import json
import tempfile
import time
import unittest
from pathlib import Path

from integration.sr_policy_sender_integrate import build_policies, publish


class TestPolicyExport(unittest.TestCase):
    def setUp(self):
        self.plan = {'status':'PLAN_READY','generated_at':123,
                     'topology':{'links':[{'src':'L0101','dst':'L0102'},{'src':'L0102','dst':'L0103'}]},
                     'demands':[{'id':'001','src':'L0101','dst':'L0103'}],
                     'routes':{'001':[{'path':['L0101','L0102','L0103']}]}}

    def test_exact_legacy_fields(self):
        policies, skipped = build_policies(self.plan)
        self.assertFalse(skipped)
        self.assertEqual(policies,[{'biz_id':'leo_te_001','src':'L0101','dst':'L0103','mode':'end',
                                    'priority':10,'via':['L0102','L0103']}])

    def test_missing_advertised_edge_is_skipped(self):
        self.plan['topology']['links'].pop()
        policies, skipped=build_policies(self.plan)
        self.assertFalse(policies)
        self.assertEqual(len(skipped),1)

    def test_files_are_single_line_and_update_same_business(self):
        with tempfile.TemporaryDirectory() as temp:
            publish(self.plan,temp)
            target=Path(temp)/'leo_te_001.json'
            self.assertEqual(len(target.read_text().splitlines()),1)
            publish(self.plan,temp,priority=20)
            self.assertEqual(json.loads(target.read_text())['priority'],20)
            self.assertEqual(list(Path(temp).iterdir()),[target])

    def test_empty_demands_do_not_publish_or_remove_prior_files(self):
        with tempfile.TemporaryDirectory() as temp:
            publish(self.plan,temp)
            previous=Path(temp)/'leo_te_001.json'
            result=publish({'status':'WAITING_FOR_DEMANDS'},temp)
            self.assertEqual(result['count'],0)
            self.assertTrue(previous.exists())

    def test_native_duplicate_destination_pair_is_not_ambiguous(self):
        self.plan['demands'].append(dict(self.plan['demands'][0],id='002'))
        policies, skipped=build_policies(self.plan)
        self.assertEqual(len(skipped),2)
        self.assertFalse(policies)

    def test_failed_output_file_does_not_block_other_policy(self):
        self.plan['demands'].append({'id':'002','src':'L0102','dst':'L0103'})
        self.plan['routes']['002']=[{'path':['L0102','L0103']}]
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp)/'leo_te_001.json').mkdir()  # one file cannot be replaced
            report=publish(self.plan,temp)
            self.assertEqual(report['status'],'PARTIAL_EXPORT')
            self.assertEqual(report['count'],1)
            self.assertTrue((Path(temp)/'leo_te_002.json').is_file())

    def test_waiting_for_topology_produces_no_policy(self):
        self.assertEqual(build_policies({'status':'WAITING_FOR_TOPOLOGY'}), ([], []))

    def fresh_topology(self):
        self.plan['topology'].update(source='frr-isis-lsdb', read_at=time.time(), checks_passed=True,
                                     nodes=[{'id':n} for n in ('L0101','L0102','L0103')])

    def test_solver_error_reissues_previous_valid_policy(self):
        self.fresh_topology()
        with tempfile.TemporaryDirectory() as temp:
            first=publish(self.plan,temp)
            target=Path(temp)/'leo_te_001.json'
            previous=json.loads(target.read_text())
            target.unlink()  # the reader may have consumed the previous file
            failed=dict(self.plan,status='SOLVER_ERROR',routes={})
            report=publish(failed,temp,previous=first['cached_policies'])
            self.assertEqual(report['status'],'PRIOR_POLICIES_REISSUED')
            self.assertEqual(json.loads(target.read_text()),previous)

    def test_partial_solve_updates_success_and_reissues_failed(self):
        self.fresh_topology()
        self.plan['demands'].append({'id':'002','src':'L0102','dst':'L0103'})
        self.plan['routes']['002']=[{'path':['L0102','L0103']}]
        with tempfile.TemporaryDirectory() as temp:
            first=publish(self.plan,temp)
            partial=dict(self.plan,status='PARTIAL_PLAN',routes={'002':self.plan['routes']['002']})
            report=publish(partial,temp,priority=20,previous=first['cached_policies'])
            self.assertEqual(len(report['new_files']),1)
            self.assertEqual(len(report['reissued_files']),1)
            self.assertEqual(json.loads((Path(temp)/'leo_te_001.json').read_text())['priority'],10)
            self.assertEqual(json.loads((Path(temp)/'leo_te_002.json').read_text())['priority'],20)

    def test_missing_edge_in_authoritative_topology_retires_own_file(self):
        self.fresh_topology()
        with tempfile.TemporaryDirectory() as temp:
            first=publish(self.plan,temp)
            failed=dict(self.plan,status='SOLVER_ERROR',routes={},topology=dict(self.plan['topology'],links=[]))
            report=publish(failed,temp,previous=first['cached_policies'])
            self.assertEqual(len(report['retired']),1)
            self.assertFalse(list(Path(temp).glob('*.json')))
            self.assertFalse(report['cached_policies'])

    def test_unknown_topology_retains_without_republishing(self):
        with tempfile.TemporaryDirectory() as temp:
            first=publish(self.plan,temp)
            failed={'status':'WAITING_FOR_TOPOLOGY','topology':{'nodes':[],'links':[]}}
            report=publish(failed,temp,previous=first['cached_policies'])
            self.assertEqual(report['count'],0)
            self.assertTrue((Path(temp)/'leo_te_001.json').exists())
            self.assertEqual(len(report['retained']),1)

    def test_first_failure_does_not_invent_policy(self):
        self.fresh_topology()
        with tempfile.TemporaryDirectory() as temp:
            report=publish(dict(self.plan,status='SOLVER_ERROR',routes={}),temp)
            self.assertEqual(report['count'],0)
            self.assertFalse(list(Path(temp).glob('*.json')))


if __name__ == '__main__':
    unittest.main()
