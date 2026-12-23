"""不连接真实飞书、不打开浏览器，验证双击入口的启动和复用行为。"""

import json
import socket
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from superagent_runtime import launcher


def test_double_click_starts_one_background_service(tmp_path, monkeypatch):
    # 模拟首次端口关闭、启动成功和再次双击；历史数据库必须沿用。
    monkeypatch.chdir(tmp_path)
    (tmp_path / "chat.sqlite3").touch()
    monkeypatch.setenv("SUPERAGENT_GITHUB_BINDINGS", json.dumps({
        "oc_demo": [{"repository": "team/demo", "verify_command": "pytest"}],
    }))
    monkeypatch.setattr(launcher, "online", Mock(side_effect=[False, True, True]))
    monkeypatch.setattr(launcher.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    spawn = Mock()
    spawn.return_value.poll.return_value = None
    monkeypatch.setattr(launcher.subprocess, "Popen", spawn)
    browser = Mock(return_value=True)
    monkeypatch.setattr(launcher.webbrowser, "open", browser)
    launcher.main()
    launcher.main()
    spawn.assert_called_once()
    assert spawn.call_args.args[0][-4:] == ["demo", "--db", "chat.sqlite3", "--feishu"]
    assert spawn.call_args.kwargs["creationflags"] == 0x08000000
    assert browser.call_count == 2
    browser.assert_called_with("http://127.0.0.1:8000/dashboard")


def test_foreign_port_blocks_start(tmp_path, monkeypatch):
    # 其他服务即使返回 HTTP 响应也不能被误当作在线的 SuperAgent。
    monkeypatch.chdir(tmp_path)
    conn = Mock()
    conn.return_value.getresponse.return_value.status = 404
    monkeypatch.setattr(launcher, "HTTPConnection", conn)
    start = Mock()
    monkeypatch.setattr(launcher, "start", start)
    with pytest.raises(RuntimeError, match="8000"):
        launcher.main()
    start.assert_not_called()


@pytest.mark.parametrize("occupied", [False, True])
def test_windows_probe_timeout(monkeypatch, occupied):
    # Windows 连接空端口时可能先返回超时。只有确认端口可绑定才允许启动。
    conn = Mock()
    conn.return_value.request.side_effect = TimeoutError("timed out")
    monkeypatch.setattr(launcher, "HTTPConnection", conn)
    probe = Mock()
    monkeypatch.setattr(socket, "socket", lambda *args: nullcontext(probe))
    if occupied:
        probe.bind.side_effect = OSError("address in use")
        with pytest.raises(RuntimeError, match="8000"):
            launcher.online()
    else:
        assert launcher.online() is False
    probe.bind.assert_called_once_with(("127.0.0.1", 8000))
    conn.return_value.close.assert_called_once()
