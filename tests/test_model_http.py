"""在 HTTP 传输层注入模型服务故障，保留真实 SDK 的编码、解析和异常处理。"""

import json
from functools import partial

import httpx
import pytest
from openai import OpenAI

from superagent_runtime import llm
from superagent_runtime.agent_tools import ScopeJudgment


@pytest.mark.parametrize(("responses", "error"), [
    pytest.param(["timeout", 200], None, id="timeout-then-success"),
    pytest.param([429, 200], None, id="rate-limit-then-success"),
    pytest.param([503, 503], "HTTP 503", id="temporary-errors-exhaust-budget"),
    pytest.param(["invalid", 429], "HTTP 429", id="bad-json-and-http-share-one-retry"),
    pytest.param([401], "HTTP 401", id="authentication-fails-immediately"),
])
def test_provider_retry_budget(monkeypatch, responses, error):
    requests = []
    context = {"message": "测试请求"}

    def respond(request):
        # 按尝试次数返回预设响应，全部请求都停在进程内。记录实际发出的 URL 和 JSON。
        requests.append((str(request.url), json.loads(request.content)))
        outcome = responses[len(requests) - 1]
        if outcome == "timeout":
            raise httpx.ReadTimeout("模拟超时", request=request)
        if outcome in (200, "invalid"):
            content = "{" if outcome == "invalid" else '{"belongs":true,"reason":"同一任务"}'
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": content}}],
            })
        return httpx.Response(outcome, json={"error": {"message": "private-provider-detail"}})

    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-key")
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(llm, "OpenAI", partial(OpenAI, http_client=httpx.Client(transport=transport)))
    messages = [{"role": "user", "content": json.dumps(context)}]
    if error is None:
        assert llm.request(messages, schema=ScopeJudgment) == {
            "belongs": True, "reason": "同一任务",
        }
    else:
        with pytest.raises(RuntimeError, match=error) as raised:
            llm.request(messages, schema=ScopeJudgment)
        assert "private-provider-detail" not in str(raised.value)
    assert len(requests) == len(responses)
    assert all(item == requests[0] for item in requests)
    url, body = requests[0]
    assert url == "https://api.deepseek.com/chat/completions"
    assert body["model"] == "deepseek-flash" and body["response_format"] == {"type": "json_object"}
    assert json.loads(body["messages"][-1]["content"]) == context


def test_provider_native_tool_calls_keep_id_and_arguments(monkeypatch):
    """保留真实 SDK 编解码，核对持久化循环所依赖的原生工具调用字段。"""
    calls = [{"id": "call-route", "type": "function", "function": {
        "name": "orchestrator_eval", "arguments": '{"trigger_id":"trigger-1"}',
    }}]
    schema = [{"type": "function", "function": {"name": "orchestrator_eval", "parameters": {"type": "object"}}}]

    def respond(request):
        payload = json.loads(request.content)
        assert payload["tools"] == schema and "response_format" not in payload
        # 模型配置必须进入实际 SDK 请求；第三方地址只收到标准工具调用字段。
        assert str(request.url) == "https://provider.example/v1/chat/completions"
        assert payload["model"] == "vendor/custom-model" and "thinking" not in payload
        assert request.headers["Authorization"] == "Bearer unit-test-key"
        return httpx.Response(200, json={
            "id": "native", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": calls,
            }}],
        })

    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-key")
    monkeypatch.setenv("DEEPSEEK_MODEL", "vendor/custom-model")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://provider.example/v1")
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(llm, "OpenAI", partial(OpenAI, http_client=httpx.Client(transport=transport)))
    assert llm.request([{"role": "user", "content": "处理消息"}], tools=schema) == {
        "role": "assistant", "content": "", "tool_calls": calls,
    }


