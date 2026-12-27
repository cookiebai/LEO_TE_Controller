"""Choose a routable satellite source for a remote IPv6 Redis connection."""

import ipaddress
import socket
from pathlib import Path

# SRv6 steering in the 1500-byte veth testbed adds up to 144 bytes of outer
# IPv6/SRH overhead.  Control-plane Redis connections intentionally remain on
# stable satellite loopbacks, so cap their pre-connect MSS just like the
# iperf3 TCP data connections.  Without this cap, large controller replies
# (notably the benchmark plan) can be blackholed after post-exit SRv6 policy
# installation even though small Redis heartbeats still pass.
CONTROL_TCP_MAXSEG = 1200


def tcp_connect(host, port, timeout, source_address=None, maxseg=CONTROL_TCP_MAXSEG):
    """Create a TCP connection with an optional pre-connect MSS cap."""
    last_error = None
    for family, socktype, proto, _, sockaddr in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        sock = socket.socket(family, socktype, proto)
        try:
            if maxseg and hasattr(socket, 'TCP_MAXSEG'):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, int(maxseg))
            if source_address is not None:
                sock.bind(source_address)
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    if last_error is not None:
        raise last_error
    raise OSError(f'no usable TCP address for {host}:{port}')


def redis_source(host):
    """Return a socket source_address, or None for normal OS selection."""
    try:
        target = ipaddress.IPv6Address(host)
    except ValueError:
        return None
    if (target.is_loopback or target.is_unspecified or target.is_link_local
            or target.is_multicast or target.ipv4_mapped):
        return None
    # Read the current container's namespace on each connection, including
    # reconnects. Clock synchronization should not have to spawn an ip process.
    try:
        rows = Path('/proc/net/if_inet6').read_text().splitlines()
    except OSError:
        return None
    candidates = set()
    for row in rows:
        fields = row.split()
        if len(fields) != 6:
            continue
        raw, _, prefix, _, flags, device = fields
        try:
            address = ipaddress.IPv6Address(int(raw, 16))
            # IFA_F_DADFAILED, IFA_F_DEPRECATED and IFA_F_TENTATIVE
            unavailable = int(flags, 16) & 0x68
        except ValueError:
            continue
        if target == address:
            return None
        if unavailable or device != 'lo' or prefix != '80':
            continue
        # Same fc00:<ring>:<node>::1/128 scheme as lsdb_integrate.node_identity.
        # The shared image locator fc00::1 has zero ring and node numbers.
        groups = address.exploded.split(':')
        ring, node = (int(v, 16) for v in groups[1:3])
        if (1 <= ring <= 99 and 1 <= node <= 99
                and str(address) == f'fc00:{ring:x}:{node:x}::1'):
            candidates.add(str(address))
    if len(candidates) == 1:
        return candidates.pop(), 0
    return None
