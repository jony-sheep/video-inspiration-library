"""Archive and simulated-relay tests. No network, model or cloud credentials required."""

import hashlib
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from inbox.__main__ import poll
from inbox.worker import Worker, WorkerError, _archive_lock


def attachment(name, data):
    return {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


class Response(io.BytesIO):
    def __init__(self, payload, status=200, **headers):
        super().__init__(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        self.status = status
        self.headers = headers

    def getheader(self, name):
        return self.headers.get(name)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.payload = b"local-test-file"
        self.voice = b"local-test-voice"
        self.calls = []
        self.item = {"id": str(uuid4()), "created_at": 1731000000,
                     "url": "https://example.invalid/clip", "note": "喜欢转场",
                     "file": attachment("视频.mp4", self.payload), "voice": None}
        self.worker = Worker("http://127.0.0.1:8080", "test-key", self.root)
        self.connection = self.enterContext(patch("http.client.HTTPConnection"))
        self.connection.return_value.request.side_effect = self.capture
        self.connection.return_value.getresponse.side_effect = self.respond

    def capture(self, method, path, body, headers):
        self.assertEqual(headers["Authorization"], "Bearer test-key")
        self.assertEqual(method, "POST" if body else "GET")
        self.calls.append((path.split("/")[-1], json.loads(body) if body else {}, headers))

    def respond(self):
        action, body, headers = self.calls[-1]
        if action == "claim":
            return Response({"job": {"id": self.item["id"], "lease": "c"*32,
                                     "lease_seconds": 15, "item": self.item}})
        if action == "file":
            if "Range" in headers:
                start = int(headers["Range"][6:-1])
                size = len(self.payload)
                return Response(self.payload[start:], 206,
                                **{"Content-Range": f"bytes {start}-{size-1}/{size}"})
            return Response(self.payload)
        if action == "voice":
            return Response(self.voice)
        if action in {"ack", "fail", "renew"}:
            return Response({"ok": True})
        self.fail("Unknown action")

    def actions(self):
        return [action for action, _, _ in self.calls]

    def receipt(self):
        return json.loads((self.root / "receipts" / (self.item["id"] + ".json")).read_bytes())

    def test_two_receipts_share_content_even_with_different_extensions(self):
        self.assertTrue(self.worker.run_once())
        first = self.receipt()
        self.item.update(id=str(uuid4()), note="喜欢字幕")
        self.item["file"]["name"] = "其他.mov"
        self.assertTrue(self.worker.run_once())
        second = self.receipt()
        self.assertEqual(first["note"], "喜欢转场")
        self.assertEqual(second["note"], "喜欢字幕")
        self.assertEqual(second["url"], self.item["url"])
        self.assertEqual(first["file"]["path"], second["file"]["path"])
        self.assertEqual((self.root / first["file"]["path"]).read_bytes(), self.payload)
        self.assertEqual(self.actions(), ["claim", "file", "ack", "claim", "ack"])

    def test_voice_must_be_verified_before_ack(self):
        good = self.voice
        self.item["voice"] = attachment("memo.webm", good)
        self.voice = b"x" * len(good)
        with self.assertRaises(WorkerError):
            self.worker.run_once()
        self.assertEqual(self.calls[-1][1]["reason"], "checksum")
        self.assertFalse(any((self.root / "receipts").iterdir()))
        self.voice = good
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.actions(), ["claim", "file", "voice", "fail", "claim", "voice", "ack"])
        self.assertEqual(self.calls[-1][1]["voice_sha256"], self.item["voice"]["sha256"])
        self.assertEqual((self.root / self.receipt()["voice"]["path"]).read_bytes(), good)

    def test_interrupt_and_resume(self):
        def interrupt():
            if self.calls[-1][0] == "file":
                return Response(self.payload[:4])
            return self.respond()
        self.connection.return_value.getresponse.side_effect = interrupt
        with self.assertRaises(WorkerError):
            self.worker.run_once()
        self.assertEqual(self.calls[-1][1]["reason"], "network")
        self.assertFalse(any((self.root / "receipts").iterdir()))
        self.connection.return_value.getresponse.side_effect = self.respond
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.calls[-2][2]["Range"], "bytes=4-")
        self.assertFalse(any((self.root / "partial").iterdir()))

    def test_lost_lease_stops_transfer_and_preserves_prefix(self):
        def reassigned():
            if self.calls[-1][0] == "renew":
                return Response({}, status=409)
            return self.respond()

        self.connection.return_value.getresponse.side_effect = reassigned
        with patch("inbox.worker._CHUNK", 4), patch("inbox.worker.monotonic", side_effect=[0, 5]):
            with self.assertRaisesRegex(WorkerError, "租约已失效"):
                self.worker.run_once()
        self.assertEqual(self.actions(), ["claim", "file", "renew"])
        self.assertFalse(any((self.root / "receipts").iterdir()))
        self.connection.return_value.getresponse.side_effect = self.respond
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.calls[-2][2]["Range"], "bytes=4-")
        self.assertEqual((self.root / self.receipt()["file"]["path"]).read_bytes(), self.payload)

    def test_ack_timeout_and_replay(self):
        def lose_ack():
            if self.calls[-1][0] == "ack":
                raise TimeoutError("secret")
            return self.respond()
        self.connection.return_value.getresponse.side_effect = lose_ack
        with self.assertRaisesRegex(WorkerError, "连接中断"):
            self.worker.run_once()
        receipt = self.receipt()
        self.connection.return_value.getresponse.side_effect = self.respond
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.actions(), ["claim", "file", "ack", "claim", "ack"])
        self.assertEqual(self.receipt(), receipt)
        self.assertNotIn("lease", receipt)

    def test_replay_does_not_overwrite_existing_note(self):
        self.worker.run_once()
        saved = self.receipt()
        self.item["note"] = "不同内容"
        with self.assertRaisesRegex(WorkerError, "冲突"):
            self.worker.run_once()
        self.assertEqual(self.receipt(), saved)
        self.assertEqual(self.actions()[-1], "fail")

    def test_existing_archive_corruption_kept_for_repair(self):
        self.worker.run_once()
        path = self.root / self.receipt()["file"]["path"]
        path.write_bytes(b"damaged")
        with self.assertRaisesRegex(WorkerError, "已有原件"):
            self.worker.run_once()
        self.assertEqual(path.read_bytes(), b"damaged")
        self.assertEqual(self.actions()[-1], "fail")

    def test_empty_queue(self):
        self.connection.return_value.getresponse.side_effect = [Response({"job": None})]
        self.assertFalse(self.worker.run_once())

    def test_dns_error_does_not_report_disk_failure(self):
        self.connection.return_value.request.side_effect = OSError("private host")
        with self.assertRaises(WorkerError) as caught:
            self.worker.run_once()
        self.assertEqual(caught.exception.reason, "network")
        self.assertFalse(caught.exception.deferred)
        self.assertNotIn("private", str(caught.exception))

    def test_acknowledged_failure_does_not_delay_next_item(self):
        second = str(uuid4())
        stop = threading.Event()

        def serve():
            action = self.actions()[-1]
            if action == "file" and self.item["id"] != second:
                return Response(b"x" * len(self.payload))
            if action == "fail":
                self.item["id"] = second
            if action == "ack":
                stop.set()
            return self.respond()

        self.connection.return_value.getresponse.side_effect = serve
        with patch.object(stop, "wait", side_effect=AssertionError("unexpected queue delay")), \
                patch("builtins.print"):
            poll(self.worker, stop, 60)
        self.assertEqual(self.actions(), ["claim", "file", "fail", "claim", "file", "ack"])
        self.assertEqual(self.receipt()["id"], second)
        self.assertEqual(self.calls[0][1], self.calls[3][1])
        self.assertNotIn("worker_id", self.receipt())

    def test_no_external_plaintext_or_redirect(self):
        for endpoint in ("http://example.org", "https://user:secret@example.org",
                         "https://example.org/?token=secret"):
            with self.assertRaises(WorkerError):
                Worker(endpoint, "test-key", self.root)
        for code in (307, 401, 403, 409, 500):
            self.connection.return_value.getresponse.side_effect = [
                Response(b"private", status=code, Location="https://example.org")]
            with self.assertRaises(WorkerError) as caught:
                self.worker.run_once()
            self.assertNotIn("private", str(caught.exception))
        self.assertEqual(self.actions(), ["claim"] * 5)

    def test_server_cannot_select_an_absolute_path(self):
        self.item["file"]["name"] = "../../not-video.cmd"
        self.worker.run_once()
        path = self.receipt()["file"]["path"]
        self.assertRegex(path, r"^objects/[0-9a-f]{2}/[0-9a-f]{64}\.bin$")
        self.item["id"] = "../escape"
        with self.assertRaises(WorkerError):
            self.worker.run_once()
        self.assertEqual(self.actions()[-1], "claim")

    def test_only_one_writer_per_archive(self):
        with _archive_lock(self.root):
            with self.assertRaises(WorkerError):
                self.worker.run_once()
        self.assertEqual(self.actions(), [])
        self.assertTrue(self.worker.run_once())


if __name__ == "__main__":
    unittest.main()
