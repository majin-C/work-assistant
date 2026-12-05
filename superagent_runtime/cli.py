"""启动完整聊天演示或单独运行某个角色。"""

import argparse
import importlib
import os

from dotenv import load_dotenv

from .runtime import run_worker
from .store import Store


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("demo", "feishu", "init", "api", "router-agent", "agent", "tool", "dream"))
    parser.add_argument("--db", required=True)
    parser.add_argument("--app", help="导出 run_turn 和/或 TOOLS 的 Python 模块")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--lease", type=float, default=10)
    parser.add_argument("--feishu", action="store_true", help="demo 同时启动飞书收发进程")
    parser.add_argument("--env-file", default=".env", help="本地凭证文件，默认读取当前目录的 .env")
    parser.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.supervised:
        # 父进程加载一次本地配置。子进程使用监督器按角色分发的环境变量。
        load_dotenv(args.env_file)
    if args.role == "feishu" or args.feishu:
        if not all(os.environ.get(key, "").strip() for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET")):
            parser.error("请先在 .env 中设置 FEISHU_APP_ID 和 FEISHU_APP_SECRET")
    if not 0 < args.lease < float("inf"):
        parser.error("--lease 必须是正的有限秒数")
    if args.supervised:
        from .supervisor import watch_parent

        watch_parent()
    if args.role == "demo":
        from .docker_tool import prepare_image
        from .supervisor import demo_slots, supervise

        # 启动前检查外部依赖，避免多个进程持续失败或接受无法执行的任务。
        if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
            parser.error("请先设置 DEEPSEEK_API_KEY")
        try:
            prepare_image()
        except RuntimeError as exc:
            parser.error(str(exc))
        supervise(demo_slots(Store(args.db).path, args.port, args.lease, feishu=args.feishu))
        return
    store = Store(args.db)
    if args.role == "feishu":
        from .feishu import run_feishu

        try:
            run_feishu(store, os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"])
        except KeyboardInterrupt:
            pass
    elif args.role == "api":
        import uvicorn
        from .api import create_app

        uvicorn.run(create_app(store), host="127.0.0.1", port=args.port)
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
        if args.role == "agent":
            run_worker(store, plugin.run_turn, lease_seconds=args.lease)
        else:
            run_worker(store, tools=plugin.TOOLS, lease_seconds=args.lease)


if __name__ == "__main__":
    main()
