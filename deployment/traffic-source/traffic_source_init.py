#!/usr/bin/env python3
"""Boot-time IS-IS leaf configuration for the standalone traffic-source image.

The module is deliberately dependency-free so it can be unit-tested on the host
and executed inside minimal router containers.  It never configures an SRv6
locator; generated IS-IS configuration always sets the overload bit.
"""

import ctypes
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import grp
import re
import socket
import struct
import subprocess
import sys
import time

FRR_CONF = Path('/etc/frr/frr.conf')
FRR_DAEMONS = Path('/etc/frr/daemons')
STATUS_FILE = Path('/run/traffic-source/status.json')
INIT_LOG = Path('/var/log/traffic-source-init.log')

VALID_MODES = {'auto', 'integrate66', 'scale1200', 'level12'}
SCALE1200_PREFIXES = (ipaddress.IPv6Network('fd30::/16'), ipaddress.IPv6Network('fd10::/16'))
FC00_PREFIX = ipaddress.IPv6Network('fc00::/16')


def log(message):
    stamp = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    line = f'[{stamp}] {message}'
    print(line, flush=True)
    try:
        INIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with INIT_LOG.open('a') as fh:
            fh.write(line + '\n')
    except OSError:
        pass


def run(args, *, check=False, timeout=15, input_text=None):
    return subprocess.run(args, input=input_text, capture_output=True, text=True,
                          timeout=timeout, check=check)


def ip_rows():
    reply = run(['ip', '-j', '-6', 'addr', 'show'], timeout=5)
    if reply.returncode != 0:
        raise RuntimeError(reply.stderr.strip() or 'ip -6 addr show failed')
    return json.loads(reply.stdout)


def interface_ipv6(rows, *, include_loopback=True):
    """Return [(ifname, IPv6Interface)] for non-tentative global IPv6 addresses."""
    result = []
    for row in rows:
        iface = row.get('ifname') or ''
        if not include_loopback and iface == 'lo':
            continue
        for addr in row.get('addr_info', []):
            if addr.get('family') != 'inet6' or addr.get('tentative') or addr.get('dadfailed'):
                continue
            try:
                value = ipaddress.IPv6Interface(f"{addr['local']}/{addr['prefixlen']}")
            except (KeyError, ValueError):
                continue
            # Python's is_global is false for ULA fc00::/7 even though those
            # addresses are the routable fabric addresses used by both labs.
            if not (value.ip.is_link_local or value.ip.is_multicast or
                    value.ip.is_loopback or value.ip.is_unspecified):
                result.append((iface, value))
    return result


def is_reserved_satellite_address(value):
    """True for addresses inside fc00:<ring 1..6>:<node 1..11>::/48."""
    try:
        ip = ipaddress.IPv6Address(str(value))
    except ValueError:
        return False
    if ip not in FC00_PREFIX:
        return False
    parts = ip.exploded.split(':')
    ring = int(parts[1], 16)
    node = int(parts[2], 16)
    return 1 <= ring <= 6 and 1 <= node <= 11


def is_scale1200_address(value):
    try:
        ip = ipaddress.IPv6Address(str(value))
    except ValueError:
        return False
    return any(ip in prefix for prefix in SCALE1200_PREFIXES)


def is_integrate66_address(value):
    try:
        ip = ipaddress.IPv6Address(str(value))
    except ValueError:
        return False
    return ip in FC00_PREFIX and not is_reserved_satellite_address(ip)


def detect_mode(rows, requested='auto'):
    """Detect integrate66/scale1200 from interface addresses.

    Non-loopback addresses are authoritative.  Loopback business prefixes are
    only used when no non-loopback global address exists yet; this prevents an
    optional loopback prefix from overriding the actual uplink evidence.
    """
    requested = (requested or 'auto').strip().lower()
    if requested not in VALID_MODES:
        raise ValueError(f'invalid TRAFFIC_ISIS_MODE {requested!r}; expected one of {sorted(VALID_MODES)}')
    if requested != 'auto':
        return requested

    for include_lo in (False, True):
        addresses = interface_ipv6(rows, include_loopback=include_lo)
        if any(is_scale1200_address(addr.ip) for _, addr in addresses):
            return 'scale1200'
        if any(is_integrate66_address(addr.ip) for _, addr in addresses):
            return 'integrate66'
    return None


