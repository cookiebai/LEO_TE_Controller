#!/usr/bin/env python3
"""79-container ground/external-source TCP/UDP mixed-mode validation harness for the 6x11 lab.

Topology default: 66 satellites in a non-wrapped 6x11 grid (121 physical
links, 242 directed IS-IS links), one GROUND_CTRL leaf and twelve independent
traffic-source leaves.  Resources carry a unique run label and cleanup only
uses exact names/labels belonging to this run.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_WORKDIR = SCRIPT_DIR / 'lab66-work'
INTEGRATION_IMAGE = os.environ.get('GROUND_EXT_INTEGRATION_IMAGE', 'integration:ground-ext-v3-git-20261226')
TRAFFIC_IMAGE = os.environ.get('GROUND_EXT_TRAFFIC_IMAGE', 'leo-traffic-source:isis-v6-v3-git-20261226')
LABEL_KEY = 'ground-ext-v3-tcp-v3-validation'
GROUND_IDX = 99
GROUND_IP = f'fc00:100:{GROUND_IDX:x}::2'
GROUND_GW = f'fc00:100:{GROUND_IDX:x}::1'
GROUND_SENDER = 'GROUND_CTRL'
HOST_PYTHON = Path(os.environ.get('GROUND_EXT_HOST_PYTHON') or sys.executable)
CONTROLLER_ROOT = Path(os.environ.get('LEO_TE_CONTROLLER_ROOT') or (SCRIPT_DIR.parents[1] if (SCRIPT_DIR.parents[1] / 'throughput').is_dir() else SCRIPT_DIR))
RINGS = 6
COLS = 11


def run_cmd(argv, *, input_text=None, timeout=60, check=True):
    p = subprocess.run([str(x) for x in argv], input=input_text, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"command failed {' '.join(map(str, argv[:10]))}: rc={p.returncode}: {(p.stderr or p.stdout)[-1600:]}")
    return p


def docker(*args, **kwargs):
    return run_cmd(['docker', *args], **kwargs)


def docker_exec(container, *args, input_text=None, timeout=60, check=True):
    argv = ['docker', 'exec'] + (['-i'] if input_text is not None else []) + [container, *map(str, args)]
    return run_cmd(argv, input_text=input_text, timeout=timeout, check=check)


def host_nsenter(*args, timeout=120):
    return run_cmd([
        'docker', 'run', '--rm', '--privileged', '--pid', 'host', '--network', 'host',
        '--entrypoint', 'nsenter', 'ubuntu:22.04', '-t', '1', '-m', '-p', '--', *map(str, args)
    ], timeout=timeout)


def node_name(r, n):
    return f'L{r:02d}{n:02d}'


def endpoint_ipv6(idx):
    return f'fc00:200:{idx:x}::1'


def access_pair(idx):
    return f'fc00:100:{idx:x}::1', f'fc00:100:{idx:x}::2'


def load_ext_demands(path=None):
    candidates = []
    if path:
        candidates.append(Path(path))
    candidates += [
        SCRIPT_DIR / 'demands_ext12_v3_tcp.json',
        CONTROLLER_ROOT / 'tests' / 'fixtures' / 'traffic_source_v3' / 'demands_ext12_v3_tcp.json',
    ]
    for candidate in candidates:
        if candidate.is_file():
            return json.loads(candidate.read_text()), candidate
    raise FileNotFoundError('demands_ext12_v3_tcp.json was not found beside the script or in the V3 input directory')


def full_sources(rows):
    ordered = []
    for row in rows:
        if row['src'] not in ordered:
            ordered.append(row['src'])
    return ordered


def make_small_demands():
    return [{
        'id': 'bizext001', 'src': 'L0101', 'dst': 'L0103', 'class': 'class_2_embb', 'demand': 8000,
        'tx_node': 'SRC_A', 'tx_ip': endpoint_ipv6(1),
        'rx_node': 'DST_B', 'rx_ip': endpoint_ipv6(2), 'port': 39001,
    }]


def json_objects(text):
    """Parse concatenated JSON objects even if a tool prints a prose banner first."""
    decoder = json.JSONDecoder()
    result = []
    pos = 0
    while pos < len(text):
        start = -1
        # Find the next plausible object/array start.  raw_decode either accepts
        # a complete JSON value at that exact point or the scan advances one byte.
        for idx in range(pos, len(text)):
            if text[idx] in '{[':
                start = idx
                break
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        result.append(value)
        pos = end
    return result


def last_json(text):
    rows = json_objects(text)
    if not rows:
        raise ValueError('command output did not contain a JSON object')
    return rows[-1]


def ground_frr_config(sysid='0002.0000.0099'):
    return f'''frr defaults traditional
hostname GROUND_CTRL
log file /var/log/frr/frr.log
service integrated-vtysh-config
!
interface eth0
 ipv6 router isis SRv6
 isis circuit-type level-1
 isis network point-to-point
 isis hello-interval 3
 isis hello-multiplier 3
exit
!
interface lo
 ipv6 router isis SRv6
 isis passive
exit
!
router isis SRv6
 net 49.0001.{sysid}.00
 is-type level-1
 metric-style wide
 set-overload-bit
 topology ipv6-unicast
exit
!
end
'''


class Lab66ExtV3TcpV3:
    def __init__(self, workdir, token=None, keep=False):
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.token = token or uuid.uuid4().hex[:6]
        self.prefix = f'g66{self.token}-'
        self.vprefix = f'g{self.token}'
        self.keep = keep
        self.containers = {}
        self.satellites = []
        self.leaves = {}
        self.ground = self.prefix + 'ground'
        self.state_file = self.workdir / f'lab66-{self.token}-state.json'
        self.command_log = self.workdir / f'lab66-{self.token}-commands.log'
        self.deploy_file = self.workdir / f'lab66-{self.token}-deployed.json'

    def log(self, message):
        line = f"[{time.strftime('%Y-%m-%dT%H:%M:%S%z')}] {message}"
        print(line, flush=True)
        with self.command_log.open('a') as fh:
            fh.write(line + '\n')

    def save_state(self):
        data = {'token': self.token, 'prefix': self.prefix, 'vprefix': self.vprefix,
                'containers': self.containers, 'satellites': self.satellites,
                'leaves': self.leaves, 'ground': self.ground}
        self.state_file.write_text(json.dumps(data, indent=2) + '\n')

    def load_deployed(self):
        if not self.deploy_file.is_file():
            raise RuntimeError(f'deployment file not found: {self.deploy_file}')
        data = json.loads(self.deploy_file.read_text())
        self.satellites = data['satellites']
        self.leaves = data['leaves']
        self.ground = data['ground']
        return data

    def assert_no_collision(self):
        rows = docker('ps', '-a', '--filter', f'label={LABEL_KEY}={self.token}', '--format', '{{.Names}}', check=True).stdout.split()
        if rows:
            raise RuntimeError(f'validation label collision: {rows}')

    def start_sleep_container(self, name, image, hostname, memory='256m', env=None, role='satellite'):
        argv = ['run', '-d', '--name', name, '--hostname', hostname, '--network', 'none', '--privileged',
                '--memory', memory, '--sysctl', 'net.ipv6.conf.all.disable_ipv6=0',
                '--sysctl', 'net.ipv6.conf.all.forwarding=1',
                '--label', f'{LABEL_KEY}={self.token}', '--label', f'leo-validation-role={role}',
                '--entrypoint', '/bin/sleep']
        for key, value in (env or {}).items():
            argv += ['-e', f'{key}={value}']
        argv += [image, 'infinity']
        docker(*argv, timeout=30)
        self.containers[name] = {'image': image, 'hostname': hostname, 'role': role}
        self.save_state()

    def start_traffic_container(self, endpoint, idx):
        name = self.prefix + endpoint.lower()
        env = {
            'TRAFFIC_NODE_NAME': endpoint,
            'TRAFFIC_ISIS_MODE': 'auto',
            'TRAFFIC_DETECT_TIMEOUT': '30',
            'TRAFFIC_POST_START_WAIT': '1',
            'TRAFFIC_BUSINESS_PREFIX': endpoint_ipv6(idx) + '/128',
        }
        argv = ['run', '-d', '--name', name, '--hostname', endpoint, '--network', 'none', '--privileged',
                '--memory', '192m', '--sysctl', 'net.ipv6.conf.all.disable_ipv6=0',
                '--label', f'{LABEL_KEY}={self.token}', '--label', 'leo-validation-role=traffic-source']
        for key, value in env.items():
            argv += ['-e', f'{key}={value}']
        argv += [TRAFFIC_IMAGE]
        docker(*argv, timeout=30)
        self.containers[name] = {'image': TRAFFIC_IMAGE, 'hostname': endpoint, 'role': 'traffic-source'}
        self.save_state()
        return name

    def pid(self, container):
        return docker('inspect', '-f', '{{.State.Pid}}', container).stdout.strip()

    def host_script(self, text, tag):
        path = self.workdir / f'host-{self.token}-{tag}.sh'
        path.write_text(text)
        path.chmod(0o700)
        return host_nsenter('/bin/sh', str(path), timeout=180)

    def create_grid_links(self, rings, cols, wrap):
        commands = ['set -e']
        count = 0

        def add_pair(a, iface_a, b, iface_b):
            nonlocal count
            count += 1
            ta = f'{self.vprefix}a{count:03d}'
            tb = f'{self.vprefix}b{count:03d}'
            pid_a = self.pid(a)
            pid_b = self.pid(b)
            commands.append(f'ip link add {ta} type veth peer name {tb}')
            commands.append(f'ip link set {ta} netns {pid_a} name {iface_a}')
            commands.append(f'ip link set {tb} netns {pid_b} name {iface_b}')

        cname = {node: self.prefix + node.lower() for node in self.satellites}
        for r in range(1, rings + 1):
            for n in range(1, cols + 1):
                a = node_name(r, n)
                b = node_name(r, n % cols + 1)
                add_pair(cname[a], 'eth1', cname[b], 'eth2')
        inter_range = range(1, rings + 1) if wrap else range(1, rings)
        for r in inter_range:
            r2 = r % rings + 1 if wrap else r + 1
            for n in range(1, cols + 1):
                a = node_name(r, n)
                b = node_name(r2, n)
                add_pair(cname[a], 'eth4', cname[b], 'eth3')
        self.host_script('\n'.join(commands) + '\n', 'grid')
        self.log(f'created {count} satellite veth links (wrap={wrap})')
        return count

    def create_access_link(self, sat_container, leaf_container, idx, ground=False):
        ta = f'{self.vprefix}c{idx:02x}'
        tb = f'{self.vprefix}d{idx:02x}'
        sif = 'eth0' if ground else 'eth5'
        pid_s = self.pid(sat_container)
        pid_l = self.pid(leaf_container)
        script = f'''set -e
ip link add {ta} type veth peer name {tb}
ip link set {ta} netns {pid_s} name {sif}
ip link set {tb} netns {pid_l} name eth0
'''
        self.host_script(script, f'access-{idx}')
        return sif

    def configure_satellites(self):
        def configure(node):
            c = self.prefix + node.lower()
            cfg = json.dumps({'name': node, 'man': {}, 'ports': {}}, separators=(',', ':'))
            docker_exec(c, '/bin/sh', '-c', "printf '%s' '" + cfg + "' > /cfg.sh", timeout=10)
            p = docker_exec(c, 'bash', '/configure_node66.sh', timeout=150, check=False)
            detail = ''
            if p.returncode != 0:
                log = docker_exec(c, '/bin/sh', '-c', 'tail -80 /node66-frr-setup.log 2>/dev/null; tail -80 /node66-frr-start.log 2>/dev/null', check=False).stdout
                detail = log[-1600:]
            return {'node': node, 'rc': p.returncode, 'stdout': p.stdout[-800:], 'stderr': p.stderr[-800:], 'detail': detail}

        with ThreadPoolExecutor(max_workers=min(16, len(self.satellites))) as pool:
            rows = list(pool.map(configure, self.satellites))
        bad = [row for row in rows if row['rc'] != 0]
        (self.workdir / f'configure-node66-{self.token}.json').write_text(json.dumps(rows, indent=2) + '\n')
        if bad:
            raise RuntimeError('configure_node66 failed: ' + json.dumps(bad[:3], indent=2))
        self.log(f'configure_node66 succeeded on {len(rows)} satellites')

    def start_route_monitors(self):
        def start(node):
            c = self.prefix + node.lower()
            p = docker('exec', '-d', c, 'bash', '/route_monitor.sh', timeout=15, check=False)
            return {'node': node, 'rc': p.returncode, 'output': (p.stdout + p.stderr)[-500:]}
        with ThreadPoolExecutor(max_workers=min(16, len(self.satellites))) as pool:
            rows = list(pool.map(start, self.satellites))
        bad = [row for row in rows if row['rc'] != 0]
        if bad:
            raise RuntimeError('route_monitor launch failed: ' + json.dumps(bad, indent=2))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            missing = []
            for node in self.satellites:
                c = self.prefix + node.lower()
                p = docker_exec(c, '/bin/sh', '-c', "grep -q 'LISTEN ' /var/log/leo-policy-udp-receiver.log 2>/dev/null", check=False, timeout=10)
                if p.returncode != 0:
                    missing.append(node)
            if not missing:
                self.log(f'route_monitor LISTEN confirmed on {len(self.satellites)} satellites')
                return
            time.sleep(1)
        raise RuntimeError('route_monitor did not listen on: ' + ','.join(missing[:12]))

    def configure_access(self, sat_node, leaf_container, idx, leaf_node, ground=False):
        sat_container = self.prefix + sat_node.lower()
        iface = self.create_access_link(sat_container, leaf_container, idx, ground=ground)
        gw, leaf_ip = access_pair(idx)
        docker_exec(sat_container, 'ip', 'link', 'set', iface, 'up')
        docker_exec(sat_container, 'ip', '-6', 'addr', 'replace', gw + '/64', 'dev', iface, 'nodad')
        docker_exec(sat_container, 'vtysh', '-c', 'configure terminal', '-c', f'interface {iface}',
                    '-c', 'ipv6 router isis SRv6', '-c', 'isis circuit-type level-1',
                    '-c', 'isis network point-to-point', '-c', 'isis hello-interval 3',
                    '-c', 'isis hello-multiplier 3', '-c', 'end', timeout=20)
        docker_exec(leaf_container, 'ip', 'link', 'set', 'lo', 'up')
        docker_exec(leaf_container, 'ip', 'link', 'set', 'eth0', 'up')
        docker_exec(leaf_container, 'ip', '-6', 'addr', 'replace', leaf_ip + '/64', 'dev', 'eth0', 'nodad')
        self.log(f'attached {leaf_node} to {sat_node} on {iface} ({leaf_ip})')

    def configure_ground(self, attach_sat):
        self.configure_access(attach_sat, self.ground, GROUND_IDX, 'GROUND_CTRL', ground=True)
        cfg = ground_frr_config()
        daemons = 'zebra=yes\nisisd=yes\nstaticd=yes\nbgpd=no\nospfd=no\nospf6d=no\nripd=no\nripngd=no\npimd=no\nldpd=no\nnhrpd=no\neigrpd=no\nbabeld=no\nsharpd=no\npbrd=no\nbfdd=no\nfabricd=no\nvrrpd=no\nzebra_options=" -s 90000000"\nisisd_options=" -A ::1"\n'
        script = """set -e
