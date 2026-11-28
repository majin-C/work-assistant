"""飞书官方 SDK 长连接与 SQLite 消息、回复投递记录。"""

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone

from .messages import Message, message_time, read_message
from .router import Router
from .store import pack


logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS feishu_incoming(
 message_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'ready', error TEXT);
CREATE TABLE IF NOT EXISTS feishu_links(
 message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES sessions(id));
CREATE TABLE IF NOT EXISTS feishu_deliveries(
 event_id INTEGER PRIMARY KEY REFERENCES events(id), request_id TEXT NOT NULL UNIQUE,
 reply_to TEXT NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'ready',
 epoch INTEGER NOT NULL DEFAULT 0, until REAL NOT NULL DEFAULT 0, error TEXT, message_id TEXT);
CREATE INDEX IF NOT EXISTS feishu_delivery_queue ON feishu_deliveries(state,until,event_id);
-- 飞书来源由消息 ID 和聊天身份共同确定。HTTP 入口允许另一个聊天复用相同消息 ID。
CREATE VIEW IF NOT EXISTS feishu_sources AS
 SELECT i.message_id,c.sid AS chat_sid,c.chat_id FROM feishu_incoming i JOIN conversations c
 ON c.chat_id=json_extract(i.payload,'$.message.chat_id')
 AND c.chat_type=CASE json_extract(i.payload,'$.message.chat_type') WHEN 'p2p' THEN 'direct' ELSE 'group' END
 WHERE i.state='done';
