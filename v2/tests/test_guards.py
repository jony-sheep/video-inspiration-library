"""A1-05 / A1-07 隔离回归。只涉及临时账本与合成校验值。"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock

from inbox.guards import (
    BudgetExceeded,
    ChargeLedger,
    ReconciliationRequired,
    can_clear_staging,
)


class PendingChargeTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "模拟账本.sqlite3"
        self.ledger = ChargeLedger(self.path, 100)

    def test_timeout_restart_reconcile_and_unrelated_job(self):
        provider = {}

        def timeout_after_receipt(op):
            other = ChargeLedger(self.path, 100)
            self.assertEqual(other.pending(), [op])
            self.assertEqual(other.remaining(), 20)
            provider[op] = 65
            raise TimeoutError("received without response")

        with self.assertRaises(TimeoutError):
            self.ledger.run_once("video-a", 80, timeout_after_receipt)
        new = ChargeLedger(self.path, 100)
        never_send = Mock()
        with self.assertRaises(ReconciliationRequired):
            new.run_once("video-a", 80, never_send)
        with self.assertRaises(BudgetExceeded):
            new.run_once("video-b", 21, never_send)
        self.assertEqual(new.run_once("video-c", 20, lambda _: 15), 15)
        self.assertEqual(new.remaining(), 5)
        for _ in range(2):
            self.assertEqual(new.settle("video-a", provider["video-a"]), 65)
        self.assertEqual(new.run_once("video-a", 80, never_send), 65)
        never_send.assert_not_called()
        self.assertEqual(new.remaining(), 20)
        self.assertEqual(new.pending(), [])
        with self.assertRaises(ValueError):
            new.settle("video-a", 66)
        with self.assertRaises(KeyError):
            new.settle("unknown", 1)
        self.assertEqual(new.remaining(), 20)

    def test_invalid_amount_and_invalid_receipt_never_release_funds(self):
        never_send = Mock()
        for invalid in [False, -5, 0, 0.5, 2**64]:
            with self.assertRaises(ValueError):
                self.ledger.run_once("x", invalid, never_send)
        never_send.assert_not_called()
        with self.assertRaises(ValueError):
            self.ledger.run_once("x", 40, lambda _: None)
        self.assertEqual(self.ledger.remaining(), 60)
        self.assertEqual(self.ledger.pending(), ["x"])
        self.ledger.settle("x", 0)
        self.assertEqual(self.ledger.remaining(), 100)
        with self.assertRaises(ValueError):
            ChargeLedger(self.path, 200)

    def test_parallel_requests_cannot_overspend_or_duplicate(self):
        for shared_key in [False, True]:
            with self.subTest(shared_key=shared_key):
                db = ChargeLedger(self.path.with_name(f"parallel-{shared_key}.db"), 100)
                barrier = Barrier(6)
                provider = Mock(return_value=60)

                def run(index):
                    barrier.wait(timeout=10)
                    try:
                        return db.run_once("same" if shared_key else str(index), 60, provider)
                    except (ReconciliationRequired, BudgetExceeded):
                        return None

                with ThreadPoolExecutor(max_workers=6) as workers:
                    results = list(workers.map(run, range(6)))
                provider.assert_called_once()
                self.assertIn(60, results)
                self.assertEqual(db.remaining(), 40)


class StagingRetentionTests(unittest.TestCase):
    def test_require_verified_recovery_from_independent_device(self):
        digest = sha256(b"example clip").hexdigest()
        evidence = dict(
            source_sha256=digest,
            archive_sha256=digest,
            restored_sha256=digest.upper(),
            archive_device="disk-0",
            backup_device="disk-1",
            independent_verified=True,
            backup_available=True,
            restore_verified=True,
        )
        self.assertTrue(can_clear_staging(**evidence))
        self.assertFalse(can_clear_staging())
        for field in evidence:
            with self.subTest(missing=field):
                self.assertFalse(can_clear_staging(
                    **{k: v for k, v in evidence.items() if k != field}
                ))
        for field in ["archive_sha256", "source_sha256", "restored_sha256"]:
            with self.subTest(corrupt=field):
                self.assertFalse(can_clear_staging(**{**evidence, field: "a" * 64}))
        for invalid in [
            {"backup_available": False},
            {"independent_verified": False},
            {"restore_verified": "false"},
            {"backup_device": "  DISK-0 "},
            {"backup_device": " "},
            {"archive_device": "C:", "backup_device": "E:"},
            {"archive_device": "C:/media", "backup_device": "E:/backup"},
            {"archive_device": "unknown"},
            {"source_sha256": "g" * 64, "restored_sha256": "g" * 64, "archive_sha256": "g" * 64},
        ]:
            with self.subTest(invalid=invalid):
                self.assertFalse(can_clear_staging(**{**evidence, **invalid}))
