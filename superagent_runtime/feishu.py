"""飞书官方 SDK 长连接与 SQLite 消息、回复投递记录。"""

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone

from .feishu_content import MAX_BYTES, DocumentError, documents, render
from .messages import Message, message_time
from .router import Router
from .store import pack


logger = logging.getLogger(__name__)
class FeishuAPI:
    """认证、令牌缓存和 API 编码均交给飞书 SDK。"""

    def __init__(self, app_id, app_secret):
        # SDK 只在真实接入时加载，本地消息存储与受控网关测试可独立运行。
        import lark_oapi as lark

        self.client = (lark.Client.builder().app_id(app_id).app_secret(app_secret)
                       .timeout(10).log_level(lark.LogLevel.WARNING).build())
        request = (lark.BaseRequest.builder().http_method(lark.HttpMethod.GET)
                   .uri('/open-apis/bot/v3/info').token_types({lark.AccessTokenType.TENANT}).build())
        response = self.client.request(request)
        data = json.loads(response.raw.content)
        if data.get("code") != 0 or not data.get("bot", {}).get("open_id"):
            raise RuntimeError(f"无法获取飞书机器人信息，错误码 {data.get('code')}")
        self.bot_id = data["bot"]["open_id"]

    def download_file(self, message_id, file_key):
        """使用入站事件携带的资源凭据下载原文件，无需通过历史消息接口反查。"""
        from lark_oapi.api.im.v1 import GetMessageResourceRequest

        request = (GetMessageResourceRequest.builder().message_id(message_id)
                   .file_key(file_key).type("file").build())
        result = self.client.im.v1.message_resource.get(request)
        if not result.success() or result.file is None:
            raise DocumentError(f"下载附件失败（飞书错误码 {result.code}），请检查机器人资源下载权限。")
        return result.file.read(MAX_BYTES + 1)

    def cloud_text(self, kind, token):
        """知识库节点先解析到云文档，其他类型不冒充可读取的文档。"""
        from lark_oapi.api.docx.v1 import RawContentDocumentRequest
        from lark_oapi.api.wiki.v2 import GetNodeSpaceRequest

        if kind == "wiki":
            result = self.client.wiki.v2.space.get_node(GetNodeSpaceRequest.builder().token(token).build())
            if not result.success():
                raise DocumentError(f"读取知识库失败（飞书错误码 {result.code}），请检查节点访问权限。")
            if result.data.node.obj_type != "docx":
                raise DocumentError("该知识库节点不是新版飞书文档，请提供文档或导出附件。")
            token = result.data.node.obj_token
        result = self.client.docx.v1.document.raw_content(
            RawContentDocumentRequest.builder().document_id(token).build())
        if not result.success():
            raise DocumentError(f"读取云文档失败（飞书错误码 {result.code}），请检查应用权限并将文档共享给机器人。")
        return result.data.content

    def reply(self, message_id, text, request_id):
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        # 同一持久化投递始终沿用同一 uuid，覆盖服务端已发送而本地尚未确认的窗口。
        body = (ReplyMessageRequestBody.builder().msg_type("text")
                .content(pack({"text": text})).uuid(request_id).build())
        request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        response = self.client.im.v1.message.reply(request)
        if not response.success():
            raise RuntimeError(f"飞书回复失败，错误码 {response.code}")
        return response.data.message_id

    def conversation_name(self, chat_type, chat_id, sender_id):
        """群聊读取群名，私聊只查询发件人的姓名字段。"""
        if chat_type == "group":
            from lark_oapi.api.im.v1 import GetChatRequest

            response = self.client.im.v1.chat.get(GetChatRequest.builder().chat_id(chat_id).build())
            if response.success():
                return response.data.name if response.data else None
        else:
            from lark_oapi.api.contact.v3 import BasicBatchUserRequest, BasicBatchUserRequestBody

            body = BasicBatchUserRequestBody.builder().user_ids([sender_id]).build()
            request = BasicBatchUserRequest.builder().user_id_type("open_id").request_body(body).build()
            response = self.client.contact.v3.user.basic_batch(request)
            if response.success():
                users = response.data.users if response.data else None
                return next((user.name for user in users or [] if user.user_id == sender_id), None)

        logger.warning("飞书会话名称暂未读到，错误码 %s", response.code)
        return None


