import hashlib
import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

import uvicorn

from inbox.server import create_app
from inbox.store import Store, Problem
from inbox.worker import Worker


def meta(data, name="样片.mp4"):
    return dict(name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest())


def payload(data=b"example", **extra):
    return {"id": str(uuid.uuid4()), "file": meta(data), "note": "倒影", **extra}


class InboxTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 100
        self.store = self.open()

    def open(self):
        return Store(self.root / "relay", clock=lambda: self.now, lease_seconds=15)

    def receive(self):
        p = payload()
        self.store.create(p)
        self.store.put(p["id"], "file", 0, b"example")
        return p

    def test_concurrent_retry_has_one_claim(self):
        p = payload()
        with ThreadPoolExecutor(max_workers=5) as pool:
            rows = list(pool.map(self.store.create, [p]*10))
            self.assertTrue(all(i["id"] == p["id"] for i in rows))
            self.store.put(p["id"], "file", 0, b"example")
            jobs = list(pool.map(lambda _: self.store.claim(), range(6)))
        self.assertEqual(sum(j is not None for j in jobs), 1)
        with self.assertRaises(Problem) as duplicate:
            self.store.create({**p, "note": "另一个想法"})
        self.assertEqual(duplicate.exception.status, 409)

    def test_interrupted_upload_and_uncommitted_tail(self):
        p = payload()
        uid = self.store.create(p)["id"]
        self.store.put(uid, "file", 0, b"exam")
        self.assertIsNone(self.store.claim())
        with next(self.store.files.iterdir()).open("ab") as f:
            f.write(b"uncommitted")
        fresh = self.open()
        self.assertEqual(fresh.create(p)["file"]["offset"], 4)
        with self.assertRaises(Problem):
            fresh.put(uid, "file", 0, b"exam")
        fresh.put(uid, "file", 4, b"ple")
        self.assertEqual(fresh.download(uid, "file")[0].read_bytes(), b"example")

    def test_mismatch_no_false_success_and_unknown_hash_reset(self):
        uid = self.store.create(payload())["id"]
        with self.assertRaises(Problem) as mismatch:
            self.store.put(uid, "file", 0, b"invalid")
        self.assertEqual(mismatch.exception.status, 422)
        self.assertEqual(self.store.get(uid)["file"]["offset"], 0)
        self.assertIsNone(self.store.claim())
        self.store.put(uid, "file", 0, b"example")
        uid = self.store.create(payload(file={"name":"video.mp4","size":7}))["id"]
        partial = self.store.put(uid, "file", 0, b"aaaa")
        self.store.put(uid, "file", 0, b"example", reset_from=4, generation=partial["file"]["upload_id"])
        self.assertEqual(self.store.download(uid, "file")[0].read_bytes(), b"example")
        self.assertEqual(len(list(self.store.files.iterdir())), 1)

    def test_expired_lease_and_duplicate_ack(self):
        uid = self.receive()["id"]
        job = self.store.claim()
        self.now += 16
        fresh = self.open()
        new = fresh.claim()
        self.assertEqual(new["id"], uid)
        ack = {"lease": job["lease"], "sha256": meta(b"example")["sha256"]}
        with self.assertRaises(Problem):
            fresh.finish(uid, ack, True)
        ack["lease"] = new["lease"]
        with self.assertRaises(Problem):
            fresh.finish(uid, {**ack, "sha256": "bad"}, True)
        for _ in range(2):
            self.assertTrue(fresh.finish(uid, ack, True)["ok"])
        self.assertIsNone(fresh.claim())
        self.assertEqual(fresh.get(uid)["status"], "archived")

    def test_failed_job_does_not_block_others(self):
        uid = self.receive()["id"]
        for _ in range(3):
            job = self.store.claim()
            self.store.finish(uid, {"lease": job["lease"], "reason": "network"}, False)
            self.assertIsNone(self.store.claim())
            self.now += 200
        self.assertEqual(self.store.get(uid)["status"], "failed")
        self.assertEqual(self.receive()["id"], self.store.claim()["id"])
        self.store.retry(uid)
        self.assertEqual(self.store.claim()["id"], uid)

    def test_metadata_validation(self):
        for invalid in [payload(id="bad"),payload(url="javascript:alert(1)"),
                        payload(file=meta(b"x","../dir.jpg")),payload(file=None),
                        payload(file={"name":"abc.mp4", "size":513*1024**2})]:
            with self.subTest(invalid=invalid),self.assertRaises(Problem):
                self.store.create(invalid)


class LoopbackCase(unittest.TestCase):
    """Real HTTP within loopback. No external endpoint or user data."""
    def wrap_app(self, app):
        return app

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 100
        self.store = Store(self.root / "relay", clock=lambda:self.now)
        self.phone, self.archive, self.code = [secrets.token_urlsafe(32) for _ in range(3)]
        app = create_app(self.store, self.phone, self.archive, launch_code=self.code)
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1",0))
        self.port = sock.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(self.wrap_app(app), lifespan="off", ws="none",
                                                    access_log=False, log_level="error"))
        self.thread = threading.Thread(target=self.server.run,kwargs={"sockets":[sock]},daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown)
        for _ in range(300):
            if self.server.started:
                break
            time.sleep(.01)
        self.assertTrue(self.server.started)
        self.url = f"http://127.0.0.1:{self.port}"
        self.worker = Worker(self.url, self.archive, self.root / "archive")

    def shutdown(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())

    def call(self, method, path, body=None, *, key=None, status=200):
        c = http.client.HTTPConnection("127.0.0.1",self.port,timeout=5)
        self.addCleanup(c.close)
        if isinstance(body,dict):
            body = json.dumps(body).encode()
        c.request(method,path,body,{"Authorization":"Bearer "+(key or self.phone)})
        r = c.getresponse()
        data = r.read()
        c.close()
        self.assertEqual(r.status,status,(r.status,path,data[:100]))
        return json.loads(data)


