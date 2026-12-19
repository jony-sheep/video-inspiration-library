"""Single-workspace relay. Files are private; only committed offsets are visible."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import UUID

MIB = 1024 * 1024
CHUNK = 4 * MIB
LIMITS = {"file": 512 * MIB, "voice": 10 * MIB}
EXT = {
    "file": set("mp4 m4v mov webm mkv avi heic heif jpg jpeg png webp gif".split()),
    "voice": set("webm ogg wav m4a mp3 mp4 aac".split()),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY, created_at INTEGER NOT NULL, request TEXT NOT NULL,
    url TEXT NOT NULL, note TEXT NOT NULL, status TEXT NOT NULL,
    lease TEXT, expires_at INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
    next_at INTEGER NOT NULL DEFAULT 0, reason TEXT
);
CREATE INDEX IF NOT EXISTS item_queue ON items(status,next_at,expires_at);
CREATE TABLE IF NOT EXISTS active_claims (
    worker TEXT PRIMARY KEY, item TEXT NOT NULL UNIQUE REFERENCES items(id),
    lease TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assets (
    item TEXT NOT NULL REFERENCES items(id), slot TEXT NOT NULL,
    name TEXT NOT NULL, size INTEGER NOT NULL, expected TEXT,
    offset INTEGER NOT NULL DEFAULT 0, digest TEXT, path TEXT NOT NULL,
    PRIMARY KEY(item,slot), CHECK(offset>=0 AND offset<=size)
);
CREATE INDEX IF NOT EXISTS by_digest ON assets(digest);
CREATE TABLE IF NOT EXISTS chunk_checks (
    item TEXT NOT NULL, slot TEXT NOT NULL, hashes TEXT NOT NULL,
    PRIMARY KEY(item,slot), FOREIGN KEY(item,slot) REFERENCES assets(item,slot)
);
PRAGMA user_version=1;
"""


class Problem(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require(ok, message, status=400):
    if not ok:
        raise Problem(status, message)


def clean_id(value):
    try:
        if isinstance(value, str) and str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise Problem(400, "收藏编号应为标准 UUID")


def text(value, limit):
    require(isinstance(value, str) and len(value) <= limit and "\0" not in value,
            f"请输入不超过 {limit} 字的文本")
    return value.strip()


def metadata(slot, value):
    require(isinstance(value, dict), "缺少文件信息")
    name = text(value.get("name"), 255)
    require(not re.search(r'[/\\:\x00-\x1f]', name), "请使用不带路径的文件名")
    require(Path(name).suffix.lower()[1:] in EXT[slot], "暂不支持这个文件格式")
    size = value.get("size")
    require(type(size) is int and 0 < size <= LIMITS[slot],
            f"文件不能为空，最大 {LIMITS[slot] // MIB} MiB", 413)
    sha = value.get("sha256") or None
    require(sha is None or (isinstance(sha, str) and re.fullmatch("[a-f0-9]{64}", sha)),
            "校验值格式不正确")
    info = {"name": name, "size": size, "sha256": sha}
    checks = value.get("chunk_sha256")
    if checks is not None:
        require(sha is None and isinstance(checks, list) and len(checks) == (size + CHUNK - 1) // CHUNK
                and all(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h) for h in checks),
                "分块校验值不正确")
        info["chunk_sha256"] = checks
    return info


def upload_id(asset):
    # Resetting a legacy upload rotates its staging path. Stale tabs must not append to it.
    return hashlib.sha256(asset["path"].encode()).hexdigest()


def verify_file(f, expected, checks):
    if not checks:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
        return sha, expected is not None and expected != sha
    # Read committed chunks back too, including those from previous sessions.
    digest = hashlib.sha256()
    for check in checks:
        block = f.read(CHUNK)
        if hashlib.sha256(block).hexdigest() != check:
            return None, True
        digest.update(block)
    return digest.hexdigest(), False


