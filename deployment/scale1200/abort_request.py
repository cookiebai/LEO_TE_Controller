"""Atomically request stop across host-user and root-container writers."""
import os,tempfile
from pathlib import Path

def request_abort(root,reason):
 root=Path(root)
 fd,name=tempfile.mkstemp(prefix='.abort-',dir=root)
 try:
  with os.fdopen(fd,'w') as out:out.write(str(reason))
  os.replace(name,root/'ABORT')
 finally:
  if os.path.exists(name):os.unlink(name)