class RelayHTTPTests(LoopbackCase):
    def test_role_separation_and_one_time_pairing(self):
        self.call("GET","/api/inbox",key="bad",status=401)
        self.call("GET","/api/inbox",key=self.archive,status=401)
        self.call("POST","/api/jobs/claim",{},status=401)
        self.assertEqual(self.call("POST","/start",{"code":self.code})["token"],self.phone)
        self.call("POST","/start",{"code":self.code},status=403)
        self.call("POST","/api/inbox",b"invalid",status=400)

    def test_link_then_attachment_audio_and_range(self):
        p=payload(file=None,url="https://example.org/123",voice=meta(b"memo","片段.wav"))
        path="/api/inbox/"+p["id"]
        self.call("POST","/api/inbox",p)
        self.call("PUT",path+"/voice?offset=0",b"memo")
        self.assertEqual(self.call("GET",path)["status"],"link")
        self.assertFalse(self.worker.run_once())
        for _ in range(2):
            self.call("POST",path+"/attach",{"file":meta(b"example")})
        self.call("PUT",path+"/file?offset=0",b"example")
        partial=self.root/"archive/partial"/(meta(b"example")["sha256"]+".part")
        partial.write_bytes(b"ex")
        self.assertTrue(self.worker.run_once())
        item=self.call("GET",path)
        self.assertEqual((item["status"],item["note"],item["url"]),("archived","倒影",p["url"]))
        info=json.loads(next((self.root/"archive/receipts").glob("*.json")).read_bytes())
        for key, data in (("file",b"example"),("voice",b"memo")):
            self.assertEqual((self.root/"archive"/info[key]["path"]).read_bytes(),data)

    def test_repeat_lost_response_and_worker_interrupted_after_publish(self):
        for note in ["运镜","转场"]:
            p=payload(note=note)
            for _ in range(3):
                self.call("POST","/api/inbox",p)
            self.call("PUT","/api/inbox/"+p["id"]+"/file?offset=0",b"example")
        send = self.worker._post

        def exit_before_ack(path, data):
            if path.endswith("/ack"):
                raise SystemExit(1)
            return send(path, data)

        with patch.object(self.worker, "_post", side_effect=exit_before_ack):
            with self.assertRaises(SystemExit):
                self.worker.run_once()
        self.assertEqual(len(list((self.root/"archive/receipts").glob("*.json"))),1)
        self.now += 901
        self.assertTrue(self.worker.run_once())
        self.assertTrue(self.worker.run_once())
        self.assertFalse(self.worker.run_once())
        self.assertEqual(len(list((self.root/"archive/objects").glob("*/*"))),1)
        rows=self.call("GET","/api/inbox")["items"]
        self.assertEqual([i["status"] for i in rows],["archived","archived"])
        self.assertEqual({i["note"] for i in rows},{"运镜","转场"})
        self.assertEqual(len(list((self.root/"archive/receipts").glob("*.json"))),2)

    def test_renew_only_active_lease(self):
        uid = self.store.create(payload())["id"]
        self.store.put(uid, "file", 0, b"example")
        job = self.store.claim()
        path = f"/api/jobs/{uid}/renew"
        token = {"lease": job["lease"]}
        self.now += job["lease_seconds"] // 2
        self.call("POST", path, token, status=401)
        renewed = self.call("POST", path, token, key=self.archive)
        self.now = job["expires_at"]
        self.assertIsNone(self.store.claim())
        self.now = renewed["expires_at"]
        self.call("POST", path, token, key=self.archive, status=409)
        new = self.store.claim()
        self.assertNotEqual(new["lease"], job["lease"])
        self.call("POST", path, token, key=self.archive, status=409)
        current = {"lease": new["lease"]}
        self.store.finish(uid, {**current, "sha256": meta(b"example")["sha256"]}, True)
        self.call("POST", path, current, key=self.archive, status=409)

    def test_slow_download_and_verification_outlive_original_lease(self):
        uid = self.store.create(payload())["id"]
        self.store.put(uid, "file", 0, b"example")

        def advance():
            # Simulate 250 seconds per step without waiting or changing the OS clock.
            self.now += 250
            return self.now + 10000  # Worker and relay clocks have unrelated origins.

        with patch("inbox.worker._CHUNK", 2), patch("inbox.worker.monotonic", side_effect=advance):
            self.assertTrue(self.worker.run_once())
        self.assertGreater(self.now, 100 + 2 * self.store.lease_seconds)
        self.assertEqual(self.store.get(uid)["status"], "archived")
        self.assertIsNone(self.store.claim())
