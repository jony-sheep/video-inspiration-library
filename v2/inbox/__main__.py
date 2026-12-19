"""Run the inbox locally, or start the relay and archive host independently."""

import argparse
import os
from pathlib import Path
import secrets
import threading
import webbrowser

from .worker import Worker, WorkerError


def poll(worker, stop, seconds):
    failures = 0
    while not stop.is_set():
        try:
            got = worker.run_once()
        except WorkerError as error:
            failures += 1
            if error.deferred and failures == 1:
                # The relay has delayed this item already. Try the next one now.
                # Repeated failures still back off to avoid flooding a damaged store.
                print(f"单条归档暂缓 · {error}", flush=True)
                continue
            if failures <= 2 or failures % 10 == 0:
                print(f"归档暂缓 · {error}", flush=True)
            stop.wait(min(300, seconds * 2 ** min(5, failures)))
        else:
            failures = 0
            if got:
                print("已校验并归档一条收藏", flush=True)
            else:
                stop.wait(seconds)


def read_key(name):
    value = os.environ.get(name, "")
    if len(value) < 32 or not value.isascii() or not value.isprintable() or " " in value:
        raise SystemExit(f"请设置 {name}，使用至少 32 位的独立随机凭据")
    return value


def serve(args):
    import uvicorn
    from .store import Store
    from .server import create_app

    local = args.mode == "local"
    if local:
        code = secrets.token_urlsafe(32) if not args.no_open else None
        phone, archive = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    else:
        code = None
        phone, archive = read_key("INBOX_PHONE_KEY"), read_key("INBOX_WORKER_KEY")
    store = Store(args.root / "relay")
    app = create_app(store, phone, archive, launch_code=code)
    url = f"http://127.0.0.1:{args.port}"
    config = uvicorn.Config(app, host="127.0.0.1", port=args.port, access_log=False,
                            proxy_headers=False, server_header=False, log_level="warning",
                            lifespan="off", ws="none", timeout_keep_alive=5)
    server = uvicorn.Server(config)
    stop = threading.Event()

    def on_start():
        while not server.started:
            if stop.wait(.1):
                return
        print(f"收件入口 {url}  ·  Ctrl+C 退出", flush=True)
        if not local:
            return
        print(f"归档目录 {args.root / 'archive'}", flush=True)
        if code:
            webbrowser.open_new_tab(url + "/start#" + code)
        if os.isatty(0):
            print("仅本机使用。如需重新连接，输入本次临时收件密钥（请勿转发）", flush=True)
            print(phone, flush=True)
        poll(Worker(url, archive, args.root / "archive"), stop, 2)

    listener = threading.Thread(target=on_start, daemon=True)
    listener.start()
    try:
        server.run()
    finally:
        stop.set()
        listener.join(timeout=3)


def main():
    parser = argparse.ArgumentParser(description="灵感经纬 · Alpha 1 收件箱")
    parser.add_argument("mode", choices=["local", "relay", "worker"])
    parser.add_argument("--root", type=Path, default=Path.home() / "VideoInspirationData")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true", help="本地模式不打开浏览器")
    parser.add_argument("--url", help="独立归档时的 HTTPS 收件服务根地址")
    parser.add_argument("--interval", type=int, default=60, help="独立归档轮询秒数")
    parser.add_argument("--once", action="store_true", help="独立归档仅处理一个任务")
    args = parser.parse_args()
    args.root = args.root.expanduser().resolve()
    if not 1 <= args.port <= 65535 or args.interval < 1:
        parser.error("端口或轮询间隔不正确")
    if args.mode == "worker":
        if not args.url:
            parser.error("独立归档需要 --url")
        worker = Worker(args.url, read_key("INBOX_WORKER_KEY"), args.root / "archive")
        if args.once:
            print("已归档" if worker.run_once() else "没有待归档的文件")
        else:
            poll(worker, threading.Event(), args.interval)
    else:
        serve(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except WorkerError as exc:
        raise SystemExit(str(exc)) from None