class Store:
    def __init__(self, root, *, clock=time.time, lease_seconds=900):
        self.root = Path(root).resolve()
        self.files = self.root / "payloads"
        self.files.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.clock = clock
        self.lease_seconds = lease_seconds
        with self.db() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise RuntimeError("数据版本不兼容，请先恢复匹配的程序版本")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.root / "relay.sqlite3", timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def _row(db, uid):
        row = db.execute("SELECT * FROM items WHERE id=?", (uid,)).fetchone()
        require(row, "没有这个收件编号", 404)
        return row

    @staticmethod
    def _asset(db, uid, slot):
        row = db.execute("""SELECT * FROM assets LEFT JOIN chunk_checks USING(item,slot)
                            WHERE item=? AND slot=?""", (uid, slot)).fetchone()
        require(row, "没有这个附件", 404)
        return row

    @staticmethod
    def _add(db, uid, slot, info):
        # Physical names are generated locally, never supplied by the sender.
        db.execute("INSERT INTO assets(item,slot,name,size,expected,path) VALUES(?,?,?,?,?,?)",
                   (uid, slot, info["name"], info["size"], info["sha256"], secrets.token_hex(24)))
        if "chunk_sha256" in info:
            db.execute("INSERT INTO chunk_checks VALUES(?,?,?)",
                       (uid, slot, json.dumps(info["chunk_sha256"])))

    def _view(self, db, uid):
        row = self._row(db, uid)
        result = {k: row[k] for k in ("id", "url", "note", "created_at", "status", "reason")}
        result.update(file=None, voice=None, backup="unverified", analysis="not_started")
        for a in db.execute("SELECT * FROM assets LEFT JOIN chunk_checks USING(item,slot) WHERE item=?", (uid,)):
            result[a["slot"]] = dict(name=a["name"], size=a["size"], offset=a["offset"],
                                     sha256=a["digest"] or a["expected"])
            if not a["digest"] and not a["expected"]:
                if a["hashes"]:
                    result[a["slot"]]["chunk_sha256"] = json.loads(a["hashes"])
                else:
                    result[a["slot"]]["upload_id"] = upload_id(a)
        return result

    def get(self, uid):
        with self.db() as db:
            db.execute("BEGIN")
            return self._view(db, uid)

    def recent(self):
        with self.db() as db:
            db.execute("BEGIN")
            return [self._view(db, r["id"]) for r in db.execute(
                "SELECT id FROM items ORDER BY rowid DESC LIMIT 100")]

    def create(self, body):
        uid = clean_id(body.get("id"))
        url, note = text(body.get("url", ""), 4096), text(body.get("note", ""), 2000)
        if url:
            try:
                parsed = urlsplit(url)
                valid = parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username
                valid = valid and not re.search(r"[\s\\]", url)
                parsed.port
            except ValueError:
                valid = False
            require(valid, "请填写有效的 HTTP 或 HTTPS 链接")
        assets = {s: metadata(s, body[s]) for s in EXT if body.get(s) is not None}
        require(url or "file" in assets, "请选择文件或输入来源链接")
        request = json.dumps([url, note, assets], sort_keys=True)
        with self.db(True) as db:
            prev = db.execute("SELECT request FROM items WHERE id=?", (uid,)).fetchone()
            if prev:
                require(prev[0] == request, "同一编号的内容不同，请核对后重新收藏", 409)
            else:
                db.execute("INSERT INTO items(id,created_at,request,url,note,status) VALUES(?,?,?,?,?,?)",
                           (uid, int(self.clock()), request, url, note, "uploading" if assets else "link"))
                for slot, info in assets.items():
                    self._add(db, uid, slot, info)
            return self._view(db, uid)

    def attach(self, uid, body):
        info = metadata("file", body.get("file"))
        with self.db(True) as db:
            row = self._row(db, uid)
            if row["status"] == "link":
                self._add(db, uid, "file", info)
                db.execute("UPDATE items SET status='uploading' WHERE id=?", (uid,))
            else:
                require(row["url"], "只有链接收藏可以补交视频或图片", 409)
                a = self._asset(db, uid, "file")
                checks = json.loads(a["hashes"]) if a["hashes"] else None
                require((a["name"], a["size"], a["expected"], checks) ==
                        (info["name"], info["size"], info["sha256"], info.get("chunk_sha256")),
                        "已关联其他文件", 409)
            return self._view(db, uid)

    def put(self, uid, slot, offset, chunk, reset_from=None, generation=None):
        require(0 < len(chunk) <= CHUNK, "分块大小应在 1 字节到 4 MiB 之间", 413)
        mismatch = False
        duplicate = None
        with self.db(True) as db:
            a = self._asset(db, uid, slot)
            end = offset + len(chunk)
            checks = json.loads(a["hashes"]) if a["hashes"] else None
            if not a["digest"] and not a["expected"] and not checks and a["offset"]:
                require(generation == upload_id(a), "上传已在其他页面重新开始，请刷新后重新选择", 409)
            if reset_from is not None:
                require(not checks and not a["expected"] and not a["digest"]
                        and offset == 0 and a["offset"] == reset_from,
                        "上传状态已变，请重新确认", 409)
                # Keep old progress intact until the new prefix is durably recorded.
                old_staging = self.files / a["path"]
                db.execute("UPDATE assets SET offset=0,path=? WHERE item=? AND slot=?",
                           (secrets.token_hex(24), uid, slot))
                a = self._asset(db, uid, slot)
            require(a["digest"] is None and offset == a["offset"], "进度已改变，请刷新后续传", 409)
            require(end <= a["size"], "超出登记的文件长度")
            if checks:
                require(offset % CHUNK == 0 and len(chunk) == min(CHUNK, a["size"] - offset),
                        "分块位置或长度不正确")
                require(hashlib.sha256(chunk).hexdigest() == checks[offset // CHUNK],
                        "分块校验不一致，请重新选择原文件", 422)
            path = self.files / a["path"]
            require(offset == 0 or (path.exists() and path.stat().st_size >= offset),
                    "暂存文件不完整，请检查存储", 503)
            # A crash after fsync but before commit may leave an uncommitted suffix.
            with path.open("r+b" if path.exists() else "w+b") as f:
                f.seek(offset)
                f.write(chunk)
                f.truncate()
                f.flush()
                os.fsync(f.fileno())
                if end == a["size"]:
                    f.seek(0)
                    sha, mismatch = verify_file(f, a["expected"], checks)
            if mismatch:
                db.execute("UPDATE assets SET offset=0 WHERE item=? AND slot=?", (uid, slot))
            elif end < a["size"]:
                db.execute("UPDATE assets SET offset=? WHERE item=? AND slot=?", (end, uid, slot))
            else:
                other = db.execute("SELECT path FROM assets WHERE digest=? LIMIT 1", (sha,)).fetchone()
                physical = a["path"]
                if other and (self.files / other["path"]).is_file():
                    with (self.files / other["path"]).open("rb") as existing:
                        if hashlib.file_digest(existing, "sha256").hexdigest() == sha:
                            physical = other["path"]
                            duplicate = path
                db.execute("UPDATE assets SET offset=?,digest=?,path=? WHERE item=? AND slot=?",
                           (end, sha, physical, uid, slot))
                left = db.execute("SELECT 1 FROM assets WHERE item=? AND digest IS NULL", (uid,)).fetchone()
                if not left:
                    db.execute("""UPDATE items SET status=CASE WHEN EXISTS
                        (SELECT 1 FROM assets WHERE item=? AND slot='file')
                        THEN 'received' ELSE 'link' END WHERE id=?""", (uid, uid))
            view = self._view(db, uid)
        for leftover in (duplicate, old_staging if reset_from is not None else None):
            if leftover:
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass  # Only an unreferenced staging copy remains.
        require(not mismatch, "文件校验不一致，进度已重置，请重传该文件", 422)
        return view

    def download(self, uid, slot):
        with self.db() as db:
            asset = self._asset(db, uid, slot)
            require(asset["digest"], "文件还未完整接收", 409)
            path = self.files / asset["path"]
            require(path.is_file() and path.stat().st_size == asset["size"], "文件不可用，请检查存储", 503)
            return path, asset["name"]

    def claim(self, worker_id=None):
        if worker_id is not None:
            require(isinstance(worker_id, str) and re.fullmatch("[a-f0-9]{32}", worker_id),
                    "归档目录标识无效")
        with self.db(True) as db:
            now = int(self.clock())
            if worker_id:
                # The writer lock belongs to this archive directory. A lost response
                # or restart can recover the same claim without extending its life.
                current = db.execute("""SELECT i.id, i.lease, i.expires_at FROM items i
                    JOIN active_claims c ON c.item=i.id AND c.lease=i.lease
                    WHERE c.worker=? AND i.status='processing' AND i.expires_at>?""",
                    (worker_id, now)).fetchone()
                if current:
                    return dict(current, lease_seconds=self.lease_seconds,
                                remaining_seconds=current["expires_at"] - now,
                                item=self._view(db, current["id"]))
            db.execute("""DELETE FROM active_claims WHERE NOT EXISTS (
                SELECT 1 FROM items WHERE id=active_claims.item AND lease=active_claims.lease
                AND status='processing' AND expires_at>?)""", (now,))
            db.execute("""UPDATE items SET status='failed',reason='timeout',lease=NULL,expires_at=NULL
                WHERE status='processing' AND expires_at<=? AND attempts>=3""", (now,))
            row = db.execute("""SELECT id FROM items WHERE (status='received' AND next_at<=?)
                OR (status='processing' AND expires_at<=?) ORDER BY rowid LIMIT 1""", (now, now)).fetchone()
            if not row:
                return None
            uid, lease, until = row[0], secrets.token_hex(16), now + self.lease_seconds
            db.execute("""UPDATE items SET status='processing',lease=?,expires_at=?,
                attempts=attempts+1,reason=NULL WHERE id=?""", (lease, until, uid))
            if worker_id:
                db.execute("INSERT INTO active_claims(worker,item,lease) VALUES(?,?,?)",
                           (worker_id, uid, lease))
            return dict(id=uid, lease=lease, expires_at=until, lease_seconds=self.lease_seconds,
                        item=self._view(db, uid))

    def renew(self, uid, body):
        lease = body.get("lease")
        require(isinstance(lease, str), "领取凭据无效", 409)
        with self.db(True) as db:
            now = int(self.clock())
            until = now + self.lease_seconds
            updated = db.execute("""UPDATE items SET expires_at=?
                WHERE id=? AND status='processing' AND lease=? AND expires_at>?""",
                (until, uid, lease, now))
            require(updated.rowcount == 1, "领取凭据无效或已过期", 409)
            return {"ok": True, "expires_at": until}

    def finish(self, uid, body, success):
        with self.db(True) as db:
            row = self._row(db, uid)
            now = int(self.clock())
            require(row["lease"] and row["lease"] == body.get("lease"), "领取凭据无效", 409)
            archived = row["status"] == "archived"
            require((success and archived) or (row["status"] == "processing" and row["expires_at"] > now),
                    "任务已过期，请重新领取", 409)
            if success:
                item = self._view(db, uid)
                require(body.get("sha256") == item["file"]["sha256"] and
                        body.get("voice_sha256") == (item["voice"] or {}).get("sha256"),
                        "归档校验值不匹配", 422)
                db.execute("UPDATE items SET status='archived',expires_at=NULL WHERE id=?", (uid,))
            else:
                reason = body.get("reason")
                require(reason in ("network", "io", "checksum", "other"), "未知错误类型")
                state = "failed" if row["attempts"] >= 3 else "received"
                db.execute("""UPDATE items SET status=?,lease=NULL,expires_at=NULL,next_at=?,reason=?
                    WHERE id=?""", (state, now + 10 ** row["attempts"], reason, uid))
            db.execute("DELETE FROM active_claims WHERE item=?", (uid,))
            return {"ok": True}

    def retry(self, uid):
        with self.db(True) as db:
            require(self._row(db, uid)["status"] == "failed", "只能重试归档失败的任务", 409)
            db.execute("UPDATE items SET status='received',attempts=0,next_at=0,reason=NULL WHERE id=?", (uid,))
            return self._view(db, uid)
