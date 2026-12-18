"""Alpha 1 隔离预演。无外部模型调用、无文件清理操作。"""

from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterator


class ReconciliationRequired(RuntimeError):
    """同一操作已预留费用，须查账，不能再次提交。"""


class BudgetExceeded(RuntimeError):
    """剩余预算不足以覆盖本次调用的最高费用。"""


def _amount(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("金额必须为非负整数，单位为百万分之一元")
    return value


class ChargeLedger:
    """独立账本，金额为百万分之一元。只接受单一预算周期和账户。

    调用方须保存稳定的操作编号，并向服务方传递同一编号。
    重启后沿用原账本。未决操作只能凭核账结果结算，不能自动过期。
    """

    def __init__(self, path: Path, limit: int):
        if str(path) in ("", ":memory:"):
            raise ValueError("需要持久账本")
        self.path = Path(path).resolve()
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS budget (ceiling INTEGER NOT NULL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS charges ("
                "op TEXT PRIMARY KEY, reserved INTEGER NOT NULL, actual INTEGER)"
            )
            row = db.execute("SELECT ceiling FROM budget").fetchone()
            if row is None:
                db.execute("INSERT INTO budget VALUES (?)", (_amount(limit),))
            elif row[0] != _amount(limit):
                raise ValueError("预算上限与原账本不一致")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # 预留与额度检查必须串行。网络请求在事务提交、连接关闭后执行。
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _remaining(db: sqlite3.Connection) -> int:
        return db.execute(
            "SELECT (SELECT ceiling FROM budget) - "
            "COALESCE(SUM(COALESCE(actual, reserved)), 0) FROM charges"
        ).fetchone()[0]

    def remaining(self) -> int:
        """扣除已结算及在途费用。若外部实际收费超过预估，可显示负值。"""
        with self._transaction() as db:
            return self._remaining(db)

    def pending(self) -> list[str]:
        """返回重启后需要向服务方核账的操作编号。"""
        with self._transaction() as db:
            return [row[0] for row in db.execute(
                "SELECT op FROM charges WHERE actual IS NULL ORDER BY op"
            )]

    def run_once(self, op: str, upper_bound: int, submit: Callable[[str], int]) -> int:
        """先落盘预留，再调用一次回调。已结算则复用金额，异常保留未决记录。"""
        if not isinstance(op, str) or not op or op != op.strip() or not _amount(upper_bound):
            raise ValueError("需提供操作编号和正整数费用上限")
        with self._transaction() as db:
            row = db.execute("SELECT actual FROM charges WHERE op = ?", (op,)).fetchone()
            if row is not None:
                if row[0] is None:
                    raise ReconciliationRequired(op)
                return row[0]
            if upper_bound > self._remaining(db):
                raise BudgetExceeded(op)
            db.execute("INSERT INTO charges VALUES (?, ?, NULL)", (op, upper_bound))
        return self.settle(op, submit(op))

    def settle(self, op: str, actual: int) -> int:
        """仅凭已确认的应付金额结算。零表示已核实未收费。"""
        _amount(actual)
        with self._transaction() as db:
            row = db.execute("SELECT actual FROM charges WHERE op = ?", (op,)).fetchone()
            if row is None:
                raise KeyError(op)
            if row[0] is None:
                db.execute("UPDATE charges SET actual = ? WHERE op = ?", (actual, op))
            elif row[0] != actual:
                raise ValueError("与已结算金额不符")
        return actual


def can_clear_staging(
    *,
    source_sha256: str | None = None,
    archive_sha256: str | None = None,
    restored_sha256: str | None = None,
    archive_device: str | None = None,
    backup_device: str | None = None,
    independent_verified: bool = False,
    backup_available: bool = False,
    restore_verified: bool = False,
) -> bool:
    """判断单个中转原片是否具备清理前提。默认保留。

    设备编号由调用方核实为物理设备或独立存储标识，不可传入分区路径。
    恢复校验值必须来自本次原片的实际恢复结果，不能用清单中的期望值代替。
    """
    if not all(x is True for x in (independent_verified, backup_available, restore_verified)):
        return False
    # 只收经过规范化的设备标识，不能将 C: 与 E: 等卷标误作两块盘。
    identities = set()
    for device in (archive_device, backup_device):
        if not isinstance(device, str):
            return False
        device = device.strip().casefold()
        if device in ("", "unknown", "none") or re.search(r"[/\\]|^[a-z]:?$", device):
            return False
        identities.add(device)
    if len(identities) != 2:
        return False
    digests = (source_sha256, archive_sha256, restored_sha256)
    if any(not isinstance(h, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", h) for h in digests):
        return False
    return len({h.lower() for h in digests}) == 1
