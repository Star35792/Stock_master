"""预览或离线清理本地 stock_master.duckdb 的查询溢写文件（Windows）。"""

from __future__ import annotations

import argparse
import ctypes
import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from hashlib import sha256
from pathlib import Path

from app.utils.duckdb_write_lock import duckdb_write_lock

BACKEND_ROOT = Path(__file__).resolve().parents[2]
# DuckDB's StandardBufferManager and TemporaryFileManager generate these names.
SPILL_NAME = re.compile(
    r"duckdb_temp_block-[0-9]+\.block|"
    r"duckdb_temp_storage_(?:DEFAULT|S(?:32|64|96|128|160|192|224)K)-[0-9]+\.tmp"
)
GENERIC_READ = 0x80000000
FILE_SHARE_READ_WRITE = 0x00000003
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


def checked_stat(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    is_expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not is_expected_type(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (not directory and info.st_nlink != 1)
    ):
        raise RuntimeError(f"路径类型异常，已停止：{path}")
    return info


def fingerprint(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def hold_path(path: Path, *, directory: bool = False) -> Iterator[None]:
    """拒绝主库的其他读写者，并固定父目录以防止重命名或替换。"""
    before = checked_stat(path, directory=directory)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel32.CreateFileW
    open_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    open_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    flags = FILE_FLAG_OPEN_REPARSE_POINT
    if directory:
        flags |= FILE_FLAG_BACKUP_SEMANTICS
    handle = open_file(
        str(path), GENERIC_READ, FILE_SHARE_READ_WRITE if directory else 0,
        None, OPEN_EXISTING, flags, None,
    )
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.WinError(ctypes.get_last_error())
        raise RuntimeError(f"无法锁定 {path}：{error}") from error
    try:
        if not os.path.samestat(before, checked_stat(path, directory=directory)):
            raise RuntimeError(f"锁定时路径已变化：{path}")
        yield
    finally:
        close_handle(handle)


def inventory(directory: Path) -> list[tuple[Path, os.stat_result]]:
    files = []
    for path in sorted(directory.iterdir()):
        if not SPILL_NAME.fullmatch(path.name):
            raise RuntimeError(f"溢写目录中发现无法确认的项目，已停止：{path}")
        files.append((path, checked_stat(path)))
    return files


def summarize(files: list[tuple[Path, os.stat_result]]) -> None:
    size = sum(info.st_size for _, info in files)
    digest = sha256()
    for path, info in files:
        digest.update(f"{path.name} {fingerprint(info)}\n".encode("ascii"))
    print(f"溢写文件 {len(files):,} 个，共 {size / 2**30:.2f} GiB（{size:,} 字节）")
    if files:
        print(f"清单 SHA-256 {digest.hexdigest()}（文件名与元数据）")
        for path, info in sorted(files, key=lambda item: item[1].st_size, reverse=True)[:5]:
            print(f"  {info.st_size / 2**30:7.2f} GiB  {path.name}")


def remove_spill(directory: Path, files: list[tuple[Path, os.stat_result]]) -> None:
    removed_count = removed_bytes = 0
    try:
        for path, info in files:
            if fingerprint(checked_stat(path)) != fingerprint(info):
                raise RuntimeError(f"文件自清单生成后已变化：{path}")
            path.unlink()
            removed_count += 1
            removed_bytes += info.st_size
        if next(directory.iterdir(), None) is not None:
            raise RuntimeError(f"清理期间溢写目录内容发生变化：{directory}")
    finally:
        print(f"已删除 {removed_count:,} 个溢写文件（{removed_bytes:,} 字节）", flush=True)


def cleanup(database: Path, *, apply: bool) -> None:
    directory = database.with_name(database.name + ".tmp")
    checked_stat(database.parent, directory=True)
    checked_stat(database)
    print(f"检查目录 {directory}")
    try:
        checked_stat(directory, directory=True)
    except FileNotFoundError:
        print("溢写目录不存在，可回收 0 字节。")
        return

    if not apply:
        summarize(inventory(directory))
        print("仅预览。停止后端和维护或研究进程后，可用 --apply 执行清理。")
        return

    lock_path = database.parent / "duckdb_write.lock"
    with hold_path(database.parent, directory=True):
        for path in (lock_path, lock_path.with_suffix(".lock.guard")):
            try:
                checked_stat(path)
            except FileNotFoundError:
                pass
        with (
            duckdb_write_lock(lock_path, timeout_seconds=0),
            hold_path(database),
            hold_path(directory, directory=True),
        ):
            files = inventory(directory)
            summarize(files)
            remove_spill(directory, files)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="实际删除已核验的 DuckDB 溢写文件")
    args = parser.parse_args()
    if os.name != "nt" or Path.cwd() != BACKEND_ROOT:
        parser.error("请在 Windows 上从仓库的 backend 目录运行。")
    try:
        cleanup(BACKEND_ROOT / "data" / "stock_master.duckdb", apply=args.apply)
    except (OSError, RuntimeError) as exc:
        print(f"清理中止：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
