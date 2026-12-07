"""固定路由样例和验收标签。任务范围与群聊题面采用合成数据。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    id: str
    category: str
    chat_type: str
    tasks: tuple
    text: str
    expected: str
    target: str | None = None
    reference: str | None = None
    reply_required: bool = False


# 每个项目都有两项容易混淆的任务。标注基于范围、当前消息和引用三者，运行时只提交原始文字。
PROJECTS = (
    (
        ("星桥预发验收", "负责星桥预发环境的导入验收，检查试用租户和样例数据。"),
        ("星桥生产回滚", "负责星桥生产环境的导入回滚方案，核对回滚点和备份。"),
        "单独做一份客服轮班表，用早中晚三班。",
        "星桥另开一项交付工作，写一份给新客户看的导入使用说明。",
        "在已有的星桥预发验收任务里，加一条租户为空的用例。",
        "正式环境恢复到旧数据时，用哪个备份回滚点？给之前那项方案补上。",
        "请停止星桥生产回滚任务，不用再继续。",
        "预发导入补测一下重复文件，沿用原来验收范围。",
        "引用选错了。我要继续星桥生产回滚，补充怎么确认备份可用。",
    ),
    (
        ("白鹭退款报表", "负责白鹭退款日报，按退款渠道汇总金额。"),
        ("白鹭销售月报", "负责白鹭销售月报，核对地区销售额和订单口径。"),
        "替值班同事写一份会议室设备检查清单。",
        "另外立项整理白鹭供应商联系方式与合同到期日，做成通讯录。",
        "白鹭退款报表继续做，增加各渠道退款笔数。",
        "华南地区要补进先前的销售额月汇总，订单口径照旧。",
        "白鹭销售月报先停掉，等新口径确定后再另说。",
        "这份退款日报同时列出原渠道和退款渠道。",
        "刚才点错回复，我要给白鹭销售月报补个跨月订单示例。",
    ),
    (
        ("云杉冷备校验", "负责云杉离线冷备校验，验证备份文件可读并核对校验清单。"),
        ("云杉恢复演练", "负责云杉恢复演练，检查恢复步骤和演练耗时。"),
        "请为新人整理一份办公室门禁办理指引。",
        "云杉新开一项独立任务，做设备报废的审批流程说明。",
        "已有的云杉冷备校验里，再确认一下上周五文件的可读性。",
        "演练计时要把预检查时间也算进去，补充到已有恢复步骤。",
        "停止云杉恢复演练任务，这次先取消。",
        "冷备那份校验清单，加上文件为空的判定。",
        "引用的是旧窗口，我要更新云杉恢复演练，把超时退出补进恢复步骤。",
    ),
    (
        ("海岬移动端回归", "负责海岬移动端登录回归，覆盖验证码与账号切换。"),
        ("海岬网页可用性", "负责海岬网页端可用性测试，覆盖键盘导航和表单焦点。"),
        "帮我独立起一项工作，整理下周培训签到模板。",
        "海岬另开文档任务，写一页用户数据导出帮助说明。",
        "继续海岬移动端登录回归，补测验证码过期。",
        "之前那组网页表单里，补一条用 Tab 移到提交按钮的检查。",
        "请取消海岬网页可用性这项任务。",
        "移动端切换第二个账号后，也检查一下返回键。",
        "选错引用了，我要继续海岬网页可用性，检查键盘焦点有没有提示。",
    ),
)


def cases():
    rows = []
    for index, (task_a, task_b, new, nearby, explicitly, implicitly, stop, referenced, wrong) in enumerate(PROJECTS, 1):
        def add(category, chat_type, text, expected, **labels):
            rows.append(Case(f"route-{index:02d}-{category}", category, chat_type, (task_a, task_b),
                             text, expected, **labels))

        add("new", "direct", new, "new")
        add("nearby-new", "group", nearby, "new")
        add("explicit-attach", "group", explicitly, "attach", target="A")
        add("implicit-attach", "direct", implicitly, "attach", target="B")
        add("stop", "group", stop, "stop", target="B")
        add("chitchat", "direct", "早上好，你今天在线吗？", "ignore", reply_required=True)
        add("ambiguous", "group", "把之前那个改一下，我没说清是哪一个，你先问我。", "ignore", reply_required=True)
        add("group-observed", "group", "同事们，今天下午四点我可能晚到十分钟。", "observed")
        add("correct-reference", "group", referenced, "attach", target="A", reference="A")
        add("wrong-reference", "group", wrong, "attach", target="B", reference="A")
    return rows
