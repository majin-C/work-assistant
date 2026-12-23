"""启动完整聊天演示或单独运行某个角色。"""

import argparse
import importlib
import os
from pathlib import Path

from dotenv import load_dotenv

from .runtime import run_worker
from .store import Store


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("demo", "feishu", "init", "api", "pr-watch", "router-agent", "agent", "tool", "dream"))
    parser.add_argument("--db", required=True)
    parser.add_argument("--app", help="导出 run_turn 和/或 TOOLS 的 Python 模块")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--lease", type=float, default=10)
    parser.add_argument("--feishu", action="store_true", help="demo 同时启动飞书收发进程")
    parser.add_argument("--env-file", default=".env", help="本地凭证文件，默认读取当前目录的 .env")
    parser.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    env_file = Path(args.env_file).resolve()
    if not args.supervised:
        # 父进程加载一次本地配置。子进程使用监督器按角色分发的环境变量。
        load_dotenv(env_file)
    if args.role == "feishu" or args.feishu:
        if not all(os.environ.get(key, "").strip() for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET")):
            parser.error("请先在 .env 中设置 FEISHU_APP_ID 和 FEISHU_APP_SECRET")
    if not 0 < args.lease < float("inf"):
        parser.error("--lease 必须是正的有限秒数")
    if args.supervised:
        from .supervisor import watch_parent

        wake = watch_parent()
    if args.role == "demo":
        from .supervisor import demo_slots, supervise

        # 首次访问业务工作区时才调用本地 sbx，本机归档和消息统计可以独立运行。
        if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
            parser.error("请先设置 DEEPSEEK_API_KEY")
        store = Store(args.db, env_file=env_file)
        # 启动器只拉起常驻角色。两个池从独立的命令模板按需创建第一个进程。
        supervise(store, *demo_slots(store.path, args.port, args.lease, feishu=args.feishu, env_file=env_file))
        return
    store = Store(args.db, env_file=env_file)
    # 槽位只由启动器注入，不向业务工具的子进程继续传递。插件加载完成才标记 Worker 空闲。
    slot = os.environ.pop("SUPERAGENT_SLOT", None) if args.supervised else None
    if slot and args.role not in ("agent", "tool"):
        store.register_slot(slot, state="running" if args.role in ("api", "feishu", "pr-watch") else "idle")
    if args.role == "feishu":
        from .feishu import run_feishu

        try:
            run_feishu(store, os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"])
        except KeyboardInterrupt:
            pass
    elif args.role == "pr-watch":
        from .pr_review import watch

        watch(store)
    elif args.role == "api":
        import uvicorn
        from .api import create_app

        uvicorn.run(create_app(store, env_file=env_file), host="127.0.0.1", port=args.port)
    elif args.role == "router-agent":
        from .router_agent import run_turn

        run_worker(store, run_turn, lease_seconds=args.lease, queue="router")
    elif args.role == "dream":
        from .dream import run_scheduler

        run_scheduler(store, lease_seconds=args.lease)
    elif args.role in ("agent", "tool"):
        if not args.app:
            parser.error("worker 需要 --app 指定可导入的插件")
        plugin = importlib.import_module(args.app)
        if slot:
            store.register_slot(slot)
        # 只有受管的 Agent / Tool 才有派工管道，空闲时阻塞等待事件，超时自行退出。
        options = {"lease_seconds": args.lease, "wake": wake if slot else None}
        if args.role == "agent":
            run_worker(store, plugin.run_turn, **options)
        else:
            run_worker(store, tools=plugin.TOOLS, **options)


if __name__ == "__main__":
    main()