def choose_uplink(rows, mode, explicit=None):
    interfaces = [row.get('ifname') for row in rows if row.get('ifname') and row.get('ifname') != 'lo']
    if explicit:
        return explicit
    nonlo = interface_ipv6(rows, include_loopback=False)
    if mode == 'scale1200':
        for iface, addr in nonlo:
            if is_scale1200_address(addr.ip):
                return iface
    if mode == 'integrate66':
        for iface, addr in nonlo:
            if is_integrate66_address(addr.ip):
                return iface
    return interfaces[0] if interfaces else 'eth0'


def wait_for_detection(requested='auto', timeout=30.0, interval=0.5):
    deadline = time.monotonic() + max(0.0, timeout)
    rows = ip_rows()
    mode = detect_mode(rows, requested)
    while mode is None and time.monotonic() < deadline:
        time.sleep(interval)
        rows = ip_rows()
        mode = detect_mode(rows, requested)
    timed_out = mode is None
    if timed_out:
        mode = 'level12'
    return {'mode': mode, 'rows': rows, 'timed_out': timed_out}


def node_name():
    return (os.environ.get('TRAFFIC_NODE_NAME') or os.environ.get('TE_NODE_NAME') or
            os.environ.get('NODE_NAME') or os.environ.get('HOSTNAME') or 'traffic-source').strip()


def forbidden_node_name(name):
    match = re.fullmatch(r'L(\d{2})(\d{2})', name or '')
    return bool(match and 1 <= int(match.group(1)) <= 6 and 1 <= int(match.group(2)) <= 11)


def system_id_hex(name):
    # Satellite system IDs begin with 0000 (66-star) or 0001 (1200-star).
    # The fixed 0002 prefix keeps generated leaf IDs outside both namespaces,
    # while the digest makes independent sources deterministic and unique.
    digest = hashlib.sha256(name.encode('utf-8')).hexdigest()
    return '0002' + digest[:8]


def dotted_system_id(name):
    raw = system_id_hex(name)
    return '.'.join(raw[i:i + 4] for i in range(0, 12, 4))


def generated_config(mode, name, uplink):
    if mode == 'scale1200':
        instance = 'OPENSN'
        is_type = 'level-2-only'
        circuit = 'level-2-only'
    elif mode == 'integrate66':
        instance = 'SRv6'
        is_type = 'level-1'
        circuit = 'level-1'
    else:
        instance = 'TRAFFIC'
        is_type = 'level-1-2'
        circuit = None

    lines = [
        '! traffic-source-autogenerated: do not edit in-place; set TRAFFIC_PRESERVE_FRR_CONF=1 for custom config',
        'frr defaults traditional',
        f'hostname {re.sub(r"[^A-Za-z0-9_.-]", "-", name)[:60] or "traffic-source"}',
        'log syslog informational',
        'service integrated-vtysh-config',
        '!',
        f'interface {uplink}',
        f' ipv6 router isis {instance}',
    ]
    if circuit:
        lines.append(f' isis circuit-type {circuit}')
    lines += [
        ' isis network point-to-point',
        'exit',
        '!',
        'interface lo',
        f' ipv6 router isis {instance}',
        ' isis passive',
        'exit',
        '!',
        f'router isis {instance}',
        f' net 49.0001.{dotted_system_id(name)}.00',
        f' is-type {is_type}',
        ' metric-style wide',
        ' set-overload-bit',
    ]
    if mode in ('integrate66', 'level12'):
        lines.append(' topology ipv6-unicast')
    if mode == 'scale1200':
        lines.append(' spf-interval level-2 2')
    lines += ['exit', '!', 'end', '']
    return '\n'.join(lines)


def meaningful_config_lines(text):
    result = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith('!') and not line.startswith('#'):
            result.append(line)
    return result


def custom_config_present(path=FRR_CONF):
    try:
        text = path.read_text()
    except OSError:
        return False
    if 'traffic-source-autogenerated' in text:
        return False
    meaningful = meaningful_config_lines(text)
    boilerplate = {'log syslog informational', 'service integrated-vtysh-config'}
    return any(line not in boilerplate for line in meaningful)


def atomic_write_config(text, path=FRR_CONF):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.traffic-source.tmp')
    tmp.write_text(text)
    try:
        os.chown(tmp, pwd.getpwnam('frr').pw_uid, grp.getgrnam('frr').gr_gid)
    except (KeyError, PermissionError, OSError):
        pass
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


