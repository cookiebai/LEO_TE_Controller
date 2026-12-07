#!/usr/bin/env bash
set -euo pipefail
script_root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python_bin="$script_root/../.venv/bin/python"
if [[ ! -x "$python_bin" ]]; then
    printf 'ERROR: 缺少项目共享 Python 虚拟环境：%s\n' "$python_bin" >&2
    printf '请先在项目上级目录创建环境（现有依赖建议使用 Python 3.10–3.12）：\n  cd %q\n  python3 -m venv .venv\n  .venv/bin/python -m pip install -r LEO_TE_Controller/requirements.txt -r OpenSN-Library/TopoConfigurators/Standard/requirements.txt\n安装完成后返回 LEO_TE_Controller 目录，先运行 ./lab1200.sh preflight；新服务器还需核对镜像、验收文件和保护配置。\n' "$script_root/.." >&2
    exit 2
fi
exec "$python_bin" "$script_root/scripts/lab1200.py" "$@"
