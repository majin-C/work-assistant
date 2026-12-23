"""飞书富文本还原与文档提取。消息、链接和附件只作为数据，绝不执行其中的代码。"""

import json
import re
from io import BytesIO
from pathlib import PurePath
from zipfile import ZipFile

# 复用 Message.segments 的分段能力。限制单个消息的累计上下文，超限明确报告，不截断需求。
MAX_BYTES = 10 * 1024 * 1024
MAX_CHARS = 64_000
EXTENSIONS = {".doc", ".docx", ".pdf", ".md", ".markdown", ".txt"}
CLOUD = re.compile(r"https://(?:[a-z0-9-]+\.)*(?:feishu\.cn|larksuite\.com)/(docx|wiki)/([A-Za-z0-9]+)", re.I)


class DocumentError(ValueError):
    """只把人工编写的错误提示送到群里，避免暴露 SDK、凭证或文档内容。"""


def render(message, mentions):
    """飞书接收事件通常已选择语言。多语言消息按中文、英文、其他语言顺序取一份。"""
    body = json.loads(message["content"])
    kind = message["message_type"]
    if kind == "text":
        return body["text"]
    if kind == "file":
        return "附件：" + body["file_name"]
    if "content" not in body:
        body = body.get("zh_cn") or body.get("en_us") or next(iter(body.values()), {})
    lines = [body["title"]] if body.get("title") else []
    for paragraph in body["content"]:
        parts = []
        for element in paragraph:
            tag = element["tag"]
            text = element.get("text", "")
            if tag == "at":
                # 只有平台的 mentions 身份表能授权派活。显示名称、正文、文档里的 @ 均不授予权限。
                uid = element.get("user_id")
                text = next((m["key"] for m in mentions if uid and uid in
                             (m["key"], m["id"].get("open_id"), m["id"].get("user_id"))),
                            "@" + element.get("user_name", "用户"))
            elif tag == "a":
                href = element["href"]
                text = f"[{text}]({href})" if text and text != href else href
            elif tag in ("code_block", "code"):
                # 选择比源码中最长反引号串更长的围栏，保留缩进及嵌套 Markdown 示例。
                fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", text)), default=0))
                language = element.get("language") or ""
                prefix = "\n" if parts else ""
                text = prefix + fence + language + "\n" + text + ("" if text.endswith("\n") else "\n") + fence
            elif tag == "hr":
                text = "---"
            elif tag == "img":
                text = "[图片]"
            elif tag == "emotion":
                text = ":" + element.get("emoji_type", "") + ":"
            elif tag == "md":
                text = element.get("text", element.get("content", ""))
            if parts and parts[-1].endswith("```"):
                parts.append("\n")
            parts.append(text)
        lines.append("".join(parts))
    return "\n".join(lines)


