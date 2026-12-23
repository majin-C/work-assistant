"""本机 HTTP 接口。事件游标直接使用已提交事件的递增 ID。"""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Path as RoutePath, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from filelock import Timeout
from starlette.concurrency import run_in_threadpool

from .dashboard import (SessionRole, TaskState, execution_overview, process_overview, session_list,
                        task_board, task_detail, task_list)
from .dashboard_bindings import BindingChange, overview, repository_choices, save_binding
from .dashboard_github import DashboardGithubLogin
from .dashboard_memory import PublicationPreview, enqueue_dream, memory_overview, preview_candidate, publish_candidate
from .dashboard_model import ModelUpdate, model_settings, save_model_settings
from .github_access import GithubCommandError
from .memory import CANDIDATE_ID
from .messages import ChatType, Message
from .router import Router
from .store import Store
from .system_prompt import SystemPromptUpdate, WORKER_PROMPT_PATH, save_worker_prompt, worker_prompt_record


def _local_dashboard(request, section, *, write=False):
    """本机看板的敏感读取和写入限定为自身来源，写入使用 JSON。"""
    url = request.url
    origin = request.headers.get("origin")
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    if url.hostname not in ("127.0.0.1", "localhost", "::1") or (
            origin and origin != f"{url.scheme}://{url.netloc}"):
        raise HTTPException(403, f"请在本机看板操作 {section}")
    if write and media_type != "application/json":
        raise HTTPException(415, f"{section} 操作需要 JSON 请求")


