"""本机 HTTP 接口。事件游标直接使用已提交事件的递增 ID。"""

import asyncio
import json

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .messages import ChatType, Message
from .router import Router
from .store import Store


def create_app(store: Store):
    app = FastAPI(title="SuperAgent Router")
    router = Router(store)

    @app.post("/messages", status_code=202)
    def submit(msg: Message):
        try:
            return router.accept(msg.model_dump(mode="json"))
        except KeyError:
            raise HTTPException(404, "当前聊天中没有该任务") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/conversations/{chat_type}/{chat_id:path}/tasks/{task_id}/snapshot")
    def task_snapshot(chat_type: ChatType, chat_id: str, task_id: str):
        # 快照与 SSE 使用同一个聊天范围，任务 ID 属于其他聊天时同样返回 404。
        sid = router.conversation(chat_type, chat_id)
        snapshot = store.task_snapshot(sid, task_id) if sid else None
        if snapshot is None:
            raise HTTPException(404, "当前聊天中没有该任务")
        return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})

    @app.get("/conversations/{chat_type}/{chat_id:path}/events")
    async def events(chat_type: ChatType, chat_id: str, request: Request, after: str = "0"):
        try:
            cursor = int(request.headers.get("last-event-id", after))
            if not 0 <= cursor < 2**63:
                raise ValueError()
        except ValueError:
            raise HTTPException(400, "事件游标须在 SQLite 的非负整数范围内") from None
        sid = await run_in_threadpool(router.conversation, chat_type, chat_id)
        if not sid:
            raise HTTPException(404, "未知聊天会话")

        async def stream():
            # 先回放已有事件，再持续追读；断线只结束订阅，不取消后台工作。
            nonlocal cursor
            yield ": connected\n\n"
            while not await request.is_disconnected():
                batch = await run_in_threadpool(store.events, sid, cursor)
                for item in batch:
                    cursor = item["id"]
                    yield f"id: {cursor}\nevent: {item['kind']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"
                if not batch:
                    await asyncio.sleep(0.1)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    return app