"""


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


class FeishuGateway:
    def __init__(self, store, api):
        self.store, self.api = store, api
        self.router = Router(store)
        with store.connection() as db:
            db.executescript(SCHEMA)

    def receive(self, event):
        """SDK 回调只持久化。模型和发送操作在回调返回后异步执行。"""
        sender, message = event["sender"], event["message"]
        if sender["sender_type"] != "user" or message["chat_type"] not in ("p2p", "group"):
            return
        if message["message_type"] != "text":
            logger.info("已忽略非文本飞书消息 %s", message["message_id"])
            return
        with self.store.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO feishu_incoming(message_id,payload) VALUES(?,?)",
                (message["message_id"], pack(event)),
            )

    def route_one(self):
        """消息入队、原消息与任务的映射以及接收完成标记一起提交。"""
        with self.store.transaction() as db:
            self.sync_links(db)
            # 每个聊天只比较最早的未处理消息。等待引用目标时保持本聊天顺序，其他聊天仍能投递。
            row = db.execute("""WITH heads AS (
                SELECT rowid AS seq,message_id,payload,
                       row_number() OVER (PARTITION BY json_extract(payload,'$.message.chat_id')
                                          ORDER BY rowid) AS position
                FROM feishu_incoming WHERE state='ready')
                SELECT message_id,payload FROM heads h WHERE position=1 AND NOT EXISTS (
                    SELECT 1 FROM feishu_sources f JOIN routing_inputs r
                    ON r.chat_sid=f.chat_sid AND r.message_id=f.message_id
                    WHERE f.message_id=json_extract(h.payload,'$.message.parent_id')
                      AND f.chat_id=json_extract(h.payload,'$.message.chat_id') AND r.state='pending')
                ORDER BY seq LIMIT 1""").fetchone()
            if not row:
                return False
            event = json.loads(row["payload"])
            message = event["message"]
            try:
                normalized = self.normalize(db, event)
            except (ValueError, KeyError, TypeError):
                # 在领取消息的同一事务内标记格式错误，避免误标记另一条已被并发处理的消息。
                db.execute("UPDATE feishu_incoming SET state='failed',error='消息格式无效' WHERE message_id=?",
                           (row["message_id"],))
                logger.warning("飞书消息 %s 格式无效，已保存失败标记", row["message_id"])
                return True
            response = self.router.accept_message(db, normalized)
            if "task_id" in response:
                db.execute("INSERT INTO feishu_links VALUES(?,?,?)",
                           (message["message_id"], message["chat_id"], response["task_id"]))
            db.execute("UPDATE feishu_incoming SET state='done' WHERE message_id=?", (row["message_id"],))
            logger.info("飞书消息 %s 已处理，动作 %s", row["message_id"], response["action"])
            return True

    @staticmethod
    def sync_links(db):
        """模型决定与退回重分配完成后，从路由事实更新飞书消息映射。"""
        # 退回后可能以闲聊或澄清结束，届时没有新目标覆盖旧映射。只移除失去归属的入站消息映射。
        db.execute("""DELETE FROM feishu_links WHERE message_id IN (
                      SELECT f.message_id FROM feishu_sources f JOIN routing_inputs r
                      ON r.chat_sid=f.chat_sid AND r.message_id=f.message_id
                      WHERE r.state!='assigned' AND r.excluded!='[]')""")
        db.execute("""INSERT INTO feishu_links(message_id,chat_id,task_id)
                      SELECT r.message_id,f.chat_id,r.task_sid FROM routing_inputs r
                      JOIN feishu_sources f ON f.message_id=r.message_id AND f.chat_sid=r.chat_sid
                      WHERE r.state='assigned'
                      ON CONFLICT(message_id) DO UPDATE SET task_id=excluded.task_id
                      WHERE feishu_links.task_id!=excluded.task_id""")

    def normalize(self, db, event):
        message = event["message"]
        text = json.loads(message["content"])["text"]
        mentions = message.get("mentions") or []
        addressed = any(item["id"].get("open_id") == self.api.bot_id for item in mentions)
        for item in mentions:
            # 将飞书占位符恢复为模型可读的名称，是否触发任务使用机器人的 open_id 判定。
            text = text.replace(item["key"], "@" + item["name"])
        link = db.execute(
            "SELECT task_id FROM feishu_links WHERE message_id=? AND chat_id=?",
            (message.get("parent_id"), message["chat_id"]),
        ).fetchone()
        return Message(
            message_id=message["message_id"], chat_id=message["chat_id"],
            chat_type="direct" if message["chat_type"] == "p2p" else "group",
            sender_id=event["sender"]["sender_id"]["open_id"], text=text,
            source="feishu", at=datetime.fromtimestamp(int(message["create_time"]) / 1000, timezone.utc),
            meta={"parentId": message.get("parent_id"), "rootId": message.get("root_id"),
                  "threadId": message.get("thread_id")},
            mentions_agent=addressed, reply_to_task_id=link[0] if link else None,
        ).model_dump(mode="json")

    def deliver_one(self):
        # 仅对飞书来源的轮次交付最终事件。内部 API 和 SSE 使用同一份已提交结果。
        with self.store.transaction() as db:
            self.sync_links(db)
            event = db.execute(
                """SELECT e.id,e.kind,e.body,r.message_id FROM events e
                   JOIN turns t ON t.id=json_extract(e.body,'$.turn_id')
                   JOIN routing_inputs r ON r.id=json_extract(t.prompt,'$.trigger_id')
                   JOIN feishu_sources f ON f.message_id=r.message_id AND f.chat_sid=r.chat_sid
                   WHERE e.kind IN ('task.succeeded','task.failed')
                     AND r.task_sid=t.sid AND r.task_sid=json_extract(e.body,'$.task_id')
                     AND coalesce(json_extract(e.body,'$.result.silent'),0)=0
                     AND NOT EXISTS(SELECT 1 FROM feishu_deliveries d WHERE d.event_id=e.id)
                   UNION ALL
                   SELECT e.id,e.kind,e.body,f.message_id FROM events e
                   JOIN feishu_sources f ON f.chat_sid=e.sid AND f.message_id=json_extract(e.body,'$.message_id')
                   WHERE e.kind='message.reply'
                     AND NOT EXISTS(SELECT 1 FROM feishu_deliveries d WHERE d.event_id=e.id)
                   ORDER BY e.id LIMIT 1"""
            ).fetchone()
            if event:
                data = json.loads(event["body"])
                if event["kind"] == "message.reply":
                    text = data["text"]
                elif event["kind"] == "task.succeeded":
                    text = data["result"]["reply"]
                else:
                    text = "任务执行失败，请稍后重试。"
                db.execute(
                    "INSERT INTO feishu_deliveries(event_id,request_id,reply_to,text) VALUES(?,?,?,?)",
                    (event["id"], str(uuid.uuid4()), event["message_id"], text),
                )
            # 领取与重领都递增代次，网络请求放在事务外，迟到响应不能覆盖新投递者。
            now = time.time()
            row = db.execute(
                """UPDATE feishu_deliveries SET state='running',epoch=epoch+1,until=?
                   WHERE event_id=(SELECT event_id FROM feishu_deliveries
                     WHERE state IN ('ready','running') AND until<=? ORDER BY event_id LIMIT 1)
                   RETURNING *""", (now + 60, now)
            ).fetchone()
        if not row:
            return False
        try:
            message_id = self.api.reply(row["reply_to"], row["text"], row["request_id"])
        except Exception as exc:
            # 失败信息只记录异常类型，避免把网络认证头或原始服务响应带到日志里。
            with self.store.transaction() as db:
                db.execute(
                    """UPDATE feishu_deliveries SET state='ready',until=?,error=?
                       WHERE event_id=? AND epoch=? AND state='running'""",
                    (time.time() + min(2 ** min(row["epoch"], 6), 60), type(exc).__name__, row["event_id"], row["epoch"]),
                )
            logger.warning("飞书回复暂未送达，事件 %s，%s", row["event_id"], type(exc).__name__)
            return False
        with self.store.transaction() as db:
            changed = db.execute(
                """UPDATE feishu_deliveries SET state='done',message_id=?,error=NULL
                   WHERE event_id=? AND epoch=? AND state='running' AND until>?""",
                (message_id, row["event_id"], row["epoch"], time.time()),
            ).rowcount
            if changed:
                # 已发送的机器人回复也是可引用的原文，与确认标记在同一事务写入。
                source = db.execute("""SELECT f.chat_sid,f.chat_id,c.chat_type FROM feishu_sources f
                                       JOIN conversations c ON c.sid=f.chat_sid WHERE f.message_id=?""",
                                    (row["reply_to"],)).fetchone()
                parent = read_message(db, source["chat_sid"], row["reply_to"], "feishu")
                at = message_time(None)
                # 出站回复允许长于用户入站文本，内容沿用已持久化的投递正文。
                outgoing = {"message_id": message_id, "chat_type": source["chat_type"],
                            "chat_id": source["chat_id"], "sender_id": self.api.bot_id,
                            "source": "feishu", "at": at, "text": row["text"],
                            "meta": {"parentId": row["reply_to"],
                                     "rootId": parent["meta"]["rootId"] or row["reply_to"],
                                     "threadId": parent["meta"]["threadId"]}}
                db.execute("""INSERT OR IGNORE INTO chat_messages(sid,message_id,source,at,payload,response)
                              VALUES(?,?,?,?,?,?)""", (source["chat_sid"], message_id, "feishu", at,
                              pack(outgoing), pack({"action": "sent", "event_id": row["event_id"]})))
                # 回复机器人的答复时，也能定位到原任务。此映射与交付完成标记共同持久化。
                original = db.execute("SELECT chat_id,task_id FROM feishu_links WHERE message_id=?", (row["reply_to"],)).fetchone()
                if original:
                    db.execute("INSERT OR IGNORE INTO feishu_links VALUES(?,?,?)", (message_id, *original))
                logger.info("飞书回复已送达，事件 %s", row["event_id"])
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


def run_feishu(store, app_id, app_secret):
    import lark_oapi as lark

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    gateway = FeishuGateway(store, FeishuAPI(app_id, app_secret))

    def receive(data):
        gateway.receive(json.loads(lark.JSON.marshal(data.event)))

    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(receive).build()
    stopping = threading.Event()
    processor = threading.Thread(target=gateway.process, args=(stopping,), daemon=True)
    processor.start()
    try:
        # 使用官方 SDK 的重连及事件应答。主线程保持长连接，独立线程处理持久化队列。
        logger.info("飞书接入正在启动，消息会保存到 %s", store.path)
        lark.ws.Client(app_id, app_secret, event_handler=handler, log_level=lark.LogLevel.INFO).start()
    finally:
        stopping.set()
        processor.join(timeout=15)
