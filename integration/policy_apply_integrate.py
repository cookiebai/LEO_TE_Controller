"""Install exported path.cmd policies on their own IPv6 lab endpoints."""
import ipaddress
import json
import re
import subprocess
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from integration.lsdb_integrate import node_identity, write_json
from integration.feeder_lsdb_integrate import unicast_ipv6
from integration.queue_agent_integrate import local_config
from integration.policy_transport_integrate import PORT, VERSION, DeliveryError, send_request, serve
from integration.workflow_integrate import local_addresses

DEFAULT_POLICY_OWNER = 'task1'
RUNTIME=Path('/run/leo-te')
STATE=RUNTIME/'local-policy-state.json'
TABLE='6004'
PREF='12004'
PROTO='196'
METRIC='10'
ERRORS=(OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError)


def ip(*args):
    return subprocess.run(['ip',*args],capture_output=True,text=True,check=True,timeout=5).stdout


def table_routes(protocol=None):
    try:
        args=['-j','-6','route','show','table',TABLE]
        if protocol is not None:args+=['proto',protocol]
        return json.loads(ip(*args))
    except subprocess.CalledProcessError as exc:
        if 'FIB table does not exist' in (exc.stderr or ''):
            return []
        raise


def rules():
    return json.loads(ip('-j','-6','rule','show'))


def addr_for(node,addresses):
    addr=str(ipaddress.IPv6Address(addresses[node]))
    identity=node_identity(addr+'/128')
    if not identity or identity[0]!=node:
        raise ValueError('Node and advertised loopback disagree')
    return addr


def controller_endpoint(plan):
    node = plan['controller_node']
    if node is None:
        address = unicast_ipv6(plan['controller_address'])
        return address, address
    return node, addr_for(node, plan['nodes'])


def local_address(node):
    rows=json.loads(ip('-j','-6','addr','show','dev','lo'))
    addresses={i[2] for row in rows for v in row.get('addr_info',[])
               if v.get('family')=='inet6'
               if (i:=node_identity(v['local']+'/'+str(v['prefixlen']))) and i[0]==node}
    if len(addresses)!=1:raise ValueError('Local node loopback is unavailable')
    return addresses.pop()


def state_for(node,address):
    if STATE.exists():
        s=json.loads(STATE.read_text())
        if s.get('node')!=node or s.get('address')!=address:
            raise ValueError('Previous local policy owner does not match the node')
        return s
    return {'node':node,'address':address,'routes':{},'rule':False}


def route_destination(row):
    net=ipaddress.IPv6Network(row['dst'],strict=False)
    if net.prefixlen!=128:raise ValueError('Only owned /128 policy routes are allowed')
    return str(net.network_address)


def owned_rule(row,address):
    return (str(row.get('priority'))==PREF and str(row.get('table'))==TABLE and
            row.get('src','').split('/')[0]==address)


def assert_owned(s):
    for row in rules():
        if str(row.get('priority'))==PREF or str(row.get('table'))==TABLE:
            if not s['rule'] or not owned_rule(row,s['address']):
                raise ValueError('Policy table/rule reserved by another program; untouched')
    all_routes=table_routes()
    # iproute2 versions can display an unexpected textual protocol alias for
    # numeric values; ask the kernel to filter exactly the reserved protocol.
    own_routes=table_routes(PROTO)
    if len(all_routes)!=len(own_routes) or any(route_destination(row) not in s['routes'] for row in own_routes):
        raise ValueError('Foreign policy table entries; untouched')


def clear_owned_routes(node):
    address = local_address(node)
    state = state_for(node, address)
    assert_owned(state)
    if state['rule'] and any(owned_rule(rule, address) for rule in rules()):
        ip('-6', 'rule', 'del', 'pref', PREF, 'from', address + '/128', 'lookup', TABLE)
    for row in table_routes():
        dst = route_destination(row)
        ip('-6', 'route', 'del', dst + '/128', 'table', TABLE, 'proto', PROTO, 'metric', METRIC)
    STATE.unlink(missing_ok=True)


