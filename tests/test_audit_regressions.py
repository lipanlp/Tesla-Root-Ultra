"""针对全仓库深度审计修复的核心 bug 的回归测试。"""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as webapp
import helper
import rootssh_ops as rso
import usb_core as core
from patches import mcu_sentry, transport as pt


class AuditRegressionTests(unittest.TestCase):
    def test_fat32_geometry_does_not_infinite_loop_on_boundary_sizes(self):
        # 66/131/196 MB 曾触发 fat_sz 在 k 与 k+1 间死循环震荡
        for mb in (36, 64, 66, 131, 196, 261, 326, 512):
            plan = core.image_plan(mb)
            fat_sz, data_start, clusters, spc = core.fat32_geometry(plan["part_size"])
            self.assertGreaterEqual(clusters, 65525)
            self.assertGreaterEqual(fat_sz * core.SECTOR_SIZE, (clusters + 2) * 4)
            self.assertGreater(data_start, 0)
            self.assertGreaterEqual(spc, 1)

    def test_bool_same_and_looks_changed_do_not_conflate_non_booleans(self):
        self.assertTrue(rso._bool_same("true", "1"))
        self.assertTrue(rso._bool_same("false", "0"))
        self.assertFalse(rso._bool_same("en_US", "zh_CN"))
        self.assertFalse(rso._bool_same("0", "2"))
        self.assertFalse(rso._bool_same("en_US", "false"))
        self.assertTrue(rso._looks_changed("en_US", "zh_CN"))
        self.assertTrue(rso._looks_changed("2", "0"))
        self.assertFalse(rso._looks_changed("zh_CN", "zh_CN"))

    def test_gui_cn_jcc_6byte_preserves_length_and_jump_target(self):
        # cmp eax, 0x434e (3d 4e 43 00 00) + je rel32 (0f 84 11 22 33 44)
        code = b"\x90\x90\x3d\x4e\x43\x00\x00\x0f\x84\x11\x22\x33\x44\x90\x90\x90"
        with mock.patch.object(mcu_sentry, "_rd", return_value=code):
            hit = mcu_sentry._gui_cn_jcc(0x1000, len(code))
        self.assertIsNotNone(hit)
        self.assertEqual(hit["off"], 0x1007)
        self.assertEqual(hit["old"], "0f8411223344")
        self.assertEqual(hit["new"], "90e911223344")
        self.assertEqual(len(hit["old"]), len(hit["new"]))

    def test_transport_quotes_known_hosts_with_spaces_and_run_ok_empty_err(self):
        with tempfile.TemporaryDirectory(prefix="Tesla Root ") as td:
            with mock.patch.object(pt.rsk, "runtime_dir", return_value=Path(td)):
                tr = pt.Transport(pt.Target(mode="tailscale", host="tesla-mcu", port=2222, user="root"))
                opts = tr._options("-p")
        kh_opts = [o for o in opts if o.startswith("UserKnownHostsFile=")]
        self.assertEqual(len(kh_opts), 1)
        self.assertTrue(kh_opts[0].startswith('UserKnownHostsFile="') and kh_opts[0].endswith('"'))

        tr2 = pt.Transport(pt.Target(mode="tailscale", host="tesla-mcu", port=2222, user="root"))
        with mock.patch.object(tr2, "run", return_value=(0, "ok\n", "")):
            ok, out, err = tr2.run_ok("echo ok")
        self.assertTrue(ok)
        self.assertEqual(out, "ok\n")
        self.assertEqual(err, "")

    def test_read_json_rejects_malformed_nondict_and_oversized(self):
        def call_read(raw: bytes, length_hdr: str | None = None):
            h = webapp.Handler.__new__(webapp.Handler)
            h.headers = {"Content-Length": str(len(raw)) if length_hdr is None else length_hdr}
            h.rfile = io.BytesIO(raw)
            return h._read_json()

        body, code, _ = call_read(b'{"a": 1}')
        self.assertEqual((body, code), ({"a": 1}, 200))

        body, code, _ = call_read(b"[1, 2, 3]")
        self.assertIsNone(body)
        self.assertEqual(code, 400)

        body, code, _ = call_read(b"{broken")
        self.assertIsNone(body)
        self.assertEqual(code, 400)

        body, code, _ = call_read(b"", length_hdr="99999999")
        self.assertIsNone(body)
        self.assertEqual(code, 413)

    def test_4kn_block_overlap_rejected_when_partition_ends_in_last_4k_block(self):
        # 4Kn 盘共 1024 个 4K 块 = 8192 个 512B 扇区，N-2 = 8190，所在 4K 块为 [8184, 8192)
        # 若分区占到 512B 扇区 8186（未覆盖 8190，但落入同一 4K RMW 块），必须拒绝
        raw = {
            "id": "disk9", "node": "/dev/disk9", "raw_node": "/dev/rdisk9",
            "name": "4Kn USB", "bus": "USB", "external": True, "virtual": False,
            "size_bytes": 8192 * 512, "sector_size": 4096,
            "scheme_raw": "FDisk_partition_scheme",
            "partitions": [{"offset": 2048 * 512, "size": (8186 - 2048) * 512}],
            "mounted": False, "mount_points": [],
        }
        ev = core.evaluate_device(raw)
        self.assertFalse(ev["eligible"])
        self.assertTrue(any("尾部未分配空间" in r for r in ev["reasons"]))

    def test_ui_critical_fixes_present(self):
        html = (Path(webapp.ROOT) / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('case "rs-file-item":', html)
        self.assertNotIn('case "rs-files-item":', html)
        self.assertIn("function rsChannelReady()", html)
        self.assertIn("function isActiveBackupStatus(", html)
        self.assertIn("keep_tailscale: keep", html)
        self.assertIn("rsH(extra ||", html)


if __name__ == "__main__":
    unittest.main()
