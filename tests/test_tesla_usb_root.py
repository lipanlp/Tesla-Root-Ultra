#!/usr/bin/env python3
"""Tesla Root Suite 单元测试：负载格式、设备预检（含 4Kn）、helper 在模拟磁盘上的整块读改写/恢复、离线镜像。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import usb_core as core  # noqa: E402
import app as webapp  # noqa: E402
import helper  # noqa: E402

HELPER = ROOT / "helper.py"
SECTOR = 512


def make_image(path: Path, total_sectors=8192, partitions=((2048, 4096, 0x83),), sig=True):
    """创建模拟磁盘镜像：扇区 0 写入指定 MBR 分区表项，其余为 0。"""
    with open(path, "wb") as fh:
        fh.truncate(total_sectors * SECTOR)
        mbr = bytearray(SECTOR)
        for idx, (start, count, ptype) in enumerate(partitions[:4]):
            entry = bytearray(16)
            entry[4] = ptype
            entry[8:12] = int(start).to_bytes(4, "little")
            entry[12:16] = int(count).to_bytes(4, "little")
            mbr[446 + idx * 16: 446 + (idx + 1) * 16] = entry
        if sig:
            mbr[510:512] = b"\x55\xaa"
        fh.seek(0)
        fh.write(mbr)
    return path


def run_helper(args):
    return subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True)


class PayloadTests(unittest.TestCase):
    def test_default_marker_payload_layout(self):
        payload, layout = core.build_payload(core.DEFAULT_COMMAND)
        self.assertEqual(len(payload), 512)
        self.assertTrue(payload.startswith(b"Intel Raid ISM Cfg Sig. \nE:REMOVE_CMD=/bin/sh -c \"printf usb-cmd-ok >/run/usb-cmd-marker\""))
        self.assertEqual(payload[24], 0x0A)
        self.assertEqual(payload[25:38], b"E:REMOVE_CMD=")
        self.assertEqual(payload[:24], b"Intel Raid ISM Cfg Sig. ")
        body_len = 38 + len(core.DEFAULT_COMMAND)
        self.assertEqual(payload[body_len:], bytes(512 - body_len))
        self.assertEqual(layout["command_bytes"], len(core.DEFAULT_COMMAND))
        self.assertEqual(layout["padding_bytes"], 512 - body_len)
        self.assertEqual(layout["total_bytes"], 512)
        self.assertEqual(layout["sha256"], hashlib.sha256(payload).hexdigest())

    def test_max_command_length_boundary(self):
        payload, layout = core.build_payload("a" * 474)
        self.assertEqual(len(payload), 512)
        self.assertEqual(layout["padding_bytes"], 0)
        self.assertEqual(payload[38:], b"a" * 474)
        with self.assertRaises(ValueError):
            core.build_payload("a" * 475)

    def test_invalid_commands_rejected(self):
        for bad in ["", "echo hi\nid", "echo hi\rid", "echo 中文", "echo \x00", "echo \x1b[31m"]:
            raw, err = core.validate_command(bad)
            self.assertIsNotNone(err, f"should reject {bad!r}")
            self.assertEqual(raw, b"")

    def test_preview_api_matches_builder(self):
        code, body = webapp.api_preview({"command": core.DEFAULT_COMMAND})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        _, layout = core.build_payload(core.DEFAULT_COMMAND)
        self.assertEqual(body["sha256"], layout["sha256"])
        code, body = webapp.api_preview({"command": "a" * 475})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertIn("过长", body["error"])


class EvaluateDeviceTests(unittest.TestCase):
    def base(self, **kw):
        raw = {
            "id": "disk4", "node": "/dev/disk4", "raw_node": "/dev/rdisk4", "name": "TEST USB", "bus": "USB",
            "external": True, "virtual": False, "size_bytes": 8192 * 512, "sector_size": 512,
            "scheme_raw": "FDisk_partition_scheme", "partitions": [{"offset": 2048 * 512, "size": 4096 * 512}],
            "mounted": False, "mount_points": [],
        }
        raw.update(kw)
        return core.evaluate_device(raw)

    def test_valid_disk_passes(self):
        dev = self.base()
        self.assertTrue(dev["eligible"], dev["reasons"])
        self.assertEqual(dev["total_sectors"], 8192)
        self.assertEqual(dev["target_sector"], 8190)
        self.assertEqual(dev["target_offset"], 8190 * 512)
        self.assertEqual(dev["free_tail_sectors"], 8192 - 6144)
        self.assertTrue(all(c["ok"] for c in dev["checks"]))

    def test_gpt_rejected(self):
        dev = self.base(scheme_raw="GUID_partition_scheme")
        self.assertFalse(dev["eligible"])
        self.assertEqual([c["key"] for c in dev["checks"] if not c["ok"]], ["mbr"])
        self.assertTrue(any("GPT" in r for r in dev["reasons"]))

    def make_4kn_raw(self, **kw):
        """4Kn 盘：逻辑块 4096，容量 16 MB，主分区从逻辑块 256 起、占 1024 块（4 MB）。"""
        raw = {
            "id": "disk5", "node": "/dev/disk5", "raw_node": "/dev/rdisk5", "name": "TEST 4KN",
            "bus": "USB", "external": True, "virtual": False,
            "size_bytes": 4096 * 4096, "sector_size": 4096,
            "scheme_raw": "FDisk_partition_scheme",
            "partitions": [{"offset": 256 * 4096, "size": 1024 * 4096}],
            "mounted": False, "mount_points": [],
        }
        raw.update(kw)
        return raw

    def test_4kn_sector_accepted(self):
        dev = core.evaluate_device(self.make_4kn_raw())
        self.assertTrue(dev["eligible"], dev["reasons"])
        # total_sectors / target_sector 一律是 512 字节单位
        self.assertEqual(dev["total_sectors"], 32768)
        self.assertEqual(dev["target_sector"], 32766)
        self.assertEqual(dev["target_offset"], 32766 * 512)
        loc = dev["payload_location"]
        self.assertEqual(loc["block_size"], 4096)
        self.assertEqual(loc["in_block"], 3072)
        self.assertEqual(loc["block_offset"], 32766 * 512 - 3072)
        self.assertEqual(loc["lba_block"], loc["block_offset"] // 4096)
        self.assertEqual(dev["sector_size"], 4096)
        sec = [c for c in dev["checks"] if c["key"] == "sector"][0]
        self.assertTrue(sec["ok"])
        self.assertIn("4Kn", sec["detail"])

    def test_4kn_tail_occupied_rejected(self):
        # 分区以逻辑块为单位：256 + 3968 = 4224 块 → 覆盖到 512 单位 33792 > 32766
        raw = self.make_4kn_raw(partitions=[{"offset": 256 * 4096, "size": 3968 * 4096}])
        dev = core.evaluate_device(raw)
        self.assertFalse(dev["eligible"])
        self.assertEqual({c["key"] for c in dev["checks"] if not c["ok"]}, {"tail"})

    def test_unsupported_sector_rejected(self):
        dev = self.base(sector_size=2048, size_bytes=2048 * 4096)
        self.assertFalse(dev["eligible"])
        failed = {c["key"] for c in dev["checks"] if not c["ok"]}
        self.assertEqual(failed, {"sector", "tail"})

    def test_payload_location_formula(self):
        # 64 MB 4Kn 盘：N(512)=131072 → 偏移 131070*512 = 0x3FFF600，块 0x3FFF000 内偏移 1536? 不：in_block = 3072
        for total_bytes, bs, expect_in in [
            (8192 * 512, 512, 0),
            (64 * 1024 * 1024, 4096, 3072),
            (4096 * 4096, 4096, 3072),
        ]:
            loc = core.payload_location(total_bytes, bs)
            self.assertEqual(loc["offset"], (total_bytes // 512 - 2) * 512)
            self.assertEqual(loc["block_offset"] % bs, 0)
            self.assertEqual(loc["offset"] - loc["block_offset"], expect_in)
            self.assertEqual(loc["block_offset"] + loc["in_block"], loc["offset"])
        with self.assertRaises(ValueError):
            core.payload_location(8192 * 512, 2048)

    def test_windows_error_diagnostics(self):
        self.assertIn("写保护", core.win32_error_text(19))
        self.assertIn("占用", core.win32_error_text(32))
        self.assertIn("4Kn", core.win32_error_text(87))
        self.assertIn("Win32 错误码 9999", core.win32_error_text(9999))
        self.assertIn("虚标", core.diagnose_windows_error(19, "readback"))
        self.assertEqual(helper.win32_error_text(19), core.win32_error_text(19))
        self.assertIn("4Kn", helper.win32_error_text(87))
        self.assertIn("Win32 错误码 9999", helper.win32_error_text(9999))

    def test_no_tail_space_rejected(self):
        # 分区一直占到整盘末尾：N-2 落入分区范围
        dev = self.base(partitions=[{"offset": 2048 * 512, "size": (8192 - 2048) * 512}])
        self.assertFalse(dev["eligible"])
        failed = {c["key"] for c in dev["checks"] if not c["ok"]}
        self.assertEqual(failed, {"tail"})

    def test_target_equals_last_used_is_allowed(self):
        # 分区恰好结束在 N-2：N-2 是第一个未分配扇区，允许写入
        dev = self.base(partitions=[{"offset": 2048 * 512, "size": (8190 - 2048) * 512}])
        self.assertTrue(dev["eligible"], dev["reasons"])

    def test_target_inside_partition_rejected(self):
        # 分区结束在 N-1：N-2 被分区占用
        dev = self.base(partitions=[{"offset": 2048 * 512, "size": (8191 - 2048) * 512}])
        self.assertFalse(dev["eligible"])
        self.assertEqual({c["key"] for c in dev["checks"] if not c["ok"]}, {"tail"})

    def test_unknown_layout_rejected(self):
        dev = self.base(layout_unknown=True)
        self.assertFalse(dev["eligible"])
        self.assertEqual({c["key"] for c in dev["checks"] if not c["ok"]}, {"tail"})
        self.assertIn("无法确认分区布局", dev["reasons"][0])

    def test_non_external_rejected(self):
        dev = self.base(external=False)
        self.assertFalse(dev["eligible"])
        self.assertEqual({c["key"] for c in dev["checks"] if not c["ok"]}, {"external"})


class HelperDiskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.img = make_image(self.dir / "fake-disk.img")
        self.original_bytes = self.img.read_bytes()
        self.original_sha = hashlib.sha256(self.original_bytes).hexdigest()
        self.payload, self.layout = core.build_payload(core.DEFAULT_COMMAND)
        self.payload_file = self.dir / "payload.bin"
        self.payload_file.write_bytes(self.payload)
        self.backup_file = self.dir / "original_sector.bin"
        self.result_file = self.dir / "result.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write_args(self, **kw):
        cfg = {
            "device": str(self.img), "sector": "8190", "expected": "8192",
            "payload": str(self.payload_file), "backup": str(self.backup_file),
            "result": str(self.result_file),
        }
        cfg.update(kw)
        return ["write", "--device", cfg["device"], "--sector", cfg["sector"],
                "--expected-total-sectors", cfg["expected"], "--payload-file", cfg["payload"],
                "--backup-file", cfg["backup"], "--result-file", cfg["result"]]

    def read_result(self):
        return json.loads(self.result_file.read_text())

    def test_write_then_restore_roundtrip(self):
        proc = run_helper(self.write_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = self.read_result()
        self.assertTrue(res["ok"])
        self.assertTrue(res["readback_ok"])
        self.assertEqual(res["original_sha256"], hashlib.sha256(bytes(512)).hexdigest())
        self.assertEqual(res["payload_sha256"], self.layout["sha256"])
        self.assertEqual(res["readback_sha256"], self.layout["sha256"])
        self.assertEqual(res["total_sectors"], 8192)
        # 备份文件是 512 字节全零
        self.assertEqual(self.backup_file.read_bytes(), bytes(512))
        # 只有 N-2 扇区被改动
        raw = self.img.read_bytes()
        off = 8190 * 512
        self.assertEqual(raw[off:off + 512], self.payload)
        self.assertEqual(raw[:off], self.original_bytes[:off])
        self.assertEqual(raw[off + 512:], self.original_bytes[off + 512:])

        # 恢复
        restore_result = self.dir / "restore.json"
        proc = run_helper([
            "restore", "--device", str(self.img), "--sector", "8190",
            "--expected-total-sectors", "8192", "--restore-file", str(self.backup_file),
            "--expected-sha256", res["original_sha256"], "--result-file", str(restore_result),
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res2 = json.loads(restore_result.read_text())
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["readback_ok"])
        self.assertEqual(res2["restored_sha256"], res["original_sha256"])
        self.assertEqual(hashlib.sha256(self.img.read_bytes()).hexdigest(), self.original_sha)

    def test_macos_geometry_uses_sdk_block_count_ioctl(self):
        # sys/disk.h: _IOR('d', 25, uint64_t); 17 is not DKIOCGETBLOCKCOUNT.
        self.assertEqual(helper.DKIOCGETBLOCKCOUNT, 0x40086419)
        self.assertEqual(helper.DKIOCGETBLOCKSIZE, 0x40046418)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "fake-device"
            path.touch()
            geometry_calls = []

            def fake_ioctl(fd, request, buf, mutate=False):
                geometry_calls.append((request, len(buf), mutate))
                if request == helper.DKIOCGETBLOCKCOUNT:
                    buf[:] = (8192).to_bytes(8, "little")
                elif request == helper.DKIOCGETBLOCKSIZE:
                    buf[:] = (512).to_bytes(4, "little")
                else:
                    raise OSError(25, "Inappropriate ioctl for device")

            with mock.patch.object(helper.platform, "system", return_value="Darwin"), \
                 mock.patch("fcntl.ioctl", side_effect=fake_ioctl):
                geometry = helper.device_geometry(0, "/dev/fake-device")
            self.assertEqual(geometry, (8192, 512))
            self.assertEqual(
                geometry_calls,
                [(0x40086419, 8, True), (0x40046418, 4, True)],
            )

    def test_macos_authorization_failure_has_recovery_hint(self):
        for failure, expected in [
            (OSError(1, "operation not permitted"), "osascript"),
            (subprocess.TimeoutExpired(["osascript"], 300), "sudo python3 app.py"),
        ]:
            with mock.patch.object(core, "is_privileged", return_value=False), \
                 mock.patch.object(core.platform, "system", return_value="Darwin"), \
                 mock.patch.object(core.subprocess, "run", side_effect=failure):
                rc, message = core.run_privileged_helper(["write"])
            self.assertEqual(rc, 1)
            self.assertIn(expected, message)
            self.assertIn("sudo python3 app.py", message)

        result = subprocess.CompletedProcess(["osascript"], 1, stdout="", stderr="execution error: -1743")
        with mock.patch.object(core, "is_privileged", return_value=False), \
             mock.patch.object(core.platform, "system", return_value="Darwin"), \
             mock.patch.object(core.subprocess, "run", return_value=result):
            rc, message = core.run_privileged_helper(["write"])
        self.assertEqual(rc, 1)
        self.assertIn("sudo python3 app.py", message)

    def test_rejects_wrong_expected_total_sectors(self):
        proc = run_helper(self.write_args(expected="8193"))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("容量与预检不一致", res["error"])
        self.assertEqual(hashlib.sha256(self.img.read_bytes()).hexdigest(), self.original_sha)
        self.assertFalse(self.backup_file.exists())

    def test_rejects_sector_inside_partition(self):
        # 分区覆盖到盘尾：N-2 落在分区里
        img2 = make_image(self.dir / "overlap.img", partitions=[(2048, 8192 - 2048, 0x83)])
        sha_before = hashlib.sha256(img2.read_bytes()).hexdigest()
        proc = run_helper(self.write_args(device=str(img2)))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("位于 MBR 分区", res["error"])
        self.assertEqual(hashlib.sha256(img2.read_bytes()).hexdigest(), sha_before)

    def test_rejects_gpt_protective_mbr(self):
        img3 = make_image(self.dir / "gpt.img", partitions=[(1, 8191, 0xEE)])
        proc = run_helper(self.write_args(device=str(img3)))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("GPT", res["error"])

    def test_rejects_missing_mbr_signature(self):
        img4 = make_image(self.dir / "nosig.img", sig=False)
        proc = run_helper(self.write_args(device=str(img4)))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("0x55AA", res["error"])

    def test_rejects_bad_payload_size(self):
        bad = self.dir / "bad.bin"
        bad.write_bytes(b"x" * 100)
        proc = run_helper(self.write_args(payload=str(bad)))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("512", res["error"])


class WriteGuardTests(unittest.TestCase):
    def test_active_backup_detection(self):
        with tempfile.TemporaryDirectory() as td:
            old_root = core.BACKUP_ROOT
            try:
                core.BACKUP_ROOT = Path(td)
                dev = {"name": "TEST USB", "total_sectors": 8192, "target_sector": 8190}
                self.assertIsNone(core.find_active_backup(dev))
                op = core.BACKUP_ROOT / "20260101-000000_disk4_abcd"
                op.mkdir(parents=True)
                meta = {
                    "id": op.name, "status": "written", "created_at": "2026-01-01T00:00:00",
                    "device": {"name": "TEST USB", "total_sectors": 8192}, "sector": 8190,
                    "original_sha256": "00" * 32,
                }
                (op / "meta.json").write_text(json.dumps(meta))
                active = core.find_active_backup(dev)
                self.assertIsNotNone(active)
                self.assertEqual(active["id"], op.name)
                self.assertEqual(len(core.load_backups()), 1)
                # 恢复后不再阻塞
                meta["status"] = "restored"
                (op / "meta.json").write_text(json.dumps(meta))
                self.assertIsNone(core.find_active_backup(dev))
                self.assertEqual(core.load_backups()[0]["status"], "restored")
            finally:
                core.BACKUP_ROOT = old_root


class HelperInspectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.img = make_image(self.dir / "fake-disk.img")
        self.original = self.img.read_bytes()
        self.result_file = self.dir / "inspect.json"

    def tearDown(self):
        self.tmp.cleanup()

    def inspect_args(self, sector="8190", expected="8192"):
        return ["inspect", "--device", str(self.img), "--sector", sector,
                "--expected-total-sectors", expected, "--result-file", str(self.result_file)]

    def read_result(self):
        return json.loads(self.result_file.read_text())

    def test_inspect_empty_tail_sector_is_read_only(self):
        proc = run_helper(self.inspect_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = self.read_result()
        self.assertTrue(res["ok"])
        self.assertEqual(res["op"], "inspect")
        self.assertEqual(res["total_sectors"], 8192)
        self.assertEqual(res["block_size"], 512)
        self.assertEqual(len(res["sector_hex"]), 1024)
        self.assertEqual(bytes.fromhex(res["sector_hex"]), bytes(512))
        self.assertEqual(res["sha256"], hashlib.sha256(bytes(512)).hexdigest())
        # 只读：镜像未发生变化
        self.assertEqual(self.img.read_bytes(), self.original)

    def test_inspect_decodes_written_rootssh_payload(self):
        import rootssh_kit as rsk
        # trigger_command 会写 fixip_token：必须隔离运行时目录，不能污染仓库根目录的 rootssh_runtime/。
        # 注意：真机上仓库根可能已经存在正在使用的 rootssh_runtime（真实使用后的状态），所以断言
        # 「测试前后仓库根的 fixip_token 没有被创建/改动」，而不是断言文件不存在。
        live_token = ROOT / "rootssh_runtime" / "fixip_token"
        before = live_token.read_bytes() if live_token.exists() else None
        with tempfile.TemporaryDirectory() as rt, mock.patch.dict(os.environ, {"ROOTSSH_RUNTIME": rt}):
            cmd = rsk.trigger_command(["192.168.0.22"])
            self.assertTrue(Path(rt, "fixip_token").is_file())
        after = live_token.read_bytes() if live_token.exists() else None
        self.assertEqual(before, after, "测试不应在仓库根写入或改动 fixip_token")
        payload, layout = core.build_payload(cmd)
        with open(self.img, "r+b") as fh:
            fh.seek(8190 * 512)
            fh.write(payload)
        proc = run_helper(self.inspect_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = self.read_result()
        self.assertTrue(res["ok"])
        self.assertEqual(res["sha256"], layout["sha256"])
        data = bytes.fromhex(res["sector_hex"])
        self.assertEqual(data, payload)
        parsed = rsk.parse_payload_sector(data)
        self.assertTrue(parsed["is_rootssh"])
        self.assertEqual(parsed["cmd"], cmd)

    def test_inspect_rejects_wrong_sector_and_total(self):
        proc = run_helper(self.inspect_args(sector="8189"))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("N-2", res["error"])
        proc = run_helper(self.inspect_args(expected="8193"))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("预检", res["error"])



def make_4kn_image(path: Path, blocks=1024, part_start_block=256, part_blocks=400, fill=0xA5):
    """4096 字节逻辑块的模拟 4Kn 盘：总 blocks*4096 字节；主分区表项以逻辑块为单位。"""
    with open(path, "wb") as fh:
        fh.truncate(blocks * 4096)
        last = bytearray([fill]) * 4096
        fh.seek((blocks - 1) * 4096)
        fh.write(last)
        mbr = bytearray(512)
        entry = bytearray(16)
        entry[4] = 0x83
        entry[8:12] = int(part_start_block).to_bytes(4, "little")
        entry[12:16] = int(part_blocks).to_bytes(4, "little")
        mbr[446:462] = entry
        mbr[510:512] = b"\x55\xaa"
        fh.seek(0)
        fh.write(mbr)
    return path


class Helper4KnTests(unittest.TestCase):
    """4Kn（4096B 逻辑块）整块读改写：模拟盘是普通文件，用 mock 把 geometry 报告成 4096。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.img = make_4kn_image(self.dir / "fake-4kn.img")
        self.original = self.img.read_bytes()
        self.payload, self.layout = core.build_payload(core.DEFAULT_COMMAND)
        self.payload_file = self.dir / "payload.bin"
        self.payload_file.write_bytes(self.payload)
        self.backup_file = self.dir / "original_sector.bin"
        self.result_file = self.dir / "result.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_helper_inproc(self, argv, geometry=(8192, 4096)):
        with mock.patch.object(helper, "device_geometry", return_value=geometry):
            rc = helper.main(argv)
        return rc, (json.loads(self.result_file.read_text()) if self.result_file.exists() else {})

    def write_args(self, **kw):
        cfg = {"sector": "8190", "expected": "8192", "payload": str(self.payload_file),
               "backup": str(self.backup_file), "result": str(self.result_file)}
        cfg.update(kw)
        return ["write", "--device", str(self.img), "--sector", cfg["sector"],
                "--expected-total-sectors", cfg["expected"], "--payload-file", cfg["payload"],
                "--backup-file", cfg["backup"], "--result-file", cfg["result"]]

    def restore_args(self, backup, expected_sha, **kw):
        cfg = {"sector": "8190", "expected": "8192", "result": str(self.result_file)}
        cfg.update(kw)
        return ["restore", "--device", str(self.img), "--sector", cfg["sector"],
                "--expected-total-sectors", cfg["expected"], "--restore-file", str(backup),
                "--expected-sha256", expected_sha, "--result-file", cfg["result"]]

    def test_write_4kn_backs_up_whole_block_and_changes_only_512_slice(self):
        rc, res = self.run_helper_inproc(self.write_args())
        self.assertEqual(rc, 0, res.get("error"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["logical_block_size"], 4096)
        self.assertEqual(res["block_size"], 4096)
        self.assertEqual(res["total_sectors"], 8192)
        self.assertEqual(res["payload_offset"], 8190 * 512)
        self.assertEqual(res["block_offset"], 8190 * 512 - 3072)
        self.assertEqual(res["in_block"], 3072)
        self.assertEqual(res["backup_bytes"], 4096)
        # 备份是整块（4096 字节），哈希对整块
        orig_block = self.original[-4096:]
        self.assertEqual(self.backup_file.read_bytes(), orig_block)
        self.assertEqual(res["original_sha256"], hashlib.sha256(orig_block).hexdigest())
        self.assertEqual(res["original_slice_sha256"], hashlib.sha256(orig_block[3072:3584]).hexdigest())
        # 回读：512 切片哈希 = 负载哈希，整块哈希 = 预期块哈希
        self.assertEqual(res["readback_sha256"], self.layout["sha256"])
        expected_block = bytearray(orig_block)
        expected_block[3072:3584] = self.payload
        self.assertEqual(res["readback_block_sha256"], hashlib.sha256(bytes(expected_block)).hexdigest())
        self.assertTrue(res["readback_ok"])
        # 盘上：只有块内 [3072, 3584) 变了，其余 3584 字节原样
        after = self.img.read_bytes()
        self.assertEqual(after[-4096:-1024], bytes(orig_block[:3072]))
        self.assertEqual(after[-1024:-512], self.payload)
        self.assertEqual(after[-512:], bytes(orig_block[3584:]))
        self.assertEqual(after[:-4096], self.original[:-4096])

    def test_restore_4kn_whole_block_roundtrip(self):
        rc, res = self.run_helper_inproc(self.write_args())
        self.assertEqual(rc, 0, res.get("error"))
        rc, res2 = self.run_helper_inproc(self.restore_args(self.backup_file, res["original_sha256"]))
        self.assertEqual(rc, 0, res2.get("error"))
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["restore_mode"], "whole_block")
        self.assertEqual(res2["logical_block_size"], 4096)
        self.assertEqual(res2["restored_sha256"], res["original_sha256"])
        self.assertEqual(res2["restored_payload_sha256"], res["original_slice_sha256"])
        self.assertTrue(res2["readback_ok"])
        self.assertEqual(self.img.read_bytes(), self.original)

    def test_restore_4kn_accepts_legacy_512_backup_by_slice_merge(self):
        rc, res = self.run_helper_inproc(self.write_args())
        self.assertEqual(rc, 0, res.get("error"))
        legacy = self.dir / "legacy_512.bin"
        legacy.write_bytes(bytes(512))            # 旧版 512 字节备份（该盘块内原始切片为全 0）
        rc, res2 = self.run_helper_inproc(self.restore_args(legacy, hashlib.sha256(bytes(512)).hexdigest()))
        self.assertEqual(rc, 0, res2.get("error"))
        self.assertEqual(res2["restore_mode"], "slice_merge")
        self.assertTrue(res2["readback_ok"])
        after = self.img.read_bytes()
        self.assertEqual(after[-4096:-1024], self.original[-4096:-1024])   # 块内其他字节保持 A5
        self.assertEqual(after[-1024:-512], bytes(512))
        self.assertEqual(after[-512:], self.original[-512:])

    def test_inspect_4kn_reads_512_slice_inside_whole_block(self):
        self.result_file = self.dir / "inspect.json"
        argv = ["inspect", "--device", str(self.img), "--sector", "8190",
                "--expected-total-sectors", "8192", "--result-file", str(self.result_file)]
        rc, res = self.run_helper_inproc(argv)
        self.assertEqual(rc, 0, res.get("error"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["block_size"], 4096)
        self.assertEqual(res["in_block"], 3072)
        self.assertEqual(len(res["sector_hex"]), 1024)
        # 4Kn 块里 512 字节载荷切片位于 [3072, 3584)，inspect 返回的正是切片而不是块头
        self.assertEqual(bytes.fromhex(res["sector_hex"]), self.original[-4096:][3072:3584])
        self.assertEqual(res["block_sha256"], hashlib.sha256(self.original[-4096:]).hexdigest())
        self.assertEqual(self.img.read_bytes(), self.original)             # 只读

    def test_4kn_rejects_partition_covering_target_in_block_units(self):
        # 分区从逻辑块 256 起，占 992 块 → 覆盖到 512 单位 (256+992)*8 = 9984 > 8190
        img2 = make_4kn_image(self.dir / "overlap4k.img", part_blocks=992)
        sha_before = hashlib.sha256(img2.read_bytes()).hexdigest()
        argv = self.write_args()
        idx = argv.index("--device")
        argv[idx + 1] = str(img2)
        rc, res = self.run_helper_inproc(argv)
        self.assertNotEqual(rc, 0)
        self.assertIn("位于 MBR 分区", res["error"])
        self.assertEqual(hashlib.sha256(img2.read_bytes()).hexdigest(), sha_before)

    def test_unsupported_block_size_rejected(self):
        rc, res = self.run_helper_inproc(self.write_args(), geometry=(8192, 2048))
        self.assertNotEqual(rc, 0)
        self.assertIn("只支持 512 或 4096", res["error"])
        self.assertEqual(self.img.read_bytes(), self.original)

    def test_4kn_raw_device_rejects_sub_block_reads(self):
        """回归：真实 4Kn 原始设备不接受 512 字节读（EINVAL / WinError 87）。

        prepare_target 过去按 512 字节读第 0 块解析 MBR → 实盘 100% 失败。这里给 _read_at / _write_at
        套上「只允许整块 4096 字节 I/O」的守卫（普通稀疏文件不会这样报错，所以旧测试抓不到）。
        """
        real_read, real_write = helper._read_at, helper._write_at
        seen = []

        def block_read(fd, offset, size):
            seen.append(("r", offset, size))
            if offset % 4096 or size % 4096:
                raise OSError(22, "Invalid argument")      # 内核在 4Kn 盘上对非整块读写的拒绝
            return real_read(fd, offset, size)

        def block_write(fd, offset, data):
            seen.append(("w", offset, len(data)))
            if offset % 4096 or len(data) % 4096:
                raise OSError(22, "Invalid argument")
            return real_write(fd, offset, data)

        with mock.patch.object(helper, "_read_at", side_effect=block_read), \
             mock.patch.object(helper, "_write_at", side_effect=block_write):
            rc, res = self.run_helper_inproc(self.write_args())
            self.assertEqual(rc, 0, res.get("error"))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["mbr_block_size"], 4096)
            # 第 0 块必须整块读（4096），不能只读 512
            self.assertIn(("r", 0, 4096), seen)
            self.assertNotIn(("r", 0, 512), seen)
            # 恢复同样整块
            rc2, res2 = self.run_helper_inproc(self.restore_args(self.backup_file, res["original_sha256"]))
            self.assertEqual(rc2, 0, res2.get("error"))
            self.assertTrue(res2["ok"], res2)
        self.assertEqual(self.img.read_bytes(), self.original)

    def test_windows_geometry_returns_512byte_units_for_4kn(self):
        """回归：_win_disk_geometry 曾返回 disk_size // bytes_per_sector（4Kn 上小 8 倍）→ 容量不匹配。"""
        import struct as _struct
        for bs in (512, 4096):
            disk_size = 64 * 1024 * 1024
            raw = _struct.pack("<QIIIIQ", 100, 12, 255, 63, bs, disk_size)
            n, block = helper._parse_win_geometry(raw)
            self.assertEqual(block, bs)
            self.assertEqual(n, disk_size // 512, "总扇区数必须是 512 字节单位")
        with self.assertRaises(OSError):
            helper._parse_win_geometry(_struct.pack("<QIIIIQ", 0, 0, 0, 0, 0, 4096))

    def test_macos_geometry_normalizes_4kn_block_count_to_512_units(self):
        calls = []

        def fake_ioctl(fd, request, buf, mutate=False):
            calls.append(request)
            if request == helper.DKIOCGETBLOCKCOUNT:
                buf[:] = (1024).to_bytes(8, "little")          # 1024 个 4Kn 块 = 4 MB
            elif request == helper.DKIOCGETBLOCKSIZE:
                buf[:] = (4096).to_bytes(4, "little")
            else:
                raise OSError(25, "Inappropriate ioctl for device")

        with mock.patch.object(helper.platform, "system", return_value="Darwin"), \
             mock.patch("fcntl.ioctl", side_effect=fake_ioctl):
            geometry = helper.device_geometry(0, "/dev/fake-device")
        self.assertEqual(geometry, (8192, 4096))


class OfflineImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_image_layout_mbr_fat32_and_payload(self):
        import struct
        out = self.dir / "usb.img"
        res = core.build_offline_image(out, size_mb=64)
        self.assertTrue(res["ok"])
        self.assertEqual(res["size_bytes"], 64 * 1024 * 1024)
        self.assertEqual(out.stat().st_size, 64 * 1024 * 1024)
        with open(out, "rb") as fh:
            mbr = fh.read(512)
            self.assertEqual(mbr[510:512], b"\x55\xaa")
            self.assertEqual(mbr[446 + 4], 0x0C)
            part_start = struct.unpack_from("<I", mbr, 446 + 8)[0]
            part_count = struct.unpack_from("<I", mbr, 446 + 12)[0]
            self.assertEqual((part_start, part_count), (2048, 131072 - 2048 - 2048))
            fh.seek(part_start * 512)
            bs = fh.read(512)
            self.assertEqual(bs[510:512], b"\x55\xaa")
            self.assertEqual(struct.unpack_from("<H", bs, 0x0B)[0], 512)      # bytes/sector
            self.assertEqual(bs[0x0D], 1)                                     # sectors/cluster
            self.assertEqual(struct.unpack_from("<H", bs, 0x0E)[0], 32)       # reserved
            self.assertEqual(bs[0x10], 2)                                     # nfats
            self.assertEqual(struct.unpack_from("<I", bs, 0x20)[0], part_count)
            self.assertEqual(bs[0x52:0x5A], b"FAT32   ")
            self.assertEqual(bs[0x47:0x52], b"TESLACAM   ")
            # 分区末尾之后（N-2 之前）保持未分配（全 0）
            target = (64 * 1024 * 1024 // 512 - 2) * 512
            self.assertEqual(res["plan"]["target_offset"], target)
            fh.seek(part_start * 512 + part_count * 512)
            tail = fh.read(target - (part_start + part_count) * 512)
            self.assertEqual(tail, bytes(len(tail)))
            fh.seek(target)
            payload = fh.read(512)
            self.assertTrue(payload.startswith(b"Intel Raid ISM Cfg Sig. \nE:REMOVE_CMD="))
            self.assertEqual(hashlib.sha256(payload).hexdigest(), res["payload_sha256"])
            # helper 只读检查能解析出同一个 N-2 载荷
            rfile = self.dir / "inspect.json"
            proc = run_helper(["inspect", "--device", str(out), "--sector", str(64 * 1024 * 1024 // 512 - 2),
                               "--expected-total-sectors", str(64 * 1024 * 1024 // 512),
                               "--result-file", str(rfile)])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ins = json.loads(rfile.read_text())
            self.assertTrue(ins["ok"])
            self.assertEqual(ins["sha256"], res["payload_sha256"])

    def test_image_default_evaluate_device_eligible(self):
        out = self.dir / "usb.img"
        core.build_offline_image(out, size_mb=64)
        dev = core.evaluate_device({
            "id": "img", "node": str(out), "raw_node": str(out), "name": "IMG", "bus": "USB",
            "external": True, "virtual": False, "size_bytes": out.stat().st_size, "sector_size": 512,
            "scheme_raw": "FDisk_partition_scheme",
            "partitions": [{"offset": 2048 * 512, "size": (131072 - 4096) * 512}],
            "mounted": False, "mount_points": [],
        })
        self.assertTrue(dev["eligible"], dev["reasons"])
        self.assertEqual(dev["target_sector"], 131070)

    def test_image_size_and_label_validation(self):
        out = self.dir / "bad.img"
        for bad in (10, core.IMAGE_MAX_MB + 1, True, "64"):
            with self.assertRaises(ValueError):
                core.build_offline_image(out, size_mb=bad)
        with self.assertRaises(ValueError):
            core.build_offline_image(out, size_mb=64, label="BAD LABEL")
        with self.assertRaises(ValueError):
            core.build_offline_image(out, size_mb=64, command="echo 中文")
        self.assertFalse(out.exists())

    def test_image_uses_given_command(self):
        out = self.dir / "cmd.img"
        res = core.build_offline_image(out, size_mb=40, command='echo hi >/tmp/x')
        payload, _ = core.build_payload('echo hi >/tmp/x')
        with open(out, "rb") as fh:
            fh.seek(res["plan"]["target_offset"])
            self.assertEqual(fh.read(512), payload)

    def test_min_image_builds_valid_fat32_geometry(self):
        plan = core.image_plan(core.IMAGE_MIN_MB)
        self.assertGreaterEqual(plan["clusters"], 65525)
        self.assertEqual(plan["clusters"], (plan["part_size"] - plan["data_start_sector"]) // plan["sectors_per_cluster"])
        self.assertLess(plan["fat_sz_sectors"], plan["data_start_sector"])

if __name__ == "__main__":
    unittest.main()