def prepare_local(node, policy_owner=DEFAULT_POLICY_OWNER):
    """Clean up our prior routes and prepare the selected installation mode."""
    report={'node':node,'policy_owner':policy_owner,'ready':False}
    try:
        if policy_owner == 'task1':
            if STATE.exists():
                clear_owned_routes(node)
            report.update(ready=True, status='EXTERNAL_INSTALLER')
            write_json(RUNTIME/'policy-prepared.json', report)
            return report
        clear_owned_routes(node)
        ports=local_config()
        enabled=[];failed=[]
        for port in ('all','default','lo',*ports):
            if not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}',port) or port=='eth0':
                failed.append(port);continue
            try:
                # Applies only to this container network namespace and existing
                # FRR business ports (not the host or management interface).
                Path('/proc/sys/net/ipv6/conf',port,'seg6_enabled').write_text('1\n')
                enabled.append(port)
            except OSError as exc:
                failed.append({'interface':port,'error':str(exc)})
        report.update(ready=bool(set(enabled).intersection(ports)) and not failed,enabled=enabled,failed=failed)
    except ERRORS as exc:
        report['error']=str(exc)
    write_json(RUNTIME/'policy-prepared.json',report)
    return report


def validate_policy(policy,traffic_plan,edges=None):
    src,dst=policy['src'],policy['dst'];biz=policy['biz_id'];via=policy['via']
    demands={('leo_te_'+d['id'],d['src'],d['dst']) for d in traffic_plan['demands']}
    if (not isinstance(biz,str) or not re.fullmatch(r'leo_te_[A-Za-z0-9_-]{1,80}',biz)
            or (biz,src,dst) not in demands or policy.get('mode')!='end'
            or not isinstance(via,list) or not via or via[-1]!=dst
            or len(set([src,*via]))!=len(via)+1):
        raise ValueError('Policy does not match a current business or physical path')
    for node in [src,*via]:
        addr_for(node,traffic_plan['nodes'])
    if edges is not None and any((a,b) not in edges for a,b in zip([src,*via],via)):
        raise ValueError('Policy contains an unobserved directed link')
    return src,dst,via


def read_exports(calculation,export,traffic_plan):
    """Read exactly this export's files from path.cmd; ignore stale files."""
    if export.get('source_plan_time')!=calculation.get('generated_at'):
        raise ValueError('Export is not from the current calculation')
    edges={(v['src'],v['dst']) for v in calculation['topology']['links']}
    details=[];policies=[];seen=set()
    for raw in export.get('files',[]):
        try:
            path=Path(raw)
            if path.parent!=Path('/path.cmd') or not re.fullmatch(r'leo_te_[A-Za-z0-9_-]{1,80}\.json',path.name) or path.is_symlink():
                raise ValueError('Unexpected policy file')
            p=json.loads(path.read_text())
            src,dst,_=validate_policy(p,traffic_plan,edges)
            if path.stem!=p['biz_id'] or (src,dst) in seen:
                raise ValueError('Duplicate or mismatched business file')
            seen.add((src,dst));policies.append(p)
        except ERRORS as exc:
            details.append({'file':str(raw),'error':str(exc)})
    return policies,details


