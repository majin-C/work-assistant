"""主模型的 HTTP 传输和结构化判断；Agent 循环由 pi_harness 接入 Pi。"""

import os
import time
from urllib.parse import urlsplit

from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, OpenAI


MODEL_KEY = "DEEPSEEK_MODEL"
BASE_URL_KEY = "DEEPSEEK_BASE_URL"
API_KEY = "DEEPSEEK_API_KEY"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"


def model_destination(values):
    """运行时环境和看板读取的 .env 共用主模型默认值。"""
    return ((values.get(MODEL_KEY) or "").strip() or DEFAULT_MODEL,
            (values.get(BASE_URL_KEY) or "").strip() or DEFAULT_BASE_URL)


class ContextTooLong(RuntimeError):
    """模型明确拒绝了上下文长度，Agent 可在持久化补救后重试一次。"""


def request(messages, *, tools=None, schema=None, max_tokens=4096, timeout=None, on_usage=None):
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
    with OpenAI(api_key=key, base_url=base_url,
                timeout=60 if timeout is None else timeout, max_retries=0) as client:
        for attempt in range(attempts):
            try:
                response = client.chat.completions.create(**parameters)
                if on_usage is not None:
                    on_usage(getattr(response, "usage", None))
                if not response.choices or response.choices[0].finish_reason not in ("stop", "tool_calls"):
                    raise ValueError("模型未完成回复")
                message = response.choices[0].message
                if schema is not None:
                    return schema.model_validate_json(message.content or "").model_dump()
                calls = [{"id": item.id, "type": "function", "function": {
                    "name": item.function.name, "arguments": item.function.arguments,
                }} for item in (message.tool_calls or [])]
                if not calls and not (message.content or "").strip():
                    raise ValueError("模型返回为空")
                value = {"role": "assistant", "content": message.content or ""}
                if calls:
                    value["tool_calls"] = calls
                return value
            except ValueError:
                failure = "主模型未返回有效结构化结果"
            except APIStatusError as exc:
                # 只把已知的上下文长度拒绝分类，服务端原始响应仍不会写入公开错误。
                if exc.status_code in (400, 413) and any(marker in str(exc.body).lower() for marker in (
                    "prompt_too_long", "prompt is too long", "too many tokens",
                    "context_length_exceeded", "maximum context length",
                )):
                    raise ContextTooLong("主模型拒绝了过长的请求上下文") from None
                failure = f"主模型请求失败（HTTP {exc.status_code}）"
                if exc.status_code not in (408, 429) and not 500 <= exc.status_code < 600:
                    raise RuntimeError(failure) from None
            except APITimeoutError:
                if timeout is not None:
                    raise TimeoutError from None
                failure = "主模型连接失败或超时"
            except APIConnectionError:
                failure = "主模型连接失败或超时"
            except APIError:
                raise RuntimeError("主模型调用失败") from None
            if attempt + 1 < attempts:
                time.sleep(0.5)
    raise RuntimeError(failure)
