"""主模型的 HTTP 传输和结构化判断；Agent 循环由 pi_harness 接入 Pi。"""

import json
import os
import re
import time
from urllib.parse import urlsplit

from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, OpenAI


MODEL_KEY = "DEEPSEEK_MODEL"
BASE_URL_KEY = "DEEPSEEK_BASE_URL"
API_KEY = "DEEPSEEK_API_KEY"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"
WORKER_OUTPUT_LIMIT = 16_384


def worker_output_limit(model, base_url):
    """只提高已核实支持长输出的官方模型上限，兼容端点的能力不能从模型名推断。"""
    if urlsplit(base_url).hostname == "api.deepseek.com" and model in ("deepseek-flash", "deepseek-v4-pro"):
        return WORKER_OUTPUT_LIMIT
    return 4096


def model_destination(values):
    """运行时环境和看板读取的 .env 共用主模型默认值。"""
    return ((values.get(MODEL_KEY) or "").strip() or DEFAULT_MODEL,
            (values.get(BASE_URL_KEY) or "").strip() or DEFAULT_BASE_URL)


class ContextTooLong(RuntimeError):
    """模型明确拒绝了上下文长度，Agent 可在持久化补救后重试一次。"""


class InvalidReply(ValueError):
    """仅携带本地生成的原因与纠正说明，避免把供应商回复或截断的代码写入事件。"""

    def __init__(self, reason, hint=None):
        super().__init__(reason)
        self.hint = hint


