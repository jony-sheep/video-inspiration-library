"""Exercise the real relay and worker CLIs, using only temporary storage and loopback."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ProcessCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = self.root / "worker" / "archive"
        self.phone = secrets.token_urlsafe(32)
        self.worker_key = secrets.token_urlsafe(32)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.start_relay()

    def start(self, mode, *args):
        env = dict(os.environ, INBOX_WORKER_KEY=self.worker_key, PYTHONIOENCODING="utf-8")
        if mode == "relay":
            env["INBOX_PHONE_KEY"] = self.phone
        else:
            env.pop("INBOX_PHONE_KEY", None)
        with (self.root / f"{mode}.log").open("wb") as log:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "inbox", mode, "--root", self.root / mode, *args],
                cwd=Path(__file__).resolve().parents[1], env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.addCleanup(self.stop, proc)
        return proc

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    def wait_for(self, predicate, process, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.assertIsNone(process.poll(), f"Unexpected exit of {process.args[4]}")
            if predicate():
                return
            time.sleep(.05)
        self.fail(f"Timed out waiting for {process.args[4]}")

    def start_relay(self):
        self.relay = self.start("relay", "--port", str(self.port))
        # The CLI flushes its listening address only after Uvicorn has started.
        self.wait_for(lambda: self.url.encode() in (self.root / "relay.log").read_bytes(), self.relay)
        return self.relay

    def start_worker(self, *extra):
        return self.start("worker", "--url", self.url, "--interval", "1", *extra)

    def call(self, method, path, body=None):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body, {"Authorization": "Bearer " + self.phone})
            response = conn.getresponse()
            self.assertEqual(response.status, 200, (method, path))
            return json.loads(response.read())
        finally:
            conn.close()


class ProcessTests(ProcessCase):
    def test_resume_upload_after_relay_crash(self):
        uid = str(uuid4())
        path = "/api/inbox/" + uid
        first, last = bytes(4 * 1024 * 1024), b"last"
        info = {"name": "断点.mp4", "size": len(first) + len(last),
                "chunk_sha256": [digest(first), digest(last)]}
        self.call("POST", "/api/inbox", {"id": uid, "file": info})
        partial = self.call("PUT", path + "/file?offset=0", first)
        self.assertEqual(partial["file"]["offset"], len(first))
        self.stop(self.relay)
        self.start_relay()
        resumed = self.call("GET", path)
        self.assertEqual(resumed, partial)
        final = self.call("PUT", path + "/file?offset=" + str(resumed["file"]["offset"]), last)
        self.assertEqual(final["file"]["sha256"], digest(first + last))
        self.assertEqual(self.start_worker("--once").wait(timeout=15), 0)
        self.assertEqual(self.call("GET", path)["status"], "archived")
        original, = (self.archive / "objects").glob("*/*.mp4")
        self.assertEqual(digest(original.read_bytes()), digest(first + last))

    def test_offline_worker_drains_backlog_after_relay_returns(self):
        expected = {}
        memo = b"synthetic voice"
        for index in range(10):
            uid = str(uuid4())
            # Two separate collections share the first clip, with distinct notes.
            clip = f"synthetic clip {index % 9}".encode()
            note = f"构图与转场 · 第 {index + 1} 条"
            expected[uid] = note, digest(clip)
            body = {"id": uid, "note": note,
                    "file": {"name": "素材.mp4", "size": len(clip), "sha256": digest(clip)},
                    "voice": {"name": "语音.wav", "size": len(memo), "sha256": digest(memo)}}
            self.call("POST", "/api/inbox", body)
            self.call("PUT", f"/api/inbox/{uid}/file?offset=0", clip)
            item = self.call("PUT", f"/api/inbox/{uid}/voice?offset=0", memo)
            self.assertEqual(item["status"], "received")
        self.assertFalse(self.archive.exists())
        self.stop(self.relay)
        worker = self.start_worker()
        self.wait_for(lambda: "归档暂缓".encode() in (self.root / "worker.log").read_bytes(), worker)
        self.start_relay()

        def drained():
            items = self.call("GET", "/api/inbox")["items"]
            return len(items) == 10 and all(item["status"] == "archived" for item in items)

        self.wait_for(drained, worker, timeout=30)
        receipts = list((self.archive / "receipts").glob("*.json"))
        self.assertCountEqual([p.stem for p in receipts], expected.keys())
        for path in receipts:
            receipt = json.loads(path.read_bytes())
            note, sha = expected[path.stem]
            self.assertEqual((receipt["id"], receipt["note"]), (path.stem, note))
            for slot, check in (("file", sha), ("voice", digest(memo))):
                asset = receipt[slot]
                self.assertEqual(asset["sha256"], check)
                self.assertEqual(digest((self.archive / asset["path"]).read_bytes()), check)
        self.assertEqual(len(list((self.archive / "objects").glob("*/*"))), 10)  # 9 clips + 1 memo
        self.assertFalse(any((self.archive / "partial").iterdir()))
