"""TCP counterpart of the node-local Python UDP measurement probe."""

import socket
import time

from leo_throughput.common import make_window, positive_float, result_envelope, wait_for_start, wait_until, write_final_result


def finish(args, role, start, samples, extra):
    windows = [make_window(i, start+i, start+i+1, count) for i,count in enumerate(samples)]
    result = result_envelope(measurement_role=role, measurement_type='tcp-probe-payload',
                             start_at=start, duration=args.duration, windows=windows,
                             flow_id=args.flow_id,node_name=args.node_name,run_id=args.run_id,
                             extra=dict(extra,transport='tcp'))
    if args.output:
        write_final_result(result,args.output,args,run_id=args.run_id)
    else:
        import json
        print(json.dumps(result))


def run_server(args):
    family = socket.AF_INET if args.family == 'ipv4' or (args.family == 'auto' and args.bind and ':' not in args.bind) else socket.AF_INET6
    with socket.socket(family,socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6,socket.IPV6_V6ONLY,int(args.family!='auto'))
        listener.bind((args.bind or ('::' if family==socket.AF_INET6 else '0.0.0.0'),args.port))
        listener.listen(1)
        start=wait_for_start(args.start_at,args.start_file)
        end=start+args.duration
        samples=[0]*args.duration
        connected=False
        while time.time()<end and not connected:
            listener.settimeout(min(.2,max(.001,end-time.time())))
            try:
                conn,_=listener.accept()
            except socket.timeout:
                continue
            connected=True
            with conn:
                wait_until(start)
                while time.time()<end:
                    conn.settimeout(min(.2,max(.001,end-time.time())))
                    try:
                        data=conn.recv(65535)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    index=int(time.time()-start)
                    if 0<=index<args.duration:
                        samples[index]+=len(data)
        if not connected:
            raise ValueError('TCP receiver did not establish a connection')
    finish(args,'rx',start,samples,{'port':args.port,'bind':args.bind})


def run_client(args):
    start=wait_for_start(args.start_at,args.start_file)
    end=start+args.duration
    rate=positive_float(args.rate_mbps*1000 if args.rate_mbps is not None else args.rate_kbps,'rate')
    payload=bytes(args.payload_bytes)
    family=socket.AF_UNSPEC if args.family=='auto' else socket.AF_INET if args.family=='ipv4' else socket.AF_INET6
    af,_,_,_,endpoint=socket.getaddrinfo(args.destination,args.port,family,socket.SOCK_STREAM)[0]
    samples=[0]*args.duration
    sent=0
    target=int(rate*1000*args.duration/8)
    with socket.socket(af,socket.SOCK_STREAM) as sock:
        sock.bind((args.source_ip or ('::' if af==socket.AF_INET6 else '0.0.0.0'),args.source_port))
        wait_until(start)
        if time.time()>=end:
            raise ValueError('TCP measurement epoch has expired')
        sock.settimeout(min(3,end-time.time()))
        sock.connect(endpoint)
        while time.time()<end and sent<target:
            # Preserve the configured offered-load budget, including partial writes.
            wait_until(min(end,start+sent*8/(rate*1000)))
            remaining=end-time.time()
            if remaining<=0:
                break
            sock.settimeout(min(.2,remaining))
            try:
                count=sock.send(payload[:min(len(payload),target-sent)])
            except socket.timeout:
                continue
            if count<=0:
                raise OSError('TCP connection closed during send')
            sent+=count
            index=int(time.time()-start)
            if 0<=index<args.duration:
                samples[index]+=count
    finish(args,'tx',start,samples,{'rate_kbps':rate,'payload_bytes':args.payload_bytes,
                                    'destination':args.destination,'port':args.port})
