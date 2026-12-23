"""Worker 系统提示词文件（项目根目录 AGENTS.md）的校验、读取与原子保存。"""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .memory import atomic_write, read_text


# 提示词文件固定放在安装根目录。运行时读取该绝对路径，不依赖服务从哪个目录启动。
WORKER_PROMPT_PATH = Path(__file__).resolve().parent.parent / "AGENTS.md"

# 上限远高于现有规则正文，给团队补充领域约束留出空间，同时阻止异常请求写入超长文件。
MAX_WORKER_PROMPT_LENGTH = 100_000


class SystemPromptUpdate(BaseModel):
    """看板保存请求只接受一份非空提示词，并去除保存时误带的首尾空白。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=MAX_WORKER_PROMPT_LENGTH)


def _visible_text(raw):
    """文件末尾统一保留一个换行便于外部工具编辑，返回给模型和界面时不带它。"""

    return raw.rstrip("\r\n")


def worker_prompt(path=None):
    """从 AGENTS.md 读取 Worker 的系统约束；空文件视为配置损坏而不静默沿用旧内容。"""

    path = WORKER_PROMPT_PATH if path is None else Path(path)
    text = _visible_text(read_text(path))
    if not text.strip():
        raise ValueError("AGENTS.md 中的 Worker 系统提示词不能为空")
    return text


def worker_prompt_record(path=None):
    """返回编辑页使用的正文和文件修改时间，不把文件内容复制到运行数据库。"""

    path = WORKER_PROMPT_PATH if path is None else Path(path)
    content = worker_prompt(path)
    updated_at = path.stat().st_mtime_ns // 1_000_000
    return {"content": content, "updated_at": updated_at}


def save_worker_prompt(content, path=None):
    """原子替换 AGENTS.md；读者只会看到完整旧版或完整新版，不会读到半份提示词。"""

    path = WORKER_PROMPT_PATH if path is None else Path(path)
    # 换行是文件排版的一部分，不属于模型约束；保存后始终使用当前仓库通用的 LF。
    atomic_write(path, content + "\n", prefix=".AGENTS-")
    return worker_prompt_record(path)
