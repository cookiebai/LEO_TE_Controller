from abort_request import request_abort
import json, subprocess, time
from pathlib import Path
ROOT=Path(__file__).resolve().parent
def run():
 start=time.time()
 while not (ROOT/'validation-finished').exists() and not (ROOT/'ABORT').exists():
  if time.time()-start>10200:
   request_abort(ROOT,'Supervisor reached 170-minute safety deadline');break
  time.sleep(5)
 # Stop any new work before resource release. Existing resources are archived first.
 request_abort(ROOT,'Trial ended; protected resource release requested')
 time.sleep(3)
 (ROOT/'stop-diagnostics').touch()
 argv=['docker','run','--rm','--name','bxr1200-cleanup-20261121d','--label','opensn.trial=20261121_controlfix','--privileged','--pid','host','--network','host','--cgroupns','host','--cpuset-cpus','16-31','--cpus','0.5','--memory','512m','-v','/sys/fs/cgroup:/host-cgroup:rw','-v','/usr/bin/docker:/usr/bin/docker:ro','-v','/var/run/docker.sock:/var/run/docker.sock','-v',str(ROOT)+':/evidence','-w','/evidence','--entrypoint','python3','realssd/satellite-router:latest','-u','cleanup.py']
 with (ROOT/'cleanup.log').open('w') as out:
  result=subprocess.run(argv,stdout=out,stderr=subprocess.STDOUT)
 (ROOT/'supervisor-finished.json').write_text(json.dumps(dict(time=time.time(),cleanup_returncode=result.returncode)))

try:run()
except BaseException as exc:
 (ROOT/'supervisor-error.json').write_text(json.dumps(dict(time=time.time(),error=repr(exc),stage='supervision_or_cleanup_launch')))
 raise
