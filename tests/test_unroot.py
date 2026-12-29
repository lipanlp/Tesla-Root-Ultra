#!/usr/bin/env python3
"""「后路」相关测试：车机侧 unroot.sh（假根目录 + 假命令）、fixip 首运快照、sdv 原值记录、下发 API。

全部在临时目录里用假根（--root）与 PATH 桩命令运行，不会触碰本机真实文件系统或任何车机。
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as webapp  # noqa: E402
import rootssh_ops as rso  # noqa: E402
from patches import mcu_sentry  # noqa: E402

UNROOT = ROOT / "rootssh" / "unroot.sh"
FIXIP_TEMPLATE = ROOT / "rootssh" / "fixip.template.sh"

SV_STUB = "#!/bin/sh\necho \"sv $*\" >> \"$STUB_LOG\"\nexit 0\n"
SDV_STUB = "#!/bin/sh\necho \"sdv $*\" >> \"$STUB_LOG\"\nexit 0\n"
UMOUNT_STUB = textwrap.dedent("""\
    #!/bin/sh
    echo "umount $*" >> "$STUB_LOG"
    # 把 fake /proc/mounts 里对应挂载点那一行去掉，模拟卸载成功
    if [ "$1" = "-l" ]; then p="$2"; else p="$1"; fi
    [ -n "$MOCK_MOUNTS" ] && [ -f "$MOCK_MOUNTS" ] || exit 0
    grep -v " ${p} " "$MOCK_MOUNTS" > "$MOCK_MOUNTS.tmp" 2>/dev/null || true
    mv "$MOCK_MOUNTS.tmp" "$MOCK_MOUNTS"
    exit 0
""")
CRONTAB_STUB = textwrap.dedent("""\
    #!/bin/sh
    echo "crontab $*" >> "$STUB_LOG"
    if [ "$1" = "-l" ]; then
      printf '%s\\n' '0 3 * * * /usr/local/bin/backup.sh' '@reboot sh /var/lib/tailscale-kit/bin/start-tailscaled.sh # tailscale-kit'
    elif [ "$1" = "-" ]; then
      cat > "$STUB_CRONTAB_OUT"
    fi
    exit 0
