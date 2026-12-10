"""本机看板通过专用 GitHub CLI 发起设备授权。"""

import re
import subprocess
import threading

from filelock import FileLock, Timeout

from .github_access import GithubAccess, GithubCommandError


DEVICE_CODE = re.compile(r"First copy your one-time code:\s*([A-Z0-9]{4}-[A-Z0-9]{4})\s*$")
DEVICE_URL = "https://github.com/login/device"


class DashboardGithubLogin:
    """所有看板标签页共享一个登录进程，完成后从专用配置重新检查身份。"""

    def __init__(self, db_path):
        self.db_path = db_path
        self.lock = threading.Lock()
        self.process = None
        self.progress = None

    def status(self):
        with self.lock:
            if self.progress is not None:
                return dict(self.progress)

        try:
            access = GithubAccess(self.db_path, command_timeout=5)
            expected = access.expected_login()
        except GithubCommandError as error:
            return {"state": "unavailable", "message": str(error)}
        if not expected:
            return {"state": "signed_out"}
        try:
            login = access.account()["login"]
        except GithubCommandError:
            return {"state": "signed_out", "expected_login": expected}
        if login.casefold() != expected.casefold():
            return {"state": "mismatch", "login": login, "expected_login": expected}
        return {"state": "signed_in", "login": login}

    def start(self):
        with self.lock:
            if self.process is not None:
                return dict(self.progress)
            try:
                access = GithubAccess(self.db_path, command_timeout=5)
                access.directory.mkdir(parents=True, exist_ok=True)
                # 多个看板进程共用专用配置时，只有一个可以授权并写入已核实账号。
                profile_lock = FileLock(access.directory / "superagent-login.lock", timeout=0, thread_local=False)
                profile_lock.acquire()
            except GithubCommandError as error:
                return {"state": "unavailable", "message": str(error)}
            except Timeout:
                return {"state": "failed", "message": "已有一个 GitHub 授权正在进行。"}
            except OSError:
                return {"state": "unavailable", "message": "无法写入专用 GitHub 登录目录。"}

            # 新版 gh 默认复制设备码后会换一条提示。显式禁用复制，让 CLI
            # 输出看板读取的设备码提示，用户仍在 GitHub 官网确认授权。
            process = None
            try:
                expected = access.expected_login(for_authorization=True)
                process = subprocess.Popen(
                    [
                        access.gh, "auth", "login", "--hostname", "github.com",
                        "--git-protocol", "https", "--web", "--clipboard=false",
                    ],
                    env=access.environment | {"NO_COLOR": "1", "CLICOLOR_FORCE": "0"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                return {"state": "failed", "message": "无法启动 GitHub CLI，请检查安装后重试。"}
            except GithubCommandError as error:
                return {"state": "unavailable", "message": str(error)}
            finally:
                if process is None:
                    profile_lock.release()
            self.process = process
            self.progress = {"state": "authorizing", "expected_login": expected}
            threading.Thread(target=self._watch, args=(process, access, profile_lock), daemon=True).start()
            return dict(self.progress)

    def logout(self):
        """移除工作区的授权绑定，保留系统凭据库中可能被其他 gh 会话使用的账号。"""
        with self.lock:
            if self.process is not None:
                raise GithubCommandError("GitHub 授权正在进行，请稍后重试。")
            access = GithubAccess(self.db_path, command_timeout=5)
            if not access.directory.exists():
                return
            try:
                # 与设备登录使用同一把锁，避免退出和写入新绑定交错。
                with FileLock(access.directory / "superagent-login.lock", timeout=0):
                    access.login_file.unlink(missing_ok=True)
                    self.progress = None
            except Timeout:
                raise GithubCommandError("另一个进程正在授权 GitHub，请稍后重试。") from None
            except OSError:
                raise GithubCommandError("无法清除本工作区的 GitHub 登录绑定。") from None

    def _watch(self, process, access, profile_lock):
        # 限制未完成授权占用进程的时长，计时器只结束它所跟踪的这一次授权。
        timeout = threading.Timer(15 * 60, self.close, args=(process,))
        timeout.daemon = True
        timeout.start()
        result = {"state": "failed", "message": "GitHub 授权未完成，请检查网络或重新登录。"}
        try:
            with process.stdout:
                for line in process.stdout:
                    match = DEVICE_CODE.search(line)
                    if match:
                        # 只公布符合格式的一次性用户码。CLI 的其余输出可能带有敏感信息。
                        with self.lock:
                            self.progress.update(code=match.group(1), verification_url=DEVICE_URL)
            if process.wait() == 0:
                login, expected = access.confirm_login()
                # 对绑定过的工作区，账号不符时显示预期账号以便重新授权。
                result = None if expected is None else {
                    "state": "mismatch", "login": login, "expected_login": expected,
                }
        except GithubCommandError as error:
            result = {"state": "failed", "message": str(error)}
        except OSError:
            self.close(process)
            process.wait()
        finally:
            timeout.cancel()
            with self.lock:
                self.process = None
                self.progress = result
                profile_lock.release()

    def close(self, process=None):
        with self.lock:
            if (self.process is not None and (process is None or process is self.process)
                    and self.process.poll() is None):
                self.process.kill()