def create_app(store: Store, *, env_file=".env", system_prompt_file=WORKER_PROMPT_PATH):
    github_login = DashboardGithubLogin(store.path)
    env_path = Path(env_file).resolve()
    # 让 API 的路由与看板写入使用同一个配置源。
    store.env_file = env_path

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            # 服务退出时结束仍在等待用户确认的 gh 进程。
            github_login.close()

    app = FastAPI(title="SuperAgent Router", lifespan=lifespan)
    router = Router(store)
    assets = Path(__file__).with_name("dashboard_assets")
    app.mount("/dashboard/assets", StaticFiles(directory=assets), name="dashboard-assets")

    @app.get("/dashboard", include_in_schema=False)
    def dashboard():
        # 入口决定脚本和样式的版本。浏览器不能按不同任务链接缓存旧入口，否则新版 API
        # 已返回工具错误，已有链接仍可能展示旧下拉框。静态资源继续按各自版本缓存。
        return FileResponse(assets / "index.html", media_type="text/html", headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/bindings")
    def binding_overview(request: Request):
        _local_dashboard(request, "仓库管理")
        try:
            return JSONResponse(overview(store), headers={"Cache-Control": "no-store"})
        except (ValueError, OSError):
            raise HTTPException(422, "无法读取会话绑定，请检查配置文件。") from None

    @app.get("/api/dashboard/repositories")
    def list_repositories(request: Request):
        _local_dashboard(request, "仓库管理")
        try:
            return JSONResponse(repository_choices(store), headers={"Cache-Control": "no-store"})
        except GithubCommandError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.post("/api/dashboard/bindings")
    async def update_binding(request: Request):
        # 验收命令可在任务沙箱内执行，因此仅允许本机同源看板写入。
        _local_dashboard(request, "仓库管理", write=True)
        try:
            change = BindingChange.model_validate(await request.json())
        except ValueError:
            raise HTTPException(422, "请检查会话和仓库配置，选填的验收命令不能超过 4000 个字符。") from None
        try:
            return await run_in_threadpool(save_binding, store, change)
        except (Timeout, OSError, UnicodeError):
            raise HTTPException(409, "配置文件暂时无法保存，请稍后重试。") from None
        except (ValueError, GithubCommandError) as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/dashboard/github")
    def dashboard_github(request: Request):
        _local_dashboard(request, "GitHub")
        return JSONResponse(github_login.status(), headers={"Cache-Control": "no-store"})

    @app.post("/api/dashboard/github/login")
    def dashboard_github_login(request: Request):
        _local_dashboard(request, "GitHub", write=True)
        return JSONResponse(github_login.start(), headers={"Cache-Control": "no-store"})

    @app.post("/api/dashboard/github/logout")
    def dashboard_github_logout(request: Request):
        _local_dashboard(request, "GitHub", write=True)
        try:
            github_login.logout()
        except GithubCommandError as error:
            raise HTTPException(409, str(error)) from None
        return JSONResponse({"state": "signed_out"}, headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/model")
    def dashboard_model_settings(request: Request):
        _local_dashboard(request, "模型配置")
        try:
            result = model_settings(env_path)
        except (OSError, UnicodeError):
            raise HTTPException(500, "无法读取模型配置文件。") from None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/dashboard/model")
    async def dashboard_save_model(request: Request):
        _local_dashboard(request, "模型配置", write=True)
        try:
            # FastAPI 的默认字段错误会回显原始输入。手动校验避免把密钥放回响应。
            update = ModelUpdate.model_validate(await request.json())
        except ValueError:
            raise HTTPException(422, "请检查模型名称、API 地址和 API Key 的格式。") from None
        try:
            result = await run_in_threadpool(save_model_settings, env_path, update)
        except UnicodeError:
            raise HTTPException(500, "模型配置文件无法读取。") from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        except Timeout:
            raise HTTPException(409, "模型配置正在保存，请稍后重试。") from None
        except OSError:
            raise HTTPException(500, "无法写入模型配置文件。") from None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/system-prompt")
    def dashboard_system_prompt(request: Request):
        """直接读取 AGENTS.md 的当前正文，供本机约束信息页面编辑。"""
        _local_dashboard(request, "System Prompt")
        try:
            result = worker_prompt_record(system_prompt_file)
        except (OSError, UnicodeError, ValueError):
            raise HTTPException(500, "无法读取 AGENTS.md 中的 Worker 系统提示词。") from None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/dashboard/system-prompt")
    async def dashboard_save_system_prompt(request: Request):
        """保存唯一的 Worker 提示词；格式错误只返回通用提示，不回显用户正文。"""
        _local_dashboard(request, "System Prompt", write=True)
        try:
            update = SystemPromptUpdate.model_validate(await request.json())
        except ValueError:
            raise HTTPException(422, "系统提示词不能为空，且不能超过 100000 个字符。") from None
        try:
            result = await run_in_threadpool(save_worker_prompt, update.content, system_prompt_file)
        except (OSError, UnicodeError):
            raise HTTPException(500, "无法保存 AGENTS.md 中的 Worker 系统提示词。") from None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/tasks")
    def dashboard_tasks(state: TaskState | None = None, limit: int = Query(20, ge=1, le=100),
                        offset: int = Query(0, ge=0, lt=2**63)):
        # 浏览器每次读取 SQLite 中已提交的最新状态，禁止 HTTP 缓存复用旧响应。
        return JSONResponse(task_list(store, state, limit, offset), headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/tasks/{task_id}")
    def dashboard_task(task_id: str, turn: int | None = Query(None, ge=1, lt=2**63)):
        detail = task_detail(store, task_id, turn)
        if detail is None:
            raise HTTPException(404, "找不到该任务或轮次")
        return JSONResponse(detail, headers={"Cache-Control": "no-store"})

    @app.post("/api/dashboard/tasks/{task_id}/{action}")
    def control_task(request: Request, task_id: str, action: Literal["pause", "continue"]):
        # 与失败续跑分开，暂停和继续不改动已保存的模型回复、工具结果或轮次编号。
        _local_dashboard(request, "任务控制", write=True)
        try:
            with store.transaction() as db:
                state = store.set_task_paused(db, task_id, action == "pause")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"state": state}

    @app.post("/api/dashboard/tasks/{task_id}/turns/{turn}/resume", status_code=202)
    def resume_model_turn(request: Request, task_id: str, turn: int = RoutePath(ge=1, lt=2**63),
                          epoch: int = Query(ge=1, lt=2**63)):
        # POST 只恢复与本机页面所见代次一致的失败步骤，GET 和页面轮询不会派发任务。
        _local_dashboard(request, "任务续跑", write=True)
        try:
            with store.transaction() as db:
                store.resume_model_turn(db, task_id, turn, epoch)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return {"task_id": task_id, "turn_id": turn, "state": "ready"}

    @app.get("/api/dashboard/board")
    def dashboard_board(state: TaskState | None = None, limit: int = Query(20, ge=1, le=100),
                        offset: int = Query(0, ge=0, lt=2**63)):
        return JSONResponse(task_board(store, state, limit, offset), headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/processes")
    def dashboard_processes(request: Request):
        # PID 和当前任务仅供本机查看，不允许跨站读取或缓存过期的进程状态。
        _local_dashboard(request, "进程状态")
        return JSONResponse(process_overview(store), headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/execution")
    def dashboard_execution(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, lt=2**63)):
        return JSONResponse(execution_overview(store, limit, offset), headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/sessions")
    def dashboard_sessions(role: SessionRole | None = None, sid: str | None = None,
                           limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, lt=2**63),
                           archived: bool = False):
        result = session_list(store, role, limit, offset, sid, archived=archived)
        if result is None:
            raise HTTPException(404, "找不到该 Session")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/dashboard/sessions/{sid}/{action}")
    def dashboard_session_archive(request: Request, sid: str, action: Literal["archive", "restore"]):
        _local_dashboard(request, "Session", write=True)
        try:
            archived_at = store.set_session_archived(sid, action == "archive")
        except KeyError:
            raise HTTPException(404, "找不到该 Session") from None
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return JSONResponse({"archived_at": archived_at}, headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/memory")
    def dashboard_memory():
        return JSONResponse(jsonable_encoder(memory_overview(store)), headers={"Cache-Control": "no-store"})

    @app.post("/api/dashboard/memory/dream", status_code=202)
    def dashboard_dream(request: Request, _body: dict):
        _local_dashboard(request, "Memory", write=True)
        return enqueue_dream(store)

    @app.get("/api/dashboard/memory/candidates/{candidate_id}/preview")
    def dashboard_memory_preview(candidate_id: str = RoutePath(pattern=f"^{CANDIDATE_ID}$")):
        try:
            return JSONResponse(jsonable_encoder(preview_candidate(store, candidate_id)),
                                headers={"Cache-Control": "no-store"})
        except FileNotFoundError:
            raise HTTPException(404, "找不到待处理候选") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/dashboard/memory/candidates/{candidate_id}/publish")
    def dashboard_memory_publish(request: Request, expected: PublicationPreview,
                                 candidate_id: str = RoutePath(pattern=f"^{CANDIDATE_ID}$")):
        _local_dashboard(request, "Memory", write=True)
        try:
            publish_candidate(store, candidate_id, expected)
        except FileNotFoundError:
            raise HTTPException(404, "候选已不在待处理列表，请刷新") from None
        except Timeout:
            raise HTTPException(409, "Dream 正在发布，请稍后重试") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "published"}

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