""")
SYSTEMCTL_STUB = "#!/bin/sh\necho \"systemctl $*\" >> \"$STUB_LOG\"\nexit 0\n"
TS_STOP_STUB = "#!/bin/sh\necho \"ts-stop\" >> \"$STUB_LOG\"\nexit 0\n"


def write_exec(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class FakeCar:
    """假车机根目录：放出补丁残留、Root 通道文件、首运快照、Tailscale kit 与自启项。"""

    def __init__(self, base: Path):
        self.r = base / "car-root"
        self.r.mkdir()
        self.mock_mounts = self.r / "proc" / "mounts"
        self.stub_log = base / "stub.log"
        self.crontab_out = base / "crontab.out"
        self.bin = base / "bin"
        self.bin.mkdir()
        for name, text in (("sv", SV_STUB), ("sdv", SDV_STUB), ("umount", UMOUNT_STUB), ("crontab", CRONTAB_STUB),
                           ("systemctl", SYSTEMCTL_STUB)):
            write_exec(self.bin / name, text)

    def p(self, rel: str) -> Path:
        return self.r / rel.lstrip("/")

    def put(self, rel: str, content: str = "x"):
        path = self.p(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def build(self):
        r = self.r
        (r / "proc").mkdir(exist_ok=True)
        # 补丁残留
        self.put("/var/car-menu/libGUI.patch", "patch")
        self.put("/var/car-menu/libVAPI.patch", "patch")
        self.put("/var/car-menu/.sdv_originals",
                 "FEATURE_CamViewerServiceEnabled=true\nGUI_CamViewerServiceEnabled=false\n"
                 "GUI_mobileCameraAccessEnabled=true\n")
        self.put("/var/lib/mcu-root-utils/no_elon/disabled.run", "#!/bin/sh\n")
        self.put("/tmp/QtCarServer.patched", "patched")
        self.put("/tmp/hl_run.orig", "orig")
        self.put("/tmp/hl_run.patched", "patched")
        self.put("/tmp/dashcam/remote_dashcam_enabled", "")
        self.put("/sys/kernel/security/xpin/enforce", "0")
        # Root 通道文件
        self.put("/home/tesla/fixip.sh", "our fixip")
        self.put("/home/tesla/revwatch.sh", "our revwatch")
        self.put("/home/tesla/revwatch.log", "log")
        self.put("/home/tesla/revwatch.out", "out")
        self.put("/home/tesla/.ssh/authorized_keys", "OUR KEY\n")
        self.put("/home/tesla/.ssh/id_rev", "OUR REV KEY")
        self.put("/home/tesla/.ssh/sshd_tesla.conf", "Port 2222")
        self.put("/root/.ssh/authorized_keys", "OUR KEY\n")
        self.put("/tmp/rev_res.txt", "res")
        self.put("/tmp/sshd_tesla.log", "log")
        # fixip 首运快照：/root/.ssh/authorized_keys 原来存在；.home 的原来不存在
        self.put("/home/tesla/.tesla-root-backup/.captured", "")
        self.put("/home/tesla/.tesla-root-backup/authorized_keys.root", "ORIGINAL ROOT KEY\n")
        self.put("/home/tesla/.tesla-root-backup/authorized_keys.home.absent", "")
        self.put("/home/tesla/.tesla-root-backup/fixip.sh", "stale copy of our own script")   # 旧模板误收进备份的副本
        self.put("/home/tesla/.tesla-root-backup/revwatch.sh.absent", "")
        self.put("/home/tesla/.tesla-root-backup/sshd_tesla.conf.absent", "")
        self.put("/home/tesla/.tesla-root-backup/id_rev.absent", "")
        # Tailscale kit
        self.put("/var/lib/tailscale-kit/config.env", "TS_HOSTNAME=tesla-mcu\n")
        write_exec(self.p("/var/lib/tailscale-kit/bin/stop-tailscaled.sh"), TS_STOP_STUB)
        self.put("/etc/systemd/system/tailscale-kit.service", "[Unit]\n")
        self.put("/etc/rc.local", "#!/bin/sh\n/usr/local/bin/other-daemon &\n"
                                  "@reboot sh /var/lib/tailscale-kit/bin/start-tailscaled.sh # tailscale-kit\n")
        self.put("/etc/local.d/tailscale-kit.start", "#!/bin/sh\n")
        # fake /proc/mounts：补丁挂载层
        lines = [
            f"{self.p('/var/car-menu/libGUI.patch')} {self.p('/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0')} ext4 rw 0 0",
            f"{self.p('/var/car-menu/libApVizGodot.patch')} {self.p('/usr/tesla/UI/lib/libApVizGodot.so.1.0.0')} ext4 rw 0 0",
            f"{self.p('/tmp/QtCarServer.patched')} {self.p('/usr/tesla/UI/bin/QtCarServer')} ext4 rw 0 0",
            f"{self.p('/tmp/hl_run.patched')} {self.p('/etc/sv/hermes-livestream/run')} ext4 rw 0 0",
            f"{self.p('/var/lib/mcu-root-utils/no_elon/disabled.run')} {self.p('/etc/sv/hermes-teleforce/run')} ext4 rw 0 0",
            # 无关挂载层，绝不能被碰
            "/dev/sda1 / ext4 rw 0 0",
            "proc /proc proc rw 0 0",
        ]
        self.mock_mounts.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return self

    def env(self):
        env = os.environ.copy()
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "")
        env["STUB_LOG"] = str(self.stub_log)
        env["MOCK_MOUNTS"] = str(self.mock_mounts)
        env["STUB_CRONTAB_OUT"] = str(self.crontab_out)
        return env

    def run(self, *args, env=None):
        argv = ["sh", str(UNROOT), "--root", str(self.r), *args]
        return subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env or self.env())

    def stub_lines(self):
        return self.stub_log.read_text(encoding="utf-8").splitlines() if self.stub_log.exists() else []


class UnrootScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.car = FakeCar(self.base).build()

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_changes_nothing(self):
        before = {str(p): p.read_bytes() for p in self.car.r.rglob("*") if p.is_file()}
        proc = self.car.run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("只读检查", proc.stdout)
        self.assertIn("umount", proc.stdout)
        self.assertIn("删除", proc.stdout)
        self.assertIn("/var/car-menu", proc.stdout)
        after = {str(p): p.read_bytes() for p in self.car.r.rglob("*") if p.is_file()}
        self.assertEqual(before, after, "dry-run 不能改动任何文件")
        # dry-run 最多只读取 crontab -l；不能调用 sv / sdv / umount / crontab - 等修改命令
        self.assertEqual([l for l in self.car.stub_lines() if l != "crontab -l"], [],
                         "dry-run 不能调用 sv/sdv/umount 等修改命令")

    def test_apply_restores_everything(self):
        proc = self.car.run("--apply")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        r = self.car.r
        # 补丁残留消失
        for rel in ("var/car-menu", "var/lib/mcu-root-utils/no_elon", "tmp/QtCarServer.patched",
                    "tmp/hl_run.orig", "tmp/hl_run.patched", "tmp/dashcam/remote_dashcam_enabled"):
            self.assertFalse((r / rel).exists(), rel)
        # xpin 复位
        self.assertEqual((r / "sys/kernel/security/xpin/enforce").read_text(encoding="utf-8").strip(), "1")
        # Root 通道：有快照的还原，快照标 absent 的删除，其余删除
        self.assertEqual((r / "root/.ssh/authorized_keys").read_text(encoding="utf-8"), "ORIGINAL ROOT KEY\n")
        for rel in ("home/tesla/.ssh/authorized_keys", "home/tesla/.ssh/id_rev", "home/tesla/.ssh/sshd_tesla.conf",
                    "home/tesla/fixip.sh", "home/tesla/revwatch.sh", "home/tesla/revwatch.log",
                    "home/tesla/revwatch.out", "home/tesla/.tesla-root-backup", "tmp/rev_res.txt",
                    "tmp/sshd_tesla.log"):
            self.assertFalse((r / rel).exists(), rel)
        # Tailscale 卸载：目录、systemd、local.d、rc.local 行、crontab 行
        self.assertFalse((r / "var/lib/tailscale-kit").exists())
        self.assertFalse((r / "etc/systemd/system/tailscale-kit.service").exists())
        self.assertFalse((r / "etc/local.d/tailscale-kit.start").exists())
        rc = (r / "etc/rc.local").read_text(encoding="utf-8")
        self.assertNotIn("tailscale-kit", rc)
        self.assertIn("/usr/local/bin/other-daemon &", rc)
        cron = self.car.crontab_out.read_text(encoding="utf-8")
        self.assertNotIn("tailscale-kit", cron)
        self.assertIn("/usr/local/bin/backup.sh", cron)
        # 补丁挂载层清空，且不碰无关挂载（/ 与 /proc 原样保留）
        mounts_left = self.car.mock_mounts.read_text(encoding="utf-8")
        self.assertNotIn("car-menu", mounts_left)
        self.assertNotIn("hooks", mounts_left)
        self.assertIn("/dev/sda1 / ext4 rw 0 0", mounts_left)
        self.assertIn("proc /proc proc rw 0 0", mounts_left)
        log = "\n".join(self.car.stub_lines())
        self.assertIn("sv stop qtcar", log)
        self.assertIn("sv stop hermes-livestream", log)
        self.assertIn("sv stop hermes-teleforce", log)
        self.assertIn("sv start qtcar", log)
        self.assertIn("systemctl daemon-reload", log)
        self.assertIn("ts-stop", log)
        self.assertNotIn("umount /dev/sda1", log)
        self.assertNotIn("umount / ", log)
        self.assertNotIn("umount proc", log)
        self.assertIn("剩余补丁挂载层：0", proc.stdout)
        self.assertNotIn("仍在：", proc.stdout)

    def test_apply_restores_recorded_sdv_originals(self):
        proc = self.car.run("--apply")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        sdv = [l for l in self.car.stub_lines() if l.startswith("sdv ")]
        self.assertIn("sdv FEATURE_CamViewerServiceEnabled true", sdv)
        self.assertIn("sdv GUI_CamViewerServiceEnabled false", sdv)
        self.assertIn("sdv GUI_mobileCameraAccessEnabled true", sdv)

    def test_apply_without_sdv_originals_defaults_to_false(self):
        (self.car.r / "var/car-menu/.sdv_originals").unlink()
        proc = self.car.run("--apply")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        sdv = [l for l in self.car.stub_lines() if l.startswith("sdv ")]
        self.assertIn("sdv FEATURE_CamViewerServiceEnabled false", sdv)
        self.assertIn("sdv GUI_mobileCameraAccessEnabled false", sdv)

    def test_apply_without_backup_removes_authorized_keys(self):
        """旧版 fixip（没有首运快照）root 过的车：清理时删除被覆盖的 authorized_keys 而不是乱还原。"""
        shutil.rmtree(self.car.r / "home/tesla/.tesla-root-backup")
        proc = self.car.run("--apply")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse((self.car.r / "root/.ssh/authorized_keys").exists())
        self.assertFalse((self.car.r / "home/tesla/.ssh/authorized_keys").exists())
        self.assertIn("没有 Root 前快照", proc.stdout)

    def test_keep_tailscale_leaves_kit_and_autostart(self):
        proc = self.car.run("--apply", "--keep-tailscale")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        r = self.car.r
        self.assertTrue((r / "var/lib/tailscale-kit/config.env").exists())
        self.assertTrue((r / "etc/systemd/system/tailscale-kit.service").exists())
        self.assertIn("tailscale-kit", (r / "etc/rc.local").read_text(encoding="utf-8"))
        self.assertNotIn("ts-stop", "\n".join(self.car.stub_lines()))
        # 其它清理照常进行
        self.assertFalse((r / "var/car-menu").exists())
        self.assertFalse((r / "home/tesla/fixip.sh").exists())

    def test_invalid_argument_rejected(self):
        proc = self.car.run("--bogus")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("未知参数", proc.stderr)


class TemplateSnapshotTests(unittest.TestCase):
    def test_fixip_snapshots_before_overwriting(self):
        text = FIXIP_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("/home/tesla/.tesla-root-backup", text)
        self.assertIn("if [ ! -f \"$BK/.captured\" ]", text)
        # 快照必须发生在写 authorized_keys 之前
        snap_pos = text.index("snap /root/.ssh/authorized_keys authorized_keys.root")
        write_pos = text.index("cat > /home/tesla/.ssh/authorized_keys <<'EOF'")
        self.assertLess(snap_pos, write_pos)
        for name in ("authorized_keys.home", "authorized_keys.root", "sshd_tesla.conf", "id_rev", "revwatch.sh"):
            self.assertIn("snap ", text)
            self.assertIn(name, text)
        # fixip.sh 是触发命令刚 curl 下来的本工具脚本（不是 Root 前原件），不能快照，否则清理会把它还原回来
        self.assertNotIn("snap /home/tesla/fixip.sh", text)
        unroot_text = (ROOT / "rootssh" / "unroot.sh").read_text(encoding="utf-8")
        self.assertIn('do_rm "$R/home/tesla/fixip.sh"', unroot_text)
        self.assertNotIn('restore_file "$R/home/tesla/fixip.sh"', unroot_text)
        self.assertIn(".absent", text)
        self.assertIn(": > \"$BK/.captured\"", text)
        # 车机 rootfs 只读、无开机自启机制：重触发时顺便拉起已安装的 Tailscale kit
        self.assertIn("start-tailscaled.sh", text)
        self.assertIn("/var/lib/tailscale-kit", text)

    def test_render_keeps_snapshot_block(self):
        import rootssh_kit as rsk
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"ROOTSSH_RUNTIME": td}):
            res = rsk.render_fixip(["192.168.0.22"], "aa:bb:cc:dd:ee:ff")
            text = Path(res["path"]).read_text(encoding="utf-8")
        self.assertIn("$BK/.captured", text)
        self.assertNotIn("__", text.replace("__trs", ""))  # 占位符已全部替换
        self.assertIn("snap /root/.ssh/authorized_keys authorized_keys.root", text)


class SdvSnapshotTests(unittest.TestCase):
    def test_snapshot_and_restore_commands_run_in_real_shell(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            f = tmp / "sdv_originals"
            bindir = tmp / "bin"
            bindir.mkdir()
            log = tmp / "calls.log"
            write_exec(bindir / "lv", "#!/bin/sh\ncase \"$1\" in A) echo 'A = true';; B) echo 'B = false';; *) echo 'C = NA';; esac\n")
            write_exec(bindir / "sdv", "#!/bin/sh\necho \"sdv $*\" >> \"" + str(log) + "\"\n")
            env = os.environ.copy()
            env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
            snap = mcu_sentry._snap_sdv_cmd(["A", "B", "C"], path=str(f))
            r = subprocess.run(["sh", "-c", snap], capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            content = f.read_text(encoding="utf-8")
            self.assertEqual(content.splitlines(), ["A=true", "B=false", "C=unknown"])
            # 第二次拍快照不覆盖首次记录（即使 lv 之后变了）
            (bindir / "lv").write_text("#!/bin/sh\necho 'A = false'\n", encoding="utf-8")
            subprocess.run(["sh", "-c", mcu_sentry._snap_sdv_cmd(["A"], path=str(f))], capture_output=True, env=env)
            self.assertEqual(f.read_text(encoding="utf-8").splitlines()[0], "A=true")
            # 还原：A→true, B→false, C(unknown)→false, 未知键 D→false
            rest = mcu_sentry._restore_sdv_cmd(["A", "B", "C", "D"], path=str(f))
            r2 = subprocess.run(["sh", "-c", rest], capture_output=True, text=True, env=env)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            calls = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(calls, ["sdv A true", "sdv B false", "sdv C false", "sdv D false"])
            # 没有记录文件时全部回 false（向后兼容旧版）
            rest2 = mcu_sentry._restore_sdv_cmd(["A"], path=str(tmp / "missing"))
            subprocess.run(["sh", "-c", rest2], capture_output=True, env=env)
            self.assertEqual(log.read_text(encoding="utf-8").splitlines()[-1], "sdv A false")


class OpsApiTests(unittest.TestCase):
    def test_unroot_car_dry_run_uploads_and_returns_output(self):
        calls = []

        def fake_raw(cmd, timeout=30, input_bytes=None):
            calls.append((cmd, input_bytes))
            out = ("UP_OK\n" if "UP_OK" in cmd else "== dry ==\n  将执行：umount /x\n").encode("utf-8")
            return {"rc": 0, "stdout": out, "stderr": b""}

        with mock.patch.object(rso.rsk, "tunnel_up", return_value=True), \
             mock.patch.object(rso.rsk, "ssh_raw", side_effect=fake_raw):
            res = rso.unroot_car(apply=False)
        self.assertTrue(res["ok"], res)
        self.assertIn("将执行", res["output"])
        self.assertEqual(len(calls), 2)
        # 第 1 条：base64 把脚本写到车机 /tmp（脚本内容在命令里，不走 stdin）
        self.assertIn("base64 -d > /tmp/.tesla-unroot.sh", calls[0][0])
        self.assertIn("chmod 700 /tmp/.tesla-unroot.sh", calls[0][0])
        script_b64 = base64.b64encode((ROOT / "rootssh" / "unroot.sh").read_bytes()).decode("ascii")
        self.assertIn(script_b64[:64], calls[0][0])
        # 第 2 条：只读运行（不带 --apply）
        self.assertEqual(calls[1][0], "sh /tmp/.tesla-unroot.sh 2>&1")

    def test_unroot_car_apply_launches_detached_with_flag(self):
        calls = []

        def fake_raw(cmd, timeout=30, input_bytes=None):
            calls.append(cmd)
            return {"rc": 0, "stdout": b"UP_OK\n" if "UP_OK" in cmd else b"UNROOT_STARTED\n", "stderr": b""}

        with mock.patch.object(rso.rsk, "tunnel_up", return_value=True), \
             mock.patch.object(rso.rsk, "ssh_raw", side_effect=fake_raw):
            res = rso.unroot_car(apply=True, keep_tailscale=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["started"])
        self.assertIn("setsid sh /tmp/.tesla-unroot.sh --apply --keep-tailscale > /tmp/tesla-unroot.log 2>&1 </dev/null & echo UNROOT_STARTED", calls[1])

    def test_unroot_car_offline_and_upload_failure(self):
        with mock.patch.object(rso.rsk, "tunnel_up", return_value=False):
            res = rso.unroot_car(apply=False)
        self.assertFalse(res["ok"])
        self.assertIn("未连通", res["error"])
        with mock.patch.object(rso.rsk, "tunnel_up", return_value=True), \
             mock.patch.object(rso.rsk, "ssh_raw", return_value={"rc": 1, "stdout": b"", "stderr": b"disk full"}):
            res2 = rso.unroot_car(apply=False)
        self.assertFalse(res2["ok"])
        self.assertIn("下发", res2["error"])

    def test_api_unroot_dry_run(self):
        with mock.patch.object(rso, "unroot_car", return_value={"ok": True, "output": "plan"}) as fn, \
             mock.patch.object(rsk_stop(), "service_stop") as stop:
            code, res = webapp.api_rootssh_unroot({})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        fn.assert_called_once_with(apply=False, keep_tailscale=False)
        stop.assert_not_called()

    def test_api_unroot_apply_stops_local_services_and_releases_lock(self):
        with mock.patch.object(rso, "unroot_car", return_value={"ok": True, "started": True, "message": "ok"}) as fn, \
             mock.patch.object(rsk_stop(), "service_stop", return_value={"ok": True}) as stop, \
             mock.patch.object(webapp, "rootssh_state", return_value={"ok": True}):
            code, res = webapp.api_rootssh_unroot({"apply": True, "keep_tailscale": True})
        self.assertEqual(code, 200)
        self.assertTrue(res["local_services_stopped"])
        fn.assert_called_once_with(apply=True, keep_tailscale=True)
        stop.assert_called_once()
        self.assertFalse(webapp.OPS_LOCK.locked())

    def test_api_unroot_apply_blocked_when_lock_held(self):
        webapp.OPS_LOCK.acquire()
        try:
            with mock.patch.object(rso, "unroot_car") as fn:
                code, res = webapp.api_rootssh_unroot({"apply": True})
            self.assertEqual(code, 409)
            fn.assert_not_called()
        finally:
            webapp.OPS_LOCK.release()

    def test_route_and_ui_present(self):
        self.assertIn("/api/rootssh/unroot", webapp.ROUTES)
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        for needle in ('data-action="rs-unroot-check"', 'data-action="rs-unroot-apply"', 'id="rsUnrootKeepTs"',
                       'id="rsUnrootBox"', '"/api/rootssh/unroot"', 'rs-unroot-check', 'rs-unroot-apply'):
            self.assertIn(needle, html, needle)


def rsk_stop():
    import rootssh_kit as rsk
    return rsk


if __name__ == "__main__":
    unittest.main()
