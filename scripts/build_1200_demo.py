#!/usr/bin/env python3
"""Build the existing OpenSN page and its actual-count API; launch no network."""
import hashlib,json,os,shutil,subprocess,sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.cpu_layout import current_cpu_layout

OPEN=ROOT.parent/'OpenSN-Library'
OUTPUT=ROOT/'build/scale1200'

def source_hashes():
 files=list((OPEN/'daemon').rglob('*.go'))+list((OPEN/'ui/src').rglob('*'))
 files += [OPEN/'daemon/go.mod',OPEN/'daemon/go.sum',OPEN/'ui/package.json',OPEN/'ui/package-lock.json',OPEN/'ui/craco.config.js']
 return {str(p.relative_to(OPEN)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files) if p.is_file()}

def verified_binary():
 binary=OUTPUT/'NodeDaemon-demo';manifest=json.loads((OUTPUT/'manifest.json').read_text())
 if hashlib.sha256(binary.read_bytes()).hexdigest()!=manifest['binary_sha256']:raise RuntimeError('demo二进制哈希不匹配')
 if manifest['sources']!=source_hashes():raise RuntimeError('OpenSN源码已改变，需重新构建demo二进制')
 return binary

def main():
 layout=current_cpu_layout();start=layout['experiment_start']
 os.sched_setaffinity(0,{start,start+1});os.nice(10)
 env=dict(os.environ,GOMAXPROCS='2',GOMEMLIMIT='768MiB',GOFLAGS='-p=2',GOTOOLCHAIN='local',GOPROXY='off',GENERATE_SOURCEMAP='false',NODE_OPTIONS='--max-old-space-size=1536')
 cache=ROOT.parent/'.cache/conda'
 node=shutil.which('node')
 if not node:
  node=next(cache.glob('nodejs-*/bin/node'),None)
  if not node:raise RuntimeError('缺少Node.js；未安装或下载新依赖')
  env['LD_LIBRARY_PATH']=':'.join(str(p) for p in sorted(cache.glob('*/lib')))
 env['PATH']=str(Path(node).parent)+os.pathsep+env['PATH']
 go=Path.home()/'go/pkg/mod/golang.org/toolchain@v0.0.1-go1.24.0.linux-amd64/bin/go'
 if not go.is_file():go=shutil.which('go')
 if not go:raise RuntimeError('缺少Go工具链')
 OUTPUT.mkdir(parents=True,exist_ok=True)
 subprocess.run([str(node),'node_modules/@craco/craco/dist/bin/craco.js','build'],cwd=OPEN/'ui',env=env,check=True)
 shutil.copytree(OPEN/'ui/build',OPEN/'daemon/share/static/dist/build',dirs_exist_ok=True)
 binary=OUTPUT/'NodeDaemon-demo'
 subprocess.run([str(go),'build','-o',str(binary),'.'],cwd=OPEN/'daemon',env=env,check=True)
 (OUTPUT/'manifest.json').write_text(json.dumps(dict(binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),sources=source_hashes()),indent=2))
 print('已构建原8080网页及实际运行计数：'+str(verified_binary()))

if __name__=='__main__':main()
