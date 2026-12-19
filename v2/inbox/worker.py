"""Pull one relay job into a private local archive, then acknowledge the lease."""

import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID


_CHUNK = 1024 * 1024
_MAX_BYTES = 512 * _CHUNK
_EXTENSIONS = {
    ".mp4", ".webm", ".mkv", ".avi", ".mov", ".m4v", ".3gp",
    ".png", ".webp", ".jpg", ".jpeg", ".gif", ".heic", ".heif", ".avif",
    ".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac", ".opus", ".bin",
}


class WorkerError(RuntimeError):
    """Only these messages and reason codes may leave the archive host."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason
        self.deferred = False


class _LeaseLost(WorkerError):
    """A stale worker must not report an outcome for a reassigned job."""


def _require(condition):
    if not condition:
        raise WorkerError("other", "收件服务返回的数据不符合归档协议")


@contextmanager
def _archive_lock(root):
    """One writer per archive. The OS releases the lock on process exit."""
    with (root / ".worker.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise WorkerError("io", "另一归档进程正在使用此目录，或目录不支持锁定") from None
        yield


def _publish(part, final):
    """Both paths belong to this archive. Persist the rename before sending ack."""
    os.replace(part, final)
    if os.name == "posix":
        fd = os.open(final.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _worker_id(root):
    """Stable only for this archive. Called under its exclusive writer lock."""
    path = root / ".worker-id"
    if path.exists():
        with path.open("rb") as f:
            value = f.read(33)
        if not re.fullmatch(rb"[0-9a-f]{32}", value):
            raise WorkerError("io", "归档目录标识损坏，请检查 .worker-id")
        return value.decode("ascii")
    value = secrets.token_hex(16)
    temp = root / ".worker-id.tmp"
    with temp.open("wb") as f:
        f.write(value.encode("ascii"))
        f.flush()
        os.fsync(f.fileno())
    _publish(temp, path)
    return value


def _matches(path, size, sha, renew):
    if path.stat().st_size != size:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
            renew()
    return digest.hexdigest() == sha


class Worker:
    def __init__(self, base_url, token, root):
        try:
            url = urlsplit(base_url)
            self.host, self.port = url.hostname, url.port
        except ValueError:
            raise WorkerError("other", "收件服务地址无效") from None
        local = self.host in ("localhost", "127.0.0.1", "::1")
        if (not self.host or url.username is not None or url.query or url.fragment
                or url.path not in ("", "/") or not self.host.isascii()
                or not (url.scheme == "https" or (url.scheme == "http" and local))):
            raise WorkerError("other", "请使用 HTTPS 服务根地址，仅本机回环地址允许 HTTP")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise WorkerError("other", "缺少有效的归档凭据")
        self.https = url.scheme == "https"
        self.token = token
        self.root = Path(root)

    @contextmanager
    def _request(self, path, body=None, offset=0):
        # http.client does not follow redirects. Never forward a credential to a new host.
        connection = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        headers = {"Authorization": "Bearer " + self.token}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        if offset:
            headers["Range"] = f"bytes={offset}-"
        conn = connection(self.host, self.port, timeout=30)
        try:
            try:
                conn.request("POST" if body is not None else "GET", path, body=data, headers=headers)
                response = conn.getresponse()
            except (ConnectionError, TimeoutError):
                raise
            except OSError:
                # DNS, TLS and offline route errors are not archive disk failures.
                raise WorkerError("network", "无法连接收件服务，请检查网络和服务地址") from None
            if response.status in (401, 403):
                raise WorkerError("other", "归档凭据无效或权限不足")
            if response.status == 409:
                raise _LeaseLost("other", "归档租约已失效，将由收件服务重新分配")
            if response.status != 200 and not (offset and response.status == 206):
                raise WorkerError("network", f"收件服务返回 HTTP {response.status}")
            yield response
        except (http.client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError):
            raise WorkerError("network", "与收件服务的连接中断，等待重试") from None
        finally:
            conn.close()

    def _post(self, path, body):
        with self._request(path, body) as response:
            raw = response.read(65537)
        _require(len(raw) <= 65536)
        result = json.loads(raw)
        _require(isinstance(result, dict))
        return result

    def _download(self, remote, part, size, renew):
        offset = part.stat().st_size if part.exists() else 0
        if offset > size:
            offset = 0
        if offset == size:
            # A previous attempt may have stopped after writing the last byte.
            with part.open("r+b") as f:
                os.fsync(f.fileno())
            return
        with self._request(remote, offset=offset) as response:
            if response.status == 206:
                _require(response.getheader("Content-Range") == f"bytes {offset}-{size-1}/{size}")
            else:
                # Some gateways ignore Range. A full response must replace the prefix.
                offset = 0
            remaining = size - offset
            with part.open("ab" if offset else "wb") as f:
                while remaining:
                    # A slow connection may take minutes to fill a single MiB.
                    chunk = response.read1(min(remaining, _CHUNK))
                    if not chunk:
                        raise WorkerError("network", "素材传输中断，已保留下载进度")
                    f.write(chunk)
                    remaining -= len(chunk)
                    renew()
                if response.read(1):
                    raise WorkerError("checksum", "服务返回的文件超过声明大小")
                f.flush()
                os.fsync(f.fileno())

    def _store(self, item_id, slot, content, renew):
        name, size, sha = content["name"], content["size"], content["sha256"]
        _require(isinstance(name, str) and type(size) is int and 0 < size <= _MAX_BYTES)
        _require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha))
        directory = self.root / "objects" / sha[:2]
        directory.mkdir(parents=True, exist_ok=True)
        existing = next((p for p in directory.glob(sha + ".*") if p.suffix in _EXTENSIONS), None)
        if existing:
            if not _matches(existing, size, sha, renew):
                raise WorkerError("checksum", "已有原件校验失败，已保留现场并暂停本次归档")
            path = existing
        else:
            ext = Path(name).suffix.lower()
            path = directory / (sha + (ext if ext in _EXTENSIONS else ".bin"))
            part = self.root / "partial" / (sha + ".part")
            self._download(f"/api/inbox/{item_id}/{slot}", part, size, renew)
            if not _matches(part, size, sha, renew):
                part.unlink()
                raise WorkerError("checksum", "下载内容未通过校验，下一次将重新拉取")
            _publish(part, path)
        return {"name": name, "size": size, "sha256": sha,
                "path": path.relative_to(self.root).as_posix()}

    def _archive(self, item, renew):
        receipt = {key: item[key] for key in ("id", "url", "note", "created_at")}
        for slot in ("file", "voice"):
            data = item.get(slot)
            receipt[slot] = (None if slot == "voice" and data is None
                             else self._store(item["id"], slot, data, renew))
        path = self.root / "receipts" / (item["id"] + ".json")
        if path.exists():
            if json.loads(path.read_bytes()) != receipt:
                raise WorkerError("other", "收藏编号与已有归档记录冲突，未覆盖原记录")
        else:
            temp = path.with_suffix(".tmp")
            with temp.open("w", encoding="utf-8") as f:
                json.dump(receipt, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            renew()
            _publish(temp, path)
        return receipt

    def _process(self):
        started = monotonic()
        job = self._post("/api/jobs/claim", {"worker_id": _worker_id(self.root)})["job"]
        if job is None:
            return False
        uid, lease = job["id"], job["lease"]
        _require(isinstance(uid, str) and str(UUID(uid)) == uid)
        _require(isinstance(lease, str) and re.fullmatch("[0-9a-f]{32}", lease))
        endpoint = f"/api/jobs/{uid}"
        duration = job.get("lease_seconds", 0)  # Older relays lack /renew.
        _require(type(duration) is int and duration >= 0)
        remaining = job.get("remaining_seconds", duration)
        _require(type(remaining) is int and remaining >= 0)
        renew_at = started + min(remaining, duration) / 3

        def renew():
            # Only advancing work extends a lease. A stalled worker must time out.
            nonlocal renew_at
            now = monotonic()
            if duration and now >= renew_at:
                result = self._post(endpoint + "/renew", {"lease": lease})
                _require(result.get("ok") is True)
                renew_at = now + duration / 3

        try:
            item = job["item"]
            _require(item["id"] == uid)
            receipt = self._archive(item, renew)
        except _LeaseLost:
            raise
        except (WorkerError, OSError, TypeError, KeyError, ValueError) as error:
            reason = (error.reason if isinstance(error, WorkerError)
                      else "io" if isinstance(error, OSError) else "other")
            try:
                result = self._post(endpoint + "/fail", {"lease": lease, "reason": reason})
                if isinstance(error, WorkerError) and result.get("ok") is True:
                    error.deferred = True
            except (WorkerError, OSError, ValueError):
                pass  # Expiry will make the job eligible if the report could not be sent.
            raise
        # Once the receipt is durable, an ambiguous ack must never trigger a fail.
        ack = self._post(endpoint + "/ack", {
            "lease": lease, "sha256": receipt["file"]["sha256"],
            "voice_sha256": receipt["voice"]["sha256"] if receipt["voice"] else None,
        })
        _require(ack.get("ok") is True)
        return True

    def run_once(self):
        """Return False only when the queue is empty. All errors are sanitized."""
        try:
            for subdir in ("receipts", "partial"):
                (self.root / subdir).mkdir(parents=True, exist_ok=True)
            with _archive_lock(self.root):
                return self._process()
        except OSError:
            raise WorkerError("io", "归档读写失败，请检查目录权限和剩余空间") from None
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise WorkerError("other", "收件服务或本地归档记录格式无效") from None