def apply_local(node,bundle,traffic_plan,deadline=None):
    """Only install routes for this node's own source loopback and demands."""
    ack={'node':node,'run_id':bundle.get('run_id'),'batch':bundle['batch'],'installed':[],'failed':[]}
    policies=bundle['policies']
    try:
        if bundle['run_id']!=traffic_plan['run_id'] or bundle['node']!=node:
            raise ValueError('Wrong session or recipient')
        address=local_address(node)
        if address!=addr_for(node,traffic_plan['nodes']):
            raise ValueError('Local address does not match experiment')
        s=state_for(node,address);assert_owned(s)
        prepared=json.loads((RUNTIME/'policy-prepared.json').read_text())
        if not prepared.get('ready') or prepared.get('node')!=node:
            raise ValueError('Local SRv6 preparation incomplete')
        for policy in policies:
            try:
                if deadline is not None and time.monotonic()>=deadline:raise ValueError('Policy installation window expired')
                src,dst,via=validate_policy(policy,traffic_plan)
                if src!=node:raise ValueError('Not a local source policy')
                dst_address=addr_for(dst,traffic_plan['nodes'])
                first=addr_for(via[0],traffic_plan['nodes'])
                route=json.loads(ip('-j','-6','route','get',first))[0]
                dev=route.get('dev');gw=route.get('gateway')
                if dev not in local_config() or not gw:
                    raise ValueError('No reachable business-interface next hop')
                ipaddress.IPv6Address(gw)
                # Use the observed loopbacks as segments. Inline appends the
                # original destination; exclude it from intermediates.
                segment_nodes=bundle.get('segments',{}).get(policy['biz_id'],via)
                if not isinstance(segment_nodes,list) or not segment_nodes or segment_nodes[-1]!=dst:
                    raise ValueError('Invalid segment list')
                indices=[via.index(v) for v in segment_nodes]
                if indices!=sorted(set(indices)):
                    raise ValueError('Segment list is not an ordered path subsequence')
                segments=[addr_for(v,traffic_plan['nodes']) for v in segment_nodes[:-1]]
                args=['-6','route','replace',dst_address+'/128','table',TABLE,'proto',PROTO]
                if segments:args+=['encap','seg6','mode','inline','segs',','.join(segments)]
                args+=['via',gw,'dev',dev,'metric',METRIC,'mtu','1280']
                s['routes'][dst_address]=policy['biz_id'];write_json(STATE,s)
                ip(*args)
                ack['installed'].append(policy['biz_id'])
            except ERRORS as exc:
                ack['failed'].append({'biz_id':policy.get('biz_id'),'error':str(exc)})
        if ack['installed'] and not any(owned_rule(r,address) for r in rules()):
            s['rule']=True;write_json(STATE,s)
            ip('-6','rule','add','pref',PREF,'from',address+'/128','lookup',TABLE)
        # Verify the selected local route, not end-to-end path traversal.
        for policy in policies:
            if policy.get('biz_id') not in ack['installed']:continue
            try:
                dst_address=addr_for(policy['dst'],traffic_plan['nodes'])
                r=json.loads(ip('-j','-6','route','get',dst_address,'from',address))[0]
                if str(r.get('table'))!=TABLE:
                    raise ValueError('Source-specific route not selected')
                segment_nodes=bundle.get('segments',{}).get(policy['biz_id'],policy['via'])
                if len(segment_nodes)>1 and (r.get('encap')!='seg6' or r.get('mode')!='inline'):
                    raise ValueError('Selected route does not carry SRv6 Inline')
            except ERRORS as exc:
                ack['installed'].remove(policy['biz_id'])
                ack['failed'].append({'biz_id':policy['biz_id'],'error':str(exc)})
    except ERRORS as exc:
        ack['installed']=[]
        ack['failed']=[{'biz_id':p.get('biz_id'),'error':str(exc)} for p in policies]
    write_json(RUNTIME/'policy-local-result.json',ack)
    return ack


def wait_worker(node, plan, process, shared_time, controller_ip):
    deadline = time.monotonic() + max(0, plan['clock']['end_at'] - shared_time)
    if plan.get('policy_owner', DEFAULT_POLICY_OWNER) == 'task4' and node in {d['src'] for d in plan['demands']}:
        try:
            controller, source = controller_endpoint(plan)
            # When the configured controller is the satellite loopback, require
            # that the traffic plan names that same address.
            configured = ipaddress.ip_address(controller_ip)
            if plan['controller_node'] is None:
                if source != str(configured):
                    raise ValueError('Ground controller address disagrees with traffic plan')
            elif configured.version == 6:
                identity = node_identity(str(configured) + '/128')
                if identity and source != str(configured):
                    raise ValueError('Controller address disagrees with traffic plan')
            serve(node, controller, local_address(node), source, plan, shared_time, apply_local)
        except ERRORS as exc:
            write_json(RUNTIME / 'policy-listener-error.json', {
                'run_id': plan['run_id'], 'node': node, 'error': str(exc)})
    return process.wait(timeout=max(1, deadline - time.monotonic()) + 30)


def compressed_segments(calculation,policies):
    # Preserve the full path in path.cmd. Only compress when the authoritative
    # IS-IS graph has uniform positive costs, so unique hop-shortest segments
    # are also unique IGP shortest segments. Never truncate a physical path.
    topology=calculation['topology']
    if topology.get('source')!='frr-isis-lsdb' or not topology.get('checks_passed'):
        return {}
    links=topology['links']
    metrics={v.get('igp_metric') for v in links}
    if len(metrics)!=1 or not all(isinstance(v,(int,float)) and v>0 for v in metrics):
        return {}
    import networkx as nx
    from python_te_solver.sid_compression import SIDCompressor
    graph=nx.DiGraph()
    graph.add_edges_from((v['src'],v['dst']) for v in links)
    compressor=SIDCompressor(graph)
    result={}
    for p in policies:
        # Existing short paths remain explicit; longer paths can collapse
        # losslessly. 16 is a compression trigger, not an acceptance limit.
        if len(p['via'])>16:
            try:result[p['biz_id']]=compressor.compress([p['src'],*p['via']])
            except ValueError:pass
    return result


