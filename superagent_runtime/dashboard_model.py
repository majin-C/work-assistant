"""在本机看板中读取和保存主模型的 .env 配置。"""

from io import StringIO
from urllib.parse import urlsplit

from dotenv import dotenv_values
from dotenv.parser import parse_stream
from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .llm import API_KEY, BASE_URL_KEY, MODEL_KEY, model_destination
from .memory import atomic_write, read_text


class ModelUpdate(BaseModel):
    """请求只允许修改这三个主模型字段。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    model: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:/@+-]+$")
    base_url: str = Field(min_length=1, max_length=2048)
    api_key: SecretStr | None = Field(default=None, max_length=4096)


def _origin(url):
    """只接受 OpenAI 兼容接口的基础地址，避免把网址中的凭据回显到页面。"""
    try:
        parts = urlsplit(url)
        if (parts.scheme in {"http", "https"} and parts.hostname and parts.username is None
                and not any(mark in url for mark in ("?", "#", "\\", "${"))
                and not any(char.isspace() or ord(char) < 32 for char in url)):
            return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        pass
    return None


def model_settings(path):
    """读取 .env 中保存的名称与地址，API Key 只返回是否已填写。"""
    values = dotenv_values(path, interpolate=False)
    model, base_url = model_destination(values)
    return {"model": model, "base_url": base_url if _origin(base_url) else "",
            "has_api_key": bool((values.get(API_KEY) or "").strip())}


def save_model_settings(path, update):
    """锁定并一次替换 .env，保留与主模型无关的配置及其原始格式。"""
    origin = _origin(update.base_url)
    if not origin:
        raise ValueError("请输入有效的 HTTP 或 HTTPS API 地址，地址中请勿携带凭据或查询参数。")
    key = update.api_key.get_secret_value().strip() if update.api_key else ""
    if key and ("${" in key or any(not 33 <= ord(char) <= 126 for char in key)):
        raise ValueError("API Key 只能包含可见的 ASCII 字符，且不能包含环境变量插值。")

    with FileLock(path.with_name(path.name + ".lock"), timeout=3):
        try:
            original = read_text(path)
        except FileNotFoundError:
            original = ""
        values = dotenv_values(stream=StringIO(original), interpolate=False)
        _, previous_url = model_destination(values)
        has_key = bool((values.get(API_KEY) or "").strip())
        if not key and not has_key:
            raise ValueError("请填写 API Key。")
        if not key and origin != _origin(previous_url):
            raise ValueError("更换 API 服务地址时，请重新填写要发送给该服务的 API Key。")

        changes = {MODEL_KEY: update.model, BASE_URL_KEY: update.base_url.rstrip("/")}
        if key:
            changes[API_KEY] = key
        newline = "\r\n" if "\r\n" in original else "\n"
        # 使用 dotenv 的解析器保留注释、空行和多行值，三个字段在一次替换中一起生效。
        content = "".join(entry.original.string for entry in parse_stream(StringIO(original))
                          if entry.key not in changes)
        if content and not content.endswith("\n"):
            content += newline
        for name, value in changes.items():
            escaped = value.replace("\\", "\\\\").replace("'", "\\'")
            content += f"{name}='{escaped}'{newline}"
        # 临时文件也使用被 Git 排除的 .env 前缀，异常中断时不会出现待提交的密钥文件。
        atomic_write(path, content, prefix=".env-")
        return {"model": changes[MODEL_KEY], "base_url": changes[BASE_URL_KEY], "has_api_key": True}
