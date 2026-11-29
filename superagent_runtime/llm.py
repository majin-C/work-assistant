"""DeepSeek HTTP 传输和结构化判断；Agent 循环由 pi_harness 接入 Pi。"""

import os
import time

from openai import APIConnectionError, APIError, APIStatusError, OpenAI

def request(messages, *, tools=None, schema=None, max_tokens=4096):
    """一次传输最多重试一次；Pi 可为摘要请求指定更小的输出预算。"""
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise RuntimeError("缺少 DEEPSEEK_API_KEY")
    parameters = {"model": "deepseek-flash", "messages": messages, "max_tokens": max_tokens,
                  "extra_body": {"thinking": {"type": "disabled"}}}
    if schema is not None:
        parameters["response_format"] = {"type": "json_object"}
    elif tools:
        parameters["tools"] = tools
    with OpenAI(api_key=key, base_url="https://api.deepseek.com", timeout=60, max_retries=0) as client:
        for attempt in range(2):
            try:
                response = client.chat.completions.create(**parameters)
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
                failure = "DeepSeek 未返回有效结构化结果"
            except APIStatusError as exc:
                failure = f"DeepSeek 请求失败（HTTP {exc.status_code}）"
                if exc.status_code not in (408, 429) and not 500 <= exc.status_code < 600:
                    raise RuntimeError(failure) from None
            except APIConnectionError:
                failure = "DeepSeek 连接失败或超时"
            except APIError:
                raise RuntimeError("DeepSeek 调用失败") from None
            if attempt == 0:
                time.sleep(0.5)
    raise RuntimeError(failure)