def dispatch(node, traffic_plan, calculation, export, output, shared_time, protocol='tcp', timeout=15):
    """Send only this export's policies directly to their source nodes."""
    policies, invalid = read_exports(calculation, export, traffic_plan)
    groups = defaultdict(list)
    for policy in policies:
        groups[policy['src']].append(policy)
    run = traffic_plan['run_id']
    batch = uuid.uuid4().hex
    expiry = min(traffic_plan['clock']['end_at'], shared_time + timeout)
    deadline = time.monotonic() + max(0, expiry - shared_time)
    receipts, delivery_errors = {}, {}
    policy_owner = traffic_plan.get('policy_owner', DEFAULT_POLICY_OWNER)
    sent = 0
    if groups and expiry > shared_time:
        if traffic_plan.get('controller_node') != node:
            raise ValueError('Run direct distribution from the scheduled controller')
        sender, controller = controller_endpoint(traffic_plan)
        source_available = controller in local_addresses() if node is None else local_address(node) == controller
        if not source_available:
            raise ValueError('Controller IPv6 address is unavailable')
        segments = compressed_segments(calculation, policies)

        def request(src, items, part):
            return dict(version=VERSION, type='install', sender=sender, run_id=run, node=src,
                        batch=batch, part=part, policies=items, expires_at=expiry,
                        segments={p['biz_id']: segments[p['biz_id']] for p in items if p['biz_id'] in segments})

        def remote(src, items):
            destination = addr_for(src, traffic_plan['nodes'])
            parts = [items] if protocol == 'tcp' else [[policy] for policy in items]
            receipt = dict(node=src, run_id=run, batch=batch, installed=[], failed=[])
            errors = []
            sent_count = 0
            for part, chunk in enumerate(parts):
                try:
                    ack = send_request(controller, destination, protocol, request(src, chunk, part), deadline)
                    sent_count += len(chunk)
                    receipt['installed'].extend(ack['installed'])
                    receipt['failed'].extend(ack['failed'])
                except ERRORS as exc:
                    request_sent = isinstance(exc, DeliveryError) and exc.sent
                    if request_sent:
                        sent_count += len(chunk)
                    errors.append({'businesses': [p['biz_id'] for p in chunk], 'sent': request_sent, 'error': str(exc)})
            return receipt, errors, sent_count

        install_on_controller = policy_owner == 'task4' and node in groups
        with ThreadPoolExecutor(max_workers=min(32, len(groups))) as pool:
            pending = {src: pool.submit(remote, src, items) for src, items in groups.items()
                       if src != node or not install_on_controller}
            if install_on_controller:
                receipts[node] = apply_local(node, request(node, groups[node], 0), traffic_plan, deadline)
            for src, future in pending.items():
                receipt, errors, sent_count = future.result()
                sent += sent_count
                if receipt['installed'] or receipt['failed']:
                    receipts[src] = receipt
                if errors:
                    delivery_errors[src] = errors
    installed = sum(len(v['installed']) for v in receipts.values())
    expected = len(traffic_plan['demands'])
    explicitly_failed = sum(len(v['failed']) for v in receipts.values())
    status = 'PARTIAL_INSTALL'
    if installed == expected and expected:
        status = 'INSTALLED'
    elif policy_owner == 'task1' and sent == expected and expected and not explicitly_failed:
        status = 'SENT_AWAITING_CONFIRMATION'
    execution = 'not_confirmed'
    if installed:
        execution = 'task1_installation_confirmed' if policy_owner == 'task1' else 'local_route_selection_verified'
    result = dict(status=status, policy_owner=policy_owner, run_id=run, batch=batch,
                  transport=protocol, control_port=PORT, expected=expected, exported=len(policies),
                  sent=sent, installed=installed, failed_or_missing=max(0, expected - installed),
                  missing_sources=sorted(groups.keys() - receipts.keys()),
                  invalid_files=invalid, delivery_errors=delivery_errors, receipts=receipts,
                  execution_status=execution, end_to_end_path_verified=False)
    write_json(output, result)
    return result
