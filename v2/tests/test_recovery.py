"""Restart the actual CLI worker at three HTTP boundaries, with the relay clock fixed."""

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time

from starlette.responses import Response

from inbox.store import Store
from test_relay import LoopbackCase, payload


class RestartTests(LoopbackCase):
    def wrap_app(self, app):
        self.paused = threading.Event()
        self.release = threading.Event()
        self.gate = None
        self.ranges = []

        async def pause():
            self.paused.set()
            await asyncio.to_thread(self.release.wait, 15)

        async def gated(scope, receive, send):
            action = scope["path"].split("/")[-1]
            if action == "file":
                self.ranges.append(dict(scope["headers"]).get(b"range"))
            if action == self.gate == "ack":
                # The receipt exists, but the relay never commits the ack.
                await pause()
                return await Response(status_code=503)(scope, receive, send)

            async def intercept(message):
                if action == self.gate and message["type"] == "http.response.body":
                    if action == "claim":
                        await pause()  # Lease committed, response not delivered yet.
                    elif action == "file" and not self.paused.is_set():
                        await send(message)
                        await pause()  # Only the first file block has crossed the wire.
                        return
                await send(message)

            await app(scope, receive, intercept)
        return gated

    def start(self):
        cmd = [sys.executable, "-B", "-m", "inbox", "worker", "--url", self.url,
               "--root", str(self.root), "--once"]
        env = dict(os.environ, INBOX_WORKER_KEY=self.archive, PYTHONUTF8="1")
        return subprocess.Popen(cmd, cwd=Path(__file__).resolve().parents[1], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def interrupt(self, gate, part=None):
        self.gate = gate
        self.paused.clear()
        self.release.clear()
        proc = self.start()
        try:
            self.assertTrue(self.paused.wait(10), gate)
            if part:
                end = time.monotonic() + 5
                while time.monotonic() < end and not (part.exists() and part.stat().st_size):
                    time.sleep(.01)
                self.assertGreater(part.stat().st_size, 0)
            self.assertIsNone(proc.poll())
        finally:
            proc.kill()
            self.gate = None
            self.release.set()
            proc.communicate(timeout=10)

    def test_recover_lost_claim_partial_file_and_unconfirmed_receipt(self):
        content = bytes(range(256)) * 4096
        data = payload(content, note="重启后仍保留的备注")
        uid = self.store.create(data)["id"]
        self.store.put(uid, "file", 0, content)
        archive = self.root / "archive"
        partial = archive / "partial" / (data["file"]["sha256"] + ".part")
        receipt = archive / "receipts" / (uid + ".json")
        self.interrupt("claim")
        self.assertEqual(self.store.get(uid)["status"], "processing")
        self.assertIsNone(self.store.claim(secrets.token_hex(16)))
        self.interrupt("file", partial)
        offset = partial.stat().st_size
        self.assertLess(offset, len(content))
        self.assertFalse(receipt.exists())
        self.interrupt("ack")
        saved = receipt.read_bytes()
        self.assertEqual(self.store.get(uid)["status"], "processing")
        proc = self.start()
        try:
            _, error = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, error)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=10)
        self.assertEqual(self.ranges, [None, f"bytes={offset}-".encode()])
        self.assertEqual(receipt.read_bytes(), saved)
        self.assertEqual(json.loads(saved)["note"], data["note"])
        self.assertEqual((archive / json.loads(saved)["file"]["path"]).read_bytes(), content)
        self.assertEqual(self.store.get(uid)["status"], "archived")
        self.assertFalse(partial.exists())
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT attempts FROM items").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM active_claims").fetchone()[0], 0)

    def test_same_owner_never_extends_or_replays_a_reassigned_lease(self):
        uid = self.store.create(payload())["id"]
        self.store.put(uid, "file", 0, b"example")
        first, second = secrets.token_hex(16), secrets.token_hex(16)
        claim = "/api/jobs/claim"
        self.call("POST", claim, {"worker_id": first}, status=401)
        self.call("POST", claim, {"worker_id": []}, key=self.archive, status=400)
        original = self.call("POST", claim, {"worker_id": first}, key=self.archive)["job"]
        self.now = original["expires_at"] - 5
        fresh = Store(self.root / "relay", clock=lambda: self.now)
        again = fresh.claim(first)
        self.assertEqual(again["remaining_seconds"], 5)
        self.assertEqual(again["lease"], original["lease"])
        self.assertNotIn(first, json.dumps(fresh.get(uid)))
        self.now += 5
        other = fresh.claim(second)
        self.assertNotEqual(other["lease"], original["lease"])
        self.assertIsNone(fresh.claim(first))
        self.call("POST", f"/api/jobs/{uid}/renew", {"lease": original["lease"]},
                  key=self.archive, status=409)
        fresh.finish(uid, {"lease": other["lease"], "reason": "io"}, False)
        self.assertIsNone(fresh.claim(second))
        self.now += 100  # Second attempt uses the longer retry delay.
        self.assertEqual(fresh.claim(first)["id"], uid)