class FeishuGateway:
    """接收、路由和回复都推进 messages 中的原记录，各阶段保持独立事务。"""

    def __init__(self, store, api):
        self.store, self.api = store, api
        self.router = Router(store)
        self._name_refresh_due = {}

    def receive(self, event):
        """SDK 回调只接住原始事件，平台重投由消息身份的唯一约束去重。"""
        sender, message = event["sender"], event["message"]
        if sender["sender_type"] != "user" or message["chat_type"] not in ("p2p", "group"):
            return
        if message["message_type"] not in ("text", "post", "file"):
            logger.info("已忽略不支持的飞书消息类型 %s", message["message_type"])
            return
        with self.store.transaction() as db:
            db.execute(
                """INSERT OR IGNORE INTO messages(id,source,chat_type,chat_id,message_id,raw,body)
                   VALUES(?,'feishu',?,?,?,?,?)""",
                (uuid.uuid4().hex, "direct" if message["chat_type"] == "p2p" else "group",
                 message["chat_id"], message["message_id"], pack(event), pack({"received_ns": time.time_ns()})),
            )

    def route_one(self):
        """先在写事务外读取文档，避免网络等待阻塞其他进程。提交前再次确认未被处理。"""
        with self.store.connection() as db:
            # 每个聊天保留接收顺序。父消息仍在研判时，其他聊天可以继续推进。
            row = db.execute("""WITH heads AS (
                SELECT *,row_number() OVER (PARTITION BY chat_type,chat_id ORDER BY seq) AS position
                FROM messages WHERE source='feishu' AND direction='in' AND state='ready' AND raw IS NOT NULL)
                SELECT * FROM heads h WHERE position=1 AND NOT EXISTS (
                    -- 引用“消息已接收”与直接引用原请求遵守相同的等待规则，避免过早把群跟进当旁观消息。
                    SELECT 1 FROM messages parent
                    LEFT JOIN events e ON e.id=parent.event_id AND e.kind='message.received'
                    JOIN messages p ON p.id=coalesce(json_extract(e.body,'$.trigger_id'),parent.id)
                    JOIN turns t ON t.id=p.router_turn
                    WHERE t.state NOT IN ('done','failed') AND parent.source=h.source AND parent.chat_type=h.chat_type
                    AND parent.chat_id=h.chat_id AND parent.message_id=json_extract(h.raw,'$.message.parent_id')
                    AND p.routing_state='pending')
                ORDER BY seq LIMIT 1""").fetchone()
            if row is None:
                return False
            try:
                event = json.loads(row["raw"])
                normalized, steer_now = self.normalize(db, event)
            except (ValueError, KeyError, TypeError, AttributeError):
                db.execute("UPDATE messages SET state='failed' WHERE id=? AND state='ready'", (row["id"],))
                logger.warning("飞书消息 %s 格式无效，已保存失败标记", row["message_id"])
                return True
            failure = None
            try:
                normalized["segments"] = documents(db, self.api, event["message"], normalized)
            except DocumentError as exc:
                failure = str(exc)
            except Exception as exc:
                logger.warning("飞书资料读取失败 %s，%s", row["message_id"], type(exc).__name__)
                failure = "文件或云文档读取失败，请检查格式、权限和网络后重新发送。"
        with self.store.transaction() as db:
            if not db.execute("SELECT 1 FROM messages WHERE id=? AND state='ready'", (row["id"],)).fetchone():
                return True
            # 文件上传只登记资料；识别失败时由原消息的持久化回复流程告知用户，禁止带残缺需求派活。
            response = self.router.accept_message(db, normalized, steer_now=steer_now,
                                                  document_error=failure,
                                                  upload=event["message"]["message_type"] == "file")
            logger.info("飞书消息 %s 已处理，动作 %s", row["message_id"], response["action"])
            return True

    def normalize(self, db, event):
        """引用归属直接查询原消息的 task_sid，机器人答复与入站消息采用同一方式。"""
        message = event["message"]
        mentions = message.get("mentions")
        if mentions is None:
            mentions = []  # 平台允许普通消息省略提及列表，或显式传入空值。
        # 异常提及和超范围时间戳都是单条入站数据错误，让路由按既有 failed 流程结算。
        if not isinstance(mentions, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("id"), dict) for item in mentions
        ):
            raise ValueError("飞书消息的 mentions 格式无效")
        try:
            created_at = datetime.fromtimestamp(int(message["create_time"]) / 1000, timezone.utc)
        except (OSError, OverflowError) as exc:
            raise ValueError("飞书消息时间超出支持范围") from exc
        text = render(message, mentions)
        if not isinstance(text, str):
            raise ValueError("飞书消息的文本字段必须是字符串")
        bot_keys = [item["key"] for item in mentions if item["id"].get("open_id") == self.api.bot_id]
        # 飞书原始文本使用占位符。用事件里的机器人身份识别真正的 @，并允许它在指令前或后。
        command = text.lstrip()
        for key in bot_keys:
            command = command.removeprefix(key).lstrip()
        # 仅将确实 @ 本机器人的精确 Dream 命令交给 Router；其余消息保留原先的展示格式。
        dream_command = command.rstrip()
        for key in bot_keys:
            dream_command = dream_command.removesuffix(key).rstrip()
        if dream_command == "/dream":
            text = dream_command
        steer_now = bool(bot_keys) and command.startswith("/立即")
        if steer_now:
            text = command.removeprefix("/立即").lstrip()
            for key in bot_keys:
                text = text.removeprefix(key).lstrip()
            # 单独输入命令仍走正常回执通道，由 Router 告知用户缺少补充内容。
            text = text or "/立即"
        for item in mentions:
            text = text.replace(item["key"], "@" + item["name"])
        chat_type = "direct" if message["chat_type"] == "p2p" else "group"
        parent = db.execute(
            # 收件回执可能早于任务分配，也可能经历退回。引用时沿事件取原请求的最新归属。
            """SELECT CASE WHEN e.kind='message.received' THEN origin.task_sid ELSE m.task_sid END AS task_sid
               FROM messages m LEFT JOIN events e ON e.id=m.event_id
               LEFT JOIN messages origin ON origin.id=json_extract(e.body,'$.trigger_id')
               WHERE m.source='feishu' AND m.chat_type=? AND m.chat_id=?
               AND m.message_id=? AND m.state='done'""",
            (chat_type, message["chat_id"], message.get("parent_id")),
        ).fetchone()
        return Message(
            message_id=message["message_id"], chat_id=message["chat_id"], chat_type=chat_type,
            sender_id=event["sender"]["sender_id"]["open_id"], text=text,
            source="feishu", at=created_at,
            meta={"parentId": message.get("parent_id"), "rootId": message.get("root_id"),
                  "threadId": message.get("thread_id")},
            mentions_agent=bool(bot_keys), reply_to_task_id=parent["task_sid"] if parent else None,
        ).model_dump(mode="json"), steer_now

    def deliver_one(self):
        """出站消息同时是投递队列。确认后补齐平台消息 ID，原文立即可供后续引用。"""
        with self.store.transaction() as db:
            # raw 标明真实平台接入。HTTP 里复用同名消息 ID 的记录不会因此被发送到飞书。
            # 显式后台作业可能比模型轮次活得更久，发送最终结果前等已启动的作业结算。
            event = db.execute("""
                SELECT e.id AS event_id,e.kind,e.body,m.id AS origin_id FROM events e
                JOIN turns t ON t.id=json_extract(e.body,'$.turn_id')
                JOIN messages m ON m.id=json_extract(t.prompt,'$.trigger_id')
                WHERE m.source='feishu' AND m.direction='in' AND m.raw IS NOT NULL
                  AND e.kind IN ('task.succeeded','task.failed')
                  AND m.task_sid=t.sid AND m.task_sid=json_extract(e.body,'$.task_id')
                  -- 原轮次可能在网关尚未创建发送记录前就被手动续跑。跳过已被取代的失败通知，
                  -- 保留事件历史，续跑产生的新结果仍按自己的事件 ID 向原消息回复一次。
                  AND (e.kind!='task.failed' OR NOT EXISTS (
                      SELECT 1 FROM events q WHERE q.sid=e.sid AND q.id>e.id AND q.kind='task.queued'
                      AND json_extract(q.body,'$.turn_id')=t.id))
                  AND coalesce(json_extract(e.body,'$.result.silent'),0)=0
                  AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.turn=t.id AND j.state IN ('ready','running'))
                  AND NOT EXISTS(SELECT 1 FROM messages d WHERE d.event_id=e.id)
                UNION ALL
                SELECT e.id,e.kind,e.body,m.id FROM events e JOIN messages m
                  ON m.id=json_extract(e.body,'$.trigger_id')
                WHERE m.source='feishu' AND m.direction='in' AND m.raw IS NOT NULL
                  AND e.kind IN ('message.received','message.started','message.reply','message.steer_missed')
                  AND NOT EXISTS(SELECT 1 FROM messages d WHERE d.event_id=e.id)
                ORDER BY event_id LIMIT 1
            """).fetchone()
            if event:
                origin = db.execute("SELECT * FROM messages WHERE id=?", (event["origin_id"],)).fetchone()
                data = json.loads(event["body"])
                if event["kind"] in ("message.received", "message.started", "message.reply"):
                    text = data["text"]
                elif event["kind"] == "message.steer_missed":
                    text = "当前轮已结束，这条 /立即 插话未执行。若要继续该任务，请去掉 /立即 后重发。"
                elif event["kind"] == "task.succeeded":
                    text = data["result"]["reply"]
                else:
                    text = "任务执行失败，请稍后重试。"
                original = json.loads(origin["payload"])
                payload = {
                    "message_id": None, "source": "feishu", "chat_type": origin["chat_type"],
                    "chat_id": origin["chat_id"], "sender_id": self.api.bot_id, "text": text,
                    "meta": {"parentId": origin["message_id"],
                             "rootId": original["meta"]["rootId"] or origin["message_id"],
                             "threadId": original["meta"]["threadId"]},
                }
                db.execute(
                    """INSERT INTO messages(id,sid,source,chat_type,chat_id,direction,payload,at,event_id,task_sid)
                       VALUES(?,?,'feishu',?,?,'out',?,?,?,?)""",
                    (str(uuid.uuid4()), origin["sid"], origin["chat_type"], origin["chat_id"],
                     pack(payload), message_time(None), event["event_id"], origin["task_sid"]),
                )
            now = time.time()
            row = db.execute("""UPDATE messages SET state='running',epoch=epoch+1,until=?
                -- 同一请求按收件、开启、结算顺序发送。某条回执退避重试期间，其他请求仍可交付。
                WHERE seq=(SELECT m.seq FROM messages m WHERE m.direction='out' AND m.source='feishu'
                           AND m.state IN ('ready','running') AND m.until<=?
                           AND NOT EXISTS (SELECT 1 FROM messages prior WHERE prior.sid=m.sid
                               AND prior.direction='out' AND prior.state IN ('ready','running') AND prior.seq<m.seq
                               AND json_extract(prior.payload,'$.meta.parentId')=json_extract(m.payload,'$.meta.parentId'))
                           ORDER BY m.seq LIMIT 1)
                RETURNING *""", (now + 60, now)).fetchone()
        if row is None:
            return False
        payload = json.loads(row["payload"])
        try:
            message_id = self.api.reply(payload["meta"]["parentId"], payload["text"], row["id"])
        except Exception as exc:
            # 网络失败保留同一条记录和 UUID，重试不会产生新的发送意图。
            with self.store.transaction() as db:
                db.execute("""UPDATE messages SET state='ready',until=?,error=?
                    WHERE id=? AND epoch=? AND state='running'""",
                    (time.time() + min(2 ** min(row["epoch"], 6), 60), type(exc).__name__, row["id"], row["epoch"]))
            logger.warning("飞书回复暂未送达，事件 %s，%s", row["event_id"], type(exc).__name__)
            return False
        with self.store.transaction() as db:
            # 取回复时的最新归属，任务退回再分配后，引用这份答复也会交到正确任务。
            parent = db.execute("""SELECT task_sid FROM messages WHERE source='feishu'
                AND chat_type=? AND chat_id=? AND message_id=?""",
                (row["chat_type"], row["chat_id"], payload["meta"]["parentId"])).fetchone()
            db.execute("""UPDATE messages SET state='done',message_id=?,error=NULL,
                payload=json_set(payload,'$.message_id',?),task_sid=?
                WHERE id=? AND epoch=? AND state='running' AND until>?""",
                (message_id, message_id, parent["task_sid"], row["id"], row["epoch"], time.time()))
        return True

    def process(self, stopping):
        while not stopping.is_set():
            try:
                routed = self.route_one()
                delivered = self.deliver_one()
            except Exception as exc:
                logger.warning("飞书处理暂时失败，%s", type(exc).__name__)
                stopping.wait(1)
                continue
            if not routed and not delivered:
                stopping.wait(0.2)

    def refresh_names_once(self, stopping):
        """仓库绑定可先于第一个任务，因此收到真实飞书消息后就查询会话名称。"""
        with self.store.connection() as db:
            conversations = db.execute(
                """SELECT s.id,s.chat_type,s.chat_id,json_extract(m.payload,'$.sender_id') AS sender_id
                   FROM sessions s JOIN messages m ON m.seq=(
                       SELECT seq FROM messages WHERE sid=s.id AND source='feishu'
                       AND direction='in' AND state='done' AND raw IS NOT NULL ORDER BY seq DESC LIMIT 1
                   )
                   WHERE s.role='router' AND s.chat_type IN ('direct','group') ORDER BY m.seq DESC""",
            ).fetchall()

        for conversation in conversations:
            if stopping.is_set():
                return
            session_id = conversation["id"]
            if time.monotonic() < self._name_refresh_due.get(session_id, 0):
                continue
            # 远程名称查询不持有 SQLite 事务，也不在消息的收件、路由或回复线程上执行。
            self._name_refresh_due[session_id] = time.monotonic() + 60
            try:
                name = self.api.conversation_name(conversation["chat_type"], conversation["chat_id"],
                                                  conversation["sender_id"])
                if isinstance(name, str) and (name := name.strip()):
                    with self.store.transaction() as db:
                        db.execute("UPDATE sessions SET title=? WHERE id=? AND title IS NOT ?",
                                   (name, session_id, name))
                    self._name_refresh_due[session_id] = time.monotonic() + 300
            except Exception as exc:
                logger.warning("飞书会话名称刷新暂时失败，%s", type(exc).__name__)
            # 姓名查询接口每秒最多五次，积压会话在单个后台线程中分散发出。
            stopping.wait(0.2)

    def refresh_names(self, stopping):
        while not stopping.is_set():
            try:
                self.refresh_names_once(stopping)
            except Exception as exc:
                logger.warning("飞书会话名称刷新暂时失败，%s", type(exc).__name__)
            stopping.wait(5)


def run_feishu(store, app_id, app_secret):
    import lark_oapi as lark

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    gateway = FeishuGateway(store, FeishuAPI(app_id, app_secret))

    def receive(data):
        gateway.receive(json.loads(lark.JSON.marshal(data.event)))

    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(receive).build()
    stopping = threading.Event()
    processor = threading.Thread(target=gateway.process, args=(stopping,), daemon=True)
    names = threading.Thread(target=gateway.refresh_names, args=(stopping,), daemon=True)
    processor.start()
    names.start()
    try:
        # 使用官方 SDK 的重连及事件应答。主线程保持长连接，独立线程处理持久化队列。
        logger.info("飞书接入正在启动，消息会保存到 %s", store.path)
        lark.ws.Client(app_id, app_secret, event_handler=handler, log_level=lark.LogLevel.INFO).start()
    finally:
        stopping.set()
        processor.join(timeout=15)
        names.join(timeout=15)
