"""验证本机看板的设备登录、身份校验和浏览器来源边界。"""

import io
import json
import subprocess
import threading
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from superagent_runtime import Store, dashboard_github
from superagent_runtime.api import create_app
from superagent_runtime.github_access import GithubAccess, GithubCommandError


@pytest.mark.parametrize("preset_login", [None, "test-agent"])
def test_dashboard_github_device_login_binds_the_verified_identity(tmp_path, monkeypatch, preset_login):
    authorized = threading.Event()
    calls = []
    account = {}

    profile = tmp_path / ".superagent-github" / "db"
    login_file = profile / "superagent-login"
    system_proxy = "http://127.0.0.1:19090"

    class DeviceProcess:
        # 额外的假凭据行用于检查原始 CLI 输出不会进入浏览器响应。
        def __init__(self):
            self.stdout = io.StringIO("unrelated secret-value\n! First copy your one-time code: TEST-1234\n")

        def wait(self):
            return 0 if authorized.wait(3) else 1

        def poll(self):
            return 0 if authorized.is_set() else None

        def kill(self):
            authorized.set()

    def spawn(command, **options):
        calls.append(command)
        assert options["env"]["GH_CONFIG_DIR"] == str(profile)
        assert options["env"]["HTTPS_PROXY"] == system_proxy
        assert options["env"]["NO_PROXY"] == "api.github.com"
        return DeviceProcess()

    def user_api(command, *, stdout, **_options):
        assert command == ["fixture-gh", "api", "--hostname", "github.com", "user"]
        stdout.write(json.dumps(account).encode())
        return subprocess.CompletedProcess(command, 0)

    def check_status(client, predicate):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            response = client.get("/api/dashboard/github")
            assert response.headers["Cache-Control"] == "no-store"
            if predicate(response.json()):
                return response.json()
            sleep(0.01)
        raise AssertionError("未收到预期登录状态")

    for key in ("SUPERAGENT_GH_CONFIG_DIR", "SUPERAGENT_GH_LOGIN", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    if preset_login:
        monkeypatch.setenv("SUPERAGENT_GH_LOGIN", preset_login)
        account.update(login="other", id=1)
    monkeypatch.setenv("SUPERAGENT_GH_EXECUTABLE", "fixture-gh")
    monkeypatch.setattr("superagent_runtime.github_access.shutil.which", lambda name: name)
    # 模拟 CLI 不会自动读取的系统代理，并检查系统中的直连名单也传给 CLI。
    monkeypatch.setattr("superagent_runtime.github_access.getproxies", lambda: {"https": system_proxy})
    monkeypatch.setattr("superagent_runtime.github_access.proxy_bypass", lambda host: host == "api.github.com")
    monkeypatch.setattr(dashboard_github.subprocess, "run", user_api)
    monkeypatch.setattr(dashboard_github.subprocess, "Popen", spawn)
    with TestClient(create_app(Store(tmp_path / "db")), base_url="http://127.0.0.1:8000") as client:
        path = "/api/dashboard/github"
        foreign = {"Origin": "https://example.invalid"}
        assert client.get(path, headers=foreign).status_code == 403
        assert client.post(path + "/login", json={}, headers=foreign).status_code == 403
        assert client.get(path, headers={"Host": "example.invalid"}).status_code == 403
        assert client.post(path + "/login", content="{}", headers={"Content-Type": "text/plain"}).status_code == 415
        assert client.get(path).json()["state"] == "signed_out"
        assert not calls

        # 页面仅发起设备授权。重复操作继续等待同一个 CLI 进程，无需先提交用户名。
        for _ in range(2):
            response = client.post(path + "/login", json={})
            assert response.json()["state"] == "authorizing"
            assert response.headers["Cache-Control"] == "no-store"
        # 即使安装的 CLI 默认启用了复制，也必须输出看板所读取的设备码提示。
        assert calls == [[
            "fixture-gh", "auth", "login", "--hostname", "github.com",
            "--git-protocol", "https", "--web", "--clipboard=false",
        ]]
        assert check_status(client, lambda state: "code" in state) == {
            "state": "authorizing", "expected_login": preset_login, "code": "TEST-1234",
            "verification_url": "https://github.com/login/device",
        }

        if preset_login:
            # 预设账号时，即使 CLI 授权成功，另一账号也不能写入绑定记录。
            authorized.set()
            assert check_status(client, lambda state: state["state"] == "mismatch") == {
                "state": "mismatch", "login": "other", "expected_login": "test-agent",
            }
            assert not login_file.exists()
            authorized.clear()
            assert client.post(path + "/login", json={}).json()["state"] == "authorizing"

        account.update(login="test-agent", id=2, token="unrelated secret-value")
        authorized.set()
        assert check_status(client, lambda state: state["state"] == "signed_in") == {
            "state": "signed_in", "login": "test-agent",
        }
        assert login_file.read_text(encoding="utf-8").strip() == "test-agent"

        # 退出仅移除工作区绑定；即使系统 gh 和部署固定账号都还存在，交付也不能继续使用它。
        assert client.post(path + "/logout", json={}, headers=foreign).status_code == 403
        signed_out = client.post(path + "/logout", json={})
        assert signed_out.json() == {"state": "signed_out"}
        assert not login_file.exists()
        assert client.get(path).json() == {"state": "signed_out"}
        with pytest.raises(GithubCommandError, match="请先在本机看板登录"):
            GithubAccess(tmp_path / "db").repository("team/demo")

        # 移除预设后，已保存的授权账号仍然是身份核对的依据。
        login_file.write_text("test-agent\n", encoding="utf-8")
        monkeypatch.delenv("SUPERAGENT_GH_LOGIN", raising=False)
        account.update(login="other", id=1)
        assert client.get(path).json() == {
            "state": "mismatch", "login": "other", "expected_login": "test-agent",
        }


def test_dashboard_github_reports_missing_cli(tmp_path, monkeypatch):
    monkeypatch.setattr("superagent_runtime.github_access.shutil.which", lambda _name: None)
    with TestClient(create_app(Store(tmp_path / "db")), base_url="http://localhost:8000") as client:
        path = "/api/dashboard/github"
        responses = (client.get(path), client.post(path + "/login", json={}))
        assert all(response.status_code == 200 and response.json()["state"] == "unavailable" for response in responses)
