"""Read an FRR LSDB from the satellite currently reached by the feeder link."""

import argparse
import ipaddress
import json
import socket
import socketserver
import struct
import subprocess
import time
from pathlib import Path

from integration.lsdb_integrate import parse_lsdb, read_lsdb
from integration.policy_transport_integrate import receive_exact, send_tcp

PORT = 6505
MAX_SNAPSHOT = 16 * 1024 * 1024
ATTEMPTS = 3
READ_TIMEOUT = 4
READ_ERRORS = (OSError, ValueError, KeyError, AttributeError, TypeError, subprocess.SubprocessError)


def unicast_ipv6(value, allow_link_local=False):
    address = ipaddress.IPv6Address(value)
    if (address.scope_id or address.ipv4_mapped or address.is_multicast or address.is_unspecified
            or address.is_loopback or address.is_link_local and not allow_link_local):
        raise ValueError('Expected a usable unscoped IPv6 unicast address')
    return str(address)


def add_feeder_arguments(parser):
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument('--feeder-probe', help='Stable IPv6 destination routed through the current feeder satellite')
    sources.add_argument('--feeder-peer-file', type=Path,
                         help='Access-manager file containing the current satellite IPv6 address (optionally %%interface)')
    parser.add_argument('--feeder-interface', help='Feeder interface for route lookup or a link-local peer')


def feeder_config(args):
    if args.feeder_probe:
        return dict(probe=unicast_ipv6(args.feeder_probe), interface=args.feeder_interface)
    if args.feeder_peer_file:
        return dict(peer_file=str(args.feeder_peer_file.resolve()), interface=args.feeder_interface)
    if args.feeder_interface:
        raise ValueError('--feeder-interface requires a feeder probe or peer file')
    return None


def solver_arguments(lsdb_file, controller, feeder):
    if lsdb_file:
        return ['--lsdb-file', lsdb_file]
    if not feeder:
        return []
    args = ['--feeder-controller', controller]
    if feeder.get('probe'):
        args += ['--feeder-probe', feeder['probe']]
    else:
        args += ['--feeder-peer-file', feeder['peer_file']]
    if feeder.get('interface'):
        args += ['--feeder-interface', feeder['interface']]
    return args


def discover_peer(controller, feeder):
    interface = feeder.get('interface')
    if feeder.get('peer_file'):
        raw = Path(feeder['peer_file']).read_text().strip()
        address, _, scope = raw.partition('%')
        if scope and interface and scope != interface:
            raise ValueError('Feeder peer scope and configured interface disagree')
        interface = scope or interface
    else:
        command = ['ip', '-j', '-6', 'route', 'get', feeder['probe'], 'from', controller]
        if interface:
            command += ['oif', interface]
        reply = subprocess.run(command, capture_output=True, text=True, check=True, timeout=1)
        rows = json.loads(reply.stdout)
        if len(rows) != 1 or not rows[0].get('gateway') or not rows[0].get('dev'):
            raise ValueError('Feeder route has no visible satellite gateway; use --feeder-peer-file')
        address, interface = rows[0]['gateway'], rows[0]['dev']
    address = unicast_ipv6(address, allow_link_local=True)
    if address == controller:
        raise ValueError('Feeder peer is the controller itself')
    if ipaddress.IPv6Address(address).is_link_local and not interface:
        raise ValueError('Link-local feeder peer requires an interface')
    return address, interface


def request_snapshot(controller, peer):
    address, interface = peer
    scope = socket.if_nametoindex(interface) if ipaddress.IPv6Address(address).is_link_local else 0
    deadline = time.monotonic() + READ_TIMEOUT
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
        sock.bind((controller, 0))
        sock.settimeout(READ_TIMEOUT)
        sock.connect((address, PORT, 0, scope))
        size, = struct.unpack('!I', receive_exact(sock, 4, deadline))
        if not 0 < size <= MAX_SNAPSHOT:
            raise ValueError('Invalid feeder LSDB size')
        return json.loads(receive_exact(sock, size, deadline))


def read_feeder_topology(controller, feeder, settings, audit):
    audit.update(transport='feeder-tcp', attempts=0, errors=[])
    for attempt in range(1, ATTEMPTS + 1):
        audit['attempts'] = attempt
        try:
            peer = discover_peer(controller, feeder)
            topology = parse_lsdb(request_snapshot(controller, peer), **settings)
            if discover_peer(controller, feeder) != peer:
                raise ValueError('Feeder satellite changed while reading the LSDB')
            audit.update(status='READ', peer=peer[0], interface=peer[1],
                         satellite=topology['local_node'])
            return topology
        except READ_ERRORS as exc:
            audit['errors'].append(str(exc))
            if attempt < ATTEMPTS:
                time.sleep(.3)
    audit['status'] = 'UNAVAILABLE'
    raise ValueError('Could not read an LSDB from the current feeder satellite')


class SnapshotServer(socketserver.TCPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True

    def __init__(self, bind, controller):
        self.controller = controller
        super().__init__((bind, PORT), SnapshotHandler)

    def verify_request(self, request, client_address):
        return ipaddress.IPv6Address(client_address[0]) == ipaddress.IPv6Address(self.controller)


class SnapshotHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            data = json.dumps(read_lsdb(timeout=READ_TIMEOUT - 1), separators=(',', ':')).encode()
            if len(data) <= MAX_SNAPSHOT:
                send_tcp(self.request, data, time.monotonic() + READ_TIMEOUT)
        except READ_ERRORS:
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    serve = actions.add_parser('serve', help='Serve the satellite’s local FRR LSDB')
    serve.add_argument('--controller', required=True, help='Permitted ground controller IPv6 address')
    serve.add_argument('--bind', default='::', help='IPv6 listening address')
    args = parser.parse_args()
    try:
        with SnapshotServer(args.bind, unicast_ipv6(args.controller)) as server:
            server.serve_forever()
    except (OSError, ValueError) as exc:
        parser.exit(1, f'Feeder LSDB service failed: {exc}\n')


if __name__ == '__main__':
    main()
