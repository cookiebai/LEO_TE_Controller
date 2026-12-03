import copy
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import networkx as nx

from field_flex import cli, discovery, metrics, policy, traffic
from field_flex.common import APP, jinside


def node(key, ip='fd00::1', inode=None):
    return dict(key=key, backend='local', container=key, logical_name=key,
        netns_inode=inode or key, interfaces=[], document={}, config={},
        addresses=[dict(ip=ip, family=6, prefixlen=128, interface='lo', loopback=False)])


class AdaptiveTests(unittest.TestCase):
    def test_level1_and_level2_and_default_wrapper_are_observed(self):
        document = {'default': {'area': [{'levels': [{'id': 1, 'lsps': []}, {'id': 2, 'lsps': []}]}]}}
        self.assertEqual([v['id'] for v in discovery.levels(document)], [1, 2])

    def test_unsupported_frr_shape_is_not_a_global_gate(self):
        self.assertEqual(discovery.levels({'error': 'isis not running'}), [])

    def test_arbitrary_names_and_new_addresses_can_be_selected(self):
        nodes = {'orbit-A': node('orbit-A', 'fc00:3:5::1'), 'node with label': node('node with label', 'fc00:3:6::1')}
        with patch.object(discovery, 'route_get', return_value={'dev': 'port7'}), \
             patch.object(discovery, 'ping', return_value={'passed': True}), patch.object(discovery, 'put'):
            selected = discovery.choose(nodes)
        self.assertEqual(selected['dst_ip'], 'fc00:3:6::1')
        self.assertFalse(selected['self_test'])

    def test_duplicate_ip_cannot_fake_cross_node_reachability(self):
        nodes = {'a': node('a'), 'b': node('b')}
        with patch.object(discovery, 'ping') as ping, patch.object(discovery, 'put'):
            with self.assertRaises(ValueError):discovery.choose(nodes)
        ping.assert_not_called()

    def test_two_containers_in_same_netns_are_not_two_nodes(self):
        nodes = {'a': node('a', inode='same'), 'b': node('b', 'fd00::2', inode='same')}
        with patch.object(discovery, 'put'), patch.object(discovery, 'ping') as ping:
            with self.assertRaises(ValueError):discovery.choose(nodes)
        ping.assert_not_called()

    def test_single_node_self_selection_is_explicitly_zero_hop(self):
        with patch.object(discovery, 'route_get', return_value={'dev': 'lo'}), \
             patch.object(discovery, 'ping', return_value={'passed': True}), patch.object(discovery, 'put'):
            result = discovery.choose({'only': node('only')})
        self.assertTrue(result['self_test'])

    def test_ping_overlay_is_not_claimed_as_physical_adjacency(self):
        nodes = {'a': node('a'), 'b': node('b', 'fd00::2')}
        graph, kind = discovery.planning_graph(nodes, dict(src='a', dst='b', route={'dev': 'eth9'}))
        self.assertEqual(kind, 'endpoint-reachability-overlay')
        self.assertTrue(graph['a']['b']['virtual'])

    def test_own_tunnel_is_not_reclassified_as_a_physical_link(self):
        a, b = node('a'), node('b', 'fd00::2')
        a['addresses'].append(dict(ip='fd6e::1', family=6, prefixlen=64, interface='fx-own', loopback=False))
        b['addresses'].append(dict(ip='fd6e::2', family=6, prefixlen=64, interface='fx-own', loopback=False))
        a['test_interfaces'] = b['test_interfaces'] = ['fx-own']
        self.assertEqual(discovery.physical_graph({'a': a, 'b': b}).number_of_edges(), 0)

    def test_zero_hop_boundary_has_no_fabricated_link(self):
        graph = nx.DiGraph();graph.add_node('self')
        solver = cli.BoundarySolver(APP/'config/controller.yaml')
        answer = solver.solve_lyapunov_mcf(graph, [dict(id='local', src='self', dst='self', demand=1000, **{'class':'class_2_embb'})])
        self.assertEqual(answer['local'][0]['path'], ['self'])
        self.assertEqual(graph.number_of_edges(), 0)

    def test_original_solver_can_choose_capacity_detour_with_arbitrary_ids(self):
        graph = nx.DiGraph()
        graph.add_edge('source', 'dest', capacity=2, queue=20000, delay=10)
        graph.add_edge('source', 'transit', capacity=16, queue=0, delay=10)
        graph.add_edge('transit', 'dest', capacity=16, queue=0, delay=10)
        solver = cli.BoundarySolver(APP/'config/controller.yaml')
        answer = solver.solve_lyapunov_mcf(graph, [dict(id='real', src='source', dst='dest', demand=4000, **{'class':'class_2_embb'})])
        self.assertEqual(answer['real'][0]['path'], ['source', 'transit', 'dest'])

    def test_kernel_queue_root_is_not_added_to_child(self):
        rows = [{'kind':'tbf', 'root':True, 'handle':'c1:', 'backlog':1048576, 'drops':99},
                {'kind':'netem', 'parent':'c1:1', 'handle':'b1:', 'backlog':1048576}]
        text = 'qdisc tbf c1: root rate 16Mbit\n backlog 1Mb\nqdisc netem b1: parent c1:1 delay 10ms\n'
        with patch.object(metrics, 'jinside', return_value=rows), \
             patch.object(metrics, 'inside', return_value=subprocess.CompletedProcess([],0,text,'')):
            result = metrics.qdisc(node('a'), 'port7')
        self.assertEqual(result['queue_bytes'],1048576)
        self.assertEqual(result['capacity_mbps'],16)
        self.assertEqual(result['delay_ms'],10)

    def test_noqueue_is_missing_not_a_measured_zero(self):
        with patch.object(metrics, 'jinside', return_value=[{'kind':'noqueue','root':True,'backlog':0}]), \
             patch.object(metrics, 'inside', return_value=subprocess.CompletedProcess([],0,'qdisc noqueue 0: root','')):
            result = metrics.qdisc(node('a'), 'port7')
        self.assertFalse(result['measured']);self.assertIsNone(result['queue_bytes'])

    def test_stale_lsdb_sample_falls_back_instead_of_becoming_zero(self):
        queues = dict(node='a', timestamp=time.time()-1000, links=[])
        text = '"queue_poll_s":7,"queues":'+json.dumps(queues)+'}'
        with patch.object(metrics, 'inside', return_value=text):
            self.assertIsNone(metrics.native_row(node('a'),node('b'),'eth9',{}))

    def test_existing_root_is_preserved(self):
        graph = nx.DiGraph();graph.add_edge('a','b',interface='port9')
        s = dict(nodes={'a':node('a')},selection={'self_test':False},token='a'*32)
        q = {'qdisc_json':[{'root':True,'kind':'fq_codel','handle':'9:'}]}
        with patch.object(policy, 'qdisc', return_value=q), patch.object(policy,'record_change') as change, patch.object(policy,'put'):
            result=policy.prepare_queues(s,graph)
        change.assert_not_called();self.assertEqual(result[0]['result'],'preserved-existing-root')

    def test_foreign_route_is_preserved_during_cleanup(self):
        s = dict(nodes={'a':node('a')}, policy=None, changes=[dict(kind='route',node='a',status='applied',
            family=6,table=24000,prefix='fd00::2/128',metric=17)])
        with patch.object(policy,'identity'), patch.object(policy,'route_rows',return_value=[{'dst':'fd00::2','protocol':99}]), \
             patch.object(policy,'inside') as mutate, patch.object(policy,'save'),patch.object(policy,'put'):
            with self.assertRaises(RuntimeError):policy.undo_changes(s)
        mutate.assert_not_called();self.assertEqual(s['changes'][0]['status'],'applied')

    def test_changed_qdisc_is_preserved_during_cleanup(self):
        s = dict(nodes={'a':node('a')},policy=None,changes=[dict(kind='qdisc',node='a',status='applied',
            interface='port9',handle='c001:',installed_fingerprint=[])])
        with patch.object(policy,'identity'),patch.object(policy,'qdisc',return_value={'qdisc_json':[{'kind':'other','root':True}]}), \
             patch.object(policy,'inside') as mutate,patch.object(policy,'save'),patch.object(policy,'put'):
            with self.assertRaises(RuntimeError):policy.undo_changes(s)
        mutate.assert_not_called()

    def test_udp_rule_uses_numeric_protocol_without_etc_protocols(self):
        with patch.object(policy,'priority',return_value=18001),patch.object(policy,'record_change') as change:
            policy.add_rule({},node('a'),6,24000,'fd00::2/128',41000)
        args=change.call_args.args[3]
        self.assertEqual(args[args.index('ipproto')+1],'17')

    def test_sid_order_is_not_silently_reversed(self):
        text='fd00::2 encap seg6 mode encap segs 2 [ fd00:1::1 fd00:2::1 ] dev port9'
        self.assertEqual(policy.segments(text),['fd00:1::1','fd00:2::1'])

    def test_reused_probe_binary_is_not_overwritten_while_running(self):
        import hashlib
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'bin').mkdir()
            payload = b'probe test fixture'
            (root/'bin/flex-udp-probe').write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            with patch.object(traffic,'APP',root), patch.object(traffic,'inside',side_effect=['',subprocess.CompletedProcess([],0,digest+'  probe\n','')]) as inside:
                result=traffic.install(node('a'),dict(token='abc'))
        self.assertTrue(result.endswith('/probe'));self.assertEqual(inside.call_count,2)

    def test_nonfinite_metric_is_rejected(self):
        for value in (float('nan'),float('inf'),-1):
            with self.assertRaises(ValueError):metrics.number(value)

    def test_seg6local_uses_real_device_not_loopback(self):
        n=node('a');n['interfaces']=[{'ifname':'lo','flags':['UP']},{'ifname':'port7','flags':['UP','LOWER_UP']}]
        self.assertEqual(policy.end_device(n,{},'a'),'port7')

    def test_tunnel_sid_uses_its_owned_transport_device(self):
        report={'transport':{'endpoints':{'a':{'interface':'fx123'}}}}
        self.assertEqual(policy.end_device(node('a'),report,'a'),'fx123')

    def test_sid_counter_changes_do_not_break_route_ownership(self):
        a={'dst':'fd00::1','protocol':'196','encap':'seg6local','action':'End.T','stats64':{'packets':1,'errors':0}}
        b=copy.deepcopy(a);b['stats64']['packets']=100
        self.assertEqual(policy.route_signature(a),policy.route_signature(b))

    def test_auto_namespace_can_have_a_self_attribute(self):
        with patch.object(cli,'select',side_effect=lambda args,state: args):
            args=cli.auto_select({})
        self.assertFalse(args.self)

    def test_ping_binds_the_actual_selected_source_address(self):
        result=subprocess.CompletedProcess([],0,'ok','')
        with patch.object(discovery,'inside',return_value=result) as run:
            discovery.ping(node('a'),'fd00::2',source='fd00::1')
        self.assertIn('-I',run.call_args.args[1]);self.assertIn('fd00::1',run.call_args.args[1])

    def test_pair_selection_tries_other_real_source_addresses(self):
        nodes={'a':node('a'),'b':node('b','fd00::2')}
        for key,ip in [('a','fd42::1'),('b','fd42::2')]:
            nodes[key]['addresses'].append(dict(ip=ip,family=6,prefixlen=64,interface='port7',loopback=False))
        def ping(n,address,count=1,source=None):
            return {'passed':address.startswith('fd42:') and source.startswith('fd42:')}
        with patch.object(discovery,'route_get',return_value={'dev':'port7'}),patch.object(discovery,'ping',side_effect=ping),patch.object(discovery,'put'):
            selected=discovery.choose(nodes)
        self.assertEqual(selected['src_ip'],'fd42::1');self.assertEqual(selected['dst_ip'],'fd42::2')

    def test_missing_local_frr_tool_is_an_optional_input(self):
        with patch('field_flex.common.inside',side_effect=FileNotFoundError('vtysh')):
            self.assertEqual(jinside(node('local'),['vtysh'],{}),{})

    def test_requested_stopped_node_does_not_exclude_running_nodes(self):
        up=node('up');up['levels_seen']=[]
        def call(args,**kwargs):
            if args[:2]==['docker','ps']:return json.dumps({'Names':'up'})+'\n'
            if args[:2]==['docker','inspect']:return json.dumps([{'Id':'abc','Config':{'Labels':{}}}])
            raise AssertionError(args)
        with patch.object(discovery,'call',side_effect=call),patch.object(discovery,'snapshot',return_value=up),patch.object(discovery,'put') as write:
            result=discovery.scan(names=['up','stopped'])
        self.assertEqual(list(result),['up'])
        self.assertEqual(write.call_args.args[1]['excluded'][0]['node'],'stopped')

    def test_require_pair_rejects_a_single_node_self_result(self):
        from types import SimpleNamespace
        args=SimpleNamespace(nodes=['a'],prefix=None,local=False,src=None,dst=None,src_ip=None,dst_ip=None,
                             self=False,require_pair=True,all=False,rate_kbps=1000)
        s={'changes':[],'policy':None,'traffic':None}
        with patch.object(discovery,'scan',return_value={'a':node('a')}), \
             patch.object(discovery,'choose',return_value={'src':'a','dst':'a','self_test':True}):
            with self.assertRaisesRegex(ValueError,'Cross-node'):cli.select(args,s)


if __name__=='__main__':unittest.main()
