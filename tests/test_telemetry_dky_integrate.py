import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import redis
import yaml

from integration.telemetry_dky_integrate import node_name, parse_key, read_lists, merge_rows
from integration.lyapunov_solver_integrate import get_telemetry, fuse


class FakeRedis:
    def __init__(self, data):
        self.data = data
        self.scanned = False

    def scan_iter(self, **kwargs):
        self.scanned = True
        return iter(self.data)

    def pipeline(self, **kwargs):
        keys = []
        pipe = Mock()
        pipe.lrange.side_effect = lambda key, *_: keys.append(key)
        pipe.execute.side_effect = lambda **_: [self.data.get(k, []) for k in keys]
        return pipe


class TestDkyTelemetry(unittest.TestCase):
    def setUp(self):
        self.cfg = {'format':'dky_cs', 'max_age_seconds':60, 'timeslice':None}
        self.topology = {'nodes':[{'id':'L0104'}, {'id':'L0304'}],
                         'links':[{'src':'L0104','dst':'L0304','igp_metric':10},
                                  {'src':'L0304','dst':'L0104','igp_metric':10}]}

    def test_id_mapping(self):
        self.assertEqual(node_name('16020'), 'L6020')
        self.assertEqual(parse_key('data:ts5:10104:10304:delay'), ('L0104','L0304','delay_ms',5))
        self.assertIsNone(parse_key('data:ts0:10104:10104:loss'))
        self.assertIsNone(parse_key('data:ts0:10004:10304:loss'))

    def test_newest_timestamp_per_metric_and_direction(self):
        r=FakeRedis({'data:ts99:10104:10304:delay':['95,9.0'],
                     'data:ts0:10104:10304:delay':['99,4.2','97,5','bad','100,nan'],
                     'data:ts2:10104:10304:loss':['98,0.025','100,1.1'],
                     'data:ts0:10304:10104:delay':['98,7'],
                     'data:ts0:10304:10104:loss':['20,0.1'],
                     'data:ts0:10104:10105:delay':['100,1'],
                     'data:ts0:10304:10104:other':['100,1']})
        rows, warnings=read_lists(r,self.cfg,self.topology,now=100)
        self.assertFalse(warnings)
        by_edge={(x['src'],x['dst']):x for x in rows}
        a=by_edge['L0104','L0304'];b=by_edge['L0304','L0104']
        self.assertEqual((a['delay_ms'],a['loss_rate']), (4.2,0.025))
        self.assertEqual(a['metric_sources']['delay_ms']['timeslice'],0)
        self.assertEqual(b['delay_ms'],7)
        self.assertNotIn('loss_rate',b)
        self.assertEqual(len(rows),2)

    def test_fixed_timeslice_reads_only_topology_keys(self):
        r=FakeRedis({'data:ts0:10104:10304:delay':['100,4'],
                     'data:ts1:10104:10304:delay':['101,8']})
        rows,_=read_lists(r,dict(self.cfg,timeslice=0),self.topology,now=101)
        self.assertFalse(r.scanned)
        self.assertEqual(rows[0]['delay_ms'],4)

    def test_multi_station_merge_independent_metrics(self):
        a,_=read_lists(FakeRedis({'data:ts0:10104:10304:delay':['99,4']}),self.cfg,now=100,source='a')
        b,_=read_lists(FakeRedis({'data:ts2:10104:10304:delay':['98,5'], 'data:ts2:10104:10304:loss':['100,0.1']}),self.cfg,now=100,source='b')
        row=merge_rows([a,b])['links'][0]
        self.assertEqual((row['delay_ms'],row['loss_rate']),(4,0.1))
        self.assertEqual(row['metric_sources']['loss_rate']['source'],'b')

    @patch('integration.lyapunov_solver_integrate.read_lists')
    @patch('integration.lyapunov_solver_integrate.database')
    def test_failed_station_does_not_discard_other_station(self, db, reader):
        db.side_effect=[redis.ConnectionError('test'), Mock()]
        reader.return_value=read_lists(FakeRedis({'data:ts0:10104:10304:delay':['100,4']}),self.cfg,now=100)
        result, warnings=get_telemetry(self.cfg,['redis://one','redis://two'],self.topology)
        self.assertEqual(result['links'][0]['delay_ms'],4)
        self.assertIn('dky-cs-1',warnings[0])

    def test_fuse_preserves_units_and_missing_capacity(self):
        a,_=read_lists(FakeRedis({'data:ts0:10104:10304:delay':['100,4.027'],
                                  'data:ts0:10104:10304:loss':['100,0.01']}),self.cfg,self.topology,now=100)
        cfg={'defaults':{'capacity_mbps':16,'delay_ms':10,'loss_rate':0},'telemetry':self.cfg,
             'queue':{'max_age_seconds':5},'loss_penalty_ms':100}
        graph,audit=fuse(self.topology,merge_rows([a]),{},cfg,now=100)
        self.assertEqual(graph['L0104']['L0304']['delay'],4.027)
        self.assertEqual(graph['L0104']['L0304']['loss_rate'],0.01)
        self.assertEqual(audit[0]['loss_penalty_source'],'telemetry-fixed-weight')
        self.assertEqual(audit[0]['loss_penalty_bytes'],2000)
        self.assertEqual(audit[0]['fallbacks'],{'capacity_mbps':16,'queue_bytes':0})

    def test_external_default_small_loss_weight(self):
        cfg = yaml.safe_load((Path(__file__).resolve().parents[1]/'config/controller_integrate.yaml').read_text())
        rows,_=read_lists(FakeRedis({'data:ts0:10104:10304:delay':['100,4'],
                                    'data:ts0:10104:10304:loss':['100,0.01']}),cfg['telemetry'],self.topology,now=100)
        graph,audit=fuse(self.topology,merge_rows([rows]),{},cfg,now=100)
        row=audit[0]
        self.assertEqual(row['loss_penalty_source'],'telemetry-fixed-weight')
        self.assertAlmostEqual(row['loss_penalty_bytes'],200)
        self.assertAlmostEqual(graph['L0104']['L0304']['queue']*8/(16*1000),0.1)


if __name__=='__main__':
    unittest.main()