cat > /etc/frr/frr.conf <<'EOF_CFG'
""" + cfg + """EOF_CFG
cat > /etc/frr/daemons <<'EOF_DAEMONS'
""" + daemons + """EOF_DAEMONS
mkdir -p /var/log/frr /run/leo-te
sysctl -w net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.all.forwarding=1 net.ipv6.conf.all.accept_ra=0 >/dev/null 2>&1 || true
ip link set lo up
/usr/lib/frr/frrinit.sh start >/var/log/frr/start.log 2>&1
"""
        docker_exec(self.ground, '/bin/sh', '-c', script, timeout=30)
        self.log('ground IS-IS leaf and FRR started')

    def wait_traffic_sources(self, timeout=90):
        deadline = time.monotonic() + timeout
        pending = dict(self.leaves)
        last = {}
        while pending and time.monotonic() < deadline:
            for endpoint, spec in list(pending.items()):
                container = spec['container']
                p = docker_exec(container, 'cat', '/run/traffic-source/status.json', check=False, timeout=10)
                if p.returncode != 0:
                    last[endpoint] = 'status file missing'
                    continue
                try:
                    row = json.loads(p.stdout)
                except json.JSONDecodeError:
                    last[endpoint] = 'status file is not JSON'
                    continue
                last[endpoint] = row
                if row.get('status') == 'ready' and row.get('mode') == 'integrate66' and row.get('overload_bit') is True:
                    pending.pop(endpoint)
            if pending:
                time.sleep(2)
        if pending:
            raise RuntimeError('traffic sources not ready: ' + json.dumps({k: last.get(k) for k in pending}, indent=2)[:2400])
        self.log(f'all {len(self.leaves)} traffic sources are ready in integrate66 mode')

    def wait_topology(self, expected_nodes, expected_links, expected_leafs=None, timeout=300):
        deadline = time.monotonic() + timeout
        last = ''
        while time.monotonic() < deadline:
            p = docker_exec(self.ground, 'python3', '/LEO_TE_Controller/integration/lsdb_integrate.py',
                            '--expected-nodes', str(expected_nodes), '--expected-links', str(expected_links),
                            check=False, timeout=20)
            last = (p.stdout + p.stderr)[-2400:]
            try:
                row = json.loads(p.stdout)
                leaf_ok = expected_leafs is None or row.get('ignored_leaf_count') == expected_leafs
                if (row.get('node_count') == expected_nodes and row.get('directed_link_count') == expected_links
                        and row.get('connected') and row.get('checks_passed') and leaf_ok):
                    self.log(f'LSDB ready: nodes={expected_nodes} directed_links={expected_links}, ignored_leafs={row.get("ignored_leaf_count")}')
                    return row
            except json.JSONDecodeError:
                pass
            time.sleep(3)
        raise RuntimeError('IS-IS topology did not converge: ' + last)

    def deploy(self, mode, wrap=False, demands_path=None):
        self.assert_no_collision()
        if wrap:
            raise RuntimeError('--wrap is not supported in this delivery: configure_node66.sh and route_monitor.sh intentionally implement the non-wrapped 121-link 6x11 topology')
        if mode != 'full':
            raise RuntimeError('this delivery harness supports only the target full 66-satellite topology')
        rings, cols = RINGS, COLS
        self.satellites = [node_name(r, n) for r in range(1, RINGS + 1) for n in range(1, COLS + 1)]
        demands, source_path = load_ext_demands(demands_path)
        sources = full_sources(demands)
        if len(sources) != 12:
            raise RuntimeError(f'expected 12 ordered traffic sources in demands_ext12_v3_tcp.json, got {len(sources)}')
        leaf_specs = [(f'SRC_{src}', self.source_index(src, sources), src) for src in sources]
        demands_source = str(source_path)
        attach_ground = 'L0305'
        physical_links = rings * cols + (rings if wrap else rings - 1) * cols
        directed_links = 2 * physical_links
        demands_file = self.workdir / f'demands-{self.token}-{mode}.json'
        demands_file.write_text(json.dumps(demands, indent=2) + '\n')
        ground_env = {'NODE_NAME': 'GROUND_CTRL'}
        satellite_env = {
            'GROUND_SENDER_NAME': GROUND_SENDER,
            'GROUND_SENDER_IP': GROUND_IP,
            'GROUND_SENDER_PREFIX': 'fc00:100::/32',
        }
        for node in self.satellites:
            c = self.prefix + node.lower()
            self.start_sleep_container(c, INTEGRATION_IMAGE, node, memory='256m', env=satellite_env, role='satellite')
        self.start_sleep_container(self.ground, INTEGRATION_IMAGE, 'GROUND_CTRL', memory='512m', env=ground_env, role='ground')
        created = self.create_grid_links(rings, cols, wrap)
        self.configure_satellites()
        self.configure_ground(attach_ground)
        self.leaves = {}
        for endpoint, idx, sat in leaf_specs:
            c = self.start_traffic_container(endpoint, idx)
            self.leaves[endpoint] = {'container': c, 'index': idx, 'access_satellite': sat}
            self.configure_access(sat, c, idx, endpoint)
        self.save_state()
        self.wait_traffic_sources()
        self.start_route_monitors()
        expected_leafs = 1 + len(leaf_specs)
        topology = self.wait_topology(len(self.satellites), directed_links, expected_leafs=expected_leafs)
        result = {'token': self.token, 'mode': mode, 'wrap': wrap, 'physical_links': physical_links,
                  'directed_links': directed_links, 'created_grid_links': created,
                  'demands_file': str(demands_file), 'demands_source': demands_source,
                  'image_demands_file': '/demands_ext12_v3_tcp.json' if mode == 'full' else None,
                  'ground': self.ground, 'controller_ip': GROUND_IP, 'controller_sender': GROUND_SENDER,
                  'topology': topology, 'satellites': self.satellites, 'leaves': self.leaves,
                  'integration_image': INTEGRATION_IMAGE, 'traffic_image': TRAFFIC_IMAGE}
        self.deploy_file.write_text(json.dumps(result, indent=2) + '\n')
        self.log(f'deployment complete token={self.token}')
        return result

    @staticmethod
    def source_index(src, sources):
        # The reference demands_ext12 file uses ordinal indices 1..12 in the
        # first-seen source order.  Keep those indices stable and explicit.
        return sources.index(src) + 1

    def write_step(self, outdir, name, completed):
        (outdir / f'{name}.stdout.log').write_text(completed.stdout or '')
        (outdir / f'{name}.stderr.log').write_text(completed.stderr or '')
        return {'name': name, 'rc': completed.returncode,
                'stdout_tail': (completed.stdout or '')[-1200:], 'stderr_tail': (completed.stderr or '')[-1200:]}

    def ground_step(self, outdir, name, shell_command, timeout=300):
        self.log(f'workflow step {name}: {shell_command}')
        p = docker_exec(self.ground, 'bash', '-c', 'cd /LEO_TE_Controller && ' + shell_command,
                        timeout=timeout, check=False)
        row = self.write_step(outdir, name, p)
        if p.returncode != 0:
            raise RuntimeError(f'workflow step {name} failed rc={p.returncode}: {(p.stderr or p.stdout)[-1800:]}')
        return p, row

    def prepare_workers(self, outdir, filename='prepare-workers.json'):
        rows = []

        def probe_source_identity(item):
            endpoint, spec = item
            python = ("import sys;sys.path.insert(0,'/LEO_TE_Controller');"
                      "from integration.benchmark_workflow_integrate import resolve_endpoint_identity;"
                      "print(resolve_endpoint_identity())")
            command = (
                'tmp=/run/traffic-source/status.json.identity-probe; '
                'if [ -f /run/traffic-source/status.json ]; then mv /run/traffic-source/status.json "$tmp"; fi; '
                'trap \'if [ -f "$tmp" ]; then mv "$tmp" /run/traffic-source/status.json; fi\' EXIT; '
                f'TRAFFIC_NODE_NAME= TE_NODE_NAME= NODE_NAME= python3 -c {shlex.quote(python)}; '
                'rc=$?; exit $rc'
            )
            p = docker_exec(spec['container'], 'sh', '-c', command, timeout=20, check=False)
            lines = (p.stdout or '').strip().splitlines()
            return {'node': endpoint, 'rc': p.returncode, 'inferred': lines[-1] if lines else None,
                    'output': (p.stdout + p.stderr)[-1200:]}

        with ThreadPoolExecutor(max_workers=12) as pool:
            probe_rows = list(pool.map(probe_source_identity, sorted(self.leaves.items())))
        probe_file = outdir / filename.replace('.json', '-identity-probes.json')
        probe_file.write_text(json.dumps(probe_rows, indent=2) + '\n')
        bad_probes = [row for row in probe_rows if row['rc'] != 0 or row['inferred'] != row['node']]
        if bad_probes:
            raise RuntimeError('IS-IS automatic traffic-source identity inference failed: ' + json.dumps(bad_probes, indent=2)[:2400])
        self.log(f'IS-IS neighbor identity inference verified on {len(probe_rows)} traffic sources')

        def prepare_one(container, node, kind):
            command = f'cd /LEO_TE_Controller && sh run_integrate.sh manual prepare --controller {GROUND_IP}'
            p = docker_exec(container, 'sh', '-c', command, timeout=45, check=False)
            return {'node': node, 'kind': kind, 'rc': p.returncode, 'command': command,
                    'output': (p.stdout + p.stderr)[-1200:]}

        def satellite(node):
            return prepare_one(self.prefix + node.lower(), node, 'satellite')

        def source(item):
            endpoint, spec = item
            return prepare_one(spec['container'], endpoint, 'traffic-source')

        with ThreadPoolExecutor(max_workers=16) as pool:
            satellite_rows = list(pool.map(satellite, self.satellites))
        with ThreadPoolExecutor(max_workers=12) as pool:
            source_rows = list(pool.map(source, sorted(self.leaves.items())))
        rows = satellite_rows + source_rows

        recovered = []
        for index, row in enumerate(rows):
            if row['rc'] == 0 or row.get('kind') != 'traffic-source':
                continue
            endpoint = row['node']
            spec = self.leaves.get(endpoint)
            if not spec:
                continue
            initial_error = row['output'][-500:]
            for attempt in range(2, 7):
                time.sleep(5)
                retry = source((endpoint, spec))
                retry['retry_attempt'] = attempt
                retry['initial_error'] = initial_error
                rows[index] = retry
                if retry['rc'] == 0:
                    recovered.append(endpoint)
                    break
        if recovered:
            self.log('manual prepare recovered transient traffic-source failures: ' + ','.join(recovered))

        identity_mismatches = []
        for row in rows:
            if row['rc'] != 0:
                continue
            objects = json_objects(row['output'])
            reported = objects[-1].get('node') if objects else None
            row['reported_node'] = reported
            if reported != row['node']:
                identity_mismatches.append({'node': row['node'], 'reported_node': reported, 'kind': row['kind']})

        (outdir / filename).write_text(json.dumps(rows, indent=2) + '\n')
        bad = [row for row in rows if row['rc'] != 0]
        launched = sum('WORKER_LAUNCHED' in row['output'] for row in rows)
        if bad or launched != len(rows) or identity_mismatches:
            raise RuntimeError(f'manual prepare failed/incomplete: total={len(rows)} launched={launched} bad={bad[:5]} identity_mismatches={identity_mismatches[:5]}')
        self.log(f'manual prepare launched {launched}/{len(rows)} satellite+source workers with matching node identities')
        return {'total': len(rows), 'worker_launched': launched, 'failures': bad,
                'identity_probes': len(probe_rows), 'identity_matches': len(rows)}

    def capture_runtime_verification(self, outdir, tag='runtime', timeout=75, expected_tcp=11, expected_udp=13, traffic_start_at=None):
        # Do not burn the polling budget while the synchronized traffic clock is
        # still in its lead-in interval.  Probe the 12 sources in parallel as
        # well: under full load a sequential docker-exec scan can otherwise
        # consume most of the 60 s split-run before producing one consistent
        # process-table snapshot.
        if traffic_start_at is not None:
            lead_wait = float(traffic_start_at) + 0.75 - time.time()
            if lead_wait > 0:
                time.sleep(lead_wait)
        deadline = time.monotonic() + timeout
        capture = {'containers': {}, 'qdisc': {}, 'errors': []}
        total_clients = 0

        def probe_leaf(item):
            endpoint, spec = item
            container = spec['container']
            p = docker_exec(container, 'ps', 'aux', check=False, timeout=10)
            q = docker_exec(container, 'tc', 'qdisc', 'show', 'dev', 'eth0', check=False, timeout=10)
            return endpoint, p, q

        while time.monotonic() < deadline:
            capture = {'containers': {}, 'qdisc': {}, 'errors': []}
            total_clients = 0
            with ThreadPoolExecutor(max_workers=12) as pool:
                probe_rows = list(pool.map(probe_leaf, sorted(self.leaves.items())))
            for endpoint, p, q in probe_rows:
                text = p.stdout or ''
                capture['containers'][endpoint] = text
                capture['qdisc'][endpoint] = (q.stdout or q.stderr).strip()
                if p.returncode != 0:
                    capture['errors'].append({'endpoint': endpoint, 'error': (p.stderr or p.stdout)[-300:]})
                total_clients += sum(1 for line in text.splitlines() if 'iperf3 -c ' in line)
            if total_clients == expected_tcp + expected_udp:
                break
            time.sleep(2)
        rows = []
        for endpoint, text in sorted(capture['containers'].items()):
            for line in text.splitlines():
                if 'iperf3 -c ' not in line:
                    continue
                try:
                    command_text = line.split('iperf3 -c ', 1)[1]
                    parts = ['iperf3', '-c'] + shlex.split(command_text)
                except ValueError:
                    parts = line.split()
                transport = 'udp' if '-u' in parts else 'tcp'
                rows.append({'endpoint': endpoint, 'transport': transport, 'argv': parts, 'line': line.strip()})
        tcp_rows = [row for row in rows if row['transport'] == 'tcp']
        udp_rows = [row for row in rows if row['transport'] == 'udp']
        def has_pair(argv, flag, value):
            return flag in argv and argv.index(flag) + 1 < len(argv) and argv[argv.index(flag) + 1] == value
        report = {
            'valid': False,
            'captured_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            'total_iperf3_clients': len(rows),
            'tcp_count': len(tcp_rows),
            'udp_count': len(udp_rows),
            'tcp_with_mss_1200': sum(has_pair(row['argv'], '-M', '1200') for row in tcp_rows),
            'tcp_with_fq_rate': sum('--fq-rate' in row['argv'] for row in tcp_rows),
            'tcp_with_legacy_bitrate': sum('-b' in row['argv'] for row in tcp_rows),
            'udp_with_tcp_only_parameters': sum(('-M' in row['argv']) or ('--fq-rate' in row['argv']) for row in udp_rows),
            'udp_with_bitrate': sum('-b' in row['argv'] for row in udp_rows),
            'expected_tcp': expected_tcp,
            'expected_udp': expected_udp,
            'qdisc': capture['qdisc'],
            'rows': rows,
            'errors': capture['errors'],
        }
        report['valid'] = (len(tcp_rows) == expected_tcp and len(udp_rows) == expected_udp
                           and report['tcp_with_mss_1200'] == expected_tcp
                           and report['tcp_with_fq_rate'] == expected_tcp
                           and report['tcp_with_legacy_bitrate'] == 0
                           and report['udp_with_tcp_only_parameters'] == 0
                           and report['udp_with_bitrate'] == expected_udp
                           and not capture['errors'])
        stem = f'{tag}-runtime-verification'
        text_lines = [
            f'Runtime verification for {tag}: TCP uses -M 1200 plus --fq-rate; UDP remains -u -b',
            f"captured_at={report['captured_at']}",
            '',
        ]
        for endpoint in sorted(capture['containers']):
            text_lines.append(f'=== {endpoint}')
            text_lines.append(f"qdisc: {capture['qdisc'].get(endpoint, '')}")
            for row in rows:
                if row['endpoint'] == endpoint:
                    text_lines.append(row['line'])
            text_lines.append('')
        text_lines += [
            '=== summary',
            f"tcp iperf3 client processes with -M 1200: {report['tcp_with_mss_1200']}/{expected_tcp}",
            f"tcp iperf3 client processes with --fq-rate: {report['tcp_with_fq_rate']}/{expected_tcp}",
            f"tcp iperf3 client processes carrying legacy -b: {report['tcp_with_legacy_bitrate']}/{expected_tcp}",
            f"udp iperf3 client processes carrying TCP-only -M/--fq-rate: {report['udp_with_tcp_only_parameters']}/{expected_udp}",
            f"udp iperf3 client processes with -b: {report['udp_with_bitrate']}/{expected_udp}",
            f"valid: {report['valid']}",
        ]
        (outdir / f'{stem}.txt').write_text('\n'.join(text_lines) + '\n')
        (outdir / f'{stem}.json').write_text(json.dumps(report, indent=2) + '\n')
        if not report['valid']:
            raise RuntimeError(f'{tag} runtime iperf3 verification failed: ' + json.dumps({k: report[k] for k in (
                'total_iperf3_clients', 'tcp_count', 'udp_count', 'tcp_with_mss_1200', 'tcp_with_fq_rate',
                'tcp_with_legacy_bitrate', 'udp_with_tcp_only_parameters', 'udp_with_bitrate', 'errors')}, indent=2))
        self.log(f'{tag} runtime verification PASS: 11 TCP -M 1200/--fq-rate, 13 UDP -u/-b')
        return report

    def capture_baseline_queue_snapshot(self, outdir, clock):
        baseline_end = float(clock['phases']['baseline_end_at'])
        capture_target = baseline_end + 0.35
        wait = capture_target - time.time()
        if wait > 0:
            self.log(f'waiting {wait:.3f}s to capture baseline queue snapshot while traffic remains active')
            time.sleep(wait)
        script = r"""
