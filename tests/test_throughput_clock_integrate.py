import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

from integration.throughput_store_integrate import sync_run

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'throughput/lib'))
from leo_throughput.clock_sync import to_shared_time


class TestClock(unittest.TestCase):
    def test_one_schedule_per_run(self):
        client=Mock();client.time.return_value=(100,250000);client.set.return_value=True
        first=sync_run(client,'run1',20,3,30)
        self.assertEqual(first['start_at'],130.25)
        self.assertEqual(first['end_at'],153.25)
        client.set.assert_called_once_with('leo:throughput:run1:clock',json.dumps(first,separators=(',',':')),nx=True)
        client.set.return_value=False;client.get.return_value=json.dumps(first)
        self.assertEqual(sync_run(client,'run1',20,3,50),first)
        with self.assertRaises(ValueError):sync_run(client,'run1',21,3,30)

    def test_clock_offset_normalizes_evidence(self):
        clock={'run_id':'run1','offset_seconds':-5.5}
        result={'run_id':'run1','start_at':105.5,'windows':[{'start':105.5,'end':106.5,'bytes':100}]}
        adjusted=to_shared_time(result,clock)
        self.assertEqual(adjusted['start_at'],100)
        self.assertEqual(adjusted['windows'][0]['end'],101)
        self.assertEqual(adjusted['windows'][0]['bytes'],100)
        self.assertEqual(adjusted['local_start_at'],105.5)


if __name__=='__main__':
    unittest.main()
