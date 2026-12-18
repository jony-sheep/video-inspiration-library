"""A1-08 rehearsal using the current Store and simulated schema changes."""

import hashlib
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from uuid import uuid4

from inbox.store import Store


def snapshot(source, target):
    """Only for the stopped, single-writer test relay. Never overwrite a destination."""
    target.mkdir()
    with source.db() as db, closing(sqlite3.connect(target / "relay.sqlite3")) as saved:
        db.backup(saved)
    shutil.copytree(source.files, target / "payloads")


def collect(store, note, payload):
    uid = str(uuid4())
    item = {
        "id": uid, "url": "https://example.invalid/" + uid, "note": note,
        "file": {"name": note + ".mp4", "size": len(payload),
                 "sha256": hashlib.sha256(payload).hexdigest()},
    }
    store.create(item)
    store.put(uid, "file", 0, payload)
    return item, payload


class RollbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.live = self.root / "live"

    def check_records(self, store, expected):
        with store.db() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual({r["id"] for r in store.recent()}, {obj["id"] for obj, _ in expected})
        for source, content in expected:
            current = store.get(source["id"])
            self.assertEqual(current["status"], "received")
            self.assertEqual(current["note"], source["note"])
            self.assertEqual(current["url"], source["url"])
            self.assertEqual(current["file"]["sha256"], source["file"]["sha256"])
            path, name = store.download(current["id"], "file")
            self.assertEqual(name, source["file"]["name"])
            self.assertEqual(path.read_bytes(), content)

    def test_older_reader_and_writer_keep_new_collections_after_additive_upgrade(self):
        original = Store(self.live)
        first = collect(original, "升级前的转场", b"sample-before")
        snapshot(original, self.root / "before")

        # Simulate an optional feature, without changing the v1 compatibility number.
        upgraded = Store(self.live)
        with upgraded.db(write=True) as db:
            db.execute("ALTER TABLE items ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        second = collect(upgraded, "升级期间的构图", b"sample-during")
        with upgraded.db(write=True) as db:
            db.execute("UPDATE items SET pinned=1 WHERE id=?", (second[0]["id"],))
        snapshot(upgraded, self.root / "current")

        # A snapshot taken *before* the upgrade does not contain subsequent writes.
        self.check_records(Store(self.root / "before"), [first])
        # Rehearse code rollback detached from live data, against the latest snapshot.
        old_code = Store(self.root / "current")
        self.check_records(old_code, [first, second])
        third = collect(old_code, "回退后的配色", b"sample-after")
        self.check_records(old_code, [first, second, third])
        with old_code.db() as db:
            pinned = dict(db.execute("SELECT id,pinned FROM items"))
            self.assertEqual(pinned, {first[0]["id"]: 0, second[0]["id"]: 1, third[0]["id"]: 0})
        self.check_records(upgraded, [first, second])

    def test_newer_incompatible_schema_is_rejected_before_any_rewrite(self):
        store = Store(self.live)
        item, content = collect(store, "保留已有文件", b"do-not-migrate")
        path, _ = store.download(item["id"], "file")
        with store.db(write=True) as db:
            db.execute("PRAGMA user_version=2")
            db.execute("ALTER TABLE items RENAME COLUMN note TO future_note")
        with self.assertRaisesRegex(RuntimeError, "数据版本不兼容"):
            Store(self.live)
        with closing(sqlite3.connect(self.live / "relay.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT future_note FROM items").fetchone()[0], item["note"])
        self.assertEqual(path.read_bytes(), content)