import json, re, sys, time
sys.path.insert(0, '/LEO_TE_Controller')
from integration.queue_db_integrate import redis_client, local_queue_url
url = local_queue_url() or 'redis://127.0.0.1:6380/0'
client = redis_client(url, decode_responses=True, socket_timeout=3, socket_connect_timeout=2)
prefix = 'leo:queue:'
keys = sorted(k for k in client.scan_iter(prefix + '*') if re.fullmatch(r'leo:queue:L\d{4}', k))
queues = {}
invalid = []
for key in keys:
    raw = client.get(key)
    node = key[len(prefix):]
    try:
        row = json.loads(raw) if raw else None
        if not isinstance(row, dict) or row.get('node') != node:
            raise ValueError('identity mismatch')
        queues[node] = row
    except (ValueError, TypeError):
        invalid.append(node)
now = time.time()
links = [link for snap in queues.values() for link in snap.get('links', []) if isinstance(link, dict)]
ages = [now - float(snap['timestamp']) for snap in queues.values() if snap.get('timestamp') is not None]
meta = {
    'captured_at': now,
    'queue_nodes': len(queues),
    'invalid_nodes': invalid,
    'fresh_nodes_within_5s': sum(age <= 5 for age in ages),
    'snapshot_age_min_seconds': min(ages) if ages else None,
    'snapshot_age_max_seconds': max(ages) if ages else None,
    'links': len(links),
    'nonzero_queue_links': sum(float(row.get('queue_bytes') or 0) > 0 for row in links),
    'total_queue_bytes': sum(float(row.get('queue_bytes') or 0) for row in links),
    'max_queue_bytes': max([float(row.get('queue_bytes') or 0) for row in links] or [0]),
    'nonzero_loss_penalty_links': sum(float(row.get('queue_score_bytes') or 0) > float(row.get('queue_bytes') or 0) for row in links),
    'output': '/run/leo-te/result/baseline-queues.json',
}
with open('/run/leo-te/result/baseline-queues.json', 'w') as fh:
    json.dump(queues, fh, separators=(',', ':'))
    fh.write('\n')
