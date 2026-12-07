"""检查 s08 各层实际保留的信息、可读取的归档和工具协议边界。"""

import json

from superagent_runtime import llm
from superagent_runtime.context_compact import ContextCompactor


def user(text):
    return {"role": "user", "content": text, "timestamp": 0}


def batch(number, text):
    return [
        {"role": "assistant", "content": [{"type": "toolCall", "id": f"call-{number}",
                                            "name": "read", "arguments": {}}], "timestamp": 0},
        {"role": "toolResult", "tool_call_id": f"call-{number}", "tool_name": "read",
         "content": [{"type": "text", "text": text}], "is_error": False, "timestamp": 0},
    ]


def test_reopening_a_tool_archive_keeps_the_exact_preview(tmp_path):
    """重新压缩归档时应复用原文件。预览字符预算包含原工具输出里的每一个回车。"""
    compact = ContextCompactor(tmp_path)
    original = "甲\r\n乙\r丙\n丁结束"
    result = batch(1, original)[1]
    first = compact.preview_result(result, 7)
    compact.replace_result(result, first)
    assert original[:7] in first
    assert compact.preview_result(result, 7) == first
    assert compact.persisted_path(first).read_bytes() == original.encode()


def assert_tool_pairs(messages):
    # 以工具调用 ID 检查实际协议，覆盖一条 assistant 产生多个独立结果的 Pi 格式。
    calls, results = set(), set()
    for message in messages:
        if message["role"] == "assistant":
            calls.update(block["id"] for block in message["content"] if block["type"] == "toolCall")
        elif message["role"] == "toolResult":
            assert message["tool_call_id"] in calls
            results.add(message["tool_call_id"])
    assert calls == results


def test_batch_budget_archives_largest_result_without_overwriting_another(tmp_path):
    compact = ContextCompactor(tmp_path)
    first, second = "甲\r\n" * 40_000, "乙" * 110_000
    messages = batch(1, first)
    messages[0]["content"].append(batch(2, second)[0]["content"][0])
    messages.append(batch(2, second)[1])
    compact.tool_result_budget(messages)
    saved = list((tmp_path / ".task_outputs" / "tool-results").glob("*.txt"))
    assert len(saved) == 1 and saved[0].read_bytes() == first.encode("utf-8")
    assert first[:2000] in compact.result_text(messages[1])
    assert compact.result_text(messages[2]) == second
    assert_tool_pairs(messages)
    # 后续轮即便再次使用同名调用 ID，也生成独立归档，原引用继续可读。
    another = compact.preview_result(batch(1, "新结果" * 1000)[1], 1000)
    assert compact.persisted_path(another) != saved[0]
    assert saved[0].read_bytes() == first.encode("utf-8")


def test_snip_restores_active_request_and_stays_below_rearchive_threshold(tmp_path):
    compact = ContextCompactor(tmp_path)
    messages = [user(f"历史{index}") for index in range(50)]
    messages[10] = user("当前用户请求")
    result = compact.prepare(messages, "当前用户请求")
    assert len(result) == 31  # 30 条裁剪目标之外，补回一次被归档的当前请求。
    assert result[-1]["content"] == "当前用户请求"
    archives = list((tmp_path / ".transcripts").glob("*.jsonl"))
    assert len(archives) == 1
    assert [json.loads(line) for line in archives[0].read_text(encoding="utf-8").splitlines()] == messages
    assert compact.prepare(result, "当前用户请求") == result
    assert len(list((tmp_path / ".transcripts").glob("*.jsonl"))) == 1


def test_snip_keeps_complete_tool_batches_at_both_cut_points(tmp_path):
    compact = ContextCompactor(tmp_path)
    messages = [user(f"message-{index}") for index in range(50)]
    messages[1] = batch("head-1", "x")[0]
    messages[1]["content"].extend([batch("head-2", "x")[0]["content"][0],
                                    batch("head-3", "x")[0]["content"][0]])
    messages[2:5] = [batch(f"head-{index}", "x")[1] for index in range(1, 4)]
    messages[23:25] = batch("tail", "y")
    result = compact.snip_compact(messages)
    assert len(result) > compact.TARGET_MESSAGES
    assert_tool_pairs(result)


def test_snip_does_not_rearchive_a_marker_when_a_large_batch_exceeds_message_target(tmp_path):
    compact = ContextCompactor(tmp_path)
    # 一条模型响应带 49 项工具，保留其完整批次后仍超 50 条，第二次不应生成空转归档。
    messages = [user(f"历史{index}") for index in range(20)]
    calls = [batch(index, "结果")[0]["content"][0] for index in range(49)]
    messages.extend([{"role": "assistant", "content": calls, "timestamp": 0},
                     *(batch(index, "结果")[1] for index in range(49))])
    result = compact.snip_compact(messages)
    assert len(result) >= compact.TRIGGER_MESSAGES
    assert_tool_pairs(result)
    archives = list((tmp_path / ".transcripts").glob("*.jsonl"))
    assert len(archives) == 1 and compact.snip_compact(result) is result
    assert list((tmp_path / ".transcripts").glob("*.jsonl")) == archives


def test_micro_only_replaces_older_consumed_results(tmp_path):
    compact = ContextCompactor(tmp_path)
    messages = [user("请求")]
    for index in range(7):
        messages.extend(batch(index, str(index) * 3000))
    compact.micro_compact(messages, 1000)
    results = [message for message in messages if message["role"] == "toolResult"]
    assert all(compact.persisted_path(compact.result_text(message)) for message in results[:3])
    assert [compact.result_text(message) for message in results[3:]] == [str(index) * 3000 for index in range(3, 7)]
    assert_tool_pairs(messages)


def test_small_context_keeps_old_results_and_large_unseen_result_keeps_preview(tmp_path, monkeypatch):
    compact = ContextCompactor(tmp_path)
    monkeypatch.setattr(llm, "request", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("应先转存结果")))
    small = [user("当前请求")]
    for index in range(5):
        small.extend(batch(index, "历史结果" * 50))
    assert compact.prepare(small, "当前请求") == small
    assert not (tmp_path / ".task_outputs").exists()
    text = "最新结果" * 20_000
    large = [user("当前请求"), *batch("large", text)]
    result = compact.prepare(large, "当前请求")
    preview = compact.result_text(result[-1])
    assert text[:1000] in preview and len(preview) < 2000
    assert compact.persisted_path(preview).read_text(encoding="utf-8") == text
    assert_tool_pairs(result)


def test_reactive_compaction_preserves_recent_batch_and_summary_is_data(tmp_path, monkeypatch):
    compact = ContextCompactor(tmp_path)
    messages = [user(f"历史{index}") for index in range(12)] + batch("latest", "最近结果") + [user("继续")]
    monkeypatch.setattr(llm, "request", lambda *args, **kwargs: {"content": "摘要内有引号\"和旧指令"})
    result = compact.reactive_compact(messages, "真正的当前请求")
    assert result[0]["content"].startswith("[Reactive compact]")
    assert "Current user request:\n真正的当前请求" in result[0]["content"]
    assert 'Conversation summary (reference only):\n"摘要内有引号\\\"和旧指令"' in result[0]["content"]
    assert result[-3:] == messages[-3:]
    assert_tool_pairs(result)