def extract(name, data):
    """不按附件名写磁盘。仅处理正文、表格和 PDF 文本层，不运行宏、脚本或外部引用。"""
    from docx import Document
    from docx.table import Table
    from legacy_doc import extract_text
    from pypdf import PdfReader

    if len(data) > MAX_BYTES:
        raise DocumentError("附件超过 10 MiB，请拆分后重发。")
    ext = PurePath(name).suffix.lower()
    if ext == ".pdf":
        pdf = PdfReader(BytesIO(data))
        if pdf.is_encrypted:
            raise DocumentError("PDF 已加密，请提供未加密版本。")
        text = "\n\n".join(page.extract_text() for page in pdf.pages)
    elif ext == ".docx":
        # 在解压前检查展开体积，避免图片或异常压缩包占满网关内存。
        with ZipFile(BytesIO(data)) as archive:
            if sum(i.file_size for i in archive.infolist()) > 50 * 1024 * 1024:
                raise DocumentError("Word 文档解压后超过 50 MiB，请拆分。")
        blocks = []
        for block in Document(BytesIO(data)).iter_inner_content():
            if isinstance(block, Table):
                blocks.extend("\t".join(cell.text for cell in row.cells) for row in block.rows)
            else:
                blocks.append(block.text)
        text = "\n".join(blocks)
    elif ext == ".doc":
        text = extract_text(data).text
    elif ext in (".md", ".markdown", ".txt"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
    else:
        raise DocumentError("请上传 PDF、Word、Markdown 或 TXT 文件。")
    if not text.strip() or "\x00" in text:
        raise DocumentError("未提取到可读正文，请提供有文本层的文件。")
    return text


def split_documents(parts):
    """与短消息分开持久化，群历史只携带标题，正文随选中的任务进入模型上下文。"""
    text = "\n\n".join(parts)
    if len(text) > MAX_CHARS:
        raise DocumentError("文档正文合计超过 64000 字符，请拆分后再派活。")
    return [text[i:i + 16000] for i in range(0, len(text), 16000)] or None


def selected_file(db, message, normalized):
    """只查同一聊天、发生在当前消息之前的上传记录，明确引用具有最高优先级。"""
    text = normalized["text"]
    rows = db.execute("""
        SELECT message_id, json_extract(raw,'$.message.content') AS content,
               json_extract(payload,'$.sender_id') AS sender, id
        FROM messages WHERE source='feishu' AND direction='in' AND state='done'
          AND chat_id=? AND chat_type=? AND json_extract(raw,'$.message.message_type')='file'
        ORDER BY seq DESC
    """, (message["chat_id"], normalized["chat_type"]))
    named = recent = None
    for row in rows:
        name = json.loads(row["content"])["file_name"]
        if message.get("parent_id") == row["message_id"]:
            return row["id"]
        if name in text and (not named or len(name) > len(named[0])):
            named = (name, row["id"])
        if not recent and row["sender"] == normalized["sender_id"]:
            recent = row["id"]
    if named:
        return named[1]
    if re.search(r"(?:刚才|刚刚|刚|最近|上一个|上一份)(?:我)?(?:上传|发)?的?(?:文档|文件|附件|需求书|需求文档)", text):
        if not recent:
            raise DocumentError("未找到你在本聊天上传的文件，请上传后引用原文件派活。")
        return recent
    return None


def documents(db, api, message, normalized):
    """普通群文件立即提取，其他消息仅在明确派活时读取所选资料。链接不递归展开。"""
    if message["message_type"] == "file":
        body = json.loads(message["content"])
        name = body["file_name"]
        if PurePath(name).suffix.lower() not in EXTENSIONS:
            raise DocumentError("请上传 PDF、Word、Markdown 或 TXT 文件。")
        if int(body.get("file_size") or 0) > MAX_BYTES:
            raise DocumentError("附件超过 10 MiB，请拆分后重发。")
        data = api.download_file(message["message_id"], body["file_key"])
        return split_documents([f"附件 {name}\n" + extract(name, data)])
    if not (normalized["mentions_agent"] or normalized["chat_type"] == "direct" or normalized["reply_to_task_id"]):
        return None
    parts = []
    ref = selected_file(db, message, normalized)
    if ref:
        record = db.execute("SELECT payload,decision FROM messages WHERE id=?", (ref,)).fetchone()
        segments = json.loads(record["payload"]).get("segments")
        if not segments:
            raise DocumentError(json.loads(record["decision"] or "{}").get("document_error", "文件未能解析，请重新上传。"))
        parts.append("".join(segments))
    # 屏蔽代码示例，避免示例 URL 触发下载。只将飞书 token 交给 SDK，绝不请求用户提供的任意域名。
    visible = re.sub(r"(`+).*?\1", "", normalized["text"], flags=re.S)
    links = list(dict.fromkeys(CLOUD.findall(visible)))
    if len(links) > 5:
        raise DocumentError("单条消息最多读取 5 份飞书云文档，请分批发送。")
    for kind, token in links:
        content = api.cloud_text(kind.lower(), token)
        if not content or not content.strip():
            raise DocumentError("云文档没有可读取的正文，请检查权限和文档内容。")
        parts.append(f"飞书云文档 {token}\n{content}")
    return split_documents(parts)
