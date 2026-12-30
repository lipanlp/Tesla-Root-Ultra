#!/usr/bin/env python3
"""特权辅助程序：只做一件事 —— 在整盘 N-2 扇区上做备份 / 写入 / 恢复 / 回读校验。

支持 macOS / Linux（/dev 设备节点）与 Windows（\\\\.\\PhysicalDriveN 物理磁盘）。
由 app.py 通过系统授权弹窗（macOS: osascript / Linux: pkexec / Windows: UAC）或管理员身份直接调用。
所有安全校验都会在这里独立重做一遍（不信任上层传入的参数）：
  * 设备逻辑块大小必须为 512 字节或 4096 字节（4Kn）
  * 设备总扇区数（512 字节单位）必须与预检一致，目标扇区必须恰好为 N-2（N 为 512 字节单位总数）
  * 扇区 0 必须带 0x55AA 的 MBR 签名，禁止 GPT 保护性 MBR（0xEE）
  * 目标扇区不能落在 MBR 任何分区表项覆盖的范围内（主分区表项以逻辑块为单位，按 bs/512 换算）

4Kn 设备的读写方式：payload_offset = (total_bytes // 512 - 2) * 512；把该偏移所在
的整个逻辑块（4096 字节）读出 → 整块备份 → 只替换块内对应的 512 字节 → 整块写回 →
关闭句柄重新打开做回读校验。512 字节设备上这一流程退化为原来的单扇区读改写。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import struct
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SECTOR = 512
SUPPORTED_BLOCK_SIZES = (512, 4096)

# Win32 错误码 → 中文诊断（写保护 / 设备占用 / 4Kn 参数错误 / 虚标容量等）
WIN32_ERROR_TEXT = {
    5: "拒绝访问（需以管理员身份运行）",
    19: "U 盘写保护（物理锁开关打开，或卷被挂成只读）",
    21: "设备未就绪（U 盘被拔出或未被识别）",
    23: "数据校验错误（U 盘有坏块）",
    32: "设备被占用（关掉资源管理器里该 U 盘窗口或杀毒软件后重试）",
    87: "参数错误（扇区大小不匹配，多半是 4Kn 盘或未按整块读写）",
    121: "信号灯超时（设备无响应）",
    1117: "设备 I/O 错误（U 盘可能损坏）",
}


def win32_error_text(code) -> str:
    try:
        code = int(code)
    except (TypeError, ValueError):
        return f"Win32 错误码 {code}"
    return WIN32_ERROR_TEXT.get(code, f"Win32 错误码 {code}")


def describe_error(exc) -> str:
    """把 OSError / WinError 转成可读中文；Windows 上仅按 Win32 winerror 查表，避免混淆 POSIX errno。"""
    winerr = getattr(exc, "winerror", None)
    base = getattr(exc, "strerror", None) or str(exc)
    if isinstance(winerr, int) and winerr in WIN32_ERROR_TEXT:
        return f"{WIN32_ERROR_TEXT[winerr]}（WinError {winerr}）"
    code = getattr(exc, "errno", None)
    if isinstance(code, int) and code in WIN32_ERROR_TEXT and code >= 1000:
        return f"{WIN32_ERROR_TEXT[code]}（错误码 {code}）"
    return str(base)


def payload_offset(total_bytes: int) -> int:
    """N-2 的字节偏移（以 512 字节为计数单位，不随逻辑块大小变化）。"""
    return (int(total_bytes) // SECTOR - 2) * SECTOR


def split_payload_offset(payload_off: int, block_size: int) -> tuple[int, int]:
    """返回 (块起始字节偏移, 块内偏移)，保证两次读写的都是完整逻辑块。"""
    if block_size not in SUPPORTED_BLOCK_SIZES:
        raise ValueError(f"不支持的逻辑块大小：{block_size}")
    if payload_off < 0 or payload_off % SECTOR != 0:
        raise ValueError(f"载荷偏移无效：{payload_off}")
    block_off = (payload_off // block_size) * block_size
    return block_off, payload_off - block_off

DKIOCGETBLOCKCOUNT = 0x40086419  # _IOR('d', 25, uint64_t)  macOS（sys/disk.h）
DKIOCGETBLOCKSIZE = 0x40046418   # _IOR('d', 24, uint32_t)  macOS（sys/disk.h）
BLKGETSIZE64 = 0x80081272 if struct.calcsize("P") == 8 else 0x80041272  # Linux
BLKSSZGET = 0x1268               # Linux
BLKFLSBUF = 0x1261               # Linux: 刷新块设备页缓存，避免回读命中 RAM 缓存


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _chown_like_parent(path: Path) -> None:
    """在 POSIX 上以 root 运行时，把新建文件属主改为父目录属主，避免非 root 进程读不到备份/结果。"""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    try:
        pst = path.parent.stat()
        os.chown(path, pst.st_uid, pst.st_gid)
    except OSError:
        pass


def _flush_block_cache(fd: int, path: str) -> None:
    """Linux 块设备回读前刷掉内核页缓存，确保回读来自真实物理介质。"""
    if platform.system() == "Linux" and path.startswith("/dev/"):
        try:
            import fcntl
            fcntl.ioctl(fd, BLKFLSBUF)
        except OSError:
            pass


def _read_at(fd: int, offset: int, size: int) -> bytes:
    if hasattr(os, "pread"):
        chunks = []
        remaining = size
        pos = offset
        while remaining > 0:
            chunk = os.pread(fd, remaining, pos)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            pos += len(chunk)
        return b"".join(chunks)
    os.lseek(fd, offset, os.SEEK_SET)
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_at(fd: int, offset: int, data: bytes) -> int:
    if hasattr(os, "pwrite"):
        total = 0
        while total < len(data):
            n = os.pwrite(fd, data[total:], offset + total)
            if n <= 0:
                break
            total += n
        return total
    os.lseek(fd, offset, os.SEEK_SET)
    total = 0
    while total < len(data):
        n = os.write(fd, data[total:])
        if n <= 0:
            break
        total += n
    return total


def _win_open(path: str, write: bool):
    """Windows：用 CreateFileW 打开物理磁盘（写模式带 FILE_FLAG_WRITE_THROUGH），再包成 Python fd。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x00000080
    FILE_FLAG_WRITE_THROUGH = 0x80000000
    access = GENERIC_READ | (GENERIC_WRITE if write else 0)
    flags = FILE_ATTRIBUTE_NORMAL | (FILE_FLAG_WRITE_THROUGH if write else 0)
    handle = k32.CreateFileW(path, access, FILE_SHARE_READ | FILE_SHARE_WRITE, None,
                             OPEN_EXISTING, flags, None)
    if handle in (None, 0) or handle == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        raise OSError(err, f"CreateFileW 失败（WinError {err}）")
    try:
        fd_flags = (os.O_RDWR if write else os.O_RDONLY) | getattr(os, "O_BINARY", 0)
        return msvcrt.open_osfhandle(handle, fd_flags)
    except OSError:
        k32.CloseHandle(handle)
        raise


