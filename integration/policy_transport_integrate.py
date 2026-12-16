"""Exchange run-scoped route installation requests over IPv6."""
import hashlib
import ipaddress
import json
import math
import re
import select
import socket
import struct
import time
from contextlib import ExitStack

PORT = 6504
VERSION = 'leo-policy-v1'
TCP_LIMIT = 1024 * 1024
UDP_LIMIT = 1200


class DeliveryError(OSError):
    def __init__(self, message, sent=False):
        super().__init__(message)
        self.sent = sent


def encode(message, limit):
    data = json.dumps(message, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
    if not 0 < len(data) <= limit:
        raise ValueError(f'Control message exceeds {limit} bytes')
    return data


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError('Policy delivery window expired')
    return seconds


def receive_exact(sock, size, deadline):
    data = bytearray()
    while len(data) < size:
        sock.settimeout(remaining(deadline))
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError('Control connection closed before receipt')
        data.extend(chunk)
    return bytes(data)


def receive_tcp(sock, deadline):
    size, = struct.unpack('!I', receive_exact(sock, 4, deadline))
    if not 0 < size <= TCP_LIMIT:
        raise ValueError('Invalid control frame length')
    return receive_exact(sock, size, deadline)


def send_tcp(sock, data, deadline):
    sock.settimeout(remaining(deadline))
    sock.sendall(struct.pack('!I', len(data)) + data)


def matches_receipt(ack, request):
    if not isinstance(ack, dict):
        return False
    if (ack.get('version') != VERSION or ack.get('type') != 'receipt' or
            any(ack.get(k) != request[k] for k in ('run_id', 'node', 'batch', 'part'))):
        return False
    installed, failed = ack.get('installed'), ack.get('failed')
    if not isinstance(installed, list) or not isinstance(failed, list):
        return False
    if not all(isinstance(item, dict) for item in failed):
        return False
    reported = installed + [item.get('biz_id') for item in failed]
    if not all(isinstance(item, str) for item in reported):
        return False
    expected = {p['biz_id'] for p in request['policies']}
    return len(reported) == len(expected) and set(reported) == expected


def send_request(source, destination, protocol, request, deadline):
    data = encode(request, TCP_LIMIT if protocol == 'tcp' else UDP_LIMIT)
    sock_type = socket.SOCK_STREAM if protocol == 'tcp' else socket.SOCK_DGRAM
    sent = False
    for attempt in range(3):
        try:
            with socket.socket(socket.AF_INET6, sock_type) as sock:
                sock.bind((source, 0))
                sock.settimeout(min(2, remaining(deadline)))
                sock.connect((destination, PORT))
                if protocol == 'tcp':
                    send_tcp(sock, data, deadline)
                    sent = True
                    ack = json.loads(receive_tcp(sock, deadline))
                    if not matches_receipt(ack, request):
                        raise ValueError('Unexpected installation receipt')
                    return ack
                sock.send(data)
                sent = True
                retry_at = min(deadline, time.monotonic() + 2)
                while True:
                    sock.settimeout(remaining(retry_at))
                    reply = sock.recv(UDP_LIMIT + 1)
                    if len(reply) > UDP_LIMIT:
                        continue
                    ack = json.loads(reply)
                    if matches_receipt(ack, request):
                        return ack
        except (OSError, ValueError) as exc:
            left = deadline - time.monotonic()
            if isinstance(exc, ValueError) or attempt == 2 or left <= 0:
                raise DeliveryError(str(exc), sent) from exc
            time.sleep(min(.15, left))


def validate_request(request, node, controller, plan, shared_now, protocol, allowed):
    if (not isinstance(request, dict) or request.get('version') != VERSION or
            request.get('type') != 'install' or request.get('run_id') != plan['run_id'] or
            request.get('node') != node or request.get('sender') != controller):
        raise ValueError('Invalid control session or recipient')
    if not isinstance(request.get('batch'), str) or not re.fullmatch(r'[0-9a-f]{32}', request['batch']):
        raise ValueError('Invalid policy batch')
    if type(request.get('part')) is not int or request['part'] < 0:
        raise ValueError('Invalid policy part')
    expiry = request.get('expires_at')
    if (type(expiry) not in (int, float) or not math.isfinite(expiry) or
            not plan['clock']['phases']['baseline_end_at'] <= shared_now < expiry <= plan['clock']['end_at']):
        raise ValueError('Outside policy installation window')
    policies = request.get('policies')
    if not isinstance(policies, list) or not 1 <= len(policies) <= len(allowed):
        raise ValueError('Invalid policy count')
    if protocol == 'udp' and len(policies) != 1:
        raise ValueError('UDP expects one policy per datagram')
    ids = []
    for policy in policies:
        if not isinstance(policy, dict) or policy.get('src') != node:
            raise ValueError('Policy must originate at this node')
        business, dst = policy.get('biz_id'), policy.get('dst')
        if not isinstance(business, str) or not isinstance(dst, str) or allowed.get(business) != dst:
            raise ValueError('Unknown business')
        ids.append(business)
    if len(set(ids)) != len(ids) or not isinstance(request.get('segments'), dict):
        raise ValueError('Invalid policy identities or segments')


def serve(node, controller, local, controller_address, plan, shared_time, install):
    """Listen on the node loopback for the duration of the current run."""
    start = time.monotonic()
    end = start + max(0, plan['clock']['end_at'] - shared_time)
    allowed = {'leo_te_' + d['id']: d['dst'] for d in plan['demands'] if d['src'] == node}
    cache = {}

    def handle(data, peer, protocol):
        if ipaddress.IPv6Address(peer[0]) != ipaddress.IPv6Address(controller_address):
            raise ValueError('Unexpected controller address')
        if protocol == 'udp' and len(data) > UDP_LIMIT:
            raise ValueError('Oversized UDP control message')
        request = json.loads(data)
        current = shared_time + time.monotonic() - start
        validate_request(request, node, controller, plan, current, protocol, allowed)
        key = (request['batch'], request['part'])
        digest = hashlib.sha256(data).digest()
        if key in cache:
            previous, receipt = cache[key]
            if digest != previous:
                raise ValueError('Policy request identity reused with different content')
            return receipt
        if len(cache) >= max(128, 16 * len(allowed)):
            raise ValueError('Policy request cache limit reached')
        deadline = min(end, time.monotonic() + request['expires_at'] - current)
        receipt = install(node, request, plan, deadline)
        receipt.update(version=VERSION, type='receipt', part=request['part'])
        if protocol == 'udp':
            # Keep a negative acknowledgement inside the datagram budget.
            receipt['failed'] = [{**item, 'error': item['error'][:160]} for item in receipt['failed']]
        encoded = encode(receipt, UDP_LIMIT if protocol == 'udp' else TCP_LIMIT)
        cache[key] = (digest, encoded)
        return encoded

    with ExitStack() as stack:
        tcp = stack.enter_context(socket.socket(socket.AF_INET6, socket.SOCK_STREAM))
        udp = stack.enter_context(socket.socket(socket.AF_INET6, socket.SOCK_DGRAM))
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        for sock in (tcp, udp):
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.bind((local, PORT))
        tcp.listen(8)
        while time.monotonic() < end:
            ready, _, _ = select.select([tcp, udp], [], [], min(.25, max(0, end - time.monotonic())))
            for sock in ready:
                try:
                    if sock is tcp:
                        conn, peer = tcp.accept()
                        with conn:
                            if ipaddress.IPv6Address(peer[0]) != ipaddress.IPv6Address(controller_address):
                                continue
                            data = receive_tcp(conn, min(end, time.monotonic() + 2))
                            receipt = handle(data, peer, 'tcp')
                            send_tcp(conn, receipt, end)
                    else:
                        data, peer = udp.recvfrom(UDP_LIMIT + 1)
                        udp.sendto(handle(data, peer, 'udp'), peer)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
