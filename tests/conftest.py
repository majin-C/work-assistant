"""真实 Docker Sandboxes 验收只回收各用例在临时数据库中登记的沙箱。"""

from pathlib import Path

import pytest

from superagent_runtime import Store
from superagent_runtime.docker_sandbox import sbx


@pytest.fixture
def track_live_workspace(tmp_path):
    databases = []
    yield databases.append
    for database in databases:
        # 测试失败也要回收已创建的虚拟机。绝不针对业务数据库或其他 sbx 执行清理。
        path = Path(database).resolve()
        assert path.is_relative_to(tmp_path.resolve())
        if path.is_file():
            with Store(path).connection() as db:
                ids = db.execute("SELECT sandbox_id FROM workspace_sandboxes").fetchall()
            if ids:
                existing = sbx("ls", "-q").decode().splitlines()
                for (name,) in ids:
                    if name in existing:
                        sbx("rm", "--force", name, timeout=120)