def test_context_length_rejection_keeps_type_without_exposing_provider_body(monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(400, json={"error": {
            "code": "context_length_exceeded", "message": "maximum context length; private text",
        }})

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(llm, "OpenAI", partial(OpenAI, http_client=httpx.Client(transport=httpx.MockTransport(respond))))
    with pytest.raises(llm.ContextTooLong) as raised:
        llm.request([{"role": "user", "content": "请求"}])
    assert "private text" not in str(raised.value) and len(calls) == 1


@pytest.mark.parametrize(("stop", "arguments", "error", "hint"), [
    ("length", "{}", "模型输出被截断", "分段"),
    ("tool_calls", '{"command":"private', "工具调用参数无效", "JSON 对象"),
    ("tool_calls", "[]", "工具调用参数无效", "JSON 对象"),
    ("tool_calls", '{"timeout":NaN}', "工具调用参数无效", "JSON 对象"),
    ("stop", None, "模型返回为空", "完整"),
])
def test_provider_corrects_entire_reply_without_replaying_malformed_output(monkeypatch, stop, arguments, error, hint):
    """截断、非法 JSON 与空回复共用同一个重试预算，拒绝混合批次中看似完整的第一条命令。"""
    requests, attempts = [], []

    def respond(request):
        requests.append(json.loads(request.content))
        first = len(requests) == 1
        calls = [{"type": "function", "id": f"call-{index}",
                  "function": {"name": "bash", "arguments": value}}
                 for index, value in enumerate(['{"command":"private"}', arguments])] if first and arguments else []
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": stop if first else "stop",
                         "message": {"role": "assistant", "content": "" if first else "已修正", "tool_calls": calls}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
        })

    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-key")
    monkeypatch.setattr(llm, "OpenAI", partial(OpenAI, http_client=httpx.Client(transport=httpx.MockTransport(respond))))
    messages = [{"role": "user", "content": "写一个棋盘"}]
    result = llm.request(messages, tools=[{"type": "function", "function": {"name": "bash"}}],
                         max_tokens=16384, on_attempt=attempts.append)
    assert result == {"role": "assistant", "content": "已修正"}
    assert len(requests) == len(attempts) == 2 and requests[0]["messages"] == messages
    assert requests[1]["messages"][:-1] == messages and hint in requests[1]["messages"][-1]["content"]
    assert "private" not in str((requests, attempts))
    assert attempts[0] == {"retry": 0, "max_tokens": 16384, "prompt_tokens": 10, "completion_tokens": 8,
                           "finish_reason": stop, "error": error}
    assert attempts[1]["error"] is None and attempts[1]["retry"] == 1


@pytest.mark.parametrize("invalid", ["dsml", "native", "twice"])
def test_text_summary_does_not_forward_tool_commands(monkeypatch, invalid):
    """纯文本请求未提供工具时，仍要拦截模型在 stop 正文中生成的工具协议。"""
    requests, attempts = [], []

    def respond(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert "tools" not in payload and "private-command" not in str(payload)
        message = {"role": "assistant", "content": "已生成文件。"}
        if len(requests) == 1 or invalid == "twice":
            if invalid == "native":
                message["tool_calls"] = [{"type": "function", "id": "call", "function": {
                    "name": "bash", "arguments": '{"command":"private-command"}'}}]
            else:
                # 即使标签前已有合法文字也不能截取前缀作为成功答复。
                message["content"] += "\n<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name='bash'>private-command"
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        })

    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-key")
    monkeypatch.setattr(llm, "OpenAI", partial(OpenAI, http_client=httpx.Client(transport=httpx.MockTransport(respond))))
    messages = [{"role": "user", "content": "只汇总已有工作"}]
    if invalid == "twice":
        with pytest.raises(RuntimeError, match="正文混入工具协议"):
            llm.request(messages, on_attempt=attempts.append)
    else:
        assert llm.request(messages, on_attempt=attempts.append)["content"] == "已生成文件。"
    assert len(attempts) == len(requests) == 2 and attempts[0]["error"]
    assert "禁止调用工具" in requests[-1]["messages"][-1]["content"]
    assert "private-command" not in str(attempts)


def test_worker_output_budget_depends_on_known_provider():
    """同名的第三方模型不能被假定支持官方模型的长输出。"""
    assert llm.worker_output_limit("deepseek-flash", "https://api.deepseek.com") == 16384
    assert llm.worker_output_limit("deepseek-flash", "https://other.example") == 4096
    assert llm.worker_output_limit("other", "https://api.deepseek.com") == 4096
