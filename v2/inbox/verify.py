"""Read-only comparison of an independent CSV manifest and local archive receipts."""

import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
from uuid import UUID

from .worker import _EXTENSIONS


class Mismatch(Exception):
    """Only fixed, non-sensitive messages may be printed."""


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise Mismatch("回执字段重复")
    return fields


def checked_path(archive, relative):
    # Reject redirects inside the archive, including Windows directory junctions.
    path = archive / relative
    if path.resolve(strict=True) != path or not path.is_file():
        raise Mismatch("归档路径异常")
    return path


def check_object(archive, asset, label, expected=None):
    sha, size, relative = asset["sha256"], asset["size"], asset["path"]
    if (not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha)
            or type(size) is not int or size <= 0 or not isinstance(relative, str)
            or not isinstance(asset["name"], str)):
        raise Mismatch(f"{label}元数据损坏")
    if expected is not None and sha != expected:
        raise Mismatch("原片回执与清单校验值不符")
    # Reused bytes can have the extension of an earlier upload.
    ext = Path(relative).suffix
    if ext not in _EXTENSIONS or relative != f"objects/{sha[:2]}/{sha}{ext}":
        raise Mismatch(f"{label}路径异常")
    path = checked_path(archive, relative)
    with path.open("rb") as stream:
        if path.stat().st_size != size or hashlib.file_digest(stream, "sha256").hexdigest() != sha:
            raise Mismatch(f"{label}文件校验失败")


def check_row(archive, row, seen):
    if len(row) != 3:
        raise Mismatch("应有三列")
    uid, expected, note = row
    uid, expected = uid.strip().lower(), expected.strip().lower()
    try:
        if str(UUID(uid)) != uid:
            raise ValueError
    except ValueError:
        raise Mismatch("收件编号格式错误") from None
    if uid in seen:
        raise Mismatch("收件编号重复")
    seen.add(uid)
    if not re.fullmatch("[0-9a-f]{64}", expected):
        raise Mismatch("原片校验值格式错误")

    path = checked_path(archive, f"receipts/{uid}.json")
    if path.stat().st_size > 65536:
        raise Mismatch("回执长度异常")
    receipt = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if receipt["id"] != uid:
        raise Mismatch("回执编号不符")
    if not isinstance(receipt["url"], str) or type(receipt["created_at"]) is not int:
        raise Mismatch("回执元数据损坏")
    if receipt["note"] != note:
        raise Mismatch("备注不符")
    check_object(archive, receipt["file"], "原片", expected)
    if receipt["voice"] is not None:
        check_object(archive, receipt["voice"], "语音")


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读核对本地归档，不检查播放、服务端状态或独立备份。")
    parser.add_argument("--root", required=True, type=Path, help="与 worker 一致的数据根目录")
    parser.add_argument("--manifest", required=True, type=Path, help="UTF-8 CSV，表头为 id,sha256,note")
    parser.add_argument("--expect-count", type=int, help="要求的记录总数，例如 10")
    args = parser.parse_args(argv)
    if args.expect_count is not None and args.expect_count < 1:
        parser.error("要求的记录数必须为正数")

    seen = set()
    total = passed = 0
    try:
        archive = args.root.expanduser().resolve() / "archive"
        with args.manifest.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            if next(reader, None) != ["id", "sha256", "note"]:
                print("清单应以 id,sha256,note 开头。")
                return 1
            while True:
                line = reader.line_num + 1
                row = next(reader, None)
                if row is None:
                    break
                if not row:
                    continue
                total += 1
                try:
                    check_row(archive, row, seen)
                except Mismatch as error:
                    result = str(error)
                except OSError:
                    result = "回执或文件缺失、无法读取"
                except (KeyError, TypeError, ValueError, RuntimeError):
                    result = "回执损坏或路径异常"
                else:
                    result = "通过"
                    passed += 1
                print(f"第 {line} 行　{result}")
    except (OSError, UnicodeError, csv.Error, RuntimeError):
        print("无法完整读取清单或数据目录，请检查路径、权限和 UTF-8 CSV 格式。")
        return 1
    print(f"本地归档共核对 {total} 条，通过 {passed} 条，失败 {total - passed} 条。")
    if total == 0:
        print("清单没有记录。")
        return 1
    if args.expect_count is not None and total != args.expect_count:
        print(f"记录数与要求的 {args.expect_count} 条不符。")
        return 1
    return int(total != passed)


if __name__ == "__main__":
    raise SystemExit(main())
