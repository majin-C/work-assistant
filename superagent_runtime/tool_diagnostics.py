"""把工具错误转成可展示的原因，禁止把任意命令输出、路径或参数带入看板。"""

import re


# 只允许完整匹配的固定业务提示。带路径、凭证、用户输入的动态消息只能映射到固定类别。
_KNOWN_ERRORS = {
    "当前角色没有该工具", "当前角色不能访问该任务", "当前角色不能访问该消息",
    "当前角色不能读取其他聊天", "未知任务资源", "全局任务列表仅供 Router 使用",
    "路径必须位于当前沙箱工作区", "只能读取工作区里的普通文件", "文件超过工具大小上限",
    "workdir 必须是当前工作区内的目录", "文本文件上限为 2 MiB", "图片文件上限为 16 MiB",
    "column 超过起始行的长度", "只能读取当前 Session 的对话或工具归档", "无效的归档文件路径",
    "未知技能，可用技能为 workspace", "该 Job 不属于当前 Session", "用户停止任务", "已取消",
    "工作区没有可提交的变更。", "验收超时。", "验收命令未通过。", "专用用户未登录。",
    "请先在本机看板登录 GitHub。", "专用 GitHub 用户没有目标仓库的写权限。",
    "远端任务分支已有不同提交，需人工核对。", "发现已存在或内容不同的任务 PR，需人工核对。",
    "原飞书会话的仓库授权已变化，或任务已停止。", "GitHub 登录身份与配置的专用账号不一致。",
    "暂存记忆失败（工具证据须依次证明失败、修复和同条件下的重测成功）",
}

# 异常自带的详情可能复述代码、文件名或参数值。只展示可识别的异常类型、含义和行号。
_EXCEPTIONS = {
    "FileNotFoundError": "找不到文件或目录", "PermissionError": "权限不足",
    "ModuleNotFoundError": "未找到所需的 Python 模块", "ImportError": "导入模块失败",
    "TypeError": "参数类型或调用方式不正确", "ValueError": "程序拒绝了传入的值",
    "SyntaxError": "代码存在语法错误", "IndentationError": "代码缩进错误",
    "AttributeError": "对象缺少所需属性", "NameError": "名称未定义",
    "KeyError": "缺少指定的键", "IndexError": "索引越界", "AssertionError": "断言未通过",
    "TimeoutError": "操作超时", "ConnectionError": "连接失败", "ValidationError": "参数校验失败",
    "RuntimeError": "运行时异常", "OSError": "系统操作失败", "MemoryError": "可用内存不足",
}


def tool_error(error):
    """用于即时工具和持久作业。异常文本本身永不作为未知错误的展示内容。"""
    if not isinstance(error, str) or not error.strip():
        return None
    # 外部异常可能携带大块输入。分类只分析有限长度，防止诊断占用过多处理时间。
    text = error[:4096].strip()
    if not text:
        return None
    # 同一条错误可能由外层 Worker 或 GitHub 阶段附上名称，移除后仍需通过下方检查。
    detail = re.sub(r"^(?:(?:源码准备|验收|GitHub 发布)：|(?:RuntimeError|ValueError): )", "", text)
    if detail in _KNOWN_ERRORS:
        return detail
    if detail.startswith("可读取 tickets、"):
        return "请求的资源格式无效，请使用任务、消息或话题资源路径"
    if detail.startswith("暂存记忆失败"):
        return "暂存记忆失败，未能确认记忆内容或证据"
    # 沙箱名与环境详情仅保留在内部作业记录，看板显示可供操作者核对的固定提示。
    if detail.startswith("本地沙箱文件读取失败"):
        return "本地沙箱文件读取失败"
    if detail.startswith("本地沙箱 "):
        return "Docker Sandboxes 不可用，请检查 sbx 登录、网络策略和工作区"
    if re.match(r"\d+ validation errors? for ", detail):
        return "工具参数校验失败"
    last = text.splitlines()[-1].strip()
    kind = last.partition(":")[0]
    if kind in _EXCEPTIONS:
        message = _EXCEPTIONS[kind]
        if kind == "TypeError" and "required positional argument" in last:
            message = "函数调用缺少必需的位置参数"
        lines = re.findall(r'^[ \t]*File "[^"\n]+", line ([0-9]{1,7})\b', text, re.MULTILINE)
        location = f"（第 {lines[-1]} 行）" if lines else ""
        return f"{kind} · {message}{location}"
    for marker, description in (("No such file or directory", "找不到文件或目录"),
                                ("Permission denied", "权限不足"), ("command not found", "找不到命令"),
                                ("No space left on device", "磁盘空间不足")):
        if marker in last:
            return description
    return None


def job_outcome(job):
    """队列结算和命令成功是两个维度。只从该作业自己的最终结果提取可公开的诊断。"""
    state, code = job["state"], job["exit_code"]
    if state in ("running", "ready"):
        return state, None
    if state == "review" or job["review"]:
        return "review", tool_error(job["error"]) or "执行结果未知，需人工核对"
    if job["cancelled"]:
        return "stopped", "已请求取消，作业已停止"
    if state != "failed" and not (job["error"] or code or job["timed_out"]):
        return state, None
    # 超时优先于进程被终止产生的负退出码。非零退出码即使没有标准错误也有诊断价值。
    if job["timed_out"]:
        reason = "命令执行超时"
    else:
        reason = tool_error(job["stderr"]) or tool_error(job["error"])
    if type(code) is int and code:
        suffix = f"退出码 {code}"
        reason = f"{reason} · {suffix}" if reason else f"命令未成功 · {suffix}"
    return "failed", reason or ("已记录错误，详情未公开" if job["error"] else "未记录具体错误原因")
