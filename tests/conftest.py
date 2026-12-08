"""真实 E2B 验收只回收各用例自己的临时沙箱。"""

from pathlib import Path

import pytest


@pytest.fixture
def track_live_workspace():
    databases = []
    yield databases.append
    if databases:
        from e2b import Sandbox
        from superagent_runtime import Store

        for database in databases:
            if Path(database).is_file():
                with Store(database).connection() as db:
                    ids = db.execute("SELECT sandbox_id FROM workspace_sandboxes").fetchall()
                for (sandbox_id,) in ids:
                    Sandbox.kill(sandbox_id, request_timeout=30)
