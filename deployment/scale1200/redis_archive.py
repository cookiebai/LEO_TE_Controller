"""Archive Redis with binary-safe RESP; restore only experiment key namespaces."""
import base64, fnmatch, json, socket, time
from pathlib import Path
class Redis:
 def __init__(self):self.sock=socket.create_connection(('127.0.0.1',6379),3);self.file=self.sock.makefile('rb')
 def command(self,*args):
  values=[a if isinstance(a,bytes) else str(a).encode() for a in args]
  self.sock.sendall(b'*'+str(len(values)).encode()+b'\r\n'+b''.join(b'$'+str(len(v)).encode()+b'\r\n'+v+b'\r\n' for v in values));return self.read()
 def read(self):
  line=self.file.readline();kind=line[:1];value=line[1:-2]
  if kind==b'+':return value
  if kind==b'-':raise RuntimeError(value)
  if kind==b':':return int(value)
  if kind==b'$':
   n=int(value)
   if n<0:return None
   result=self.file.read(n);assert self.file.read(2)==b'\r\n';return result
  if kind==b'*':return [self.read() for _ in range(int(value))]
  raise RuntimeError('Invalid Redis response')
 def keys(self):
  cursor=b'0';result=[]
  while True:
   cursor,keys=self.command('SCAN',cursor,'COUNT',500);result.extend(keys)
   if cursor==b'0':return sorted(set(result))
def save(root,name):
 client=Redis();rows=[]
 for key in client.keys():
  dump=client.command('DUMP',key)
  if dump is not None:rows.append(dict(key=base64.b64encode(key).decode(),dump=base64.b64encode(dump).decode(),pttl=client.command('PTTL',key)))
 (root/name).write_text(json.dumps(dict(time=time.time(),rows=rows)))
 return len(rows)
def restore(root):
 if not (root/'redis-modified').exists():return {'skipped':'trial did not modify Redis'}
 client=Redis();before=json.loads((root/'redis-before.json').read_text());elapsed=int((time.time()-before['time'])*1000)
 scoped=lambda key:any(fnmatch.fnmatchcase(key.decode(),pattern) for pattern in ['topo:*','telemetry:queue:*','te:*','policy_queue'])
 original={base64.b64decode(v['key']):v for v in before['rows'] if scoped(base64.b64decode(v['key']))}
 removed=0;restored=0;expired=0
 for key in client.keys():
  if scoped(key) and key not in original:client.command('DEL',key);removed+=1
 for key,row in original.items():
  ttl=row['pttl']
  if ttl>=0:
   ttl-=elapsed
   if ttl<=0:client.command('DEL',key);expired+=1;continue
  client.command('RESTORE',key,max(0,ttl),base64.b64decode(row['dump']),'REPLACE');restored+=1
 return dict(removed_trial_keys=removed,restored_baseline_keys=restored,expired_baseline_keys=expired)