print(json.dumps(meta, separators=(',', ':')))
"""
        p = docker_exec(self.ground, 'python3', '-c', script, check=False, timeout=25)
        if p.returncode != 0:
            raise RuntimeError('baseline queue capture failed: ' + (p.stderr or p.stdout)[-1800:])
        try:
            report = json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise RuntimeError('baseline queue capture did not return metadata: ' + p.stdout[-1000:]) from exc
        report['capture_target_at'] = capture_target
        report['baseline_end_at'] = baseline_end
        report['capture_target_offset_seconds'] = capture_target - baseline_end
        report['valid'] = (report.get('queue_nodes') == len(self.satellites)
                           and report.get('fresh_nodes_within_5s') == len(self.satellites)
                           and not report.get('invalid_nodes')
                           and report.get('nonzero_queue_links', 0) >= 1
                           and report.get('total_queue_bytes', 0) > 0)
        (outdir / 'baseline-queue-capture.json').write_text(json.dumps(report, indent=2) + '\n')
        cp = docker('cp', f'{self.ground}:/run/leo-te/result/baseline-queues.json', str(outdir / 'baseline-queues.json'), check=False, timeout=20)
        if cp.returncode != 0 or not (outdir / 'baseline-queues.json').is_file():
            raise RuntimeError('could not copy captured baseline queue snapshot: ' + (cp.stderr or cp.stdout)[-1000:])
        if not report['valid']:
            raise RuntimeError('captured baseline queue evidence is incomplete or uncongested: ' + json.dumps(report, indent=2))
        self.log(f"baseline queue snapshot captured: nodes={report['queue_nodes']} nonzero_queue_links={report['nonzero_queue_links']} total_queue_bytes={report['total_queue_bytes']:.0f}")
        return report

    def wait_no_iperf_processes(self, outdir, tag, timeout=45):
        nodes = [(node, self.prefix + node.lower()) for node in self.satellites]
        nodes += [(endpoint, spec['container']) for endpoint, spec in sorted(self.leaves.items())]
        deadline = time.monotonic() + timeout
        remaining = {}
        while time.monotonic() < deadline:
            remaining = {}
            for node, container in nodes:
                p = docker_exec(container, '/bin/sh', '-c', "ps aux | grep '[i]perf3' || true", check=False, timeout=10)
                lines = [line for line in p.stdout.splitlines() if line.strip()]
                if lines:
                    remaining[node] = lines
            if not remaining:
                report = {'status': 'all_iperf3_processes_exited', 'checked_nodes': len(nodes), 'tag': tag}
                (outdir / f'{tag}-iperf-process-exit.json').write_text(json.dumps(report, indent=2) + '\n')
                self.log(f'{tag}: all iperf3 processes exited on {len(nodes)} worker containers')
                return report
            time.sleep(2)
        raise RuntimeError(f'{tag}: iperf3 processes still running: ' + json.dumps({k: v[:2] for k, v in list(remaining.items())[:6]}, indent=2))

    def capture_socket_isolation(self, outdir, traffic_start_at=None):
        """Verify zero residual control-port state and full one-shot server readiness."""
        nodes = [(node, self.prefix + node.lower()) for node in self.satellites]
        nodes += [(endpoint, spec['container']) for endpoint, spec in sorted(self.leaves.items())]
        probe_cmd = (
            "echo __RESIDUAL__; "
            "ss -H -tan 2>/dev/null | grep -E 'TIME-WAIT|FIN-WAIT|CLOSE-WAIT|LAST-ACK' | grep -E ':(310[0-9]{2}|320[0-9]{2})' || true; "
            "echo __LISTEN__; "
            "ss -H -ltn 2>/dev/null | grep -E ':(310[0-9]{2})' || true"
        )

        def probe(item):
            node, container = item
            p = docker_exec(container, '/bin/sh', '-c', probe_cmd, check=False, timeout=10)
            lines = p.stdout.splitlines()
            try:
                split_at = lines.index('__LISTEN__')
                residual_lines = [line for line in lines[1:split_at] if line.strip()]
                listen_lines = [line for line in lines[split_at + 1:] if line.strip()]
            except ValueError:
                residual_lines = []
                listen_lines = []
            return {'node': node, 'container': container, 'returncode': p.returncode,
                    'residual_lines': residual_lines, 'residual_count': len(residual_lines),
                    'listen_lines': listen_lines, 'listen_count': len(listen_lines),
                    'error': (p.stderr or '')[-300:] if p.returncode else ''}

        deadline = time.monotonic() + max(1.0, float(traffic_start_at or time.time()) - time.time() - 1.0)
        rows = []
        while True:
            with ThreadPoolExecutor(max_workers=16) as pool:
                rows = list(pool.map(probe, nodes))
            residual_total = sum(row['residual_count'] for row in rows)
            listener_total = sum(row['listen_count'] for row in rows)
            probe_errors = [row for row in rows if row['returncode'] != 0]
            if residual_total == 0 and listener_total == 24 and not probe_errors:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(1.0)

        report = {
            'checked_nodes': len(rows),
            'residual_total': sum(row['residual_count'] for row in rows),
            'listener_total': sum(row['listen_count'] for row in rows),
            'expected_listener_total': 24,
            'nodes_with_residual': [row['node'] for row in rows if row['residual_count']],
            'nodes_with_listeners': {row['node']: row['listen_count'] for row in rows if row['listen_count']},
            'rows': rows,
            'port_ranges': ['31000-31099', '32000-32099'],
            'states': ['TIME-WAIT', 'FIN-WAIT', 'CLOSE-WAIT', 'LAST-ACK'],
        }
        report['valid'] = (report['residual_total'] == 0 and report['listener_total'] == 24
                           and not [row for row in rows if row['returncode'] != 0])
        (outdir / 'te-socket-isolation.json').write_text(json.dumps(report, indent=2) + '\n')
        if not report['valid']:
            raise RuntimeError('TE socket isolation/readiness check failed: ' + json.dumps({
                'residual_total': report['residual_total'], 'nodes_with_residual': report['nodes_with_residual'][:12],
                'listener_total': report['listener_total'], 'expected_listener_total': 24}, indent=2))
        self.log(f"TE socket isolation/readiness PASS: 24 control listeners, zero residual states on {len(rows)} workers")
        return report

    def copy_ground_result(self, outdir, tag):
        target = outdir / f'{tag}-ground-result'
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        p = docker('cp', f'{self.ground}:/run/leo-te/result/.', str(target), check=False, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(f'could not copy {tag} ground result: {(p.stderr or p.stdout)[-1000:]}')
        return target

    def host_python(self):
        return str(HOST_PYTHON) if HOST_PYTHON.is_file() else sys.executable

    def summarize_split_phase(self, outdir, result_dir, phase):
        script = CONTROLLER_ROOT / 'throughput' / 'bin' / 'throughput_summary.py'
        output = outdir / f'{phase}.json'
        cmd = [self.host_python(), str(script), '--demands', str(result_dir / 'demands.json'),
               '--evidence-dir', str(result_dir / 'collected' / 'evidence'),
               '--warmup', '10', '--duration', '45', '--output', str(output)]
        p = run_cmd(cmd, timeout=90, check=False)
        (outdir / f'{phase}-summary.stdout.log').write_text(p.stdout or '')
        (outdir / f'{phase}-summary.stderr.log').write_text(p.stderr or '')
        if p.returncode != 0 or not output.is_file():
            raise RuntimeError(f'{phase} split summary failed rc={p.returncode}: {(p.stderr or p.stdout)[-1200:]}')
        return json.loads(output.read_text())

    def compare_split_summaries(self, outdir):
        script = CONTROLLER_ROOT / 'throughput' / 'bin' / 'throughput_compare.py'
        output = outdir / 'comparison.json'
        cmd = [self.host_python(), str(script), '--baseline', str(outdir / 'baseline.json'),
               '--te', str(outdir / 'te.json'), '--output', str(output)]
        p = run_cmd(cmd, timeout=30, check=False)
        (outdir / 'comparison.stdout.log').write_text(p.stdout or '')
        (outdir / 'comparison.stderr.log').write_text(p.stderr or '')
        if not output.is_file():
            raise RuntimeError(f'split comparison did not write output rc={p.returncode}: {(p.stderr or p.stdout)[-1200:]}')
        return json.loads(output.read_text())

    def analyze_evidence(self, outdir, split=False):
        script = SCRIPT_DIR / 'analyze_mixed_results.py'
        if not script.is_file():
            self.log('analyze_mixed_results.py not found beside orchestrator; skipping derived analysis')
            return None
        cmd = [self.host_python(), str(script), '--evidence-dir', str(outdir)]
        if split:
            cmd.append('--split-mode')
        p = run_cmd(cmd, timeout=60, check=False)
        (outdir / 'analysis.stdout.log').write_text(p.stdout or '')
        (outdir / 'analysis.stderr.log').write_text(p.stderr or '')
        if p.returncode != 0:
            raise RuntimeError(f'derived analysis failed rc={p.returncode}: {(p.stderr or p.stdout)[-1200:]}')
        row = json.loads((outdir / 'analysis-mixed.json').read_text())
        return row

    def run_workflow(self, evidence_dir=None, demands_container_file='/demands_ext12_v3_tcp.json', udp_only=False):
        deployed = self.load_deployed()
        if evidence_dir is None:
            evidence_dir = self.workdir / f'evidence-{self.token}'
        outdir = Path(evidence_dir).resolve()
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / 'deployment.json').write_text(json.dumps(deployed, indent=2) + '\n')
        summary = {'token': self.token, 'ground': self.ground, 'controller_ip': GROUND_IP,
                   'controller_sender': GROUND_SENDER, 'steps': [], 'checks': {}}
        try:
            p, row = self.ground_step(outdir, '01-init',
                f'sh run_integrate.sh manual init --ground --controller {GROUND_IP} --policy-owner task1', timeout=45)
            init = last_json(p.stdout)
            summary['checks']['init'] = init
            summary['steps'].append(row)

            prepare_report = self.prepare_workers(outdir)
            summary['checks']['prepare'] = prepare_report

            p, row = self.ground_step(outdir, '03-topology',
                f'sh run_integrate.sh manual topology --demands-file {demands_container_file}', timeout=180)
            topology_report = last_json(p.stdout)
            summary['checks']['topology'] = {
                'node_count': topology_report.get('node_count'),
                'directed_link_count': topology_report.get('directed_link_count'),
                'ignored_leaf_count': topology_report.get('ignored_leaf_count'),
                'demand_count': len(topology_report.get('demands', [])),
                'total_demand_kbps': sum(float(d.get('demand', 0)) for d in topology_report.get('demands', [])),
                'skipped': topology_report.get('skipped'),
                'protocol_counts': {
                    proto: sum(1 for d in topology_report.get('demands', []) if str(d.get('protocol') or '').lower() == proto)
                    for proto in ('tcp', 'udp')
                },
            }
            summary['steps'].append(row)
            expected_directed = deployed.get('directed_links', 242)
            if (topology_report.get('node_count') != 66 or topology_report.get('directed_link_count') != expected_directed
                    or topology_report.get('ignored_leaf_count') != 13 or len(topology_report.get('demands', [])) != 24
                    or topology_report.get('skipped') != []
                    or summary['checks']['topology']['protocol_counts'] != {'tcp': 11, 'udp': 13}):
                raise RuntimeError('topology acceptance mismatch: ' + json.dumps(summary['checks']['topology'], indent=2))

            p, row = self.ground_step(outdir, '04-traffic',
                ('sh run_integrate.sh manual traffic ' + ('-u ' if udp_only else '') + '--total-duration 150 --lead-seconds 15 '
                '--baseline-seconds 45 --te-seconds 45 --ready-timeout 10'), timeout=120)
            traffic = last_json(p.stdout)
            summary['checks']['traffic'] = traffic
            summary['steps'].append(row)
            if traffic.get('status') != 'TRAFFIC_SCHEDULED' or traffic.get('missing_prepared_workers') or traffic.get('missing_business_workers'):
                raise RuntimeError('traffic scheduling acceptance failed: ' + json.dumps(traffic, indent=2)[:2400])
            summary['checks']['runtime_verification'] = self.capture_runtime_verification(outdir, 'fqrate', traffic_start_at=traffic['clock']['start_at'])

            p, row = self.ground_step(outdir, '05-solve', 'sh run_integrate.sh manual solve', timeout=180)
            solve = last_json(p.stdout)
            summary['checks']['solve'] = solve
            summary['steps'].append(row)
            if solve.get('status') != 'PLAN_READY' or solve.get('routes') != 24:
                raise RuntimeError('solver acceptance failed: ' + json.dumps(solve, indent=2))

            p, row = self.ground_step(outdir, '06-publish', 'sh run_integrate.sh manual publish --policy-transport udp', timeout=90)
            publish = last_json(p.stdout)
            summary['checks']['publish'] = publish
            summary['steps'].append(row)
            if (publish.get('execution_status') != 'task1_installation_confirmed' or publish.get('installed') != 24
                    or publish.get('failed_or_missing') != 0):
                raise RuntimeError('policy publication acceptance failed: ' + json.dumps(publish, indent=2)[:2400])

            p, row = self.ground_step(outdir, '07-te', 'sh run_integrate.sh manual te --settle-seconds 20', timeout=60)
            summary['checks']['te'] = last_json(p.stdout)
            summary['steps'].append(row)

            p, row = self.ground_step(outdir, '08-measure', 'sh run_integrate.sh manual measure', timeout=240)
            measure = last_json(p.stdout)
            summary['checks']['measure'] = measure
            summary['steps'].append(row)
            if measure.get('status') != 'MEASUREMENT_COMPLETE' or measure.get('comparison_valid') is not True:
                raise RuntimeError('measurement acceptance failed: ' + json.dumps(measure, indent=2)[:2400])

            self.collect_evidence(outdir, summary)
            analysis = self.analyze_evidence(outdir, split=False)
            strict_pass = True if analysis is None else bool(analysis.get('strict_rate_acceptance', {}).get('pass'))
            if analysis is not None:
                summary['checks']['analysis'] = {
                    'overall': analysis.get('overall'),
                    'strict_rate_acceptance': analysis.get('strict_rate_acceptance'),
                }
            summary['status'] = 'PASS' if strict_pass else 'FAIL_STRICT_RATE'
            self.log('ground/external-source TCP/UDP mixed workflow ' + summary['status'])
        except Exception as exc:
            summary['status'] = 'FAIL'
            summary['error'] = str(exc)
            try:
                self.collect_evidence(outdir, summary)
            except Exception as collect_exc:
                summary['collect_error'] = str(collect_exc)
            (outdir / 'validation-summary.json').write_text(json.dumps(summary, indent=2) + '\n')
            raise
        (outdir / 'validation-summary.json').write_text(json.dumps(summary, indent=2) + '\n')
        return summary

    def run_split_workflow(self, evidence_dir=None, demands_container_file='/demands_ext12_v3_tcp.json', udp_only=False):
        deployed = self.load_deployed()
        if evidence_dir is None:
            evidence_dir = self.workdir / f'evidence-split-{self.token}'
        outdir = Path(evidence_dir).resolve()
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / 'deployment.json').write_text(json.dumps(deployed, indent=2) + '\n')
        summary = {'token': self.token, 'ground': self.ground, 'controller_ip': GROUND_IP,
                   'controller_sender': GROUND_SENDER, 'mode': 'split-independent-runs', 'steps': [], 'checks': {}}
        traffic_args = ('-u ' if udp_only else '') + '--total-duration 60 --lead-seconds 30 --baseline-seconds 45 --te-seconds 1 --ready-timeout 10'
        try:
            p, row = self.ground_step(outdir, '01-init-baseline',
                f'sh run_integrate.sh manual init --ground --controller {GROUND_IP} --policy-owner task1', timeout=45)
            summary['checks']['init_baseline'] = last_json(p.stdout)
            summary['steps'].append(row)

            prepare_report = self.prepare_workers(outdir, filename='prepare-workers-baseline.json')
            summary['checks']['prepare_baseline'] = prepare_report

            p, row = self.ground_step(outdir, '03-topology-baseline',
                f'sh run_integrate.sh manual topology --demands-file {demands_container_file}', timeout=180)
            topology_report = last_json(p.stdout)
            topology_check = {
                'node_count': topology_report.get('node_count'),
                'directed_link_count': topology_report.get('directed_link_count'),
                'ignored_leaf_count': topology_report.get('ignored_leaf_count'),
                'demand_count': len(topology_report.get('demands', [])),
                'total_demand_kbps': sum(float(d.get('demand', 0)) for d in topology_report.get('demands', [])),
                'skipped': topology_report.get('skipped'),
                'protocol_counts': {
                    proto: sum(1 for d in topology_report.get('demands', []) if str(d.get('protocol') or '').lower() == proto)
                    for proto in ('tcp', 'udp')
                },
            }
            summary['checks']['topology_baseline'] = topology_check
            summary['steps'].append(row)
            if (topology_report.get('node_count') != 66 or topology_report.get('directed_link_count') != deployed.get('directed_links', 242)
                    or topology_report.get('ignored_leaf_count') != 13 or len(topology_report.get('demands', [])) != 24
                    or topology_report.get('skipped') != [] or topology_check['protocol_counts'] != {'tcp': 11, 'udp': 13}):
                raise RuntimeError('baseline topology acceptance mismatch: ' + json.dumps(topology_check, indent=2))

            p, row = self.ground_step(outdir, '04-traffic-baseline',
                'sh run_integrate.sh manual traffic ' + traffic_args, timeout=90)
            traffic = last_json(p.stdout)
            summary['checks']['traffic_baseline'] = traffic
            summary['steps'].append(row)
            if traffic.get('status') != 'TRAFFIC_SCHEDULED' or traffic.get('missing_prepared_workers') or traffic.get('missing_business_workers'):
                raise RuntimeError('baseline traffic scheduling acceptance failed: ' + json.dumps(traffic, indent=2)[:2400])
            summary['checks']['runtime_verification_baseline'] = self.capture_runtime_verification(outdir, 'baseline', traffic_start_at=traffic['clock']['start_at'])
            queue_capture = self.capture_baseline_queue_snapshot(outdir, traffic['clock'])
            summary['checks']['baseline_queue_capture'] = queue_capture

            p, row = self.ground_step(outdir, '07-measure-baseline', 'sh run_integrate.sh manual measure', timeout=150)
            measure_baseline = last_json(p.stdout)
            summary['checks']['measure_baseline_raw'] = measure_baseline
            summary['steps'].append(row)
            if measure_baseline.get('collected_evidence') != 48 or 'baseline' not in measure_baseline:
                raise RuntimeError('baseline independent measurement incomplete: ' + json.dumps(measure_baseline, indent=2)[:2400])
            summary['checks']['process_exit_baseline'] = self.wait_no_iperf_processes(outdir, 'baseline')

            solve_command = ('sh run_integrate.sh manual solve --post-exit '
                             '--queues-file /run/leo-te/result/baseline-queues.json '
                             '--as-of ' + format(float(queue_capture['captured_at']), '.6f'))
            p, row = self.ground_step(outdir, '08-solve-after-baseline-exit', solve_command, timeout=180)
            solve = last_json(p.stdout)
            summary['checks']['solve'] = solve
            summary['steps'].append(row)
            if solve.get('status') != 'PLAN_READY' or solve.get('routes') != 24:
                raise RuntimeError('solver acceptance failed after baseline process exit: ' + json.dumps(solve, indent=2))

            p, row = self.ground_step(outdir, '09-publish-after-baseline-exit', 'sh run_integrate.sh manual publish --policy-transport udp --post-exit', timeout=90)
            publish = last_json(p.stdout)
            summary['checks']['publish'] = publish
            summary['steps'].append(row)
            if (publish.get('execution_status') != 'task1_installation_confirmed' or publish.get('installed') != 24
                    or publish.get('failed_or_missing') != 0):
                raise RuntimeError('policy publication acceptance failed after baseline process exit: ' + json.dumps(publish, indent=2)[:2400])

            baseline_result = self.copy_ground_result(outdir, 'baseline')
            for name in ('session.json', 'clock.json', 'demands.json', 'nodes.json', 'topology.json', 'plan.json',
                         'policy-export.json', 'policy-install.json', 'workflow.json', 'baseline.json'):
                src = baseline_result / name
                if src.is_file():
                    shutil.copy2(src, outdir / f'baseline-run-{name}')
            for name in ('plan.json', 'policy-export.json', 'policy-install.json'):
                src = baseline_result / name
                if src.is_file():
                    shutil.copy2(src, outdir / name)

            baseline_clock = json.loads((outdir / 'baseline-run-clock.json').read_text())
            minimum_socket_idle_seconds = 150.0
            traffic_lead_seconds = 30.0
            wait_until = float(baseline_clock['end_at']) + minimum_socket_idle_seconds - traffic_lead_seconds
            quiet_seconds = max(0.0, wait_until - time.time())
            timing = {
                'baseline_traffic_end_at': float(baseline_clock['end_at']),
                'minimum_socket_idle_seconds': minimum_socket_idle_seconds,
                'traffic_lead_seconds': traffic_lead_seconds,
                'init_te_not_before': wait_until,
                'quiet_sleep_seconds': quiet_seconds,
            }
            (outdir / 'split-inter-phase-timing.json').write_text(json.dumps(timing, indent=2) + '\n')
            self.log(f'split inter-phase quiet period: {quiet_seconds:.3f}s; target TE socket idle >= {minimum_socket_idle_seconds:.1f}s')
            if quiet_seconds:
                time.sleep(quiet_seconds)

            p, row = self.ground_step(outdir, '11-init-te',
                f'sh run_integrate.sh manual init --ground --controller {GROUND_IP} --policy-owner task1', timeout=45)
            summary['checks']['init_te'] = last_json(p.stdout)
            summary['steps'].append(row)

            prepare_report = self.prepare_workers(outdir, filename='prepare-workers-te.json')
            summary['checks']['prepare_te'] = prepare_report

            p, row = self.ground_step(outdir, '13-topology-te',
                f'sh run_integrate.sh manual topology --demands-file {demands_container_file}', timeout=180)
            topology_report = last_json(p.stdout)
            topology_check = {
                'node_count': topology_report.get('node_count'),
                'directed_link_count': topology_report.get('directed_link_count'),
                'ignored_leaf_count': topology_report.get('ignored_leaf_count'),
                'demand_count': len(topology_report.get('demands', [])),
                'total_demand_kbps': sum(float(d.get('demand', 0)) for d in topology_report.get('demands', [])),
                'skipped': topology_report.get('skipped'),
                'protocol_counts': {
                    proto: sum(1 for d in topology_report.get('demands', []) if str(d.get('protocol') or '').lower() == proto)
                    for proto in ('tcp', 'udp')
                },
            }
            summary['checks']['topology_te'] = topology_check
            summary['steps'].append(row)
            if (topology_report.get('node_count') != 66 or topology_report.get('directed_link_count') != deployed.get('directed_links', 242)
                    or topology_report.get('ignored_leaf_count') != 13 or len(topology_report.get('demands', [])) != 24
                    or topology_report.get('skipped') != [] or topology_check['protocol_counts'] != {'tcp': 11, 'udp': 13}):
                raise RuntimeError('TE topology acceptance mismatch: ' + json.dumps(topology_check, indent=2))

            p, row = self.ground_step(outdir, '14-traffic-te',
                'sh run_integrate.sh manual traffic ' + traffic_args, timeout=90)
            traffic = last_json(p.stdout)
            summary['checks']['traffic_te'] = traffic
            summary['steps'].append(row)
            if traffic.get('status') != 'TRAFFIC_SCHEDULED' or traffic.get('missing_prepared_workers') or traffic.get('missing_business_workers'):
                raise RuntimeError('TE traffic scheduling acceptance failed: ' + json.dumps(traffic, indent=2)[:2400])
            timing = json.loads((outdir / 'split-inter-phase-timing.json').read_text())
            timing['te_traffic_start_at'] = float(traffic['clock']['start_at'])
            timing['actual_socket_idle_seconds'] = timing['te_traffic_start_at'] - timing['baseline_traffic_end_at']
            timing['socket_idle_acceptance'] = timing['actual_socket_idle_seconds'] >= timing['minimum_socket_idle_seconds']
            (outdir / 'split-inter-phase-timing.json').write_text(json.dumps(timing, indent=2) + '\n')
            summary['checks']['split_inter_phase_timing'] = timing
            if not timing['socket_idle_acceptance']:
                raise RuntimeError('split runs are not sufficiently independent: ' + json.dumps(timing, indent=2))
            summary['checks']['socket_isolation_te'] = self.capture_socket_isolation(outdir, traffic_start_at=traffic['clock']['start_at'])
            summary['checks']['runtime_verification_te'] = self.capture_runtime_verification(outdir, 'te', traffic_start_at=traffic['clock']['start_at'])

            p, row = self.ground_step(outdir, '17-measure-te', 'sh run_integrate.sh manual measure', timeout=150)
            measure_te = last_json(p.stdout)
            summary['checks']['measure_te_raw'] = measure_te
            summary['steps'].append(row)
            if measure_te.get('collected_evidence') != 48 or 'baseline' not in measure_te:
                raise RuntimeError('TE independent measurement incomplete: ' + json.dumps(measure_te, indent=2)[:2400])
            te_result = self.copy_ground_result(outdir, 'te')
            summary['checks']['process_exit_te'] = self.wait_no_iperf_processes(outdir, 'te')
            for name in ('session.json', 'clock.json', 'demands.json', 'nodes.json', 'topology.json', 'workflow.json', 'baseline.json'):
                src = te_result / name
                if src.is_file():
                    shutil.copy2(src, outdir / f'te-run-{name}')

            self.collect_evidence(outdir, summary)

            baseline_summary = self.summarize_split_phase(outdir, baseline_result, 'baseline')
            te_summary = self.summarize_split_phase(outdir, te_result, 'te')
            comparison = self.compare_split_summaries(outdir)
            summary['checks']['split_summary'] = {
                'baseline_R_mbps': baseline_summary.get('R_mbps'),
                'te_R_mbps': te_summary.get('R_mbps'),
                'comparison_valid': comparison.get('valid'),
                'comparison_checks': comparison.get('checks'),
                'improvement_percent': comparison.get('improvement_percent'),
            }
            analysis = self.analyze_evidence(outdir, split=True)
            if analysis is not None:
                summary['checks']['analysis'] = {
                    'overall': analysis.get('overall'),
                    'strict_rate_acceptance': analysis.get('strict_rate_acceptance'),
                }
            if comparison.get('valid') is not True:
                raise RuntimeError('split comparison did not pass throughput_compare checks: ' + json.dumps(comparison, indent=2)[:2400])
            if analysis and not analysis.get('strict_rate_acceptance', {}).get('pass'):
                raise RuntimeError('split strict rate acceptance failed: ' + json.dumps(analysis.get('strict_rate_acceptance'), indent=2)[:2400])
            summary['status'] = 'PASS'
            self.log('ground/external-source split TCP/UDP mixed workflow PASS')
        except Exception as exc:
            summary['status'] = 'FAIL'
            summary['error'] = str(exc)
            (outdir / 'validation-summary.json').write_text(json.dumps(summary, indent=2) + '\n')
            raise
        (outdir / 'validation-summary.json').write_text(json.dumps(summary, indent=2) + '\n')
        return summary

    def collect_evidence(self, outdir, summary):
        result_dir = outdir / 'ground-result'
        result_dir.mkdir(exist_ok=True)
        docker('cp', f'{self.ground}:/run/leo-te/result/.', str(result_dir), check=False, timeout=60)
        for name in ('session.json', 'clock.json', 'demands.json', 'nodes.json', 'topology.json', 'plan.json',
                     'policy-export.json', 'policy-install.json', 'te-window.json', 'baseline.json', 'te.json',
                     'comparison.json', 'workflow.json'):
            src = result_dir / name
            if src.is_file():
                shutil.copy2(src, outdir / name)
        logs_dir = outdir / 'receiver-logs'
        logs_dir.mkdir(exist_ok=True)
        ground_requests = 0
        receiver_files = 0
        listen_count = 0
        for node in self.satellites:
            c = self.prefix + node.lower()
            target = logs_dir / f'{node}.log'
            p = docker('cp', f'{c}:/var/log/leo-policy-udp-receiver.log', str(target), check=False, timeout=15)
            if p.returncode == 0 and target.is_file():
                receiver_files += 1
                text = target.read_text(errors='replace')
                if 'LISTEN ' in text:
                    listen_count += 1
                ground_requests += text.count('"sender":"GROUND_CTRL"')
        status_dir = outdir / 'traffic-source-status'
        status_dir.mkdir(exist_ok=True)
        source_ready = 0
        for endpoint, spec in self.leaves.items():
            p = docker_exec(spec['container'], 'cat', '/run/traffic-source/status.json', check=False, timeout=10)
            if p.returncode == 0:
                target = status_dir / f'{endpoint}.json'
                target.write_text(p.stdout)
                try:
                    row = json.loads(p.stdout)
                    source_ready += int(row.get('status') == 'ready' and row.get('mode') == 'integrate66')
                except json.JSONDecodeError:
                    pass
        traffic_logs_dir = outdir / 'traffic-logs'
        traffic_logs_dir.mkdir(exist_ok=True)
        traffic_nodes = [(node, self.prefix + node.lower()) for node in self.satellites]
        traffic_nodes += [(endpoint, spec['container']) for endpoint, spec in sorted(self.leaves.items())]
        traffic_log_count = 0
        traffic_log_missing = []
        combined_traffic = []
        run_id = None
        session_file = result_dir / 'session.json'
        if session_file.is_file():
            try:
                run_id = json.loads(session_file.read_text()).get('run_id')
            except (OSError, ValueError, AttributeError):
                run_id = None
        if run_id:
            container_log_path = f'/run/leo-te/throughput/{run_id}/benchmark/traffic.log'
            for node, container in traffic_nodes:
                target = traffic_logs_dir / f'{node}.traffic.log'
                p = docker('cp', f'{container}:{container_log_path}', str(target), check=False, timeout=15)
                if p.returncode == 0 and target.is_file():
                    traffic_log_count += 1
                    combined_traffic.append(f'===== {node} {container_log_path} =====\n' + target.read_text(errors='replace'))
                else:
                    traffic_log_missing.append(node)
            (outdir / 'traffic.log').write_text('\n'.join(combined_traffic))
        summary['checks']['traffic_log_evidence'] = {
            'run_id': run_id,
            'files': traffic_log_count,
            'expected_workers': len(traffic_nodes),
            'missing': traffic_log_missing,
        }

        protocol_report = {'valid': False, 'error': 'protocol evidence not checked'}
        demands_copy = result_dir / 'demands.json'
        evidence_copy = result_dir / 'collected' / 'evidence'
        if demands_copy.is_file() and evidence_copy.is_dir():
            demands_rows = json.loads(demands_copy.read_text())
            expected = {str(d['id']): str(d.get('protocol') or d.get('transport') or '').lower()
                        for d in demands_rows}
            observed = {}
            for path in sorted(evidence_copy.glob('*.json')):
                try:
                    row = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                flow_id = str(row.get('flow_id') or '')
                role = str(row.get('measurement_role') or '')
                transport = str(row.get('transport') or row.get('protocol') or '').lower()
                if flow_id and role in ('tx', 'rx'):
                    observed[(flow_id, role)] = {
                        'transport': transport,
                        'path': str(path.relative_to(outdir)) if path.is_relative_to(outdir) else str(path),
                    }
            mismatches = []
            missing = []
            for flow_id, expected_proto in sorted(expected.items()):
                for role in ('tx', 'rx'):
                    item = observed.get((flow_id, role))
                    if not item:
                        missing.append({'flow_id': flow_id, 'role': role})
                    elif item['transport'] != expected_proto:
                        mismatches.append({
                            'flow_id': flow_id, 'role': role,
                            'expected': expected_proto, 'actual': item['transport'],
                            'path': item['path'],
                        })
            tx_counts = {proto: sum(1 for (flow, role), item in observed.items()
                                    if role == 'tx' and item['transport'] == proto)
                         for proto in ('tcp', 'udp')}
            rx_counts = {proto: sum(1 for (flow, role), item in observed.items()
                                    if role == 'rx' and item['transport'] == proto)
                         for proto in ('tcp', 'udp')}
            expected_counts = {proto: sum(1 for value in expected.values() if value == proto)
                               for proto in ('tcp', 'udp')}
            sorted_flow_ids = sorted(expected)
            parity_fallback = [('udp' if index % 2 == 0 else 'tcp') for index in range(len(sorted_flow_ids))]
            sorted_actual_tx = [observed.get((flow, 'tx'), {}).get('transport') for flow in sorted_flow_ids]
            protocol_report = {
                'valid': not missing and not mismatches and expected_counts == {'tcp': 11, 'udp': 13}
                         and tx_counts == expected_counts and rx_counts == expected_counts,
                'expected_counts': expected_counts,
                'tx_counts': tx_counts,
                'rx_counts': rx_counts,
                'evidence_entries': len(observed),
                'missing': missing,
                'mismatches': mismatches,
                'legacy_sorted_id_parity_transports': parity_fallback,
                'actual_tx_transports_by_sorted_flow': sorted_actual_tx,
                'matches_legacy_sorted_id_parity': sorted_actual_tx == parity_fallback,
                'per_flow': {
                    flow: {
                        'expected': proto,
                        'tx': observed.get((flow, 'tx'), {}).get('transport'),
                        'rx': observed.get((flow, 'rx'), {}).get('transport'),
                    }
                    for flow, proto in sorted(expected.items())
                },
            }
        (outdir / 'protocol-validation.json').write_text(json.dumps(protocol_report, indent=2, ensure_ascii=False) + '\n')
        summary['checks']['protocol_validation'] = protocol_report
        summary['checks']['receiver_evidence'] = {
            'receiver_log_files': receiver_files,
            'listen_count': listen_count,
            'ground_ctrl_request_lines': ground_requests,
        }
        summary['checks']['traffic_source_evidence'] = {'ready_integrate66_count': source_ready, 'expected': len(self.leaves)}
        if listen_count != len(self.satellites):
            raise RuntimeError(f'receiver listen evidence incomplete: {listen_count}/{len(self.satellites)}')
        if ground_requests < 24:
            raise RuntimeError(f'GROUND_CTRL request evidence incomplete: {ground_requests} request lines')
        if not protocol_report.get('valid'):
            raise RuntimeError('per-flow TCP/UDP transport evidence mismatch: ' + json.dumps(protocol_report, indent=2)[:2400])
        if run_id and traffic_log_count != len(traffic_nodes):
            raise RuntimeError(f'traffic.log evidence incomplete: {traffic_log_count}/{len(traffic_nodes)} missing={traffic_log_missing[:12]}')
        self.log(f'evidence collected: receiver_logs={receiver_files}, GROUND_CTRL requests={ground_requests}, ready_sources={source_ready}, traffic_logs={traffic_log_count}, protocol_valid={protocol_report.get("valid")}')

    def cleanup(self):
        rows = docker('ps', '-a', '--filter', f'label={LABEL_KEY}={self.token}', '--format', '{{.Names}}', check=False).stdout.split()
        names = sorted(set(rows) | set(self.containers))
        if not names and self.state_file.exists():
            try:
                names = sorted(json.loads(self.state_file.read_text())['containers'])
            except (OSError, ValueError, KeyError):
                names = []
        if names:
            docker('rm', '-f', *names, check=False, timeout=180)
        sweep = f'''for dev in $(ip -o link show 2>/dev/null | awk -F': ' '{{print $2}}' | grep '^{self.vprefix}[abcd]'); do ip link del "$dev" 2>/dev/null || true; done
'''
        try:
            self.host_script(sweep, 'cleanup')
        except Exception as exc:
            self.log(f'host veth sweep warning: {exc}')
        left = docker('ps', '-a', '--filter', f'label={LABEL_KEY}={self.token}', '--format', '{{.Names}}', check=False).stdout.split()
        self.log(f'cleanup complete for token={self.token}: removed={len(names)} remaining={len(left)}')
        return {'removed': len(names), 'remaining': left}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('deploy', 'run', 'all', 'run-split', 'split', 'cleanup'))
    parser.add_argument('--mode', choices=('full',), default='full')
    parser.add_argument('--workdir', default=str(DEFAULT_WORKDIR))
    parser.add_argument('--token')
    parser.add_argument('--keep', action='store_true')
    parser.add_argument('--wrap', action='store_true', help='Rejected: this delivery intentionally validates only the non-wrapped 121/242 topology')
    parser.add_argument('--demands-file', help='Host demands_ext12_v3_tcp.json used to derive source ordering; the workflow itself uses the image copy by default')
    parser.add_argument('--evidence-dir')
    parser.add_argument('--cleanup-after', action='store_true', help='With all: cleanup even if the workflow fails')
    parser.add_argument('--udp-only', action='store_true', help='Regression switch: pass -u to manual traffic instead of per-flow mixed mode')
    args = parser.parse_args()
    lab = Lab66ExtV3TcpV3(args.workdir, token=args.token, keep=args.keep)
    if args.action == 'cleanup':
        if not args.token:
            parser.error('cleanup requires --token')
        result = lab.cleanup()
        print(json.dumps(result, indent=2))
        return
    if args.action == 'deploy':
        try:
            result = lab.deploy(args.mode, wrap=args.wrap, demands_path=args.demands_file)
            print(json.dumps(result, indent=2))
        except Exception:
            if not args.keep:
                lab.cleanup()
            raise
        return
    if args.action == 'run':
        if not args.token:
            parser.error('run requires --token')
        result = lab.run_workflow(args.evidence_dir, udp_only=args.udp_only)
        print(json.dumps(result, indent=2))
        return
    if args.action == 'run-split':
        if not args.token:
            parser.error('run-split requires --token')
        result = lab.run_split_workflow(args.evidence_dir, udp_only=args.udp_only)
        print(json.dumps(result, indent=2))
        return
    # all/split: deploy, execute the selected workflow, and optionally clean up.
    # Evidence is collected before cleanup so containers can be removed safely.
    evidence = args.evidence_dir or str(lab.workdir / f'evidence-{lab.token}')
    try:
        deployed = lab.deploy(args.mode, wrap=args.wrap, demands_path=args.demands_file)
        if args.action == 'split':
            result = lab.run_split_workflow(evidence, udp_only=args.udp_only)
        else:
            result = lab.run_workflow(evidence, udp_only=args.udp_only)
        output = {'deployment': deployed, 'validation': result}
        print(json.dumps(output, indent=2))
    except Exception:
        if args.cleanup_after or not args.keep:
            lab.cleanup()
        raise
    if args.cleanup_after:
        output_cleanup = lab.cleanup()
        print(json.dumps({'cleanup': output_cleanup}, indent=2))


if __name__ == '__main__':
    main()
