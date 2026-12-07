"""验证归档搜索使用原文、当前工作区和固定输入预算。"""

from superagent_runtime.archive_recall import MAX_HITS, MAX_TEXT, search_archive
from superagent_runtime.context_compact import ContextCompactor


def test_search_finds_chinese_fact_and_deduplicates_snapshots(tmp_path):
    compact = ContextCompactor(tmp_path)
    fact = compact.user_message("已经确认交接工单编号为 PASS-7424。")
    summary = compact.user_message("[Compacted]\n\nCurrent user request:\n交接工单")
    visible = compact.user_message("星桥项目正在处理交接工单号。")
    compact.write_transcript([visible, fact])
    latest = compact.write_transcript([summary, fact, visible])

    assert search_archive(compact, ["交接工单号是多少"], [visible]) == [
        {"archive": latest, "line": 2, "role": "user", "text": fact["content"]},
    ]


def test_search_bounds_tool_excerpt_around_match_and_uses_local_archives(tmp_path):
    local, other = tmp_path / "session-a", tmp_path / "session-b"
    compact = ContextCompactor(local)
    other_compact = ContextCompactor(other)
    compact.write_file(compact.outputs, "txt", "初始化\n" + "z " * 2000 + " dock-export.zip 通过校验")
    other_compact.write_transcript([compact.user_message("dock-export.zip 的外部工作区秘密")])
    (local / "普通文件.txt").write_text("dock-export.zip 的普通文件", encoding="utf-8")
    for number in range(7):
        compact.write_transcript([compact.user_message(f"dock-export.zip 的说明 {number} " + "x" * 800)])

    evidence = search_archive(compact, ["核对 dock-export.zip"], [])
    assert len(evidence) <= MAX_HITS and sum(len(hit["text"]) for hit in evidence) <= MAX_TEXT
    assert all("dock-export.zip" in hit["text"] and "秘密" not in hit["text"] and "普通文件" not in hit["text"]
               for hit in evidence)

    # 搜索词靠近长行末尾时，预览应围绕命中位置生成，而非从首字符截断。
    for archive in compact.transcripts.glob("*.jsonl"):
        archive.unlink()
    [output] = search_archive(compact, ["核对 dock-export.zip"], [])
    assert output["role"] == "toolResult" and output["line"] == 2
    assert output["text"].endswith("dock-export.zip 通过校验")


def test_search_skips_unreadable_and_unrelated_records(tmp_path):
    compact = ContextCompactor(tmp_path)
    compact.write_file(compact.transcripts, "jsonl", "这不是有效 JSON 交接工单\n")
    compact.write_transcript([compact.user_message("构建日志中只有运行时间")])
    assert search_archive(compact, ["交接工单"], []) == []
    assert search_archive(compact, [], []) == []
