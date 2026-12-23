"""交付工具已把补丁应用到暂存区。禁止空验收、越界改动或同一 PR 混改多个模块。"""

import subprocess
import sys

changed = set(subprocess.check_output(["git", "diff", "--cached", "--name-only"], text=True).splitlines())
for module in ("coupon", "delivery", "points"):
    # 每个分支必须包含业务实现和自己的单元测试，公共入口与集成用例留给维护者。
    if changed == {f"shopdemo/{module}.py", f"shopdemo/check_{module}.py"}:
        subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", f"shopdemo.check_{module}"], check=True)
        break
else:
    sys.exit("补丁应只包含一个模块和对应的 check_ 单测文件")