def enable_isisd(path=FRR_DAEMONS):
    try:
        text = path.read_text()
    except OSError:
        return
    if re.search(r'^isisd=', text, flags=re.M):
        text = re.sub(r'^isisd=.*$', 'isisd=yes', text, flags=re.M)
    else:
        text += '\nisisd=yes\n'
    path.write_text(text)


def parse_business_prefixes(value):
    prefixes = []
    for token in re.split(r'[\s,]+', value or ''):
        if not token:
            continue
        interface = ipaddress.IPv6Interface(token)
        if interface.ip.is_multicast or interface.ip.is_link_local or interface.ip.is_unspecified:
            raise ValueError(f'invalid business prefix {token!r}')
        if is_reserved_satellite_address(interface.ip):
            raise ValueError(f'business prefix {token!r} is inside the reserved 66-star satellite range')
        prefixes.append(interface)
    return prefixes


def assign_business_prefixes(prefixes):
    run(['ip', 'link', 'set', 'lo', 'up'], timeout=5)
    assigned = []
    for interface in prefixes:
        reply = run(['ip', '-6', 'addr', 'replace', str(interface), 'dev', 'lo'], timeout=5)
        if reply.returncode != 0:
            raise RuntimeError(f'failed to assign {interface} on lo: {reply.stderr.strip()}')
        assigned.append(str(interface))
    return assigned


def configure_sysctls():
    # These sysctls are network-namespace-local because the image is intended to
    # run with its own container netns.  No host sysctl is touched.
    settings = [
        ('net.ipv6.conf.all.disable_ipv6', '0'),
        ('net.ipv6.conf.default.disable_ipv6', '0'),
        ('net.ipv6.conf.all.forwarding', '1'),
        ('net.ipv6.conf.all.accept_ra', '0'),
        # Receiving an inline-mode SRv6 packet requires host-side SRH processing
        # (segments-left is zero at the final business endpoint).  This is not
        # an SRv6 locator and does not make the leaf a transit node.
        ('net.ipv6.conf.all.seg6_enabled', '1'),
        ('net.ipv6.conf.default.seg6_enabled', '1'),
    ]
    warnings = []
    for key, value in settings:
        reply = run(['sysctl', '-w', f'{key}={value}'], timeout=5)
        if reply.returncode != 0:
            warnings.append(f'{key}: {reply.stderr.strip() or reply.stdout.strip()}')
    return warnings


def disable_tx_checksum_offload(interface):
    """Disable generic TX checksum offloading without external ethtool.

    Linux checksum offload leaves the UDP checksum field incomplete when a
    packet is later transformed by an SRv6 inline policy.  The resulting wire
    checksum is wrong for the final destination.  NETIF_F_HW_CSUM (feature
    bit 3) is the changeable generic checksum feature used by veth; IPv4/IPv6
    checksum bits are included best-effort for non-veth parents.
    """
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', interface or ''):
        return f'invalid interface name: {interface}'
    if not Path('/sys/class/net', interface).exists():
        return f'{interface}: interface not present'
    sock_ioctl = 0x8946  # SIOCETHTOOL
    set_features = 0x3B  # ETHTOOL_SFEATURES
    disabled = []
    errors = []
    for bit, label in ((3, 'tx-checksum-ip-generic'), (1, 'tx-checksum-ipv4'), (4, 'tx-checksum-ipv6')):
        # Two 32-feature blocks are enough for the checksum feature bits used
        # here.  valid selects the bit; requested=0 turns it off.
        payload = struct.pack('IIIIII', set_features, 2, 1 << bit, 0, 0, 0)
        backing = ctypes.create_string_buffer(payload, len(payload))
        ifreq = struct.pack('16sQ16x', interface.encode(), ctypes.addressof(backing))
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            fcntl.ioctl(sock.fileno(), sock_ioctl, ifreq, False)
            disabled.append(label)
        except OSError as exc:
            # Fixed or unsupported feature bits are harmless; the generic bit
            # above is the important one on the veth pairs used by both labs.
            if bit == 3:
                errors.append(f'{label}: {exc}')
        finally:
            sock.close()
    if disabled:
        return None
    return '; '.join(errors) or f'{interface}: no checksum offload feature could be changed'


def wait_and_disable_tx_checksum_offload(interface, timeout=15):
    deadline = time.time() + max(0.0, float(timeout))
    while not Path('/sys/class/net', interface).exists() and time.time() < deadline:
        time.sleep(0.25)
    return disable_tx_checksum_offload(interface)


