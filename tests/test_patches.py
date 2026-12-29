#!/usr/bin/env python3
"""车机补丁引擎（patches/）单元测试。

全部用 MockTransport（实现 run / run_ok / check）或 mock.patch 驱动，不连接真实车机、
不修改任何真实设备。覆盖：
  * 传输层：tunnel 动态密钥 / tailscale 目标校验 / 上下文隔离
  * A 区：哨兵状态解析、多层 umount 命令生成、preflight 原字节门禁
  * B 区：七组数据完整性（偏移不重叠、old/new 等长）、状态分类、原字节不符阻断（不发出 dd）
  * C 区：28 处写入表、关键字节表、合成 ELF 的段表/代码页写入、哈希门禁、配色改写、preflight
  * 定位器：内置表与字节核对、无依赖时的拒绝
  * app.py：/api/patches/* 白名单、OPS_LOCK 互斥、启用前强制 preflight（412）、离线镜像 API
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as webapp  # noqa: E402
import rootssh_kit as rsk  # noqa: E402
import rootssh_ops as rso  # noqa: E402
import usb_core as core  # noqa: E402
from patches import lib_groups, mcu_sentry, qtcar_locator, sr_enhance  # noqa: E402
from patches import transport as tr  # noqa: E402


class MockTransport:
    """最小可用的传输替身：记录每条命令，按 responder 返回 (ok, stdout, stderr)。"""

    def __init__(self, responder=None, online=True):
        self.calls: list[str] = []
        self.online = online
        self.responder = responder

    def _answer(self, cmd, timeout):
        if not self.online:
            return False, "", "offline"
        if str(cmd).strip() == f"echo {tr.RESULT_MARKER}":
            return True, tr.RESULT_MARKER + "\n", ""
        if self.responder is not None:
            got = self.responder(cmd, timeout)
            if got is not None:
                return got
        if "mount --bind" in str(cmd):
            return True, "mounted\n", ""
        return True, "", ""

    def run_ok(self, cmd, timeout=90):
        self.calls.append(cmd)
        ok, out, err = self._answer(cmd, timeout)
        return ok, out, ("" if ok else (err or "rc=1"))

    def run(self, cmd, timeout=90):
        ok, out, err = self.run_ok(cmd, timeout)
        return (0 if ok else 1), out, err

    def check(self, timeout=8):
        return self.online

    def copy_from(self, remote_path, local_path, timeout=300):
        return {"ok": False, "msg": "mock"}


class RuntimeIsolatedTestCase(unittest.TestCase):
    """把 ROOTSSH_RUNTIME / TESLA_ROOT_DATA 指到临时目录，保证测试不在仓库根目录生成 rootssh_runtime/。

    用 setUpClass（而不是 setUp）：子类常有自己的 setUp，类级隔离不会被覆盖。
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._rt_tmp = tempfile.TemporaryDirectory()
        cls._rt_backup = {k: os.environ.get(k) for k in ("ROOTSSH_RUNTIME", "TESLA_ROOT_DATA")}
        os.environ["ROOTSSH_RUNTIME"] = cls._rt_tmp.name
        os.environ["TESLA_ROOT_DATA"] = cls._rt_tmp.name

    @classmethod
    def tearDownClass(cls):
        for k, v in cls._rt_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls._rt_tmp.cleanup()
        super().tearDownClass()


# --------------------------------------------------------------------------- #
# 传输层
# --------------------------------------------------------------------------- #
class TransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = {k: os.environ.get(k) for k in ("ROOTSSH_RUNTIME", tr._ENV_MODE, tr._ENV_HOST, tr._ENV_PORT)}
        os.environ["ROOTSSH_RUNTIME"] = self.tmp.name
        for k in (tr._ENV_MODE, tr._ENV_HOST, tr._ENV_PORT):
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_tunnel_target_reads_dynamic_key_and_port(self):
        t = tr.resolve_target(None)
        self.assertEqual((t.mode, t.host, t.port, t.user), ("tunnel", "127.0.0.1", 2200, "root"))
        self.assertEqual(Path(t.key), Path(self.tmp.name) / "keys" / "id_tesla")
        self.assertEqual(t.public(), {"mode": "tunnel", "host": "127.0.0.1", "port": 2200, "user": "root"})

    def test_tunnel_mode_cannot_be_redirected_by_request_fields(self):
        t = tr.resolve_target({"mode": "tunnel", "host": "evil.example", "port": 2222, "key": "/etc/passwd", "user": "nobody"})
        self.assertEqual((t.host, t.port, t.user), ("127.0.0.1", 2200, "root"))
        self.assertTrue(t.key.endswith(os.path.join("keys", "id_tesla")))

    def test_tailscale_defaults_and_overrides(self):
        t = tr.resolve_target({"mode": "tailscale"})
        self.assertEqual((t.mode, t.host, t.port, t.user, t.key), ("tailscale", "tesla-mcu", 22, "root", ""))
        key = Path(self.tmp.name) / "my_key"
        key.write_text("dummy", encoding="utf-8")
        t2 = tr.resolve_target({"mode": "tailscale", "host": "car-01.tail.ts.net", "port": "2222", "key": str(key)})
        self.assertEqual((t2.host, t2.port, t2.key), ("car-01.tail.ts.net", 2222, str(key)))
        self.assertTrue(Path(t2.key).is_file())

    def test_tailscale_rejects_bad_inputs(self):
        for spec in (
            {"mode": "tailscale", "host": "bad host"},
            {"mode": "tailscale", "host": "-leading"},
            {"mode": "tailscale", "host": "a;rm -rf /"},
            {"mode": "tailscale", "host": "ok.host", "port": 0},
            {"mode": "tailscale", "host": "ok.host", "port": 70000},
            {"mode": "tailscale", "host": "ok.host", "port": "abc"},
            {"mode": "tailscale", "host": "ok.host", "port": True},
            {"mode": "tailscale", "host": "ok.host", "user": "Root;x"},
            {"mode": "tailscale", "host": "ok.host", "key": str(Path(self.tmp.name) / "missing_key")},
            {"mode": "evil"},
        ):
            with self.assertRaises(tr.TransportError, msg=str(spec)):
                tr.resolve_target(spec)

    def test_env_defaults_are_used_when_spec_empty(self):
        os.environ[tr._ENV_MODE] = "tailscale"
        os.environ[tr._ENV_HOST] = "from-env-host"
        os.environ[tr._ENV_PORT] = "2201"
        t = tr.resolve_target(None)
        self.assertEqual((t.mode, t.host, t.port), ("tailscale", "from-env-host", 2201))

    def test_tailscale_port_2222_uses_tool_id_tesla_key(self):
        """2222 = 工具装的 sshd_tesla：未显式给 key 时自动用 rootssh_runtime 的 id_tesla，免 tailnet SSH ACL。"""
        rsk.ensure_keys()
        t = tr.resolve_target({"mode": "tailscale", "host": "tesla-mcu", "port": 2222})
        self.assertEqual((t.mode, t.port, t.user), ("tailscale", 2222, "root"))
        self.assertEqual(Path(t.key), rsk.key_paths()["tesla"])
        # 22 端口仍是 Tailscale SSH：默认系统密钥
        t22 = tr.resolve_target({"mode": "tailscale", "host": "tesla-mcu"})
        self.assertEqual((t22.port, t22.key), (22, ""))
        # 显式 key 优先
        other = Path(self.tmp.name) / "other_key"
        other.write_text("x", encoding="utf-8")
        t2 = tr.resolve_target({"mode": "tailscale", "host": "tesla-mcu", "port": 2222, "key": str(other)})
        self.assertEqual(t2.key, str(other))

    def test_transport_argv_includes_dest_and_command(self):
        rsk.ensure_keys()
        via = tr.Transport(tr.resolve_target({"mode": "tailscale", "host": "tesla-mcu", "port": 2222}))
        argv = via.argv("id -u", exe="/usr/bin/ssh")
        self.assertEqual(argv[0], "/usr/bin/ssh")
        self.assertEqual(argv[-2:], ["root@tesla-mcu", "id -u"])
        self.assertIn("2222", argv)
        tun = tr.Transport(tr.tunnel_target()).argv("echo hi", exe="/usr/bin/ssh")
        self.assertEqual(tun[-1], "echo hi")
        self.assertEqual(tun[-2], "root@127.0.0.1")
        self.assertIn("2200", tun)

    def test_ssh_option_sets_differ_between_modes(self):
        tunnel = tr.Transport(tr.tunnel_target())._options("-p")
        self.assertIn("-p", tunnel)
        self.assertIn("StrictHostKeyChecking=no", tunnel)
        self.assertIn("IdentitiesOnly=yes", tunnel)
        self.assertIn("2200", tunnel)
        ts = tr.Transport(tr.tailscale_target("tesla-mcu"))._options("-p")
        self.assertIn("StrictHostKeyChecking=accept-new", ts)
        self.assertNotIn("StrictHostKeyChecking=no", ts)
        self.assertTrue(any("known_hosts_patch" in x for x in ts))
        self.assertNotIn("-i", ts)            # 未指定 key 时用系统默认密钥，不硬编码
        self.assertEqual(ts[0], "-p")
        self.assertEqual(ts[1], "22")

    def test_using_context_and_nesting(self):
        mock_t = MockTransport()
        self.assertIsNot(tr.current(), mock_t)
        with tr.using(mock_t) as active:
            self.assertIs(active, mock_t)
            self.assertIs(tr.current(), mock_t)
            with tr.using(None) as inner:          # 嵌套不传 → 沿用外层，而不是回落默认
                self.assertIs(inner, mock_t)
                self.assertIs(tr.current(), mock_t)
        self.assertIsNot(tr.current(), mock_t)

    def test_target_is_coerced_to_transport_in_using(self):
        target = tr.resolve_target({"mode": "tunnel"})
        with tr.using(target):
            cur = tr.current()
            self.assertIsInstance(cur, tr.Transport)
            self.assertEqual(cur.target, target)

    def test_cli_args_parse(self):
        import argparse
        ap = argparse.ArgumentParser()
        tr.add_cli_args(ap)
        args = ap.parse_args(["--transport", "tailscale", "--host", "car.ts.net", "--port", "2202"])
        via = tr.from_args(args)
        self.assertEqual((via.target.mode, via.target.host, via.target.port), ("tailscale", "car.ts.net", 2202))

    def test_check_and_run_ok_semantics(self):
        m = MockTransport()
        self.assertTrue(m.check())
        ok, out, err = m.run_ok("echo hi")
        self.assertTrue(ok)
        self.assertEqual(err, "")
        m.online = False
        self.assertFalse(m.check())
        self.assertFalse(m.run_ok("echo hi")[0])


