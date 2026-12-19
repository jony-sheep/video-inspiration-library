"""A1-01 checks with synthetic receipts and a separate CSV manifest."""

from contextlib import redirect_stdout
import csv
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from inbox.verify import main


class VerifyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.archive = self.root / "archive"
        (self.archive / "receipts").mkdir(parents=True)
        self.manifest = self.root / "私有清单.csv"
        self.file = self.asset(b"clip", ".webm")
        self.voice = self.asset(b"memo", ".wav")
        self.row = self.add_receipt("私人备注,有逗号\n第二行", self.voice)
        self.other = self.add_receipt("", None)

    def asset(self, data, ext):
        sha = hashlib.sha256(data).hexdigest()
        path = f"objects/{sha[:2]}/{sha}{ext}"
        target = self.archive / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {"name": "私人文件" + ext, "size": len(data), "path": path, "sha256": sha}

    def add_receipt(self, note, voice):
        uid = str(uuid4())
        data = {"id": uid, "note": note, "url": "https://example.invalid/private",
                "created_at": 123, "file": self.file, "voice": voice}
        self.receipt(uid).write_text(json.dumps(data), encoding="utf-8")
        return uid, self.file["sha256"].upper(), note

    def receipt(self, uid):
        return self.archive / "receipts" / f"{uid}.json"

    def verify(self, rows, count=None, success=False):
        if rows is not None:
            with self.manifest.open("w", encoding="utf-8-sig", newline="") as stream:
                csv.writer(stream).writerows([["id", "sha256", "note"], *rows])
        args = ["--root", str(self.root), "--manifest", str(self.manifest)]
        if count is not None:
            args.extend(["--expect-count", str(count)])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args), 0 if success else 1)
        report = output.getvalue()
        for value in (str(self.root), "私人", "私有", self.row[0], self.row[1], self.file["sha256"]):
            self.assertNotIn(value, report)
        return report

    def test_read_only_reused_bytes_distinct_notes_and_optional_voice(self):
        def snapshot():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in self.archive.rglob("*") if p.is_file()}
        before = snapshot()
        report = self.verify([self.row, self.other], count=2, success=True)
        self.assertIn("第 4 行", report)  # Note on the first row spans two lines.
        self.assertIn("通过 2 条", report)
        self.assertEqual(snapshot(), before)

    def test_bad_rows_do_not_hide_later_success(self):
        uid, sha, note = self.row
        report = self.verify([("bad", sha, note), (str(uuid4()), sha, note),
                              (uid, sha, "私人错误备注"), self.row, self.other])
        self.assertIn("收件编号格式错误", report)
        self.assertIn("缺失", report)
        self.assertIn("备注不符", report)
        self.assertIn("编号重复", report)
        self.assertIn("通过 1 条，失败 4 条", report)

    def test_expected_hash_and_actual_objects_are_independent_checks(self):
        uid, _, note = self.row
        self.assertIn("清单校验值不符", self.verify([(uid, "0" * 64, note)]))
        (self.archive / self.voice["path"]).write_bytes(b"oops")
        self.assertIn("语音文件校验失败", self.verify([self.row]))
        (self.archive / self.file["path"]).write_bytes(b"xxxx")
        self.assertIn("原片文件校验失败", self.verify([self.other]))

    def test_invalid_receipts_and_paths_are_rejected(self):
        path = self.receipt(self.row[0])
        data = json.loads(path.read_bytes())
        for broken in ([], {"id": self.other[0]}, {**data, "voice": {}},
                       {**data, "file": {**self.file, "size": True}}):
            with self.subTest(broken=broken):
                path.write_text(json.dumps(broken), encoding="utf-8")
                self.verify([self.row])
        path.write_bytes(b"{")
        self.assertIn("回执损坏", self.verify([self.row]))
        path.write_text('{"voice":null,' + json.dumps(data)[1:], encoding="utf-8")
        self.assertIn("回执字段重复", self.verify([self.row]))
        outside = self.root / "私人文件.webm"
        outside.write_bytes(b"clip")
        for invalid in ("../私人文件.webm", str(outside)):
            data["file"]["path"] = invalid
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertIn("原片路径异常", self.verify([self.row]))

    def test_missing_empty_malformed_and_wrong_count(self):
        self.verify(None)
        self.assertIn("没有记录", self.verify([]))
        self.assertIn("记录数", self.verify([self.row], count=10))
        for raw in (b"", b"id,note,sha256\n", b"id,sha256,note\n\xff", b'id,sha256,note\n"'):
            self.manifest.write_bytes(raw)
            self.verify(None)
