"""Alpha 1. Separate mobile and worker credentials for one private workspace."""

import hmac
import json
from pathlib import Path
import secrets
import sqlite3
import time

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.routing import Route

from .store import CHUNK, LIMITS, Problem, Store, clean_id, require

WEB = Path(__file__).with_name("web")
TYPES = {"style.css": "text/css", "app.js": "text/javascript",
         "manifest.webmanifest": "application/manifest+json",
         "icon.svg": "image/svg+xml", "sw.js": "text/javascript"}


async def read_body(request, limit):
    length = request.headers.get("content-length")
    if length:
        require(length.isascii() and length.isdecimal() and len(length) < 15, "长度不正确")
        require(int(length) <= limit, "请求内容过大", 413)
    data = bytearray()
    async for part in request.stream():
        require(len(data) + len(part) <= limit, "请求内容过大", 413)
        data.extend(part)
    return data


async def packet(request):
    raw = await read_body(request, 65536)
    try:
        value = json.loads(raw or b"{}")
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf8")
    except (ValueError, RecursionError):
        raise Problem(400, "请检查 JSON 数据") from None
    require(isinstance(value, dict), "需要一个 JSON 对象")
    return value


def create_app(store: Store, mobile_key: str, worker_key: str, *, launch_code=None):
    if mobile_key == worker_key or any(len(k) < 32 or not k.isascii() for k in (mobile_key, worker_key)):
        raise ValueError("收件和归档必须使用两枚不同的强随机凭据")
    mobile = ("Bearer " + mobile_key).encode()
    worker = ("Bearer " + worker_key).encode()
    expires = time.monotonic() + 120

    def authorize(request, role="mobile"):
        given = request.headers.get("authorization", "").encode("latin-1")
        allowed = (role != "worker" and hmac.compare_digest(given, mobile)) or (
            role != "mobile" and hmac.compare_digest(given, worker))
        require(allowed, "收件密钥无效或无权执行该操作", 401)

    async def index(request):
        return FileResponse(WEB / "index.html", media_type="text/html")

    async def static(request):
        name = request.path_params["name"]
        require(name in TYPES and (WEB / name).is_file(), "找不到资源", 404)
        return FileResponse(WEB / name, media_type=TYPES[name])

    async def local_start(request):
        nonlocal launch_code
        # Used only by the loopback launcher. The secret in the fragment never
        # enters an HTTP request URL. It is redeemed once, via a small POST.
        require(launch_code and time.monotonic() < expires, "请重新启动本地入口", 403)
        if request.method == "GET":
            return HTMLResponse("""<!doctype html><meta charset=utf-8><title>灵感经纬</title>
                <p>正在连接本机收件箱…</p><script src="/pair.js"></script>""")
        value = (await packet(request)).get("code")
        require(launch_code and isinstance(value, str) and value.isascii()
                and secrets.compare_digest(value, launch_code), "配对码已过期", 403)
        launch_code = None
        return JSONResponse({"token": mobile_key})

    async def pair_js(request):
        return FileResponse(WEB / "pair.js", media_type="text/javascript")

    async def inbox(request):
        authorize(request)
        if request.method == "POST":
            result = await run_in_threadpool(store.create, await packet(request))
            return JSONResponse(result)
        items = await run_in_threadpool(store.recent)
        return JSONResponse({"items": items, "limit_bytes": LIMITS["file"]})

    async def item(request):
        authorize(request)
        uid = clean_id(request.path_params["uid"])
        return JSONResponse(await run_in_threadpool(store.get, uid))

    async def asset(request):
        read = request.method in ("GET", "HEAD")
        authorize(request, "either" if read else "mobile")
        uid, slot = clean_id(request.path_params["uid"]), request.path_params["slot"]
        if request.method == "POST":
            if slot == "attach":
                return JSONResponse(await run_in_threadpool(store.attach, uid, await packet(request)))
            if slot == "retry":
                return JSONResponse(await run_in_threadpool(store.retry, uid))
            raise Problem(404, "没有这个操作")
        require(slot in LIMITS, "附件不存在", 404)
        if read:
            path, name = await run_in_threadpool(store.download, uid, slot)
            return FileResponse(path, filename=name, media_type="application/octet-stream")
        start = request.query_params.get("offset", "")
        require(start.isascii() and start.isdecimal() and len(start) <= 10, "请提供上传位置")
        chunk = await read_body(request, CHUNK)
        reset = request.query_params.get("reset_from")
        if reset is not None:
            require(reset.isascii() and reset.isdecimal() and len(reset) <= 10, "原位置无效")
            reset = int(reset)
        generation = request.headers.get("x-upload-id")
        return JSONResponse(await run_in_threadpool(store.put, uid, slot, int(start), chunk, reset, generation))

    async def jobs(request):
        authorize(request, "worker")
        body = await packet(request)
        if "uid" not in request.path_params:
            return JSONResponse({"job": await run_in_threadpool(store.claim, body.get("worker_id"))})
        uid, action = clean_id(request.path_params["uid"]), request.path_params["action"]
        if action == "renew":
            return JSONResponse(await run_in_threadpool(store.renew, uid, body))
        require(action in ("ack", "fail"), "没有这个操作", 404)
        return JSONResponse(await run_in_threadpool(store.finish, uid, body, action == "ack"))

    async def on_error(request, exc):
        if isinstance(exc, Problem):
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        return JSONResponse({"error": "存储暂时不可用，原编号已保留，请稍后重试"}, status_code=503)

    app = Starlette(routes=[
        Route("/", index),
        Route("/start", local_start, methods=["GET", "POST"]),
        Route("/pair.js", pair_js),
        Route("/api/inbox", inbox, methods=["GET", "POST"]),
        Route("/api/inbox/{uid}", item),
        Route("/api/inbox/{uid}/{slot}", asset, methods=["GET", "PUT", "POST"]),
        Route("/api/jobs/claim", jobs, methods=["POST"]),
        Route("/api/jobs/{uid}/{action}", jobs, methods=["POST"]),
        Route("/{name}", static),
    ], exception_handlers={Problem: on_error, OSError: on_error, sqlite3.Error: on_error})
    app.router.redirect_slashes = False
    return Headers(app)


class Headers:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def safe(message):
            if message["type"] == "http.response.start":
                message["headers"].extend([
                    (b"cache-control", b"no-store"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"content-security-policy", b"default-src 'self'; style-src 'self' 'unsafe-inline'; "
                     b"img-src 'self' data: blob:; media-src 'self' blob:; object-src 'none'; "
                     b"base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
                ])
            await send(message)
        await self.app(scope, receive, safe)
