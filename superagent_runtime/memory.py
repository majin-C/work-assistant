"""项目共享的 Markdown 记忆、证据定位与 Worker 召回。"""

import json
import logging
import os
import re
import shlex
import tempfile
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .store import pack


LOGGER = logging.getLogger(__name__)
MARKER = "<!-- superagent-memory "
MAX_RECALL_CHARS = 1600
MAX_PUBLISHED_CHARS = 10_000
# 候选文件名由 Worker 会话、轮次及工具步骤组成。仪表板仅允许访问这类标识。
CANDIDATE_ID = r"[0-9a-f]{32}-[1-9][0-9]*-[A-Za-z0-9_.-]{1,128}"
# 共享条目只接受短结论。已知的密钥形态再由程序拦一次，避免把工具输出原样存入记忆。
SECRET = re.compile(
    r"(?i)\b(?:api[_ -]?key|password|access[_ -]?token|client[_ -]?secret|密码|密钥)\s*[:=]\s*\S+"
    r"|\b(?:sk-[a-z0-9_-]{16,}|bearer\s+[a-z0-9._-]{16,})|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
PROVISIONAL = re.compile(
    r"(?:未经(?:任何)?验证|未(?:经|予)?(?:确认|验证)|还没验证).{0,38}"
    r"(?:请勿|不应|不得|不要|不能|不可)采纳"
)
HISTORY_ONLY = re.compile(r"^(?:仅|只)?(?:适用于|用于)?(?:追溯|回看|区分|记录|引用).{0,90}历史(?:做法|记录|示例|版本)")


class MemoryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MessageEvidence(MemoryModel):
    trigger_id: str = Field(min_length=1, max_length=64)
    quote: str = Field(min_length=1, max_length=480)


class JobEvidence(MemoryModel):
    failure_job_id: str = Field(min_length=1, max_length=64)
    repair_job_id: str = Field(min_length=1, max_length=64)
    retest_job_id: str = Field(min_length=1, max_length=64)


class Note(MemoryModel):
    kind: Literal["project_fact", "team_convention", "experience"]
    entity: str = Field(min_length=1, max_length=100)
    attribute: str = Field(min_length=1, max_length=100)
    claim: str = Field(min_length=1, max_length=360)
    conditions: str = Field(min_length=1, max_length=200)
    keywords: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("entity", "attribute", "claim", "conditions", mode="before")
    @classmethod
    def single_line(cls, value):
        # 条目正文有固定的 Markdown 栏位，不允许参数生成额外的标题或元数据行。
        return " ".join(value.split()) if isinstance(value, str) else value

    @field_validator("keywords")
    @classmethod
    def bounded_keywords(cls, values):
        return list(dict.fromkeys(value for value in values if 1 < len(value) <= 80))


class StageMemory(Note):
    evidence: MessageEvidence | JobEvidence

    @model_validator(mode="after")
    def validate_source(self):
        if (self.kind == "experience") != isinstance(self.evidence, JobEvidence):
            raise ValueError("项目事实和约定需要用户原话，执行经验需要三个 Job")
        if SECRET.search(pack(self.model_dump())):
            raise ValueError("共享记忆中含凭证形态的内容")
        return self


class SearchMemory(MemoryModel):
    query: str = Field(min_length=1, max_length=1000)


class Candidate(MemoryModel):
    id: str
    task: str
    turn: int
    step: str
    note: StageMemory


class Entry(Note):
    id: str
    version: int = Field(ge=1)
    observed: int
    evidence: list[dict]


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def inactive_note(note, quote=""):
    """用户明确弃用的提案和只供追溯的做法留在来源记录，不作为当前规则注入。"""
    return bool(HISTORY_ONLY.search(note.conditions) or
                any(PROVISIONAL.search(text) for text in (note.conditions, note.claim, quote)))


def memory_key(note):
    """经验的适用条件也是身份的一部分；不同环境的做法可以并存。"""
    parts = (note.kind, normalized(note.entity), normalized(note.attribute))
    return (*parts, normalized(note.conditions)) if note.kind == "experience" else parts


def existing_memory_key(note, entries):
    """事实和约定使用同一实体与属性定位目标，保留已有条目的类型和版本序列。"""
    key = memory_key(note)
    if key not in entries and note.kind != "experience":
        alternate = ("team_convention" if note.kind == "project_fact" else "project_fact", *key[1:])
        if alternate in entries:
            return alternate
    return key


def revise_entry(candidate, old, action, observed, evidence):
    """手动与自动发布共享版本和来源更新规则；合并证据时保留现有结论。"""
    provenance = {"task_id": candidate.task, **evidence}
    if action == "merge":
        refs = old.evidence if provenance in old.evidence else [*old.evidence, provenance]
        words = list(dict.fromkeys(old.keywords + candidate.note.keywords))[:8]
        revised = old.model_copy(update={"evidence": refs, "keywords": words, "observed": max(old.observed, observed)})
        if revised != old:
            revised.version += 1
        return revised
    note = candidate.note.model_dump(exclude={"evidence"})
    if old:
        note["kind"] = old.kind
    return Entry(**note, id=old.id if old else candidate.id, version=old.version + 1 if old else 1,
                 observed=observed, evidence=[provenance])


def marker(data):
    # 元数据固定占一行 Markdown 注释。引文中的段落符用 JSON 转义，解码后仍保留原文。
    escapes = str.maketrans({"<": "\\u003c", ">": "\\u003e", "\u0085": "\\u0085",
                             "\u2028": "\\u2028", "\u2029": "\\u2029"})
    return MARKER + pack(data).translate(escapes) + " -->"


def read_marker(line):
    if not line.startswith(MARKER) or not line.endswith(" -->"):
        raise ValueError("Markdown 记忆的元数据行无效")
    data = json.loads(line[len(MARKER):-4])
    if not isinstance(data, dict):
        raise ValueError("Markdown 记忆的元数据必须是对象")
    return data


def atomic_write(path, content, *, prefix=".memory-"):
    """刷新并关闭同目录临时文件后再替换，读者始终看到完整内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=prefix, delete=False) as temporary:
        temporary_path = path.parent / os.path.basename(temporary.name)
        try:
            temporary.write(content.encode("utf-8"))
            temporary.flush()
            os.fsync(temporary.fileno())
        except BaseException:
            temporary.close()
            temporary_path.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def read_text(path):
    # 二进制读取保留 CRLF 等外部修改，发布前能按实际内容比较前像。
    return path.read_bytes().decode("utf-8")


def read_published(root):
    try:
        return read_text(root / "MEMORY.md")
    except FileNotFoundError:
        return ""


def note_lines(note):
    return f"- 结论：{note.claim}\n- 适用条件：{note.conditions}"


def freeze_stage_args(ctx, index, slot, arguments):
    """在模型回复进入 Pi 检查点之前保存提议。只有随后成功执行的调用才会生成正式候选。"""
    try:
        note = StageMemory.model_validate(arguments)
    except ValueError:
        # 错误参数可能含凭证，只保留拒绝状态供 Pi 生成工具错误并继续对话。
        return {"rejected": True}
    path = ctx.store.memory_dir / "requests" / f"{ctx.session_id}-{ctx.id}-{index}-{slot}.md"
    with ctx.lease.write():
        atomic_write(path, "# 记忆工具输入\n" + marker(note.model_dump(exclude={"claim", "conditions"}))
                     + "\n" + note_lines(note) + "\n")
    return {"stage_file": path.name}


def load_stage_args(root, task, pointer):
    """只展开当前任务的宿主生成文件名，重放和 Dream 复核使用同一份 Markdown。"""
    if pointer == {"rejected": True}:
        return {}
    name = pointer.get("stage_file")
    if not isinstance(name, str) or not re.fullmatch(re.escape(task) + r"-\d+-\d+-\d+\.md", name):
        raise ValueError("记忆工具输入引用无效")
    header, *lines = read_text(root / "requests" / name).splitlines()
    if header != "# 记忆工具输入":
        raise ValueError("记忆工具输入文件无效")
    return StageMemory.model_validate(read_note(lines)).model_dump()


def published_text(entries, dream_id):
    blocks = ["# 长期记忆\n" + marker({"dream_id": dream_id})]
    for entry in entries:
        identity = entry.model_dump(exclude={"claim", "conditions"})
        blocks.append(f"## {entry.entity} · {entry.attribute}\n{marker(identity)}\n{note_lines(entry)}")
    return "\n\n".join(blocks) + "\n"


def replace_published(root, previous_id, content):
    """在发布锁内替换正文；覆盖旧标记前保存收据，供中断的发布补完归档。"""
    if previous_id and re.fullmatch(r"[0-9a-f]{32}", previous_id):
        directory = root / "dream" / previous_id
        if (directory / "plan.md").is_file():
            atomic_write(directory / "published.md", f"# 已发布\n{previous_id}\n")
    elif previous_id and re.fullmatch("manual-" + CANDIDATE_ID, previous_id):
        directory = root / "manual" / previous_id.removeprefix("manual-")
        atomic_write(directory / "published.md", f"# 已发布\n{previous_id}\n")
    atomic_write(root / "MEMORY.md", content)


def manually_published(root, publication_id, candidate_id):
    """正文已提交后即视为发布完成，归档中断时 Dream 也不会再次处理该候选。"""
    return (publication_id == f"manual-{candidate_id}"
            or (root / "manual" / candidate_id / "published.md").is_file())


def read_note(lines):
    if len(lines) != 3 or not lines[1].startswith("- 结论：") or not lines[2].startswith("- 适用条件："):
        raise ValueError("Markdown 记忆缺少结论或适用条件")
    return read_marker(lines[0]) | {"claim": lines[1][len("- 结论："):],
                                   "conditions": lines[2][len("- 适用条件："):]}


def parse_published(text):
    if not text:
        return None, []
    # 编辑器可以保存 CRLF。发布前仍比较原始文本来检测并发修改。
    sections = text.replace("\r\n", "\n").strip().split("\n\n")
    # JSON 元数据与证据原文都可能含有 Unicode 段落符；Markdown 结构只按物理行解析。
    title, header = sections[0].split("\n")
    if title != "# 长期记忆":
        raise ValueError("MEMORY.md 缺少长期记忆标题")
    entries = []
    ids, keys = set(), set()
    for section in sections[1:]:
        heading, *lines = section.split("\n")
        entry = Entry.model_validate(read_note(lines))
        key = memory_key(entry)
        if not heading.startswith("## ") or entry.id in ids or key in keys:
            raise ValueError("MEMORY.md 中有无效标题或重复条目")
        ids.add(entry.id)
        keys.add(key)
        entries.append(entry)
    return read_marker(header).get("dream_id"), entries


def candidate_text(candidate):
    data = candidate.model_dump(exclude={"note": {"claim", "conditions"}})
    return f"# 记忆候选\n{marker(data)}\n{note_lines(candidate.note)}\n"


def read_candidate(path):
    heading, *lines = read_text(path).strip().splitlines()
    if heading != "# 记忆候选":
        raise ValueError("记忆候选标题无效")
    data = read_note(lines)
    if not isinstance(data.get("note"), dict):
        raise ValueError("候选元数据缺少 note")
    data["note"].update(claim=data.pop("claim"), conditions=data.pop("conditions"))
    candidate = Candidate.model_validate(data)
    if path.stem != candidate.id:
        raise ValueError("记忆候选文件名与内容不一致")
    return candidate


def evidence_for(db, candidate):
    """用当前数据库的原始证据复核；返回排序依据、持久引用和有界原文。"""
    evidence = candidate.note.evidence
    if isinstance(evidence, MessageEvidence):
        # 只接受作为本任务输入或已通过归属检查的插话，群聊旁观和错投内容不算证据。
        row = db.execute(
            """SELECT json_extract(m.body,'$.received_ns') AS observed,json_extract(m.payload,'$.text') AS text FROM messages m
               WHERE m.id=? AND m.task_sid=? AND m.direction='in' AND m.state='done' AND (
                   EXISTS(SELECT 1 FROM turns t WHERE t.sid=m.task_sid AND t.id<=?
                          AND json_extract(t.prompt,'$.trigger_id')=m.id)
                   OR EXISTS(SELECT 1 FROM steps s JOIN turns t ON t.id=s.turn JOIN json_each(s.value) j
                             WHERE t.sid=m.task_sid AND t.id<=? AND s.key GLOB 'pi.inbox.*'
                             AND s.state='done' AND json_extract(j.value,'$.trigger_id')=m.id))""",
            (evidence.trigger_id, candidate.task, candidate.turn, candidate.turn),
        ).fetchone()
        if not row or not row["observed"] or evidence.quote not in (row["text"] or ""):
            raise ValueError("证据原句不属于当前任务已收到的用户消息")
        # 技术命令先核对原始作业和引用的用户消息。任务里实际执行过、却只出现在
        # 候选和作业里的命令需要走经验流程，不能用一段排查目标代替证据。
        jobs = db.execute("""SELECT json_extract(j.args,'$.command') FROM jobs j JOIN turns t ON t.id=j.turn
                             WHERE t.sid=? AND t.id<=? AND j.name='bash' AND j.state='done'""",
                          (candidate.task, candidate.turn))
        claim, user_text = normalized(candidate.note.claim), normalized(row["text"])
        if any(phrase in claim and phrase not in user_text for job in jobs if job[0]
               for phrase in command_phrases(job[0])):
            raise ValueError("用户消息未给出作业中的命令，请以验证过的执行经验暂存")
        return row["observed"], {"trigger_id": evidence.trigger_id}, {"quote": evidence.quote}

    ids = [evidence.failure_job_id, evidence.repair_job_id, evidence.retest_job_id]
    if len(set(ids)) != 3:
        raise ValueError("失败、修复、重测必须引用三个独立作业")
    records = []
    for job_id in ids:
        row = db.execute(
            """SELECT j.args,j.result,e.id,json_extract(e.body,'$.completed_ns') AS observed FROM jobs j JOIN turns t ON t.id=j.turn
               JOIN events e ON e.sid=t.sid AND e.kind='job.done' AND json_extract(e.body,'$.job')=j.id
               WHERE j.id=? AND t.sid=? AND t.id<=? AND j.name='bash' AND j.state='done'""",
            (job_id, candidate.task, candidate.turn),
        ).fetchone()
        if not row or not row["observed"]:
            raise ValueError("证据作业未结算或不属于该任务")
        args, result = json.loads(row["args"]), json.loads(row["result"])
        if not isinstance(result, dict) or result.get("timed_out") is not False or type(result.get("exit_code")) is not int:
            raise ValueError("证据作业缺少可靠的执行结果")
        records.append({"event": row["id"], "observed": row["observed"], "command": args["command"], "cwd": args["cwd"],
                        "exit_code": result["exit_code"],
                        "output": "\n".join(str(result.get(key, ""))[-600:] for key in ("stdout", "stderr"))})
    failure, repair, retest = records
    if (not failure["event"] < repair["event"] < retest["event"] or not failure["exit_code"]
            or repair["exit_code"] != 0 or retest["exit_code"] != 0
            or any(failure[key] != retest[key] for key in ("command", "cwd"))):
        raise ValueError("工具证据须依次证明失败、修复和同条件下的重测成功")
    # 控制外部模型收到的证据范围；正式记忆只保存 Job ID，工具日志留在原任务。
    for record in records:
        for field in ("command", "cwd", "output"):
            record[field] = SECRET.sub("[已省略凭证]", record[field])[:1200]
    return retest["observed"], evidence.model_dump(), {"jobs": records}


def command_phrases(command):
    """取复合 Shell 命令里的字面命令及参数。忽略目录切换和用于输出说明的步骤。"""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return ()
    parts, current = [], []
    for word in (*words, ";"):
        if word.strip(";&|"):
            current.append(word)
            continue
        if len(current) >= 2 and current[0] not in ("cd", "echo", "printf"):
            parts.append(normalized(" ".join(current)))
        current.clear()
    return tuple(parts)


def stage_memory(ctx, key, note):
    candidate_id = f"{ctx.session_id}-{ctx.id}-{key}"
    candidate = Candidate(id=candidate_id, task=ctx.session_id, turn=ctx.id, step=key, note=note)
    relative = f"candidates/{candidate_id}.md"
    path = ctx.store.memory_dir / relative
    content = candidate_text(candidate)

    def save(db):
        # 文件与 SQLite 不参加同一事务。稳定文件名是恢复点，已写文件只能复用相同输入。
        try:
            exists = path.is_file()
            if exists and read_text(path) != content:
                return {"error": "候选重放输入与已写文件不一致"}
            evidence_for(db, candidate)
            if not exists:
                atomic_write(path, content)
        except (ValueError, OSError) as exc:
            return {"error": f"暂存记忆失败（{exc if isinstance(exc, ValueError) else type(exc).__name__}）"}
        return {"status": "staged", "candidate_id": candidate_id, "path": relative}

    return ctx.atomic(key, ["memory_stage", relative], save)


def load_recall(root, relative):
    """仅向模型展开合法快照中的正文，评分与版本信息留在 Markdown 注释中。"""
    folder = (root / "recall").resolve()
    path = (root / relative).resolve()
    if path.parent != folder or path.suffix != ".md" or folder.parent != root:
        raise ValueError("记忆快照路径无效")
    # 这是 Markdown 的展示边界。宿主元数据行不属于可见正文。
    return "\n".join(line for line in read_text(path).split("\n") if not line.startswith(MARKER))


def record_query(ctx, key, query):
    """旁路检索待审核的候选，只写命中证据，不向 Worker 暴露候选正文。"""
    if not ctx.prompt.get("trigger_id") or ctx.prompt.get("context_only") or ctx.prompt.get("job_notification"):
        return {}
    root = ctx.store.memory_dir
    path = root / "signals" / f"{ctx.session_id}-{ctx.id}-{key}.md"
    if not path.exists():
        hits = {}
        query = normalized(query)
        user_text = normalized(ctx.prompt["message"]["text"])
        for file in (root / "candidates").glob("*.md"):
            try:
                candidate = read_candidate(file)
            except (OSError, ValueError):
                continue
            terms = {normalized(word) for word in (candidate.note.entity, candidate.note.attribute, *candidate.note.keywords)}
            terms = {word for word in terms if len(word) >= 2}
            matched = sum(word in query for word in terms)
            # 工具可以改写检索语句，但只有原始用户输入也涉及该事项才算用户查询多样性。
            if matched and any(word in user_text for word in terms):
                hits[candidate.id] = matched / len(terms)
        if not hits:
            return {}
        try:
            atomic_write(path, "# 短期检索命中\n" + marker({"hits": hits}) + "\n")
        except OSError:
            # 信号只用于后台评分。单次写入失败时不登记引用，前台仍能读取正式记忆和完成任务。
            LOGGER.warning("无法记录短期检索命中，本次交互不参与 Dream 评分")
            return {}
    return {"signal_file": path.relative_to(root).as_posix()}
