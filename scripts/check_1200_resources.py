#!/usr/bin/env python3
"""Read-only admission check; never creates or stops an experiment."""
import argparse,json
from pathlib import Path

def check(evidence, reserve_gib=8):
 memory={r.split(':')[0]:int(r.split()[1])/1048576 for r in Path('/proc/meminfo').read_text().splitlines()}
 peaks=[]
 if evidence.exists():
  with evidence.open() as stream:
   for line in stream:
    value=json.loads(line).get('parent',{}).get('memory.current')
    if value is not None:peaks.append(int(value)/2**30)
 peak=max(peaks) if peaks else None
 admitted=peak is not None and memory['MemAvailable']>=peak+reserve_gib
 return {'status':'eligible_for_protected_test' if admitted else 'not_started_memory_admission_failed' if peak is not None else 'not_started_missing_reference',
         'nodes':1200,'cpu_model':next((r.split(':',1)[1].strip() for r in Path('/proc/cpuinfo').read_text().splitlines() if r.startswith('model name')),None),
         'total_memory_gib':memory['MemTotal'],'available_memory_gib':memory['MemAvailable'],
         'historical_trial_cgroup_peak_gib':peak,'reserved_host_memory_gib':reserve_gib,
         'required_available_gib':peak+reserve_gib if peak is not None else None,
         'reference':str(evidence),'test_started':False,
         'meaning':'Historical measured memory is a conservative admission reference, not a theoretical minimum or proof that another implementation cannot fit. Passing admission is not throughput acceptance.'}

def main():
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument('--reference',type=Path,default=Path(__file__).resolve().parents[2]/'runtime/scale-tests/40x30/20261121_controlfix/connection-guard.jsonl')
 args=parser.parse_args();result=check(args.reference);print(json.dumps(result,ensure_ascii=False,indent=2))
 return 0 if result['status']=='eligible_for_protected_test' else 2
if __name__=='__main__':raise SystemExit(main())