# --------------------------------------------------------------------------- #
# A 区：mcu_sentry
# --------------------------------------------------------------------------- #
SENTRY_BEGIN = "__BEGIN__"


def _sentry_body(**over):
    d = {"xpin": "0", "bin": "2627856", "patched": "2627856", "mounted": "yes", "flag": "yes",
         "svc": "run: qtcar-carserver", "sv": "42", "hlmount": "yes", "hlrun": "run: hermes-livestream",
         "camdv": "true"}
    d.update(over)
    lines = [SENTRY_BEGIN]
    lines += [f"{k}={v}" for k, v in d.items()]
    lines.append("FEATURE_CamViewerServiceEnabled=true")
    lines.append("__END__")
    return "\n".join(lines) + "\n"


class SentryTests(unittest.TestCase):
    def test_status_parses_flags(self):
        m = MockTransport(lambda cmd, timeout: (True, _sentry_body(), "") if cmd.startswith("echo '__BEGIN__'") else None)
        res = mcu_sentry.status(transport=m)
        self.assertTrue(res["ok"], res)
        f = res["flags"]
        self.assertTrue(f["xpin_off"])
        self.assertTrue(f["bind_mounted"])
        self.assertTrue(f["flag_file"])
        self.assertTrue(f["patched_bin"])
        self.assertTrue(f["live_gated_off"])
        self.assertTrue(f["live_cam_dv"])
        self.assertTrue(f["live_ready"])
        self.assertEqual(res["missing"], [])
        self.assertIn("firmware_note", res)

    def test_status_offline_and_missing_binary(self):
        offline = mcu_sentry.status(transport=MockTransport(online=False))
        self.assertFalse(offline["ok"])
        self.assertIn("未连通", offline["msg"])

        m = MockTransport(lambda cmd, timeout: (True, _sentry_body(bin="", patched="", mounted="", flag="no",
                                                                    hlmount="", camdv="false", xpin="1"), "")
                          if cmd.startswith("echo '__BEGIN__'") else None)
        res = mcu_sentry.status(transport=m)
        self.assertTrue(res["ok"])
        self.assertFalse(res["flags"]["bind_mounted"])
        self.assertFalse(res["flags"]["live_ready"])
        self.assertEqual(len(res["missing"]), 1)
        self.assertIn("QtCarServer", res["missing"][0])

    def test_umount_all_generates_multi_layer_command(self):
        m = MockTransport(lambda cmd, timeout: (True, "left=0\n", "") if "left=" in cmd else None)
        with tr.using(m):
            ok, detail = mcu_sentry._umount_all("/usr/tesla/UI/bin/QtCarServer")
        self.assertTrue(ok, detail)
        cmd = m.calls[-1]
        self.assertIn("while [ $i -lt 8 ]", cmd)
        self.assertIn("awk -v t=/usr/tesla/UI/bin/QtCarServer '$2==t' /proc/mounts", cmd)
        self.assertIn("umount /usr/tesla/UI/bin/QtCarServer", cmd)
        self.assertIn("umount -l /usr/tesla/UI/bin/QtCarServer", cmd)
        self.assertIn("sleep 1", cmd)
        self.assertIn("left=", cmd)

    def test_umount_all_reports_residual_layers(self):
        m = MockTransport(lambda cmd, timeout: (True, "left=2\n", "") if "left=" in cmd else None)
        with tr.using(m):
            ok, detail = mcu_sentry._umount_all("/usr/tesla/UI/bin/QtCarServer", tries=3)
        self.assertFalse(ok)
        self.assertIn("left=2", detail)
        self.assertIn("[ $i -lt 3 ]", m.calls[-1])

    def test_hexdd_and_hexdd_at(self):
        a = mcu_sentry.hexdd(0xC183F7, "eb")
        b = mcu_sentry.hexdd_at("/var/car-menu/libGUI.patch", 0x1234, "b801000000c3")
        self.assertEqual(a, "printf '\\xeb' | dd of=/tmp/QtCarServer.patched bs=1 seek=12682231 conv=notrunc 2>/dev/null")
        self.assertIn("dd of=/var/car-menu/libGUI.patch bs=1 seek=4660 conv=notrunc", b)
        self.assertTrue(b.startswith("printf '\\xb8\\x01\\x00\\x00\\x00\\xc3'"))

    def _preflight_mock(self, bytes_by_id, size="2627856"):
        def responder(cmd, timeout):
            if "stat -c %s /usr/tesla/UI/bin/QtCarServer" in cmd:
                return True, size + "\n", ""
            if "__P__" in cmd:
                lines = ["__P__"] + [f"B{i} {v}" for i, v in sorted(bytes_by_id.items())] + ["__E__"]
                return True, "\n".join(lines) + "\n", ""
            return None
        return MockTransport(responder)

    def test_preflight_accepts_old_or_new_bytes(self):
        m = self._preflight_mock({0: "75", 1: "eb", 2: "b801000000c3"})
        res = mcu_sentry.preflight(transport=m)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mismatches"], [])
        self.assertEqual(res["size"], 2627856)
        cmd = [c for c in m.calls if "__P__" in c][0]
        # 三处偏移来自内置表，长度分别是 1 / 1 / 6 字节
        self.assertIn("-j 12682231 -N 1", cmd)
        self.assertIn("-N 1 /usr/tesla/UI/bin/QtCarServer", cmd)
        self.assertIn("-N 6 /usr/tesla/UI/bin/QtCarServer", cmd)

    def test_preflight_blocks_when_bytes_do_not_match(self):
        m = self._preflight_mock({0: "90", 1: "75", 2: "b801000000c3"})
        res = mcu_sentry.preflight(transport=m)
        self.assertFalse(res["ok"])
        self.assertIn("定位器", res["msg"])
        self.assertEqual(res["mismatches"][0]["offset"], 0xC183F7)
        self.assertEqual(res["mismatches"][0]["got"], "90")
        # 只读：没有任何 dd / 写命令
        self.assertFalse(any("dd " in c or "printf" in c for c in m.calls))

    def test_preflight_blocks_when_binary_missing(self):
        m = self._preflight_mock({}, size="0")
        res = mcu_sentry.preflight(transport=m)
        self.assertFalse(res["ok"])
        self.assertIn("找不到", res["msg"])

    def test_preflight_offline(self):
        res = mcu_sentry.preflight(transport=MockTransport(online=False))
        self.assertFalse(res["ok"])
        self.assertGreaterEqual(len(res["steps"]), 0)


    def test_locate_delegates_to_in_package_locator(self):
        """回归：locate() 过去引用已删除的 qtcarserver.py 与未定义的 ROOT → NameError。"""
        with mock.patch.object(qtcar_locator, "locate", return_value={"ok": True, "patches": []}) as fn:
            res = mcu_sentry.locate("/tmp/QtCarServer")
        self.assertEqual(res, {"ok": True, "patches": []})
        fn.assert_called_once_with("/tmp/QtCarServer")

    def test_emit_prints_single_line_json(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            mcu_sentry.emit({"ok": True, "msg": "中文提示"})
        self.assertEqual(json.loads(buf.getvalue()), {"ok": True, "msg": "中文提示"})
        self.assertEqual(len(buf.getvalue().strip().splitlines()), 1)

    def test_cli_entrypoint_emits_json_without_undefined_names(self):
        """回归：`python3 -m patches.mcu_sentry --locate/--preflight` 不再因 emit / ROOT 未定义抛 NameError。"""
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "QtCarServer"
            fake.write_bytes(b"\x00" * (0xC1852C + 16))
            env = os.environ.copy()
            env["ROOTSSH_RUNTIME"] = str(Path(td) / "rt")
            proc = subprocess.run([sys.executable, "-m", "patches.mcu_sentry", "--locate", "--bin", str(fake)],
                                  cwd=str(ROOT), capture_output=True, text=True, timeout=120, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertIn("ok", data)
            self.assertIn("patches", data if data.get("ok") else {"patches": []})
            proc2 = subprocess.run([sys.executable, "-m", "patches.mcu_sentry", "--preflight"],
                                   cwd=str(ROOT), capture_output=True, text=True, timeout=120, env=env)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertNotIn("Traceback", proc2.stderr)
            data2 = json.loads(proc2.stdout.strip().splitlines()[-1])
            self.assertFalse(data2["ok"])
            self.assertIn("steps", data2)


# --------------------------------------------------------------------------- #
# B 区：lib_groups
# --------------------------------------------------------------------------- #
class LibGroupsDataTests(unittest.TestCase):
    def test_seven_groups_and_ids(self):
        self.assertEqual(lib_groups.ALL_IDS, ["vent", "theater", "drivemodes", "otahide", "summon", "fsd", "noelon"])
        self.assertEqual(lib_groups.KINDS["noelon"], "noelon")
        for gid in lib_groups.ALL_IDS[:6]:
            self.assertEqual(lib_groups.KINDS[gid], "lib")
        self.assertEqual(sorted(lib_groups.BY_ID), sorted(lib_groups.ALL_IDS[:6]))

    def test_patch_bytes_well_formed(self):
        total = 0
        for g in lib_groups.GROUPS:
            self.assertTrue(g["patches"], g["id"])
            for p in g["patches"]:
                total += 1
                self.assertIn(p["var"], lib_groups.FILES, p)
                old = bytes.fromhex(p["old"])
                new = bytes.fromhex(p["new"])
                self.assertEqual(len(old), len(new), f"{g['id']} @{p['off']} old/new 长度不等")
                self.assertGreater(len(old), 0)
                self.assertNotEqual(old, new, f"{g['id']} @{p['off']} 是空补丁")
                self.assertIsInstance(p["off"], int)
                self.assertGreater(p["off"], 0)
                self.assertTrue(p["sub"])
        self.assertEqual(total, 69)

    def test_offsets_never_overlap_within_a_library(self):
        spans: dict[str, list[tuple[int, int, str]]] = {}
        for g in lib_groups.GROUPS:
            for p in g["patches"]:
                n = len(bytes.fromhex(p["new"]))
                spans.setdefault(p["var"], []).append((p["off"], p["off"] + n, g["id"]))
        for var, items in spans.items():
            items.sort()
            for (a0, a1, ga), (b0, b1, gb) in zip(items, items[1:]):
                self.assertLessEqual(a1, b0, f"{var}: {ga}@{a0}..{a1} 与 {gb}@{b0}..{b1} 重叠")
        self.assertEqual(set(spans), {"CG", "CV", "CU"})

    def test_fsd_group_has_24_patches_12_per_library(self):
        fsd = lib_groups.BY_ID["fsd"]["patches"]
        self.assertEqual(len(fsd), 24)
        self.assertEqual(sum(1 for p in fsd if p["var"] == "CG"), 12)
        self.assertEqual(sum(1 for p in fsd if p["var"] == "CV"), 12)
        self.assertTrue(all(p["new"] == "b001c39090" for p in fsd))

    def test_library_paths_and_services(self):
        self.assertEqual(lib_groups.FILES["CG"]["copy"], "/var/car-menu/libGUI.patch")
        self.assertEqual(lib_groups.FILES["CV"]["copy"], "/var/car-menu/libVAPI.patch")
        self.assertEqual(lib_groups.FILES["CU"]["copy"], "/var/car-menu/libUtils.patch")
        # A 区 GUI 守卫与 B 区共用同一份 libGUI.patch 副本
        self.assertEqual(mcu_sentry.GUI_COPY, lib_groups.FILES["CG"]["copy"])
        self.assertEqual(mcu_sentry.GUI_LIB, lib_groups.FILES["CG"]["path"])
        self.assertEqual(len(lib_groups.NOELON_SVCS), 17)
        self.assertEqual(len(set(lib_groups.NOELON_SVCS)), 17)
        self.assertEqual(len(lib_groups.ODIN_FILES), 3)

    def test_list_groups_static(self):
        out = lib_groups.list_groups()
        self.assertTrue(out["ok"])
        self.assertEqual([g["id"] for g in out["groups"]], lib_groups.ALL_IDS)
        noelon = out["groups"][-1]
        self.assertEqual(noelon["patches"], 20)


class LibGroupsLogicTests(unittest.TestCase):
    G = {"id": "x", "patches": [{"old": "aa", "new": "bb"}, {"old": "ccdd", "new": "eeff"}]}

    def test_classify(self):
        cls = lib_groups._classify
        self.assertEqual(cls(self.G, {"bt": {"x_0": "bb", "x_1": "eeff"}}), "on")
        self.assertEqual(cls(self.G, {"bt": {"x_0": "aa", "x_1": "ccdd"}}), "off")
        self.assertEqual(cls(self.G, {"bt": {"x_0": "bb", "x_1": "ccdd"}}), "partial")
        self.assertEqual(cls(self.G, {"bt": {"x_0": "bb", "x_1": "1234"}}), "unknown")
        self.assertEqual(cls(self.G, {"bt": {}}), "unknown")

    def test_state_lib_marks_staged_when_not_mounted(self):
        gid = "vent"
        g = lib_groups.BY_ID[gid]
        bt = {f"{gid}_{i}": p["new"].lower() for i, p in enumerate(g["patches"])}
        d = {"bt": bt, "mt": {"CG": ""}, "xpin": "0"}
        st = lib_groups._state_lib(gid, d)
        self.assertEqual(st["state"], "staged")
        self.assertFalse(st["mounted"])
        d["mt"]["CG"] = "1"
        self.assertEqual(lib_groups._state_lib(gid, d)["state"], "on")

    def test_state_noelon(self):
        d_off = {"n_stub": "0", "no": {base: ("0", "1") for _o, base, _x, _y in lib_groups.ODIN_FILES}}
        d_on = {"n_stub": "17", "no": {base: ("1", "0") for _o, base, _x, _y in lib_groups.ODIN_FILES}}
        d_mid = {"n_stub": "9", "no": {base: ("1", "0") for _o, base, _x, _y in lib_groups.ODIN_FILES}}
        self.assertEqual(lib_groups._state_noelon(d_off)["state"], "off")
        self.assertEqual(lib_groups._state_noelon(d_on)["state"], "on")
        self.assertEqual(lib_groups._state_noelon(d_mid)["state"], "partial")

    def test_hexdd_format(self):
        cmd = lib_groups._hexdd("/var/car-menu/libGUI.patch", 63942000, "b001c39090")
        self.assertEqual(cmd, "printf '\\xb0\\x01\\xc3\\x90\\x90' | dd of=/var/car-menu/libGUI.patch bs=1 seek=63942000 conv=notrunc 2>/dev/null")

    def test_apply_unknown_group_rejected(self):
        res = lib_groups.apply("nope", transport=MockTransport())
        self.assertFalse(res["ok"])
        self.assertIn("未知的组", res["msg"])

    def test_apply_offline_rejected(self):
        res = lib_groups.apply("vent", transport=MockTransport(online=False))
        self.assertFalse(res["ok"])
        self.assertIn("未连通", res["msg"])

    def test_apply_lib_blocks_on_mismatched_bytes_without_writing(self):
        m = MockTransport()
        bad = {"sz": {"CG": "100"}, "og": {"CG": "100"}, "mt": {"CG": ""}, "bt": {}, "no": {}, "xpin": "0"}
        for i, p in enumerate(lib_groups.BY_ID["vent"]["patches"]):
            bad["bt"][f"vent_{i}"] = "00" * (len(p["old"]) // 2)
        with mock.patch.object(lib_groups, "_probe", return_value=(bad, "")):
            res = lib_groups.apply("vent", transport=m)
        self.assertFalse(res["ok"])
        self.assertIn("不符", res["msg"])
        self.assertIn("已中止", res["msg"])
        self.assertFalse(any("dd of=" in c for c in m.calls), "原字节不符时绝不能发出 dd 写补丁命令")
        self.assertTrue(any("echo 0 > /sys/kernel/security/xpin/enforce" in c for c in m.calls))

    def test_apply_lib_requires_copy_or_original_bytes(self):
        m = MockTransport()
        off = {"sz": {"CG": "100"}, "og": {"CG": "100"}, "mt": {"CG": ""}, "bt": {}, "no": {}, "xpin": "0"}
        for i, p in enumerate(lib_groups.BY_ID["vent"]["patches"]):
            off["bt"][f"vent_{i}"] = p["old"]
        on = json.loads(json.dumps(off))
        for i, p in enumerate(lib_groups.BY_ID["vent"]["patches"]):
            on["bt"][f"vent_{i}"] = p["new"]
        with mock.patch.object(lib_groups, "_probe", side_effect=[(off, ""), (on, "")]):
            res = lib_groups.apply("vent", transport=m)
        self.assertTrue(res["ok"], res.get("msg"))
        dd = sum(c.count("dd of=/var/car-menu/libGUI.patch") for c in m.calls)
        self.assertEqual(dd, 2)
        self.assertTrue(any("mount --bind /var/car-menu/libGUI.patch /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0" in c for c in m.calls))
        self.assertTrue(any("sv restart qtcar" in c for c in m.calls))

    def test_revert_lib_keeps_everything_when_other_group_probe_fails(self):
        g = lib_groups.BY_ID["vent"]
        d = {"sz": {"CG": "100"}, "og": {"CG": "100"}, "mt": {"CG": "1"}, "bt": {}, "no": {}, "xpin": "0"}
        for i, p in enumerate(g["patches"]):
            d["bt"][f"vent_{i}"] = p["old"]
        m = MockTransport()
        with mock.patch.object(lib_groups, "_probe", side_effect=[(d, ""), (None, "probe boom")]):
            res = lib_groups.revert("vent", transport=m)
        self.assertFalse(res["ok"])
        self.assertIn("探测其他补丁组失败", res["msg"])
        self.assertFalse(any("umount" in c or "rm -f /var/car-menu" in c for c in m.calls))

    def _pf_mock(self, wrong=False):
        def responder(cmd, timeout):
            if "__PF__" in cmd:
                # 与 _preflight_probe_lines 的输出协议一致：FS <var> <tsz> <osz> <path>
                lines = ["__PF__", "FS CG 100 100 /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0"]
                for i, p in enumerate(lib_groups.BY_ID["vent"]["patches"]):
                    v = p["old"]
                    if wrong and i == 0:
                        v = "ff" * (len(v) // 2)
                    lines.append(f"PB vent {i} {v}")
                lines.append("__E__")
                return True, "\n".join(lines) + "\n", ""
            return None
        return MockTransport(responder)

    def test_preflight_passes_with_original_bytes(self):
        res = lib_groups.preflight(["vent"], transport=self._pf_mock())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["groups"]["vent"]["ok"])

    def test_status_probe_falls_back_to_original_when_shared_copy_missing(self):
        """回归：drivemodes / summon / fsd 用到 libVAPI / libUtils 副本，首次启用前副本还不存在。

        状态读取曾只读 /var/car-menu 的副本 → 这些组在启用前被误判成「字节不符（unknown）」。
        现在状态探针在副本缺失时回落到 /usr 原件（只读）：把生成的命令交给真实 sh 跑，应全部读到 old 字节 → off。
        """
        gid = "drivemodes"
        faces = lib_groups.BY_ID[gid]["patches"]
        cg_faces = [p for p in faces if p["var"] == "CG"]
        cv_faces = [p for p in faces if p["var"] == "CV"]
        self.assertTrue(cg_faces and cv_faces)
        m = MockTransport(lambda c, t: (True, "__B__\nXP 0\n__E__\n", "") if "__B__" in c else None)
        with tr.using(m):
            lib_groups._probe([gid])
        cmd = [c for c in m.calls if "__B__" in c][0]
        self.assertIn('PV_CV=/var/car-menu/libVAPI.patch; [ -f "$PV_CV" ] || PV_CV=/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0', cmd)
        self.assertIn('-j 7697056 -N 6 "$PV_CV"', cmd)
        self.assertNotIn("od -An -tx1 -j 7697056 -N 6 /var/car-menu/libVAPI.patch", cmd)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "car-menu").mkdir()
            gui_copy = tmp / "car-menu" / "libGUI.patch"
            vapi_orig = tmp / "libQtCarVAPI.so.1.0.0"
            gui_orig = tmp / "libQtCarGUI.so.1.0.0"
            util_orig = tmp / "libQtCarUtils.so.1.0.0"
            gui_orig.write_bytes(b"orig")
            util_orig.write_bytes(b"orig")
            for path, subset in ((gui_copy, cg_faces), (vapi_orig, cv_faces)):
                size = max(p["off"] + len(p["old"]) // 2 for p in subset) + 16
                with open(path, "wb") as fh:
                    fh.truncate(size)
                    for p in subset:
                        fh.seek(p["off"])
                        fh.write(bytes.fromhex(p["old"]))
            mounts = tmp / "mounts"
            mounts.write_text("", encoding="utf-8")
            xpin = tmp / "xpin_enforce"
            xpin.write_text("0", encoding="utf-8")
            local = (cmd.replace("/var/car-menu/libGUI.patch", str(gui_copy))
                        .replace("/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0", str(gui_orig))
                        .replace("/var/car-menu/libVAPI.patch", str(tmp / "car-menu" / "libVAPI.patch"))
                        .replace("/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0", str(vapi_orig))
                        .replace("/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0", str(util_orig))
                        .replace("/sys/kernel/security/xpin/enforce", str(xpin))
                        .replace("/proc/mounts", str(mounts)))
            proc = subprocess.run(["sh", "-c", local], capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            body = proc.stdout.split("__B__", 1)[1].split("__E__", 1)[0]
            d = lib_groups._parse_probe_body(body)
            self.assertEqual(len(d["bt"]), len(faces))
            for i, p in enumerate(faces):
                self.assertEqual(d["bt"]["%s_%d" % (gid, i)], p["old"].lower(), "patch %d (%s) 未读到原版字节" % (i, p["var"]))
            st = lib_groups._state_lib(gid, d)
            self.assertEqual(st["state"], "off", st)
            self.assertFalse(st["mounted"])

    def test_preflight_probe_command_uses_real_fs_protocol_in_shell(self):
        """回归：探针命令曾在 FS 行把大小当 key、并用裸换行 —— 真实车机上 6 组全部被误报「文件缺失」。

        这里把生成的 shell 片段原样交给本机 sh 执行（车机路径替换成临时文件；BSD stat 缺 -c 时套一个最小 shim），
        再把输出喂回 preflight，必须通过。
        """
        old_node = lib_groups.FILES["CG"]["copy"]
        orig_node = lib_groups.FILES["CG"]["path"]
        vars_, lines = lib_groups._preflight_probe_lines(["vent"])
        self.assertEqual(vars_, ["CG"])
        cmd = "; ".join(lines)
        self.assertIn("printf 'FS CG %s %s %s\\n'", cmd)
        self.assertNotIn("'\n'", cmd, "printf 格式里不能嵌裸换行")
        faces = lib_groups.BY_ID["vent"]["patches"]
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            orig = tmp / "libQtCarGUI.so.1.0.0"
            orig.write_bytes(b"orig")
            copy = tmp / "libGUI.patch"
            size = max(p["off"] + len(p["old"]) // 2 for p in faces) + 16
            with open(copy, "wb") as fh:
                fh.truncate(size)
                for p in faces:
                    raw = bytes.fromhex(p["old"])
                    fh.seek(p["off"])
                    fh.write(raw)
            local_cmd = cmd.replace(old_node, str(copy)).replace(orig_node, str(orig))
            env = os.environ.copy()
            if subprocess.run(["stat", "-c", "%s", "/etc/hosts"], capture_output=True).returncode != 0:
                bindir = tmp / "bin"
                bindir.mkdir()
                shim = bindir / "stat"
                shim.write_text('#!/bin/sh\n[ "$1" = "-c" ] && shift\nfmt="$1"; shift\nexec /usr/bin/stat -f "%z" "$1"\n',
                                encoding="utf-8")
                shim.chmod(0o755)
                env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
            proc = subprocess.run(["sh", "-c", local_cmd], capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            body = proc.stdout.split("__PF__", 1)[1].split("__E__", 1)[0]
            fs, pb = lib_groups._parse_preflight_body(body)
            self.assertEqual(fs["CG"][0], str(size))
            self.assertEqual(fs["CG"][1], "4")
            self.assertEqual(fs["CG"][2], str(copy))
            for i, p in enumerate(faces):
                self.assertEqual(pb.get("vent_%d" % i), p["old"].lower())
            m = MockTransport(lambda c, t: (True, proc.stdout, "") if "__PF__" in c else None)
            res = lib_groups.preflight(["vent"], transport=m)
            self.assertTrue(res["ok"], res)

    def test_preflight_blocks_and_reports_mismatch(self):
        res = lib_groups.preflight(["vent"], transport=self._pf_mock(wrong=True))
        self.assertFalse(res["ok"])
        self.assertEqual(res["groups"]["vent"]["mismatches"][0]["offset"], lib_groups.BY_ID["vent"]["patches"][0]["off"])
        self.assertIn("固件", res["msg"])

    def test_preflight_offline_and_unknown_id(self):
        self.assertFalse(lib_groups.preflight(["vent"], transport=MockTransport(online=False))["ok"])
        res = lib_groups.preflight(["nope"], transport=MockTransport())
        self.assertFalse(res["ok"])
        self.assertIn("未知的组", res["msg"])

    def test_preflight_noelon(self):
        def responder(cmd, timeout):
            if "__NF__" in cmd:
                return True, "__NF__\nSVCS 17\nODIN 3\n__NE__\n", ""
            return None
        res = lib_groups.preflight(["noelon"], transport=MockTransport(responder))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["groups"]["noelon"]["odin_found"], 3)

        def responder_bad(cmd, timeout):
            if "__NF__" in cmd:
                return True, "__NF__\nSVCS 3\nODIN 1\n__NE__\n", ""
            return None
        self.assertFalse(lib_groups.preflight(["noelon"], transport=MockTransport(responder_bad))["ok"])


# --------------------------------------------------------------------------- #
# C 区：sr_enhance
# --------------------------------------------------------------------------- #
class SrDataTests(unittest.TestCase):
    def test_records_table(self):
        recs = sr_enhance._records()
        self.assertEqual(len(recs), 28)
        self.assertEqual(len(sr_enhance.DDPATCH), 18)
        self.assertEqual(len(sr_enhance.HOOKS), 10)
        offs = []
        for name, off, old, new in recs:
            self.assertEqual(len(old), len(new), name)
            self.assertGreater(len(old), 0)
            self.assertNotEqual(old, new, name)
            offs.append(off)
        self.assertEqual(len(set(offs)), 28, "28 处写入偏移必须互不相同")
        # 前 18 处是 dd 补丁（偏移与字节原样来自数据表）
        for (name, off, old, new), (n2, o2, ohex, nhex) in zip(recs[:18], sr_enhance.DDPATCH):
            self.assertEqual((name, off, old.hex(), new.hex()), (n2, o2, ohex, nhex))
        # hook：虚拟地址 - 0x1000 = 文件偏移；weights 必须在 call 之后补回原指令 498bbf08070000
        self.assertEqual(recs[19][1], 0x14b50f - 0x1000)
        self.assertEqual(recs[19][3].hex()[:10], "e8" + recs[19][3].hex()[2:10])
        self.assertEqual(recs[19][3].hex()[10:24], "498bbf08070000")   # call 之后的 7 字节补回原指令
        self.assertEqual(len(recs[19][3]), len(recs[19][2]))

    def test_keycheck_tables(self):
        self.assertEqual(len(sr_enhance._keylist(0)), 6)
        self.assertEqual(len(sr_enhance._keylist(2)), 10)
        k3 = sr_enhance._keylist(3)
        self.assertEqual(len(k3), 10)
        imm = [k for k in k3 if k[1] == 1][0]
        self.assertEqual(imm[2], "03")
        imm2 = [k for k in sr_enhance._keylist(2) if k[1] == 1][0]
        self.assertEqual(imm2[2], "02")

    def test_junc_data(self):
        self.assertEqual(len(sr_enhance.junc_code(2)), 129)
        self.assertEqual(sr_enhance.junc_code(2)[sr_enhance.JUNC_IMM], 2)
        self.assertEqual(sr_enhance.junc_code(3)[sr_enhance.JUNC_IMM], 3)
        with self.assertRaises(ValueError):
            sr_enhance.junc_code(1)
        writes = sr_enhance.junc_writes(2)
        self.assertEqual([o for o, _ in writes], [0x141b10 - 0x1000, 0x142992 - 0x1000, 0x14193b - 0x1000])
        self.assertEqual([len(b) for _, b in writes], [129, 7, 10])
        self.assertEqual(len(sr_enhance.code_bytes()), sr_enhance.CODE_SIZE)
        self.assertEqual(sr_enhance.LIB_NEW_SIZE, 2627856)
        self.assertEqual(sr_enhance.ZIP_NEW_SIZE, 162966704)

    def test_hash_gates(self):
        with self.assertRaises(ValueError) as cm:
            sr_enhance.build_lib(b"\x7fELF" + bytes(500), side=0)
        self.assertIn("原版库哈希不符", str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            sr_enhance.build_zip(b"not a zip")
        self.assertIn("原版 zip 哈希不符", str(cm.exception))
        self.assertFalse(sr_enhance._junc_check_region(bytes(sr_enhance.JUNC_HI - sr_enhance.JUNC_LO)))
        self.assertTrue(sr_enhance._junc_check_region.__doc__ and "CAMERA_HASH" in sr_enhance._junc_check_region.__doc__)

    def test_elf_writes_on_synthetic_elf_head(self):
        ph = struct.Struct("<IIQQQQQQ")
        self.assertEqual(ph.size, 56)
        e_phoff, e_phnum = 64, 2
        head = bytearray(8192)
        head[0:4] = b"\x7fELF"
        head[4] = 2
        struct.pack_into("<Q", head, 32, e_phoff)
        struct.pack_into("<HH", head, 54, ph.size, e_phnum)
        # 段 0：PT_LOAD；段 1：最后一个 PT_LOAD，flags=6 (RW)，vaddr+memsz 恰为 .state
        ph.pack_into(head, e_phoff, 1, 5, 0, 0, 0, 0, 0, 0x1000)
        ph.pack_into(head, e_phoff + ph.size, 1, 6, 0x200000, 0x200000, 0x200000, 0x43aa0, 0x43aa0, 0x1000)
        head = bytes(head)
        writes = sr_enhance._elf_writes(head, size=0x243aa0)
        self.assertEqual([o for o, _ in writes], [32, 56, sr_enhance.PH, sr_enhance.CODE])
        self.assertEqual(struct.unpack("<Q", writes[0][1])[0], sr_enhance.PH)
        self.assertEqual(struct.unpack("<H", writes[1][1])[0], e_phnum + 1)
        table = writes[2][1]
        self.assertEqual(len(table), (e_phnum + 1) * 56)
        h0 = ph.unpack_from(table, 0)
        self.assertEqual(h0[0], 1)
        self.assertEqual((h0[2], h0[3], h0[4], h0[5], h0[6]), (sr_enhance.PH, sr_enhance.PH, sr_enhance.PH, (e_phnum + 1) * 56, (e_phnum + 1) * 56))
        h1 = ph.unpack_from(table, 56)
        self.assertEqual((h1[0], h1[1]), (1, 6))
        self.assertEqual(h1[2] + h1[5], sr_enhance.STATE)       # p_vaddr + p_memsz
        self.assertEqual(h1[6], 0x43aa0 + sr_enhance.STATE_SIZE)
        h2 = ph.unpack_from(table, 112)
        self.assertEqual((h2[0], h2[1], h2[2], h2[3], h2[4], h2[5], h2[6]), (1, 5, sr_enhance.PH, sr_enhance.PH, sr_enhance.PH, sr_enhance.CODE + sr_enhance.CODE_SIZE - sr_enhance.PH, sr_enhance.CODE + sr_enhance.CODE_SIZE - sr_enhance.PH))
        self.assertEqual(writes[3][1], sr_enhance.code_bytes())

    def test_elf_writes_rejects_bad_layout(self):
        with self.assertRaises(ValueError):
            sr_enhance._elf_writes(b"\x00" * 8192, 0x243aa0)          # 非 ELF
        head = bytearray(8192)
        head[0:4] = b"\x7fELF"; head[4] = 2
        struct.pack_into("<Q", head, 32, 64)
        struct.pack_into("<HH", head, 54, 56, 0)                       # 没有段
        with self.assertRaises(ValueError):
            sr_enhance._elf_writes(bytes(head), 0x243aa0)

    def test_palette_rewrite(self):
        src = (b"lane_line_disengaged = Color( 0.1, 0.2, 0.3, 0.4 )\n"
               b"lane_line_unavailable = Color( 0.5, 0.6, 0.7, 0.8 )\n")
        day = sr_enhance._palette(src, "day").decode()
        self.assertIn("lane_line_disengaged=Color(0.03137,0.03137,0.03137,0.70)", day)
        self.assertIn("lane_line_unavailable=Color(0,0,0,0.50)", day)
        night = sr_enhance._palette(src, "night").decode()
        self.assertIn("lane_line_disengaged=Color(0.96078,0.96078,0.96078,1)", night)
        self.assertIn("lane_line_unavailable=Color(0.85490,0.85490,0.85490,1)", night)
        with self.assertRaises(ValueError):
            sr_enhance._palette(b"lane_line_disengaged = Color(1)\n", "day")

    def test_zip_transform_dispatch(self):
        src = b"lane_line_disengaged = Color(1,2,3,4)\nlane_line_unavailable = Color(1,2,3,4)\n"
        out = sr_enhance._zip_transform("skins/m3_daydark_colors.tres", src)
        self.assertIn(b"lane_line_disengaged=Color(", out)
        with self.assertRaises(ValueError):
            sr_enhance._zip_transform("other/file.txt", b"x")

    def _stat_responder(self, **over):
        d = {"SZ": "2627856", "SZ2": "162966704", "SH1": sr_enhance.ORIG_LIB, "SH2": sr_enhance.ORIG_ZIP,
             "MTA": "0", "MTB": "0", "SV": "run: apviz", "XP": "0"}
        d.update(over)

        def responder(cmd, timeout):
            if "__B__" in cmd and "SZ2" in cmd:
                lines = ["__B__"] + [f"{k} {v}" for k, v in d.items()] + ["__E__"]
                return True, "\n".join(lines) + "\n", ""
            return None
        return responder

    def test_preflight_ok_original_hashes(self):
        res = sr_enhance.preflight(side=0, transport=MockTransport(self._stat_responder()))
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["mounted"])

    def test_preflight_blocks_wrong_original_hash(self):
        bad = self._stat_responder(SH1="00" * 32)
        res = sr_enhance.preflight(side=0, transport=MockTransport(bad))
        self.assertFalse(res["ok"])
        self.assertIn("原版哈希不符", res["msg"])

    def test_preflight_blocks_when_files_missing(self):
        res = sr_enhance.preflight(side=0, transport=MockTransport(self._stat_responder(SZ="", SZ2="")))
        self.assertFalse(res["ok"])
        self.assertIn("找不到", res["msg"])

    def test_preflight_junc_camera_hash_gate(self):
        region_len = sr_enhance.JUNC_HI - sr_enhance.JUNC_LO

        def responder(cmd, timeout):
            base = self._stat_responder()(cmd, timeout)
            if base is not None:
                return base
            if cmd.startswith("tail -c +") and "base64" in cmd:
                return True, base64.b64encode(b"\x00" * region_len).decode() + "\n", ""
            return None
        res = sr_enhance.preflight(side=2, transport=MockTransport(responder))
        self.assertFalse(res["ok"])
        self.assertIn("相机区哈希不符", res["msg"])

        with mock.patch.object(sr_enhance, "_junc_check_region", return_value=True):
            res2 = sr_enhance.preflight(side=2, transport=MockTransport(responder))
        self.assertTrue(res2["ok"], res2)

    def test_preflight_accepts_existing_mount_layers(self):
        res = sr_enhance.preflight(side=2, transport=MockTransport(self._stat_responder(MTA="1", SH1="deadbeef")))
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["mounted"])

    def test_preflight_rejects_bad_side_and_offline(self):
        self.assertFalse(sr_enhance.preflight(side=1, transport=MockTransport())["ok"])
        self.assertFalse(sr_enhance.preflight(side=0, transport=MockTransport(online=False))["ok"])

    def test_status_parses_raw_flags(self):
        m = MockTransport(self._stat_responder())
        res = sr_enhance.status(transport=m)
        self.assertTrue(res["ok"], res)
        f = res["flags"]
        self.assertTrue(f["lib_present"] and f["zip_present"] and f["svc"] and f["xpin_off"])
        self.assertTrue(f["orig_lib_exposed"] and f["orig_zip_exposed"])
        self.assertFalse(f["md_lib"] or f["md_zip"] or f["junc"])
        self.assertEqual(res["raw"]["lib_sha"], sr_enhance.ORIG_LIB[:16])

    def test_keycheck_parses_hex_readback(self):
        keys = sr_enhance._keylist(0)

        def responder(cmd, timeout):
            if "__K__" in cmd:
                lines = ["__K__"] + [f"K {off} {exp}" for off, _n, exp in keys] + ["__E__"]
                return True, "\n".join(lines) + "\n", ""
            return None
        # _keycheck 用活动传输：用 using 包一层
        with tr.using(MockTransport(responder)):
            ok, lines = sr_enhance._keycheck("/var/car-menu/libApVizGodot.new", 0)
        self.assertTrue(ok, lines)
        self.assertEqual(len(lines), 6)
        self.assertTrue(all(x.startswith("ok") for x in lines))

        def responder_bad(cmd, timeout):
            if "__K__" in cmd:
                lines = ["__K__"] + [f"K {off} {'00' * (len(exp) // 2)}" for off, _n, exp in keys] + ["__E__"]
                return True, "\n".join(lines) + "\n", ""
            return None
        with tr.using(MockTransport(responder_bad)):
            ok2, lines2 = sr_enhance._keycheck("/var/car-menu/libApVizGodot.new", 0)
        self.assertFalse(ok2)
        self.assertTrue(all(x.startswith("BAD") for x in lines2))


# --------------------------------------------------------------------------- #
# 定位器：qtcar_locator
# --------------------------------------------------------------------------- #
class LocatorTests(RuntimeIsolatedTestCase):
    def test_builtin_table_well_formed(self):
        k = qtcar_locator.KNOWN["2026.26.200.11"]
        self.assertEqual(k["source"], "builtin")
        self.assertEqual([p["id"] for p in k["patches"]], [1, 2, 3])
        offs = [p["offset"] for p in k["patches"]]
        self.assertEqual(len(set(offs)), 3)
        for p in k["patches"]:
            self.assertEqual(len(p["old"]), len(p["new"]))
            bytes.fromhex(p["old"]); bytes.fromhex(p["new"])
        defaults = [(p["offset"], p["old"], p["new"]) for p in mcu_sentry.DEFAULT_PATCHES]
        builtin = [(p["offset"], p["old"], p["new"]) for p in k["patches"]]
        self.assertEqual(defaults, builtin, "sentry 与定位器的内置偏移表必须一致")

    def test_deps_available_shape(self):
        info = qtcar_locator.deps_available()
        self.assertEqual(set(["available", "capstone", "pyelftools"]), set(info))

    def test_fallback_without_deps_verifies_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bin"
            path.write_bytes(b"\x00" * (0xC1852C + 16))
            with mock.patch.object(qtcar_locator, "_import_deps", side_effect=ImportError("no capstone")):
                bad = qtcar_locator.locate(str(path))
                self.assertFalse(bad["ok"])
                self.assertTrue(bad.get("missing_deps"))
                self.assertIn("字节不符", bad["msg"])

                data = bytearray(b"\x00" * (0xC1852C + 16))
                for p in qtcar_locator.KNOWN["2026.26.200.11"]["patches"]:
                    raw = bytes.fromhex(p["old"])
                    data[p["offset"]:p["offset"] + len(raw)] = raw
                path.write_bytes(bytes(data))
                good = qtcar_locator.locate(str(path))
                self.assertTrue(good["ok"], good)
                self.assertEqual(good["source"], "builtin")
                self.assertTrue(good["verified_bytes"])

    def test_locate_missing_file(self):
        res = qtcar_locator.locate("/nonexistent/QtCarServer")
        self.assertFalse(res["ok"])
        self.assertIn("读不到二进制", res["msg"])

    def test_human_output(self):
        txt = qtcar_locator.human({"ok": True, "source": "builtin", "patches": [{"id": 1, "what": "x", "offset": 0xC183F7, "old": "75", "new": "eb"}]})
        self.assertIn("#1 x", txt)
        self.assertIn("0xC183F7", txt)
        self.assertIn("定位失败", qtcar_locator.human({"ok": False, "msg": "boom"}))


# --------------------------------------------------------------------------- #
# app.py：API 层门禁 / 锁 / 白名单
# --------------------------------------------------------------------------- #
class PatchApiTests(RuntimeIsolatedTestCase):
    def setUp(self):
        self.target = tr.resolve_target({"mode": "tunnel"})

    def test_routes_registered(self):
        for path in ("/api/patches/status", "/api/patches/preflight", "/api/patches/groups/list",
                     "/api/patches/groups/apply", "/api/patches/groups/revert", "/api/patches/sr/apply",
                     "/api/patches/sr/revert", "/api/patches/sentry/apply", "/api/patches/sentry/revert",
                     "/api/patches/sentry/live/apply", "/api/patches/sentry/live/revert",
                     "/api/patches/sentry/locate", "/api/image/build", "/api/rootssh/install-patch-deps"):
            self.assertIn(path, webapp.ROUTES, path)

    def test_status_dispatch_and_output_shape(self):
        with mock.patch.object(mcu_sentry, "status", return_value={"ok": True, "flags": {"bind_mounted": True}}) as fn:
            code, body = webapp.api_patches_status({"area": "sentry", "transport": {"mode": "tunnel"}})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["area"], "sentry")
        self.assertEqual(body["transport"]["mode"], "tunnel")
        self.assertNotIn("key", body["transport"])
        fn.assert_called_once_with(transport=self.target)

        with mock.patch.object(lib_groups, "status", return_value={"ok": True, "groups": {}}) as fn2:
            code, body = webapp.api_patches_status({"area": "groups", "id": "vent"})
        self.assertEqual(code, 200)
        fn2.assert_called_once_with(["vent"], transport=self.target)

        with mock.patch.object(sr_enhance, "status", return_value={"ok": True}) as fn3:
            code, _ = webapp.api_patches_status({"area": "sr"})
        self.assertEqual(code, 200)
        fn3.assert_called_once_with(transport=self.target)

    def test_status_rejects_bad_inputs(self):
        self.assertEqual(webapp.api_patches_status({"area": "nope"})[0], 400)
        self.assertEqual(webapp.api_patches_status({"area": "sentry", "transport": "evil"})[0], 400)
        self.assertEqual(webapp.api_patches_status({"area": "sentry", "transport": {"mode": "tailscale", "host": "bad host"}})[0], 400)
        self.assertEqual(webapp.api_patches_status({"area": "groups", "ids": ["bogus"]})[0], 400)
        self.assertEqual(webapp.api_patches_status({"area": "groups", "ids": "vent"})[0], 400)

    def test_groups_apply_rejects_unknown_id_before_lock(self):
        code, body = webapp.api_patches_groups_apply({"id": "bogus"})
        self.assertEqual(code, 400)
        self.assertIn("未知的补丁组", body["error"])

    def test_apply_blocked_when_ops_lock_held(self):
        webapp.OPS_LOCK.acquire()
        try:
            for fn, body in ((webapp.api_patches_groups_apply, {"id": "vent"}),
                             (webapp.api_patches_sentry_apply, {}),
                             (webapp.api_patches_sr_apply, {"side": 2})):
                code, res = fn(body)
                self.assertEqual(code, 409, res)
                self.assertIn("正在进行", res["error"])
        finally:
            webapp.OPS_LOCK.release()

    def test_apply_runs_preflight_then_blocks_with_412(self):
        pf = {"ok": False, "msg": "原字节不符 —— 请先运行定位器"}
        with mock.patch.object(lib_groups, "preflight", return_value=pf) as pfn, \
             mock.patch.object(lib_groups, "apply") as afn:
            code, res = webapp.api_patches_groups_apply({"id": "vent"})
        self.assertEqual(code, 412)
        self.assertFalse(res["ok"])
        self.assertIn("定位器", res["error"])
        self.assertIs(res["preflight"], pf)
        pfn.assert_called_once_with(["vent"], transport=self.target)
        afn.assert_not_called()
        self.assertFalse(webapp.OPS_LOCK.locked())

    def test_sentry_apply_requires_preflight(self):
        with mock.patch.object(mcu_sentry, "preflight", return_value={"ok": False, "msg": "固件不符"}) as pfn, \
             mock.patch.object(mcu_sentry, "apply") as afn:
            code, res = webapp.api_patches_sentry_apply({})
        self.assertEqual(code, 412)
        afn.assert_not_called()
        pfn.assert_called_once_with(transport=self.target)

    def test_sr_apply_validates_side_and_requires_preflight(self):
        self.assertEqual(webapp.api_patches_sr_apply({"side": 1})[0], 400)
        self.assertEqual(webapp.api_patches_sr_apply({"side": True})[0], 400)
        with mock.patch.object(sr_enhance, "preflight", return_value={"ok": False, "msg": "哈希不符"}) as pfn, \
             mock.patch.object(sr_enhance, "apply") as afn:
            code, _ = webapp.api_patches_sr_apply({"side": 3})
        self.assertEqual(code, 412)
        pfn.assert_called_once_with(side=3, transport=self.target)
        afn.assert_not_called()

    def test_groups_apply_success_passes_transport_and_restart(self):
        with mock.patch.object(lib_groups, "preflight", return_value={"ok": True}) as pfn, \
             mock.patch.object(lib_groups, "apply", return_value={"ok": True, "msg": "ok"}) as afn:
            code, res = webapp.api_patches_groups_apply({"id": "fsd"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["area"], "groups")
        pfn.assert_called_once_with(["fsd"], transport=self.target)
        afn.assert_called_once_with("fsd", transport=self.target)
        self.assertFalse(webapp.OPS_LOCK.locked())

    def test_sentry_apply_passes_restart_flag(self):
        with mock.patch.object(mcu_sentry, "preflight", return_value={"ok": True}), \
             mock.patch.object(mcu_sentry, "apply", return_value={"ok": True}) as afn:
            webapp.api_patches_sentry_apply({"restart": False})
        self.assertEqual(afn.call_args.kwargs, {"do_restart": False, "transport": self.target})

    def test_sentry_live_apply_calls_apply_live(self):
        with mock.patch.object(mcu_sentry, "preflight", return_value={"ok": True}), \
             mock.patch.object(mcu_sentry, "apply_live", return_value=([{"step": "x", "ok": True}], True)) as fn:
            code, res = webapp.api_patches_sentry_live_apply({})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"], [{"step": "x", "ok": True}])
        fn.assert_called_once_with(do_restart=True, transport=self.target)

    def test_failed_apply_still_releases_lock(self):
        with mock.patch.object(lib_groups, "preflight", side_effect=RuntimeError("boom")):
            code, res = webapp.api_patches_groups_apply({"id": "vent"})
        self.assertEqual(code, 500)
        self.assertIn("补丁引擎内部错误", res["error"])
        self.assertFalse(webapp.OPS_LOCK.locked())

    def test_revert_does_not_require_preflight(self):
        with mock.patch.object(lib_groups, "revert", return_value={"ok": True, "msg": "done"}) as fn, \
             mock.patch.object(lib_groups, "preflight") as pfn:
            code, res = webapp.api_patches_groups_revert({"id": "vent"})
        self.assertEqual(code, 200)
        fn.assert_called_once_with("vent", transport=self.target)
        pfn.assert_not_called()

    def test_tailscale_transport_reaches_module_as_public_target(self):
        with mock.patch.object(sr_enhance, "status", return_value={"ok": False, "msg": "offline"}) as fn:
            code, res = webapp.api_patches_status({"area": "sr", "transport": {"mode": "tailscale", "host": "tesla-mcu"}})
        self.assertEqual(code, 200)
        self.assertEqual(res["transport"], {"mode": "tailscale", "host": "tesla-mcu", "port": 22, "user": "root"})
        passed = fn.call_args.kwargs["transport"]
        self.assertEqual((passed.mode, passed.host, passed.port, passed.key), ("tailscale", "tesla-mcu", 22, ""))

    def test_locate_requires_existing_local_bin(self):
        code, res = webapp.api_patches_sentry_locate({"bin": "/nonexistent/file"})
        self.assertEqual(code, 400)
        self.assertIn("不存在", res["error"])


class RuntimePathsTests(unittest.TestCase):
    """只读资源根（BUNDLE_ROOT）与可写数据根（data_root）的拆分：源码运行与冻结包都要正确。"""

    def test_source_mode_keeps_repo_layout(self):
        import runtime_paths as rp
        self.assertFalse(rp.FROZEN)
        self.assertEqual(rp.BUNDLE_ROOT, rp._SRC_ROOT)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(rp.DATA_ENV, None)
            self.assertEqual(rp.data_root(), rp._SRC_ROOT)
        with mock.patch.dict(os.environ, {rp.DATA_ENV: "/tmp/trs-data-override"}):
            self.assertEqual(rp.data_root(), Path("/tmp/trs-data-override"))

    def test_frozen_mode_uses_per_platform_user_data_dir(self):
        import runtime_paths as rp
        with mock.patch.object(rp, "FROZEN", True), mock.patch.object(rp.platform, "system") as sysname, \
             mock.patch.dict(os.environ, {"HOME": "/home/tester", "APPDATA": "/appdata", "XDG_DATA_HOME": "/xdg"}, clear=False) as env:
            env.pop(rp.DATA_ENV, None)
            sysname.return_value = "Darwin"
            self.assertEqual(rp.data_root(), Path("/home/tester/Library/Application Support/TeslaRootSuite"))
            sysname.return_value = "Windows"
            self.assertEqual(rp.data_root(), Path("/appdata/TeslaRootSuite"))
            sysname.return_value = "Linux"
            self.assertEqual(rp.data_root(), Path("/xdg/tesla-root-suite"))
            # 显式覆盖优先于平台目录
            env[rp.DATA_ENV] = "/custom/data"
            self.assertEqual(rp.data_root(), Path("/custom/data"))
        with mock.patch.object(rp, "FROZEN", True), mock.patch.object(rp.platform, "system", return_value="Linux"), \
             mock.patch.dict(os.environ, {"TESLA_ROOT_DATA": "/data/trs"}):
            self.assertNotEqual(rp.data_root(), rp.BUNDLE_ROOT)

    def test_frozen_kit_dir_is_writable_copy(self):
        import runtime_paths as rp
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "car_src"
            src.mkdir()
            (src / "install.sh").write_text("echo hi\n", encoding="utf-8")
            data = Path(td) / "data"
            with mock.patch.object(rp, "FROZEN", True), mock.patch.dict(os.environ, {rp.DATA_ENV: str(data)}):
                out = rp.writable_kit_dir(src)
            self.assertEqual(out, data / "car")
            self.assertTrue((out / "install.sh").is_file())
            self.assertEqual((out / "install.sh").read_text(encoding="utf-8"), "echo hi\n")
            with mock.patch.object(rp, "FROZEN", False):
                self.assertEqual(rp.writable_kit_dir(src), src)

    def test_runtime_dir_validates_name_and_honours_env(self):
        import runtime_paths as rp
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {rp.DATA_ENV: td}):
            path = rp.runtime_dir("rootssh_runtime")
            self.assertEqual(path, Path(td) / "rootssh_runtime")
            self.assertTrue(path.is_dir())
            for bad in ("", "a/b", "..", "a\\b"):
                with self.assertRaises(ValueError):
                    rp.runtime_dir(bad)

    def test_runtime_paths_wired_into_modules(self):
        """app / usb_core / rootssh_kit 的数据目录都应来自 data_root()，资源目录来自 BUNDLE_ROOT。"""
        import runtime_paths as rp
        self.assertEqual(webapp.ROOT, rp.BUNDLE_ROOT)
        self.assertEqual(webapp.UI_INDEX, rp.BUNDLE_ROOT / "ui" / "index.html")
        self.assertEqual(core.ROOT, rp.BUNDLE_ROOT)
        self.assertEqual(core.BACKUP_ROOT, rp.data_root() / "backups")
        self.assertEqual(rsk.ASSET_DIR, rp.BUNDLE_ROOT / "rootssh")
        self.assertEqual(webapp.HEADER_SERVER_VERSION if hasattr(webapp, "HEADER_SERVER_VERSION") else webapp.Handler.server_version, "TeslaRootSuite/1.1")


class ImageApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patcher = mock.patch.object(webapp, "EXPORTS_DIR", Path(self.tmp.name) / "exports")
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_build_image_api(self):
        code, res = webapp.api_image_build({"size_mb": 40, "filename": "unit-test.img"})
        self.assertEqual(code, 200, res)
        self.assertTrue(res["ok"])
        out = Path(self.tmp.name) / "exports" / "unit-test.img"
        self.assertTrue(out.is_file())
        self.assertEqual(out.stat().st_size, 40 * 1024 * 1024)
        self.assertEqual(res["plan"]["target_sector"], 40 * 1024 * 1024 // 512 - 2)
        self.assertEqual(len(res["payload_sha256"]), 64)
        self.assertFalse(webapp.BUNDLE_LOCK.locked())

    def test_build_image_api_rejects_bad_inputs(self):
        for body in ({"size_mb": 10}, {"size_mb": "abc"}, {"size_mb": 40, "filename": "../evil.img"},
                     {"size_mb": 40, "filename": "x.exe"}, {"size_mb": 40, "command": "echo 中文"},
                     {"size_mb": 40, "command": 5}, {"size_mb": 40, "label": "bad label"}):
            code, res = webapp.api_image_build(body)
            self.assertGreaterEqual(code, 400, body)
            self.assertFalse(res["ok"])
        exports = Path(self.tmp.name) / "exports"
        self.assertFalse(exports.exists() and any(exports.glob("*.img")))

    def test_build_image_api_busy_when_bundle_lock_held(self):
        webapp.BUNDLE_LOCK.acquire()
        try:
            code, res = webapp.api_image_build({"size_mb": 40})
            self.assertEqual(code, 409)
        finally:
            webapp.BUNDLE_LOCK.release()


class UiAndRootsshKitTests(RuntimeIsolatedTestCase):
    def test_ui_has_patch_tab_and_handlers(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        for needle in ('data-sub="patches"', 'id="rsPanelPatches"', 'id="ptSentryState"', 'id="ptGroups"',
                       'id="ptSrState"', 'id="ptSide"', 'id="ptHost"', 'data-action="pt-apply"',
                       'data-action="pt-revert"', 'data-action="pt-status"', 'data-action="img-build"',
                       'function ptHandleAction', 'function demoPatchApi', 'function mockPatchesInfo',
                       'api/patches/groups/apply', 'api/patches/sr/apply', 'api/patches/sentry/live/apply'):
            self.assertIn(needle, html, needle)
        # 第⑥页不出现任何硬编码密钥 / 作者名
        for bad in ("Kaiser-DMr", "SZK01010101010101", "ZZctines", "BEGIN OPENSSH PRIVATE KEY"):
            self.assertNotIn(bad, html)

    def test_patch_deps_info_and_installer_exist(self):
        info = rsk.patch_deps_info()
        for k in ("capstone", "pyelftools", "available", "pydeps", "pip_hint"):
            self.assertIn(k, info)
        self.assertTrue(callable(rsk.install_patch_deps))
        self.assertTrue(callable(rsk._pip_install_to_pydeps))
        self.assertIn("capstone", rsk._PATCH_DEPS)
        self.assertIn("pyelftools", rsk._PATCH_DEPS)

    def test_install_patch_deps_uses_pydeps_target(self):
        captured = {}

        class FakeProc:
            stdout = iter(["Collecting capstone\n", "Successfully installed capstone pyelftools\n"])

            def wait(self, timeout=None):
                return 0

        def fake_popen(cmd, **kw):
            captured["cmd"] = cmd
            return FakeProc()

        with mock.patch.object(rsk.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(rsk, "_probe_patch_deps", return_value={"available": True, "capstone": True, "pyelftools": True, "pydeps": "x", "pip_hint": "y"}):
            res = rsk.install_patch_deps()
        self.assertTrue(res["ok"], res)
        self.assertIn("--target", captured["cmd"])
        self.assertIn(str(rsk.runtime_dir() / "pydeps"), captured["cmd"])
        self.assertIn("capstone", captured["cmd"])
        self.assertIn("pyelftools", captured["cmd"])

    def test_patches_package_metadata(self):
        import patches
        self.assertEqual(patches.FIRMWARE_TESTED, "2026.26.200.11")
        self.assertEqual(patches.FIRMWARE_FIXED_ROOT, "2026.38.5.13")
        self.assertEqual([a["id"] for a in patches.areas()], ["sentry", "groups", "sr"])
        self.assertEqual(len(patches.groups()), 7)



class FakeOpsTransport:
    """ops 层用的传输替身（形状同 patches.transport.Transport）。"""

    def __init__(self, stdout="__TRS_BEGIN__\nFEATURE_x,true\n__TRS_END__\n", rc=0, up=True):
        self.stdout, self.rc, self.up = stdout, rc, up
        self.calls = []

    def run(self, cmd, timeout=25):
        self.calls.append(("run", cmd))
        return self.rc, (self.stdout if self.rc == 0 else ""), ("" if self.rc == 0 else "boom")

    def run_bytes(self, cmd, timeout=25, input_bytes=None):
        self.calls.append(("raw", cmd, input_bytes))
        return self.rc, self.stdout.encode("utf-8"), (b"" if self.rc == 0 else b"boom")

    def check(self, timeout=8):
        self.calls.append(("check",))
        return self.up

    def argv(self, cmd, exe=None):
        self.calls.append(("argv", cmd))
        return ["/usr/bin/ssh", "-p", "2222", "root@tesla-mcu", cmd]


class OpsTransportTests(RuntimeIsolatedTestCase):
    def test_default_context_uses_tunnel(self):
        self.assertIsNone(rso._OPS_TARGET.get())
        with mock.patch.object(rso.rsk, "tunnel_port_open", return_value=False):
            self.assertFalse(rso._tunnel_ready())
        self.assertIn("隧道未连通", rso._tunnel_error())

    def test_ops_transport_context_switches_ready_up_run_and_raw(self):
        fake = FakeOpsTransport()
        with rso.ops_transport(fake):
            self.assertTrue(rso._tunnel_ready())
            self.assertNotIn("隧道未连通", rso._tunnel_error())
            self.assertTrue(rso._remote_up())
            res = rso._run_ssh("echo hi")
            self.assertEqual(res["ok"], True)
            self.assertEqual(res["rc"], 0)
            self.assertIn("FEATURE_x,true", res["stdout"])
            raw = rso._ssh_raw("cat > /x", input_bytes=b"abc")
            self.assertEqual(raw["stdout"].decode("utf-8").splitlines()[0], "__TRS_BEGIN__")
            self.assertEqual(raw["stderr"], b"")
        self.assertIsNone(rso._OPS_TARGET.get())
        self.assertIn(("raw", "cat > /x", b"abc"), fake.calls)
        self.assertIn(("check",), fake.calls)
        self.assertIn(("run", "echo hi"), fake.calls)

    def test_ops_transport_failure_shapes(self):
        fake = FakeOpsTransport(rc=5, up=False)
        with rso.ops_transport(fake):
            self.assertFalse(rso._remote_up())
            res = rso._run_ssh("false")
            self.assertEqual((res["ok"], res["rc"], res["stderr"]), (False, 5, "boom"))
            raw = rso._ssh_raw("false")
            self.assertEqual((raw["rc"], raw["stderr"]), (5, b"boom"))

    def test_read_live_parses_csv_through_selected_transport(self):
        fake = FakeOpsTransport(stdout="__TRS_BEGIN__\nFEATURE_autoshiftDREnabled,true\nNAME,v\n__TRS_END__\n")
        with rso.ops_transport(fake):
            vals, err = rso.read_live()
        self.assertIsNone(err)
        self.assertEqual(vals, {"FEATURE_autoshiftDREnabled": "true", "NAME": "v"})
        self.assertIn("/usr/local/bin/ldvs", fake.calls[0][1])

    def test_spawn_ssh_command_uses_transport_argv(self):
        fake = FakeOpsTransport()
        captured = {}

        def fake_popen(argv, **kw):
            captured["argv"] = argv
            captured["kw"] = kw
            return object()
        with rso.ops_transport(fake), mock.patch.object(rso.subprocess, "Popen", side_effect=fake_popen):
            rso._spawn_ssh_command("id -u")
        self.assertEqual(captured["argv"], ["/usr/bin/ssh", "-p", "2222", "root@tesla-mcu", "id -u"])
        self.assertIn(("argv", "id -u"), fake.calls)

    def test_exec_job_thread_inherits_transport(self):
        """回归：③ 自定义命令的 runner 在后台线程跑，必须显式继承执行通道（ContextVar 不跨线程）。"""
        import time as _time
        class LocalShellTransport(FakeOpsTransport):
            def argv(self, cmd, exe=None):
                self.calls.append(("argv", cmd))
                return ["/bin/sh", "-c", cmd]
        fake = LocalShellTransport()
        with rso.ops_transport(fake):
            res = rso.start_command("echo hello_ops_transport")
            self.assertTrue(res["ok"], res)
            jid = res["job"]["id"]
        state = None; out = ""
        for _ in range(60):
            st = rso.command_job_status(jid)
            state = (st.get("job") or {}).get("state"); out = (st.get("job") or {}).get("output") or ""
            if state != "running": break
            _time.sleep(0.05)
        self.assertEqual(state, "done", st)
        self.assertIn("hello_ops_transport", out)
        self.assertIn(("argv", "echo hello_ops_transport"), fake.calls)

    def test_start_command_offline_message_for_tailscale(self):
        fake = FakeOpsTransport(rc=0)
        with rso.ops_transport(fake):
            res = rso.start_command("echo hi")
        self.assertTrue(res["ok"], res)
        # 清理作业，避免残留线程
        rso.stop_command(res.get("id"))


class OpsTransportApiTests(RuntimeIsolatedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        rsk.ensure_keys()        # 2222 端口规则会用 id_tesla，先确保密钥存在（临时 runtime 里生成）

    def test_config_dump_forwards_tailscale_target_to_ops_context(self):
        seen = {}

        def fake_dump():
            seen["target"] = rso._OPS_TARGET.get()
            return {"offline": False, "total": 1, "items": []}

        with mock.patch.object(rso, "dump_config", side_effect=fake_dump):
            code, body = webapp.api_rootssh_config_dump({"transport": {"mode": "tailscale", "host": "tesla-mcu", "port": 2222}})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        tgt = seen["target"]
        self.assertEqual((tgt.mode, tgt.host, tgt.port), ("tailscale", "tesla-mcu", 2222))
        self.assertEqual(Path(tgt.key), rsk.key_paths()["tesla"])
        self.assertIsNone(rso._OPS_TARGET.get(), "请求结束后上下文必须复位")

    def test_default_body_keeps_tunnel(self):
        seen = {}
        with mock.patch.object(rso, "dump_config", side_effect=lambda: seen.setdefault("target", rso._OPS_TARGET.get()) or {}):
            code, _ = webapp.api_rootssh_config_dump({})
        self.assertEqual(code, 200)
        self.assertIsNone(seen["target"])
        with mock.patch.object(rso, "dump_config", side_effect=lambda: seen.__setitem__("target2", rso._OPS_TARGET.get()) or {}):
            code2, _ = webapp.api_rootssh_config_dump({"transport": "tunnel"})
        self.assertEqual(code2, 200)
        self.assertIsNone(seen["target2"])

    def test_invalid_transport_rejected_before_calling_ops(self):
        with mock.patch.object(rso, "dump_config") as fn:
            for spec in ("evil", {"mode": "evil"}, {"mode": "tailscale", "host": "bad host"}, 7):
                code, body = webapp.api_rootssh_config_dump({"transport": spec})
                self.assertEqual(code, 400, (spec, body))
                self.assertFalse(body["ok"])
        fn.assert_not_called()

    def test_write_exec_files_endpoints_wrapped(self):
        """config-write 也应在 tailscale 上下文里执行（不是只有 config dump）。"""
        captured_ok = {"n": 0}

        def fake_read_live():
            captured_ok["ctx"] = rso._OPS_TARGET.get()
            captured_ok["n"] += 1
            # 第一次读（写前旧值）为 false；写后回读为 true
            return {"FEATURE_autoshiftDREnabled": "false" if captured_ok["n"] == 1 else "true"}, None

        with mock.patch.object(rso, "read_live", side_effect=fake_read_live), \
             mock.patch.object(rso, "_run_ssh", return_value={"ok": True, "rc": 0, "stdout": "__TRS_RC=0\n", "stderr": "", "output": "__TRS_RC=0\n"}), \
             mock.patch.object(rso, "log_change"):
            code, res = webapp.api_rootssh_config_write({"key": "FEATURE_autoshiftDREnabled", "value": "true",
                                                         "transport": {"mode": "tailscale", "host": "tesla-mcu", "port": 2222}})
        self.assertEqual(code, 200, res)
        self.assertEqual(captured_ok["ctx"].port, 2222)
        self.assertIsNone(rso._OPS_TARGET.get())

    def test_exec_endpoint_wrapped_with_transport(self):
        seen = {}

        def fake_start(command, timeout=120):
            seen["target"] = rso._OPS_TARGET.get()
            seen["command"] = command
            return {"ok": True, "id": "job1"}

        with mock.patch.object(rso, "start_command", side_effect=fake_start):
            code, res = webapp.api_rootssh_exec({"command": "id", "transport": {"mode": "tailscale", "host": "tesla-mcu", "port": 2222}})
        self.assertEqual(code, 200, res)
        self.assertEqual(seen["command"], "id")
        self.assertEqual((seen["target"].mode, seen["target"].port), ("tailscale", 2222))
        self.assertIsNone(rso._OPS_TARGET.get())

    def test_ui_has_port_field_and_rsapi_transport_injection(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        for needle in ('id="ptPort"', "执行通道（②~⑥ 通用）", "localOnly",
                       'rsApi("/api/rootssh/config", {})', "port: 2222", "2~⑥" if False else "②~⑤ 页的读取/写入/命令/文件"):
            self.assertIn(needle, html, needle)
        self.assertIn('"/api/rootssh/config": api_rootssh_config_dump', (ROOT / "app.py").read_text(encoding="utf-8"))

if __name__ == "__main__":
    unittest.main()