def start_frr():
    init = Path('/usr/lib/frr/frrinit.sh')
    command = [str(init), 'start'] if init.exists() else ['service', 'frr', 'start']
    # frrinit starts watchfrr, whose daemons inherit stdout/stderr.  Capturing
    # those pipes would therefore wait forever even after frrinit itself exits.
    with open('/var/log/frr/start.log', 'ab') as output:
        reply = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, timeout=30)
    if reply.returncode != 0:
        detail = Path('/var/log/frr/start.log').read_text(errors='replace')[-1000:]
        raise RuntimeError('FRR start failed: ' + detail.strip())
    return 'frrinit start completed; details in /var/log/frr/start.log'


def frr_summary():
    summary = {}
    for key, command in {
        'isis_neighbors': ['vtysh', '-c', 'show isis neighbor'],
        'isis_database_summary': ['vtysh', '-c', 'show isis database'],
        'ipv6_routes': ['ip', '-6', 'route', 'show'],
    }.items():
        reply = run(command, timeout=8)
        summary[key] = reply.stdout if reply.returncode == 0 else reply.stderr
    return summary


def write_status(status):
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(status, indent=2, sort_keys=True) + '\n')
    os.replace(tmp, STATUS_FILE)


def main():
    requested = os.environ.get('TRAFFIC_ISIS_MODE', 'auto')
    timeout = float(os.environ.get('TRAFFIC_DETECT_TIMEOUT', '30'))
    name = node_name()
    if forbidden_node_name(name):
        raise SystemExit(f'TRAFFIC node name {name!r} is reserved for 66-star satellites; use SRC_Lxxxx/DST_Lxxxx or another non-L0101..L0611 identity')

    sysctl_warnings = configure_sysctls()
    prefixes = parse_business_prefixes(os.environ.get('TRAFFIC_BUSINESS_PREFIX') or os.environ.get('TRAFFIC_BUSINESS_PREFIXES'))
    assigned = assign_business_prefixes(prefixes)
    detection = wait_for_detection(requested, timeout=timeout)
    mode = detection['mode']
    uplink = choose_uplink(detection['rows'], mode, os.environ.get('TRAFFIC_UPLINK_IFACE'))

    preserve = os.environ.get('TRAFFIC_PRESERVE_FRR_CONF', '').lower() in ('1', 'yes', 'true', 'on')
    custom = preserve or custom_config_present()
    if custom:
        log(f'using existing /etc/frr/frr.conf unchanged (preserve={preserve})')
    else:
        text = generated_config(mode, name, uplink)
        atomic_write_config(text)
        log(f'generated {mode} IS-IS leaf config on {uplink}; overload-bit enabled; no SRv6 locator configured')

    enable_isisd()
    Path('/var/log/frr').mkdir(parents=True, exist_ok=True)
    try:
        import shutil
        shutil.chown('/var/log/frr', user='frr', group='frr')
    except (PermissionError, LookupError, OSError):
        pass
    start_output = start_frr()
    if start_output:
        log(start_output.replace('\n', ' | '))

    offload_error = wait_and_disable_tx_checksum_offload(
        uplink, float(os.environ.get('TRAFFIC_OFFLOAD_WAIT', '15')))
    if offload_error:
        sysctl_warnings.append('checksum-offload: ' + offload_error)
        log('warning: checksum offload could not be disabled: ' + offload_error)
    else:
        log(f'tx checksum offload disabled on {uplink} for SRv6-safe UDP/TCP traffic')

    # Give zebra/isisd a short grace period, then capture diagnostic evidence.
    time.sleep(float(os.environ.get('TRAFFIC_POST_START_WAIT', '3')))
    summary = frr_summary()
    status = {
        'node': name,
        'mode': mode,
        'requested_mode': requested,
        'detection_timed_out': detection['timed_out'],
        'uplink': uplink,
        'business_prefixes': assigned,
        'custom_frr_conf': custom,
        'overload_bit': True,
        'srv6_locator_configured': False,
        'sysctl_warnings': sysctl_warnings,
        'status': 'ready',
        'created_at': time.time(),
    }
    write_status(status)
    log('traffic source ready: ' + json.dumps(status, sort_keys=True))
    neighbors = (summary.get('isis_neighbors') or '').strip()
    if neighbors:
        log('show isis neighbor:\n' + neighbors)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        log(f'fatal: {exc}')
        write_status({'status': 'error', 'error': str(exc), 'created_at': time.time()})
        raise SystemExit(1)
