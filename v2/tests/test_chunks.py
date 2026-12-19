"""Chunk integrity, restart and concurrent upload checks on the loopback relay."""

import hashlib
import http.client
import json
from unittest.mock import patch

from inbox.store import Store
from test_relay import LoopbackCase, payload


def chunks(first=b"exam", last=b"ple"):
    return {"name": "视频.mp4", "size": len(first) + len(last),
            "chunk_sha256": [hashlib.sha256(part).hexdigest() for part in (first, last)]}


@patch("inbox.store.CHUNK", 4)  # Exercise a full block and a short tail with seven bytes.
class ChunkTests(LoopbackCase):
    def test_resume_uses_persisted_hashes_and_rejects_wrong_tail(self):
        body = payload(file=chunks())
        uid = self.call("POST", "/api/inbox", body)["id"]
        path = "/api/inbox/" + uid + "/file?offset="
        self.call("PUT", path + "0", b"ex", status=400)
        self.call("PUT", path + "0", b"exam")
        resumed = Store(self.root / "relay").create(body)["file"]
        self.assertEqual(resumed["offset"], 4)
        self.assertEqual(resumed["chunk_sha256"], chunks()["chunk_sha256"])
        self.call("POST", "/api/inbox", {**body, "file": chunks(last=b"xyz")}, status=409)
        self.call("PUT", path + "4", b"xyz", status=422)
        self.assertEqual(self.store.get(uid)["file"], resumed)
        self.assertIsNone(self.store.claim())
        item = self.call("PUT", path + "4", b"ple")
        self.assertEqual(item["status"], "received")
        self.assertEqual(item["file"]["sha256"], hashlib.sha256(b"example").hexdigest())
        self.assertNotIn("chunk_sha256", item["file"])

    def test_same_length_damage_to_committed_prefix_forces_restart(self):
        uid = self.store.create(payload(file=chunks()))["id"]
        path = "/api/inbox/" + uid + "/file?offset="
        self.call("PUT", path + "0", b"exam")
        next(self.store.files.iterdir()).write_bytes(b"oops")
        self.call("PUT", path + "4", b"ple", status=422)
        item = self.store.get(uid)
        self.assertEqual((item["status"], item["file"]["offset"]), ("uploading", 0))
        self.assertIsNone(self.store.claim())
        self.call("PUT", path + "0", b"exam")
        self.call("PUT", path + "4", b"ple")
        self.assertEqual(self.store.download(uid, "file")[0].read_bytes(), b"example")

    def test_attachment_retry_must_match_original_chunks(self):
        uid = self.store.create(payload(file=None, url="https://example.org/clip"))["id"]
        path = "/api/inbox/" + uid + "/attach"
        body = {"file": chunks()}
        self.call("POST", path, body)
        partial = self.store.put(uid, "file", 0, b"exam")
        self.assertEqual(self.call("POST", path, body), partial)
        self.call("POST", path, {"file": chunks(first=b"diff")}, status=409)
        self.assertEqual(self.store.get(uid), partial)
        complete = self.store.put(uid, "file", 4, b"ple")
        self.assertEqual(self.call("POST", path, body), complete)
        self.call("POST", path, {"file": chunks(last=b"xyz")}, status=409)

    def test_invalid_chunk_metadata_is_not_registered(self):
        for invalid in ({"chunk_sha256": []}, {"chunk_sha256": ["x", "y"]},
                        {"sha256": hashlib.sha256(b"example").hexdigest()}):
            with self.subTest(invalid=invalid):
                self.call("POST", "/api/inbox", payload(file={**chunks(), **invalid}), status=400)
        self.assertEqual(self.store.recent(), [])

    def test_legacy_reset_rejects_stale_upload_id_even_at_same_offset(self):
        uid = self.store.create(payload(file={"name": "旧片.mp4", "size": 7}))["id"]
        path = "/api/inbox/" + uid + "/file?offset="

        def put(query, data, upload_id, status=200):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            self.addCleanup(conn.close)
            conn.request("PUT", path + query, data, {"Authorization": "Bearer " + self.phone,
                                                     "X-Upload-Id": upload_id})
            response = conn.getresponse()
            self.assertEqual(response.status, status)
            return json.loads(response.read())

        old = self.call("PUT", path + "0", b"aaaa")["file"]["upload_id"]
        current = put("0&reset_from=4", b"exam", old)["file"]["upload_id"]
        self.assertNotEqual(old, current)
        put("4", b"bbb", old, status=409)
        put("0&reset_from=4", b"aaaa", old, status=409)
        self.call("PUT", path + "4", b"bbb", status=409)
        self.assertEqual(put("4", b"ple", current)["status"], "received")
        self.assertEqual(self.store.download(uid, "file")[0].read_bytes(), b"example")
