"""Bind measurement results to the current benchmark log, never results/latest."""
import json,re,time
from pathlib import Path

def existing_runs(controller):
 root=Path(controller)/'results/runs'
 return {str(p.resolve()) for p in root.iterdir() if p.is_dir()} if root.is_dir() else set()

def logged_run_directory(log,controller):
 try:text=Path(log).read_text(errors='replace')
 except OSError:return None
 matches=re.findall(r'(?m)^\[[^\r\n]+\] 本次运行目录：([^\r\n]+)$',text)
 paths={Path(value.strip()).resolve() for value in matches}
 if not paths:return None
 if len(paths)!=1:raise ValueError('本轮日志出现多个测量目录，拒绝选择')
 path=next(iter(paths));allowed=(Path(controller)/'results/runs').resolve()
 if path.parent!=allowed:raise ValueError('本轮测量目录不属于项目results/runs')
 if not path.is_dir():raise ValueError('本轮日志中的测量目录不存在')
 return path

def measurement_record(root,controller,returncode,before):
 root=Path(root);path=None;error=None
 try:
  path=logged_run_directory(root/'benchmark.log',controller)
  if path is None:error='本轮日志没有测量启动目录，未产生可归属的结果'
  elif str(path) in before:
   path=None;error='本轮日志指向测量启动前已存在的目录，拒绝复用历史结果'
 except (OSError,ValueError) as exc:error=str(exc)
 record=dict(time=time.time(),trial=root.name,returncode=returncode,result_directory=str(path) if path else None,result_binding_error=error,source='current_benchmark_log')
 (root/'measurement-result.json').write_text(json.dumps(record,ensure_ascii=False,indent=2))
 return record

def verified_record_directory(record,root,controller):
 """Also filter legacy records in status without editing their original files."""
 if not record.get('result_directory'):return None
 if record.get('trial') not in (None,Path(root).name):return None
 try:
  path=logged_run_directory(Path(root)/'benchmark.log',controller)
  if path is not None and path==Path(record['result_directory']).resolve():return path
 except (OSError,ValueError):pass
 return None
