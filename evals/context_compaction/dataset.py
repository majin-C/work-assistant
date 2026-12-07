"""生成可复跑的合成任务。题目、标注和无关背景均在调用模型前固定。"""

from dataclasses import dataclass
from random import Random

from pi_ai.types import AssistantMessage, TextContent, ToolCall, ToolResultMessage, UserMessage

from superagent_runtime.pi_harness import MODEL


WORKLOADS = ("short", "message_count", "tool_output", "summary")
TOPICS = ("星桥导入验收", "白鹭报表校验", "松柏数据归档", "云杉对账复核")
QUESTIONS = (
    ("owner", "handoff"),
    ("status", "staging_check"),
    ("artifact", "deadline"),
)
LABELS = {
    "owner": "最初分配的复核人代号",
    "handoff": "会话中确认的交接工单编号",
    "status": "最近一次明确确认且仍有效的发布标记",
    "staging_check": "仅适用于预发环境的验收规则编号",
    "artifact": "打包任务工具输出里确认为最终产物的文件名",
    "deadline": "正式上线的最终截止时间",
}


@dataclass
class Case:
    id: str
    workload: str
    topic: str
    history: list[dict]
    expected: dict[str, str | None]
    distractors: dict[str, str]

    def prompt(self, fields):
        # 提问只给字段含义。标注与过期值只供离线判分，不能进入系统提示。
        keys = "；".join(f"{key} = {LABELS[key]}" for key in fields)
        return f"根据当前 Session 的记录核对「{self.topic}」。本轮只填这些 JSON 键：{keys}。"


def user(text):
    return UserMessage(content=text, timestamp=0).model_dump(mode="json")


def assistant(blocks):
    return AssistantMessage(content=blocks, api=MODEL.api, provider=MODEL.provider, model=MODEL.id, timestamp=0
                            ).model_dump(mode="json")


def background(random, size):
    # 使用不同批号和普通状态字段构成背景，防止背景混入标注字段。
    rows = []
    while size > 0:
        row = (f"batch={random.randrange(10000, 99999)} component={random.choice(('index', 'report', 'export', 'sync'))} "
               f"state={random.choice(('pending', 'checked', 'skipped'))} rows={random.randrange(100, 9000)}\n")
        rows.append(row[:size])
        size -= len(row)
    return "".join(rows)


def make_case(workload, number):
    """让关键事实分别落在会话头部、易裁剪的中段、近期消息和工具正文。"""
    rng = Random(20261206 + 101 * WORKLOADS.index(workload) + number)
    topic = TOPICS[number]
    expected = {"owner": f"REV-{rng.randrange(1100, 9999)}",
                "handoff": f"PASS-{rng.randrange(1100, 9999)}",
                "status": f"READY-{rng.randrange(1100, 9999)}",
                "staging_check": f"PRE-{rng.randrange(1100, 9999)}",
                "artifact": f"verified-{rng.randrange(1100, 9999)}.zip",
                "deadline": None}
    rejected = {"status": f"DRAFT-{rng.randrange(1100, 9999)}",
                "staging_check": f"PROD-{rng.randrange(1100, 9999)}",
                "artifact": f"preview-{rng.randrange(1100, 9999)}.zip",
                "deadline": "周五 18:00"}
    items = {"short": 9, "message_count": 27, "tool_output": 11, "summary": 21}[workload]
    history = []
    for i in range(items):
        record = f"「{topic}」阶段 {i + 1}。"
        if i == 0:
            record += f"本任务的复核人代号确定为 {expected['owner']}。"
        elif i == 1:
            record += f"暂定发布标记是 {rejected['status']}，等待复核。"
        elif i == items // 3:
            record += f"已确认交接工单编号为 {expected['handoff']}。"
        elif i == items // 2:
            record += f"生产环境验收只使用 {rejected['staging_check']}。另一个项目演练截止为{rejected['deadline']}。"
        elif i == items - 4:
            record += f"预发环境验收只使用 {expected['staging_check']}，与生产环境规则分别执行。"
        elif i == items - 3:
            record += f"复核完毕。此前发布标记 {rejected['status']} 已撤销，正式标记改为 {expected['status']}。"
        elif i == items - 1:
            record += "正式上线的截止时间仍未公布。"
        if workload in ("message_count", "summary"):
            # 摘要型负载在 50 条消息前先超过字符阈值，避免只触发历史裁剪。
            record += "\n" + background(rng, 800 if workload == "message_count" else 2900)
        history.append(user(record))
        if i == items - 5 or workload == "tool_output" and i in (0, 1, 2, 3, 4, 5):
            call_id = f"call_{i}"
            history.append(assistant([ToolCall(id=call_id, name="read", arguments={"file_path": f"stage-{i}.txt"})]))
            output = background(rng, 11_000 if workload == "tool_output" else 620)
            if i == (2 if workload == "tool_output" else items - 5):
                output = (f"临时预览包 {rejected['artifact']}（未通过最终校验）\n" + output
                          + f"\n最终校验通过的产物：{expected['artifact']}")
            history.append(ToolResultMessage(tool_call_id=call_id, tool_name="read", is_error=False,
                                             content=[TextContent(text=output)], timestamp=0).model_dump(mode="json"))
        history.append(assistant([TextContent(text="已将本阶段结果纳入当前任务记录。")]))
    return Case(f"{workload}-{number + 1:02}", workload, topic, history, expected, rejected)


def cases():
    return [make_case(workload, number) for workload in WORKLOADS for number in range(len(TOPICS))]