def _open_device(path: str, write: bool) -> int:
    """打开原始设备（或测试用普通文件），返回 fd。"""
    if platform.system() == "Windows" and path.startswith("\\\\.\\"):
        return _win_open(path, write)
    return os.open(path, os.O_RDWR if write else os.O_RDONLY)


def _win_disk_geometry(fd: int):
    """Windows：IOCTL_DISK_GET_DRIVE_GEOMETRY_EX 读取整盘字节数与每扇区字节数。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    IOCTL_DISK_GET_DRIVE_GEOMETRY_EX = 0x000700A0
    buf = ctypes.create_string_buffer(256)
    returned = wintypes.DWORD(0)
    ok = k32.DeviceIoControl(msvcrt.get_osfhandle(fd), IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, None, 0,
                             buf, len(buf), ctypes.byref(returned), None)
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(err, f"DeviceIoControl(DISK_GEOMETRY_EX) 失败（WinError {err}）")
    return _parse_win_geometry(buf.raw)


def _parse_win_geometry(raw: bytes):
    """解析 DISK_GEOMETRY_EX 缓冲区（纯函数，便于在非 Windows 上单测）。

    返回 (n512, bytes_per_sector)：n512 是 512 字节单位的整盘扇区数 —— 与 macOS /
    Linux / 普通文件分支及预检 meta 的口径一致。4Kn 盘上 disk_size // 4096 会小 8 倍，
    绝不能拿它去和预检的 total_sectors 比较。
    """
    _cyl, _media, _tracks, _spt, bytes_per_sector, disk_size = struct.unpack_from("<QIIIIQ", raw, 0)
    if not bytes_per_sector:
        raise OSError(0, "设备报告的逻辑扇区大小为 0")
    if disk_size % bytes_per_sector != 0:
        raise OSError(0, f"设备总字节数 {disk_size} 不是逻辑块 {bytes_per_sector} 的整数倍")
    return int(disk_size // SECTOR), int(bytes_per_sector)


def device_geometry(fd: int, path: str):
    """返回 (n512, bs)：n512 为 512 字节单位的整盘扇区数，bs 为真实逻辑块大小（512 / 4096）。/dev 与 \\\\.\\PhysicalDriveN 走 ioctl，普通文件按 512B 扇区计算（测试用）。"""
    sysname = platform.system()
    if path.startswith("/dev/") and sysname == "Darwin":
        import fcntl
        buf = bytearray(8)
        fcntl.ioctl(fd, DKIOCGETBLOCKCOUNT, buf, True)
        blocks = struct.unpack("Q", buf)[0]
        buf2 = bytearray(4)
        fcntl.ioctl(fd, DKIOCGETBLOCKSIZE, buf2, True)
        bs = struct.unpack("I", buf2)[0]
        if bs <= 0:
            raise OSError(0, "设备报告的逻辑块大小为 0")
        # 统一返回 512 字节单位的整盘扇区数，与预检 / meta 口径一致
        return int(blocks * bs // SECTOR), int(bs)
    if path.startswith("/dev/") and sysname == "Linux":
        import fcntl
        buf = bytearray(8)
        fcntl.ioctl(fd, BLKGETSIZE64, buf)
        total_bytes = struct.unpack("Q", buf)[0]
        buf2 = bytearray(4)
        fcntl.ioctl(fd, BLKSSZGET, buf2)
        bs = struct.unpack("I", buf2)[0]
        if bs <= 0:
            raise OSError(0, "设备报告的逻辑块大小为 0")
        if total_bytes % bs != 0:
            raise OSError(0, f"设备总字节数 {total_bytes} 不是逻辑块 {bs} 的整数倍")
        return int(total_bytes // SECTOR), int(bs)
    if sysname == "Windows" and path.startswith("\\\\.\\"):
        return _win_disk_geometry(fd)
    st = os.fstat(fd)
    return st.st_size // SECTOR, SECTOR


def parse_mbr(sector0: bytes):
    """解析 MBR 的 4 个主分区表项；无 0x55AA 签名时返回 None。"""
    if len(sector0) < SECTOR or sector0[510:512] != b"\x55\xaa":
        return None
    parts = []
    for i in range(4):
        entry = sector0[446 + 16 * i: 446 + 16 * (i + 1)]
        parts.append({
            "index": i + 1,
            "status": entry[0],
            "type": entry[4],
            "start": int.from_bytes(entry[8:12], "little"),
            "count": int.from_bytes(entry[12:16], "little"),
        })
    return parts


def prepare_target(fd: int, device: str, sector: int, expected_n, result: dict):
    """独立复核设备几何 + MBR + 目标扇区安全性。返回总扇区数（512 字节单位）；失败时写入 result['error'] 并返回 None。"""
    try:
        n, bs = device_geometry(fd, device)
    except OSError as exc:
        result["stage"] = "geometry"
        result["error"] = f"读取设备几何信息失败：{describe_error(exc)}"
        return None
    result["total_sectors"] = n
    result["block_size"] = bs
    result["logical_block_size"] = bs
    if bs not in SUPPORTED_BLOCK_SIZES:
        result["stage"] = "geometry"
        result["error"] = f"设备逻辑块大小为 {bs} 字节，只支持 512 或 4096 字节"
        return None
    if n <= 2:
        result["stage"] = "geometry"
        result["error"] = "设备扇区数异常，拒绝操作"
        return None
    if expected_n is not None and n != expected_n:
        result["stage"] = "geometry"
        result["error"] = f"设备容量与预检不一致（期望 {expected_n} 扇区，实际 {n} 扇区），请刷新设备列表后重试"
        return None
    if sector != n - 2:
        result["stage"] = "verify"
        result["error"] = f"目标扇区必须为整盘 N-2（N={n}，收到 {sector}），拒绝操作"
        return None
    result["stage"] = "verify"
    # 真实原始设备（/dev/rdiskN、PhysicalDriveN）不接受小于逻辑块的读：4Kn 盘上按 512 字节
    # 读第 0 块会被内核直接拒绝（EINVAL / WinError 87）。所以先读整块，再取前 512 字节解析 MBR。
    try:
        first_block = _read_at(fd, 0, bs)
    except OSError as exc:
        result["error"] = f"读取扇区 0 失败：{describe_error(exc)}"
        return None
    if len(first_block) != bs:
        result["error"] = f"读取扇区 0 失败：返回字节数不足（{len(first_block)}/{bs} 字节）"
        return None
    result["mbr_block_size"] = bs
    parts = parse_mbr(first_block[:SECTOR])
    if parts is None:
        result["error"] = "扇区 0 不是有效的 MBR（缺少 0x55AA 签名），拒绝操作"
        return None
    units = bs // SECTOR  # MBR 主分区表项的 start/count 以逻辑块为单位
    block_off, _ = split_payload_offset(payload_offset_bytes(sector), bs)
    block_start512 = block_off // SECTOR
    block_end512 = (block_off + bs) // SECTOR
    for part in parts:
        if part["count"] <= 0:
            continue
        if part["type"] == 0xEE:
            result["error"] = "检测到 GPT 保护性分区（类型 0xEE），拒绝操作"
            return None
        start512 = part["start"] * units
        end512 = (part["start"] + part["count"]) * units
        if start512 < block_end512 and end512 > block_start512:
            result["error"] = (f"目标扇区 {sector} 所在逻辑块 [{block_start512}, {block_end512}) 位于 MBR 分区 {part['index']} 内"
                               f"（LBA {part['start']}+{part['count']} × {bs} B），拒绝操作")
            return None
    result["mbr_partitions"] = parts
    return n


def _sync(fd: int):
    try:
        os.fsync(fd)
    except OSError:
        pass


def read_payload_block(fd: int, sector: int, block_size: int):
    """读取载荷所在的完整逻辑块，返回 (block, in_block, block_offset)。4Kn 也必须整块读。"""
    payload_off = payload_offset_bytes(sector)
    block_off, in_block = split_payload_offset(payload_off, block_size)
    block = _read_at(fd, block_off, block_size)
    if len(block) != block_size:
        raise OSError(0, f"读取逻辑块失败：期望 {block_size} 字节，实得 {len(block)} 字节（偏移 {block_off}）")
    return block, in_block, block_off


def payload_offset_bytes(sector: int) -> int:
    return int(sector) * SECTOR


def patched_block(block: bytes, in_block: int, payload: bytes) -> bytes:
    """整块缓冲里只替换 [in_block, in_block+512) —— 块内其余字节原样保留。"""
    if len(payload) != SECTOR:
        raise ValueError(f"负载长度必须为 512 字节，实际 {len(payload)} 字节")
    buf = bytearray(block)
    buf[in_block:in_block + SECTOR] = payload
    return bytes(buf)


def cmd_write(args) -> dict:
    result = {"ok": False, "op": "write", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    try:
        payload = Path(args.payload_file).read_bytes()
    except OSError as exc:
        return fail("payload", f"读取负载文件失败：{describe_error(exc)}")
    if len(payload) != SECTOR:
        return fail("payload", f"负载长度必须为 512 字节，实际 {len(payload)} 字节")
    result["payload_sha256"] = sha256_hex(payload)

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, True)
    except OSError as exc:
        return fail("open", f"无法以读写方式打开设备：{describe_error(exc)}")
    original_block = None
    new_block = None
    try:
        if prepare_target(fd, args.device, args.sector, args.expected_total_sectors, result) is None:
            return fail(result.get("stage", "verify"), result.get("error", "预检失败"))
        bs = result["block_size"]
        payload_off = payload_offset_bytes(args.sector)
        block_off, in_block = split_payload_offset(payload_off, bs)

        # 1) 读出整个逻辑块并整块备份（元数据记录 logical_block_size / in_block）
        result["stage"] = "backup"
        try:
            original_block, in_block, block_off = read_payload_block(fd, args.sector, bs)
        except OSError as exc:
            return fail("backup", f"读取原始逻辑块失败：{describe_error(exc)}")
        original_slice = original_block[in_block:in_block + SECTOR]
        orig_sha = sha256_hex(original_block)
        orig_slice_sha = sha256_hex(original_slice)
        result["payload_offset"] = payload_off
        result["block_offset"] = block_off
        result["in_block"] = in_block

        backup_path = Path(args.backup_file)
        tmp = backup_path.with_name(backup_path.name + ".tmp")
        try:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as handle:
                handle.write(original_block)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, backup_path)
            _chown_like_parent(backup_path)
            try:
                os.chmod(backup_path, 0o600)
            except OSError:
                pass
            if sha256_hex(backup_path.read_bytes()) != orig_sha:
                return fail("backup", "备份文件回读校验失败")
        except OSError as exc:
            return fail("backup", f"写入备份文件失败：{describe_error(exc)}")
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        # 仅在备份落盘并校验成功后才记录 original_sha256，避免备份失败时误标 needs_restore
        result["original_sha256"] = orig_sha
        result["original_slice_sha256"] = orig_slice_sha
        result["backup_file"] = str(backup_path)
        result["backup_bytes"] = len(original_block)

        # 2) 只替换块内对应的 512 字节，整块写回（4Kn 上按 512 字节写会 ERROR_INVALID_PARAMETER）
        result["stage"] = "write"
        new_block = patched_block(original_block, in_block, payload)
        try:
            wrote = _write_at(fd, block_off, new_block)
        except OSError as exc:
            return fail("write", f"写入逻辑块失败：{describe_error(exc)}")
        if wrote != bs:
            return fail("write", f"写入不完整：{wrote}/{bs} 字节")
        _sync(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    # 3) 关闭句柄重新打开，整块回读校验
    result["stage"] = "readback"
    bs = int(result.get("block_size") or SECTOR)
    block_off = int(result.get("block_offset") or 0)
    in_block = int(result.get("in_block") or 0)
    try:
        fd2 = _open_device(args.device, False)
        try:
            _flush_block_cache(fd2, args.device)
            readback = _read_at(fd2, block_off, bs)
        finally:
            os.close(fd2)
    except OSError as exc:
        return fail("readback", f"回读校验失败：{describe_error(exc)}")
    if len(readback) != bs:
        return fail("readback", f"回读校验失败：期望 {bs} 字节，实得 {len(readback)} 字节")
    slice_back = readback[in_block:in_block + SECTOR]
    result["readback_sha256"] = sha256_hex(slice_back)
    result["readback_block_sha256"] = sha256_hex(readback)
    result["readback_slice_ok"] = slice_back == payload
    result["readback_block_ok"] = readback == new_block
    result["readback_ok"] = bool(result["readback_slice_ok"] and result["readback_block_ok"])
    if not result["readback_ok"]:
        if slice_back != payload:
            diff = next((i for i in range(SECTOR) if slice_back[i] != payload[i]), -1)
            detail = f"第 {diff} 字节不一致（读出 0x{slice_back[diff]:02x}，应为 0x{payload[diff]:02x}）"
            if diff >= 0 and result.get("original_slice_sha256") is not None:
                detail += "；若该位置与写入前不同，可能是 U 盘虚标容量或末尾区块不可写，建议换盘"
        else:
            detail = "块内未改动的字节被改写（硬件/驱动异常）"
        return fail("readback", "回读内容与负载不一致，校验失败：" + detail)
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def cmd_restore(args) -> dict:
    result = {"ok": False, "op": "restore", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    try:
        original = Path(args.restore_file).read_bytes()
    except OSError as exc:
        return fail("payload", f"读取备份文件失败：{describe_error(exc)}")
    if len(original) not in (SECTOR, *SUPPORTED_BLOCK_SIZES):
        return fail("payload", f"备份文件长度必须为 512 字节（旧版）或 4096 字节（整块），实际 {len(original)} 字节")
    digest = sha256_hex(original)
    result["expected_sha256"] = args.expected_sha256 or digest
    result["backup_sha256"] = digest
    result["backup_bytes"] = len(original)
    if args.expected_sha256 and digest != args.expected_sha256.lower():
        return fail("payload", "备份文件 SHA-256 与记录不一致，拒绝恢复")

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, True)
    except OSError as exc:
        return fail("open", f"无法以读写方式打开设备：{describe_error(exc)}")
    expected_block = None
    try:
        if prepare_target(fd, args.device, args.sector, args.expected_total_sectors, result) is None:
            return fail(result.get("stage", "verify"), result.get("error", "预检失败"))
        bs = result["block_size"]
        payload_off = payload_offset_bytes(args.sector)
        block_off, in_block = split_payload_offset(payload_off, bs)
        result["payload_offset"] = payload_off
        result["block_offset"] = block_off
        result["in_block"] = in_block
        result["original_sha256"] = digest

        if len(original) == bs:
            expected_block = original                      # 整块备份：直接写回整块
            result["restore_mode"] = "whole_block"
        elif len(original) == SECTOR:
            try:
                current, _ib, _bo = read_payload_block(fd, args.sector, bs)
            except OSError as exc:
                return fail("write", f"读取当前逻辑块失败：{describe_error(exc)}")
            expected_block = patched_block(current, in_block, original)
            result["restore_mode"] = "slice_merge"
        else:
            return fail("payload", f"备份文件长度 {len(original)} 与设备逻辑块大小 {bs} 不匹配，拒绝恢复")

        result["stage"] = "write"
        try:
            wrote = _write_at(fd, block_off, expected_block)
        except OSError as exc:
            return fail("write", f"写回原扇区失败：{describe_error(exc)}")
        if wrote != bs:
            return fail("write", f"写回不完整：{wrote}/{bs} 字节")
        _sync(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    result["stage"] = "readback"
    bs = int(result.get("block_size") or SECTOR)
    block_off = int(result.get("block_offset") or 0)
    in_block = int(result.get("in_block") or 0)
    try:
        fd2 = _open_device(args.device, False)
        try:
            _flush_block_cache(fd2, args.device)
            readback = _read_at(fd2, block_off, bs)
        finally:
            os.close(fd2)
    except OSError as exc:
        return fail("readback", f"回读校验失败：{describe_error(exc)}")
    if len(readback) != bs:
        return fail("readback", f"回读校验失败：期望 {bs} 字节，实得 {len(readback)} 字节")
    result["readback_sha256"] = sha256_hex(readback)
    result["readback_ok"] = (readback == expected_block)
    if not result["readback_ok"]:
        return fail("readback", "回读内容与备份不一致，校验失败")
    result["restored_sha256"] = result["readback_sha256"]
    result["restored_payload_sha256"] = sha256_hex(readback[in_block:in_block + SECTOR])
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def cmd_inspect(args) -> dict:
    """只读检查：读取整盘 N-2 所在的完整逻辑块，返回其中 512 字节载荷切片的十六进制与哈希（不做任何写入）。"""
    result = {"ok": False, "op": "inspect", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, False)
    except OSError as exc:
        return fail("open", f"无法打开设备：{describe_error(exc)}")
    try:
        try:
            n, bs = device_geometry(fd, args.device)
        except OSError as exc:
            return fail("geometry", f"读取设备几何信息失败：{describe_error(exc)}")
        result["total_sectors"] = n
        result["block_size"] = bs
        result["logical_block_size"] = bs
        if bs not in SUPPORTED_BLOCK_SIZES:
            return fail("geometry", f"设备逻辑块大小为 {bs} 字节，只支持 512 或 4096 字节")
        if n <= 2:
            return fail("geometry", "设备扇区数异常，拒绝操作")
        if args.expected_total_sectors is not None and n != args.expected_total_sectors:
            return fail("geometry", f"设备容量与预检不一致（期望 {args.expected_total_sectors} 扇区，实际 {n} 扇区），请刷新设备列表后重试")
        if args.sector != n - 2:
            return fail("verify", f"目标扇区必须为整盘 N-2（N={n}，收到 {args.sector}）")
        payload_off = payload_offset_bytes(args.sector)
        block_off, in_block = split_payload_offset(payload_off, bs)
        result["payload_offset"] = payload_off
        result["block_offset"] = block_off
        result["in_block"] = in_block
        try:
            block, in_block, _bo = read_payload_block(fd, args.sector, bs)
        except OSError as exc:
            return fail("read", f"读取逻辑块失败：{describe_error(exc)}")
        data = block[in_block:in_block + SECTOR]
        result["sector_hex"] = data.hex()
        result["sha256"] = sha256_hex(data)
        result["block_sha256"] = sha256_hex(block)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def _powershell_exe() -> str:
    import shutil
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if exe:
        return exe
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.exists():
        return str(candidate)
    raise RuntimeError("未找到 powershell.exe（Windows 10/11 系统自带）")


def cmd_dismount(args) -> dict:
    """Windows：在管理员权限下移除该磁盘所有卷的盘符（临时卸载，重新插拔后恢复），不会写磁盘数据。"""
    result = {"ok": False, "op": "dismount", "disk": args.disk, "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    if platform.system() != "Windows":
        return fail("platform", "dismount 仅在 Windows 下使用")
    disk = int(args.disk)
    if disk < 0:
        return fail("args", "磁盘编号无效")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "$disk = %d\n"
        "try {\n"
        "  $d = Get-Disk -Number $disk -ErrorAction Stop\n"
        "  if ($d.BusType -ne 'USB' -or $d.IsSystem -or $d.IsBoot) {\n"
        "    Write-Output ('ERROR:拒绝卸载非 USB 或系统磁盘 #' + $disk)\n"
        "    exit 1\n"
        "  }\n"
        "  $parts = @(Get-Partition -DiskNumber $disk -ErrorAction Stop | Where-Object { $_.DriveLetter })\n"
        "  if ($parts.Count -eq 0) { Write-Output 'NO_VOLUMES'; exit 0 }\n"
        "  $letters = @()\n"
        "  foreach ($p in $parts) {\n"
        "    $letter = [string]$p.DriveLetter\n"
        "    Remove-PartitionAccessPath -DiskNumber $disk -PartitionNumber $p.PartitionNumber -AccessPath ($letter + ':\\') -ErrorAction Stop\n"
        "    $letters += $letter\n"
        "  }\n"
        "  Write-Output ('DISMISSED:' + ($letters -join ','))\n"
        "} catch { Write-Output ('ERROR:' + $_.Exception.Message); exit 1 }\n"
    ) % disk
    try:
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        proc = subprocess.run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                              capture_output=True, text=True, timeout=90)
    except Exception as exc:  # noqa: BLE001
        return fail("exec", f"卸载失败：{exc}")
    out = (proc.stdout or "").strip()
    if "NO_VOLUMES" in out:
        result.update(ok=True, letters=[], message="该磁盘当前没有已挂载的卷", finished_at=now_iso())
        return result
    if "DISMISSED:" in out:
        tail = out.split("DISMISSED:", 1)[1].strip().splitlines()[0]
        letters = [x.strip() for x in tail.split(",") if x.strip()]
        result.update(ok=True, letters=letters,
                      message="已卸载该磁盘上的卷（盘符已临时移除，重新插拔 U 盘后恢复）", finished_at=now_iso())
        return result
    message = out or (proc.stderr or "").strip() or "卸载失败"
    if "ERROR:" in message:
        message = message.split("ERROR:", 1)[1].strip()
    return fail("dismount", message)


def _write_result(result_file: str, result: dict) -> None:
    if not result_file:
        return
    path = Path(result_file)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        _chown_like_parent(path)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Tesla Root Suite privileged helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_write = sub.add_parser("write", help="备份原始 N-2 扇区并写入负载")
    p_write.add_argument("--device", required=True)
    p_write.add_argument("--sector", required=True, type=int)
    p_write.add_argument("--expected-total-sectors", required=True, type=int)
    p_write.add_argument("--payload-file", required=True)
    p_write.add_argument("--backup-file", required=True)
    p_write.add_argument("--result-file", default="")

    p_restore = sub.add_parser("restore", help="把备份的原始扇区写回 N-2 并校验")
    p_restore.add_argument("--device", required=True)
    p_restore.add_argument("--sector", required=True, type=int)
    p_restore.add_argument("--expected-total-sectors", required=True, type=int)
    p_restore.add_argument("--restore-file", required=True)
    p_restore.add_argument("--expected-sha256", default="")
    p_restore.add_argument("--result-file", default="")

    p_inspect = sub.add_parser("inspect", help="只读检查整盘 N-2 扇区（返回十六进制内容与 SHA-256）")
    p_inspect.add_argument("--device", required=True)
    p_inspect.add_argument("--sector", required=True, type=int)
    p_inspect.add_argument("--expected-total-sectors", required=True, type=int)
    p_inspect.add_argument("--result-file", default="")

    p_dismount = sub.add_parser("dismount", help="Windows：临时移除该磁盘所有卷的盘符（卸载卷）")
    p_dismount.add_argument("--disk", required=True, type=int)
    p_dismount.add_argument("--result-file", default="")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "write":
            result = cmd_write(args)
        elif args.command == "restore":
            result = cmd_restore(args)
        elif args.command == "inspect":
            result = cmd_inspect(args)
        else:
            result = cmd_dismount(args)
    except Exception as exc:  # noqa: BLE001 - 任何异常都要落到 result 文件里
        result = {"ok": False, "op": args.command, "stage": "exception", "error": f"内部错误：{exc}"}
    _write_result(args.result_file, result)
    try:
        print(json.dumps({"ok": bool(result.get("ok"))}, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - 以隐藏窗口启动时 stdout 可能不可用
        pass
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
