"""在全新本地虚拟机中构建 SuperAgent 工具环境，不挂载工作区或复用业务沙箱。"""

import subprocess
import uuid

from superagent_runtime.docker_sandbox import BASE_TEMPLATE, require_sbx, sbx


INSTALL = r"""
# Debian 13 的软件源使用 HTTPS，安装编译和解压工具。
set -eo pipefail
export DEBIAN_FRONTEND=noninteractive
sed -i -e 's|http://deb.debian.org|https://deb.debian.org|g' -e 's/^Types: deb .*/Types: deb/' /etc/apt/sources.list.d/*.sources
apt-get -o Acquire::Retries=3 update 2>&1 | tail -12
apt-get -o Acquire::Retries=3 install -y --no-install-recommends build-essential cmake xz-utils 2>&1 | tail -12

# 系统 Python 留给沙箱受信入口，业务代码使用单独的 Python 3.12 环境。
export UV_PYTHON_INSTALL_DIR=/opt/python UV_SYSTEM_CERTS=true
uv python install 3.12.16 --no-bin
uv venv --python 3.12 --seed /opt/superagent
uv pip install --python /opt/superagent/bin/python pytest==9.2.0 requests==2.34.2 fastapi==0.168.1 uvicorn==0.57.0
chmod -R a+rX /opt/python /opt/superagent
for tool in pip pytest py.test uvicorn fastapi; do
  if test -x /opt/superagent/bin/$tool; then ln -sf /opt/superagent/bin/$tool /usr/local/bin/$tool; fi
done

# 直接链接解释器会跳过 pyvenv.cfg，使用脚本保留虚拟环境的入口路径。
for tool in python python3 python3.12; do
  printf '%s\n' '#!/bin/sh' 'exec /opt/superagent/bin/python "$@"' > /tmp/python-entry
  install -m 755 /tmp/python-entry /usr/local/bin/$tool
done
rm /tmp/python-entry
ln -sf /opt/superagent/bin/pip /usr/local/bin/pip3

# 只在构建机下载工具，运行时不需要开放 npm 和 PyPI。
cd /tmp
curl -fLsS --retry 3 https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-x64.tar.gz -o node.tar.gz
tar -xzf node.tar.gz -C /usr/local --strip-components=1
rm node.tar.gz
npm install --global --prefix /usr/local --no-audit --no-fund --strict-ssl=true pnpm@10.34.10 typescript@5.9.3
node -v; npm -v; pnpm -v; tsc -v

# 不把安装缓存带入每个会话。验证通过后才保存模板。
apt-get clean
uv cache clean
npm cache clean --force
python3 -B -c "import pytest, requests, fastapi, uvicorn; print(fastapi.__version__)"
for t in cmake gcc g++ make git rg curl wget gh pip3 jq; do command -v "$t"; done
"""


def main():
    # 随机名称确保清理操作仅针对本次成功创建的构建机，失败时不会碰已有会话。
    name = "sa-build-" + uuid.uuid4().hex
    sbx("create", "shell", "--name", name, "--pull", "missing", "--skills", "off",
        "--static-mcp", "none", "--cpus", "2", "--memory", "2g", timeout=600)
    try:
        # 通过二进制 stdin 传递脚本，避免 Windows 换行与命令行转义，保留构建日志。
        cli = require_sbx()
        subprocess.run([cli, "exec", "-i", "-u", "root", "-w", "/", name, "bash", "-es"],
                       input=INSTALL.encode(), check=True, timeout=1800)
        # 先停止独立构建机，确保文件系统落盘，避免无人值守时弹出停止确认。
        sbx("stop", name, timeout=120)
        subprocess.run([cli, "template", "save", name, BASE_TEMPLATE], check=True, timeout=900)
    finally:
        sbx("rm", "--force", name, timeout=120)


if __name__ == "__main__":
    main()
