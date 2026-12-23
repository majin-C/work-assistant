"""本机看板修改配置后，无需重建进程，路由与发布可见同一份授权。"""

from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from superagent_runtime import Store, dashboard_bindings
from superagent_runtime.api import create_app
from superagent_runtime.github_access import GithubCommandError
from superagent_runtime.github_delivery import Delivery
from superagent_runtime.pr_review import repositories
from superagent_runtime.router import Router
from superagent_runtime.store import pack


class Access:
    """只替换 GitHub 网络。分页中的无写权限和归档仓库不应进入下拉框。"""

    def __init__(self, *args, **kwargs):
        pass

    def expected_login(self):
        return "agent"

    def account(self):
        return {"login": "agent"}

    def api(self, route, error):
        if "&page=1&" in route:
            return [{"full_name": "demo/readonly", "permissions": {"push": False}}] * 100
        return [{"full_name": "demo/project", "permissions": {"push": True}, "has_issues": True}]

    def repository(self, name):
        if name == "demo/readonly":
            raise GithubCommandError("无写权限")
        return {}, {"full_name": name, "has_issues": True, "pushed_at": "2025-01-01"}


def test_private_binding(tmp_path, monkeypatch):
    """只需真实私聊入站，不必先有开发任务。两个仓库可分别绑定和解除。"""
    monkeypatch.setattr(dashboard_bindings, "GithubAccess", Access)
    store = Store(tmp_path / "db")
    with store.transaction() as db:
        store.new_session(db, "dm", None, role="router")
        db.execute("UPDATE sessions SET chat_id='oc_dm',chat_type='direct',title='林同学' WHERE id='dm'")
        db.execute("""INSERT INTO messages(id,sid,source,chat_type,chat_id,message_id,raw,payload,body,state,routing_state)
                      VALUES('in','dm','feishu','direct','oc_dm','om_a','{}','{}','{}','done','pending')""")
    route = "/api/dashboard/bindings"
    with TestClient(create_app(store, env_file=tmp_path / ".env"), base_url="http://localhost") as client:
        assert client.get(route).json()["chats"] == {"oc_dm": "私聊 · 林同学"}
        for repo in ("demo/web", "demo/api"):
            saved = client.post(route, json={"chat_id": "oc_dm", "previous": None,
                                             "binding": {"repository": repo}}).json()["bindings"]["oc_dm"]
        assert [item["repository"] for item in saved] == ["demo/web", "demo/api"]
        result = client.post(route, json={"chat_id": "oc_dm", "previous": saved[0], "binding": None})
        assert result.json()["bindings"] == {"oc_dm": [saved[1]]}


def test_dynamic_binding_and_revocation(tmp_path, monkeypatch):
    """群名只从平台来源选取，旧任务永久失去写权限，命令中的引号与变量原样保留。"""
    monkeypatch.setattr(dashboard_bindings, "GithubAccess", Access)
    path = tmp_path / ".env"
    path.write_text("# keep\nTOKEN=local-secret\n", encoding="utf8")
    store = Store(tmp_path / "db")
    worker = Store(store.path)
    router = Router(worker)
    with store.transaction() as db:
        store.new_session(db, "group", None, role="router")
        db.execute("UPDATE sessions SET chat_id='oc_demo',chat_type='group',title='开发组' WHERE id='group'")
        db.execute("""INSERT INTO messages(id,sid,source,chat_type,chat_id,message_id,raw,payload,body,state,routing_state)
                      VALUES('in','group','feishu','group','oc_demo','om_a','{}',?,?,'done','pending')""",
                   (pack({"text": "修复蓝图", "mentions_agent": True}),
                    pack({"message": {"text": "修复蓝图"}, "trigger_id": "in", "received_ns": 1})))
    route = "/api/dashboard/bindings"
    binding = {"repository": "demo/project", "verify_command": "echo '${TOKEN}' && pytest -q"}
    change = {"chat_id": "oc_demo", "binding": binding, "previous": None}
    with TestClient(create_app(store, env_file=path), base_url="http://localhost") as client:
        assert client.get(route).json() == {"chats": {"oc_demo": "开发组"}, "bindings": {}}
        assert client.get("/api/dashboard/repositories").json() == ["demo/project"]
        assert client.post(route, json=change, headers={"Origin": "https://elsewhere.test"}).status_code == 403
        assert client.post(route, json={**change, "chat_id": "oc_unknown"}).status_code == 422
        assert client.post(route, json={**change, "binding": dict(binding, repository="demo/readonly")}).status_code == 422
        # 新增时可省略命令，保存时规范化为空串；解除后继续验证指定命令路径。
        optional = {"repository": "demo/project"}
        saved = client.post(route, json=dict(change, binding=optional)).json()["bindings"]["oc_demo"]
        assert saved == [dict(optional, verify_command="")]
        assert repositories(worker)["demo/project"].verify_command == ""
        assert client.post(route, json=dict(change, binding=None, previous=saved[0])).status_code == 200
        assert client.post(route, json=change).json()["bindings"]["oc_demo"] == [binding]
        assert client.post(route, json=change).status_code == 422
        assert repositories(worker)["demo/project"].verify_command == binding["verify_command"]
        with worker.transaction() as db:
            sid = router.assign(db, "in", title="修复蓝图")["ticket_id"]
        task = SimpleNamespace(sid=sid, row={**binding, "chat_id": "oc_demo"},
                               lease=SimpleNamespace(store=worker, check=lambda db: None))
        Delivery.check_authorized(task)
        # 新增第二个仓库不能撤销第一个任务。编辑和删除都只作用于对应的仓库。
        second = {"repository": "demo/web", "verify_command": "npm test"}
        add = dict(change, binding=second)
        assert client.post(route, json=add).json()["bindings"]["oc_demo"] == [binding, second]
        assert client.post(route, json=add).status_code == 422
        assert client.post(route, json=dict(add, previous=binding)).status_code == 422
        assert set(repositories(worker)) == {"demo/project", "demo/web"}
        edited = dict(second, verify_command="npm run check")
        assert client.post(route, json=dict(add, previous=second, binding=edited)).status_code == 200
        assert repositories(worker)["demo/web"].verify_command == "npm run check"
        assert client.post(route, json=dict(change, previous=edited, binding=None)).json()["bindings"]["oc_demo"] == [binding]
        Delivery.check_authorized(task)
        assert client.post(route, json=dict(change, previous=binding, binding=None)).json()["bindings"] == {}
        assert not repositories(worker)
        assert client.post(route, json=change).status_code == 200
        with pytest.raises(GithubCommandError, match="撤销"):
            Delivery.check_authorized(task)
        updated = dict(binding, repository="demo/next", verify_command="npm test")
        assert client.post(route, json=dict(change, previous=binding, binding=updated)).status_code == 200
        assert repositories(worker)["demo/next"].verify_command == "npm test"
        assert "local-secret" not in client.get(route).text
        assert path.read_text(encoding="utf8").startswith("# keep\nTOKEN=local-secret\n")