def _reply(response, schema, record, *, allow_tools):
    """在交给 Pi 执行前检查整批调用。部分成功的批次也不能边解析边执行。"""
    if not response.choices:
        raise InvalidReply("模型未返回候选回复")
    choice = response.choices[0]
    reason = choice.finish_reason
    # 兼容接口可能返回任意文本，看板只保存协议定义的停止原因。
    record["finish_reason"] = reason if reason in (
        "stop", "tool_calls", "length", "content_filter", "insufficient_system_resource",
    ) else "unknown"
    if reason == "length":
        raise InvalidReply("模型输出被截断", "上次输出被截断，整批工具均未执行。请分段完成任务，"
                           "本次只生成一个较小且完整的步骤，长代码分多次写入，后续步骤再继续。")
    if reason not in ("stop", "tool_calls"):
        raise InvalidReply("模型未正常结束回复")
    message = choice.message
    # 实测模型在工具被移除后可能仍以 stop 结束，并把 DSML 协议和命令塞进正文。
    # 这种内容既不能当作工具执行，也不能作为答复发到飞书。整条拒绝，绝不从正文提取命令。
    if re.search(r"</?[|｜]{1,2}DSML[|｜]{1,2}", message.content or "", re.IGNORECASE):
        raise InvalidReply("模型正文混入工具协议", "请只返回给用户的正常文字，不得包含内部协议、调用标签或待执行的命令。")
    if not allow_tools and (message.tool_calls or reason == "tool_calls"):
        raise InvalidReply("当前请求不允许工具调用", "工具已关闭，请直接用文字给出最终答复。")
    if schema is not None:
        # 结构化判断沿用原 JSON 请求，不能把自然语言的分段指令加进判断输入。
        try:
            return schema.model_validate_json(message.content or "").model_dump()
        except ValueError:
            raise InvalidReply("模型结果不符合结构化要求") from None

    calls = []
    seen = set()
    for item in message.tool_calls or []:
        try:
            # 只有完整 JSON 对象才能进入工具协议。字段约束仍由 Pi 的工具校验器反馈。
            # 排除重复 ID、非有限数值和无效 Unicode，防止写检查点时才发现无法序列化。
            function = item.function
            if (not isinstance(item.id, str) or not item.id.strip() or item.id in seen
                    or not isinstance(function.name, str) or not function.name.strip()
                    or not isinstance(function.arguments, str)):
                raise ValueError
            args = json.loads(function.arguments)
            if not isinstance(args, dict):
                raise ValueError
            json.dumps(args, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (ValueError, TypeError, AttributeError, RecursionError):
            raise InvalidReply("工具调用参数无效", "上次工具调用无效，整批均未执行。请重新生成完整调用，"
                               "每个调用使用唯一 ID，arguments 必须是符合工具定义的完整 JSON 对象。") from None
        seen.add(item.id)
        calls.append({"id": item.id, "type": "function", "function": {
            "name": function.name, "arguments": function.arguments,
        }})
    if not calls and (reason == "tool_calls" or not (message.content or "").strip()):
        raise InvalidReply("模型返回为空", "请返回完整的工具调用或明确的最终答复。")
    value = {"role": "assistant", "content": message.content or ""}
    if calls:
        value["tool_calls"] = calls
    return value


def request(messages, *, tools=None, schema=None, max_tokens=4096, timeout=None, on_usage=None, on_attempt=None):
    """普通执行最多重试一次。限时深查交由调用方计算剩余预算，单次传输不重试。"""
    key = os.environ.get(API_KEY, "").strip()
    if not key:
        raise RuntimeError(f"缺少 {API_KEY}")
    model, base_url = model_destination(os.environ)
    parameters = {"model": model, "messages": messages, "max_tokens": max_tokens}
    # thinking 是 DeepSeek 官方端点的扩展字段，兼容接口使用标准请求格式。
    if urlsplit(base_url).hostname == "api.deepseek.com":
        parameters["extra_body"] = {"thinking": {"type": "disabled"}}
    if schema is not None:
        parameters["response_format"] = {"type": "json_object"}
    elif tools:
        parameters["tools"] = tools
    attempts = 2 if timeout is None else 1
    # 普通生成、协议纠错与网络重试共享两次请求的预算。长代码生成需要更长的读取时间。
    read_timeout = 180 if max_tokens >= WORKER_OUTPUT_LIMIT else 60
    with OpenAI(api_key=key, base_url=base_url,
                timeout=read_timeout if timeout is None else timeout, max_retries=0) as client:
        for attempt in range(attempts):
            record = {"retry": attempt, "max_tokens": max_tokens, "finish_reason": None,
                      "prompt_tokens": None, "completion_tokens": None, "error": None}
            try:
                response = client.chat.completions.create(**parameters)
                usage = getattr(response, "usage", None)
                for field in ("prompt_tokens", "completion_tokens"):
                    count = getattr(usage, field, None)
                    if type(count) is int and count >= 0:
                        record[field] = count
                if on_usage is not None:
                    on_usage(usage)
                try:
                    return _reply(response, schema, record, allow_tools="tools" in parameters)
                except (AttributeError, TypeError):
                    # 部分兼容服务会返回缺少必要字段的对象，避免把对象原文转成公开错误。
                    raise InvalidReply("模型响应格式无效") from None
            except InvalidReply as exc:
                record["error"] = str(exc)
                if record["finish_reason"] == "content_filter":
                    raise RuntimeError("模型服务拒绝了本次输出") from None
                if exc.hint and schema is None:
                    # 纠正指令只在本次传输重试生效，不改写业务消息、Pi 历史或持久步骤输入。
                    hint = exc.hint if tools else "请用简短纯文本直接答复。禁止调用工具或输出内部调用标记。"
                    parameters["messages"] = [*messages, {"role": "user", "content": hint}]
            except ValueError:
                record["error"] = "模型响应格式无效"
            except APIStatusError as exc:
                # 只把已知的上下文长度拒绝分类，服务端原始响应仍不会写入公开错误。
                if exc.status_code in (400, 413) and any(marker in str(exc.body).lower() for marker in (
                    "prompt_too_long", "prompt is too long", "too many tokens",
                    "context_length_exceeded", "maximum context length",
                )):
                    record["error"] = "主模型拒绝了过长的请求上下文"
                    raise ContextTooLong(record["error"]) from None
                record["error"] = f"主模型请求失败（HTTP {exc.status_code}）"
                if exc.status_code not in (408, 429) and not 500 <= exc.status_code < 600:
                    raise RuntimeError(record["error"]) from None
            except APITimeoutError:
                record["error"] = "主模型请求超时"
                if timeout is not None:
                    raise TimeoutError from None
            except APIConnectionError:
                record["error"] = "主模型连接失败"
            except APIError:
                record["error"] = "主模型调用失败"
                raise RuntimeError(record["error"]) from None
            finally:
                # 失败和重试也有独立的记录。回调在模型调用结束后才写 SQLite，不跨网络持锁。
                if on_attempt is not None:
                    on_attempt(record)
            if attempt + 1 < attempts:
                time.sleep(0.5)
    raise RuntimeError(record["error"])
