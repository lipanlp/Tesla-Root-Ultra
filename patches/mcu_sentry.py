#!/usr/bin/env python3
"""A 区：远程哨兵录像回放 + GUI 守卫 + 实时画面（patches.mcu_sentry）。

远程哨兵回放：QtCarServer 的 hasMobileDashcamViewer / mobileDashcamViewerEnabled 硬编码
「国家码 CN → false」，车机不上报 mobile_dashcam_viewer_*，中国区 App 不显示行车记录仪查看器。
做法：patch QtCarServer 三处字节（含 hasWebcamFeature 入口恒 true）→ bind-mount 覆盖 →
重启 qtcar-carserver → 建标志文件；同时在共享副本 /var/car-menu/libGUI.patch 上给 GUI 侧
三处入口打补丁（CN 跳转改无条件、enabled 恒 true、WebcamSwitch 跳过 premium），
否则 GUI 的 DashCamManager::remoteFeaturesChanged() 会 clearSentinel 删掉标志文件。
实时画面：hermes-livestream 的 run 去掉 is-factory-gated 门控并 bind-mount，
再把 GUI_mobileCameraAccessEnabled 置 true 并回读确认。

所有车机读写都走 patches.transport（动态密钥隧道 / 可选 Tailscale）。
内置偏移仅适用固件 2026.26.200.11；换固件先运行定位器（qtcar_locator）。
车机重启后挂载失效，需要重跑；配置开关 sdv 持久。

命令行：
  python3 -m patches.mcu_sentry --status
  python3 -m patches.mcu_sentry --apply [--no-restart] [--transport tailscale --host tesla-mcu]
  python3 -m patches.mcu_sentry --revert
  python3 -m patches.mcu_sentry --live | --live-revert
  python3 -m patches.mcu_sentry --locate [--bin /local/QtCarServer]
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import struct
import tempfile

from . import transport as tr


BINPATH = "/usr/tesla/UI/bin/QtCarServer"
PATCHED = "/tmp/QtCarServer.patched"
XPIN = "/sys/kernel/security/xpin/enforce"
FLAG = "/tmp/dashcam/remote_dashcam_enabled"
SVC = "qtcar-carserver"

# 2026.26.200.11 实测偏移；换固件先用 --locate 重新定位再改这里
DEFAULT_PATCHES = [
    {"id": 1, "what": "hasMobileDashcamViewer 的 CN 判断",
     "offset": 0xC183F7, "old": "75", "new": "eb"},
    {"id": 2, "what": "mobileDashcamViewerEnabled 的 CN 判断",
     "offset": 0xC1852C, "old": "75", "new": "eb"},
    {"id": 3, "what": "mobileDashcamViewerEnabled 入口",
     "offset": 0xC184F0, "old": "5553488d35c7", "new": "b801000000c3"},
]

# GUI 守卫：libQtCarGUI 里有第三份 VehicleUtils::hasMobileDashcamViewer /
# mobileDashcamViewerEnabled（和 QtCarServer 里那份同源码、不同编译产物）。
# DashCamManager::remoteFeaturesChanged() 判它 false 时调 clearSentinel()
# 把 /tmp/dashcam/remote_dashcam_enabled 删掉 —— 标志文件过一会儿就变灰。
# 同一份共享副本 /var/car-menu/libGUI.patch（与 B 区库补丁组共用）上再打两处
# 恒 true，让 GUI 走 writeSentinel 只写不删。
GUI_LIB = "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0"
GUI_COPY = "/var/car-menu/libGUI.patch"
GUI_SVC = "qtcar"
GUI_GUARD = "/var/car-menu/gui_guard.json"   # 守卫状态（偏移/原字节），跟副本放一起（重启后仍可用于还原）
SYM_GUI_HAS = "_ZN12VehicleUtils22hasMobileDashcamViewerEv"
SYM_GUI_EN = "_ZN12VehicleUtils26mobileDashcamViewerEnabledEv"
SYM_GUI_WS = "_ZN12WebcamSwitch12updateSwitchEv"   # 实时画面：premium 门控把开关禁用/清零
SYM_BIN_WEBCAM = "_ZN12VehicleUtils16hasWebcamFeatureEv"   # QtCarServer 上报 webcam_supported
GUI_ENTRY_NEW = "b801000000c3"   # mov eax,1; ret

# 实时画面（Live Camera / 哨兵实时查看）另两件事：
#   1) hermes-livestream 的 run 里有 `is-factory-gated` 门控（eom fuse 未烧的车会被挡下，
#      服务直接 exit → 云端推流指令没人接）。把那段 if...fi 去掉，bind-mount 覆盖 run 再 sv up。
#   2) GUI_mobileCameraAccessEnabled 这个 DataValue 得是 true（WebcamSwitch 打开的那个开关）。
HERMES_SVC = "hermes-livestream"
HERMES_RUN = "/etc/sv/hermes-livestream/run"
HL_ORIG = "/tmp/hl_run.orig"
HL_PATCHED = "/tmp/hl_run.patched"
CAM_DV = "GUI_mobileCameraAccessEnabled"

# 后路：sdv 开关的原值记录（车机上持久，卸载补丁/清理前用它精确还原；没记录按 false，兼容旧版）
SDV_ORIG = "/var/car-menu/.sdv_originals"
SDV_SENTRY_KEYS = ("FEATURE_CamViewerServiceEnabled", "GUI_CamViewerServiceEnabled")


def _shq(value):
    return "'" + str(value).replace("'", "'\\''") + "'"


def _snap_sdv_cmd(keys, path=SDV_ORIG):
    """首次启用前把每个键的当前值记进 path（只在对应键还没有记录时写一行 true/false/unknown）。

    用 lv 读取（与 _revert 里的回读方式一致）；unknown 在还原时按 false 处理（等同旧版回滚行为）。
    """
    keys_s = " ".join(str(k) for k in keys)
    q = _shq(path)
    return ('mkdir -p "$(dirname %s)"; F=%s; for K in %s; do '
            'grep -q "^$K=" "$F" 2>/dev/null || { V=$(lv "$K" 2>/dev/null); '
            'case "$V" in *true*) V=true;; *false*) V=false;; *) V=unknown;; esac; '
            'echo "$K=$V" >> "$F" 2>/dev/null; }; done; echo sdv_snap_ok' % (q, q, keys_s))


def _restore_sdv_cmd(keys, path=SDV_ORIG):
    """把 path 里记录的原值写回（没有记录 / unknown → false）。"""
    q = _shq(path)
    parts = ["F=%s" % q]
    for k in keys:
        parts.append('V=$(grep "^%s=" "$F" 2>/dev/null | tail -1 | cut -d= -f2); '
                     'case "$V" in true|false) ;; *) V=false;; esac; '
                     'sdv %s "$V" 2>/dev/null || true' % (k, k))
    parts.append("echo sdv_restore_ok")
    return "; ".join(parts)


def ssh(cmd, timeout=90):
    """在当前活动传输上执行命令，返回 (rc, stdout, stderr)。"""
    return tr.current().run(cmd, timeout=timeout)


def ssh_ok(cmd, timeout=90):
    """执行并要求返回码 0，返回 (ok, out, err)。"""
    return tr.current().run_ok(cmd, timeout=timeout)


def tunnel_up():
    return tr.current().check(timeout=10)


def hexdd(offset, hexbytes):
    """在车机侧用 dd 写字节，偏移为十进制文件偏移。"""
    esc = "".join("\\x" + hexbytes[i:i + 2] for i in range(0, len(hexbytes), 2))
    return "printf '%s' | dd of=%s bs=1 seek=%d conv=notrunc 2>/dev/null" % (esc, PATCHED, offset)


def hexdd_at(path, offset, hexbytes):
    """同 hexdd，但写到指定文件（GUI 副本用）。"""
    esc = "".join("\\x" + hexbytes[i:i + 2] for i in range(0, len(hexbytes), 2))
    return "printf '%s' | dd of=%s bs=1 seek=%d conv=notrunc 2>/dev/null" % (esc, path, offset)


# ---------------------------------------------------------------- GUI 守卫
#
# 为什么还要改 GUI：GUI 里也有第三份 VehicleUtils::mobileDashcamViewerEnabled()，
# DashCamManager::remoteFeaturesChanged() 拿到 false 时会 clearSentinel() 把
# /tmp/dashcam/remote_dashcam_enabled 删掉（true 走 writeSentinel 只写不删）。
# 只 patch QtCarServer 的话，过一会儿 GUI 收到某个信号就把它删了 —— 标志文件变灰。
#
# 车机上没有 readelf/python，只能用 dd/od/grep/awk/fold 在车机侧按符号名现算：
#   1. 读 ELF 头 / 段表 / 节表（几条 dd|base64）
#   2. grep -aboF 找 mangled 符号名在 .dynstr 里的偏移 → st_name
#   3. od|tr|fold 把 .dynsym 每 24 字节一条排成 48 hex 一行，awk 找首字段 == st_name
#   4. 该记录里的 st_value 经 PT_LOAD 换算成文件偏移 → 函数入口
#   5. hasMobileDashcamViewer：函数体里 `cmp …, 0x434e` 紧跟的 jcc 改成 jmp（同 r211 资料）
#      mobileDashcamViewerEnabled：入口 6 字节 → b801000000c3（mov eax,1; ret）

def _rd(path, off, n, timeout=90):
    """读车机上 path 的 [off, off+n) 字节（tail -c +N | head -c M | base64）。"""
    cmd = "tail -c +%d %s 2>/dev/null | head -c %d | base64 | tr -d '\\n'" % (off + 1, path, n)
    ok, o, e = ssh_ok(cmd, timeout=timeout)
    if not ok:
        return None
    try:
        return base64.b64decode((o or "").strip() or b"")
    except Exception:
        return None


def _elf_layout(path=None):
    """ELF 头 / 段表 / 节表 → dict；读不到返回 None。"""
    path = path or GUI_LIB
    h = _rd(path, 0, 64)
    if not h or len(h) < 64 or h[:4] != b"\x7fELF" or h[4] != 2:
        return None
    try:
        phoff = struct.unpack_from("<Q", h, 0x20)[0]
        shoff = struct.unpack_from("<Q", h, 0x28)[0]
        phentsize = struct.unpack_from("<H", h, 0x36)[0]
        phnum = struct.unpack_from("<H", h, 0x38)[0]
        shentsize = struct.unpack_from("<H", h, 0x3A)[0]
        shnum = struct.unpack_from("<H", h, 0x3C)[0]
        shstrndx = struct.unpack_from("<H", h, 0x3E)[0]
    except Exception:
        return None
    if not (0 < phentsize <= 128 and 0 < shentsize <= 128 and shnum):
        return None
    ph = _rd(path, phoff, phentsize * phnum) or b""
    segs = []
    for i in range(phnum):
        b = ph[i * phentsize:(i + 1) * phentsize]
        if len(b) < 56:
            continue
        if struct.unpack_from("<I", b, 0)[0] != 1:   # PT_LOAD
            continue
        p_offset, p_vaddr, _p, p_filesz = struct.unpack_from("<QQQQ", b, 8)
        if p_filesz:
            segs.append((p_vaddr, p_offset, p_filesz))
    sh = _rd(path, shoff, shentsize * shnum) or b""
    secs = []
    for i in range(shnum):
        b = sh[i * shentsize:(i + 1) * shentsize]
        if len(b) < 64:
            continue
        nm = struct.unpack_from("<I", b, 0)[0]
        addr, off, size = struct.unpack_from("<QQQ", b, 16)
        secs.append({"nameoff": nm, "addr": addr, "off": off, "size": size})
    if not (0 <= shstrndx < len(secs)):
        return None
    st = secs[shstrndx]
    names = _rd(path, st["off"], st["size"]) or b""
    byname = {}
    for s in secs:
        i = s["nameoff"]
        j = names.find(b"\0", i) if i < len(names) else -1
        if 0 <= i < len(names) and j > i:
            s["name"] = names[i:j].decode("utf-8", "replace")
            byname[s["name"]] = s
    return {"segs": segs, "secs": byname}


def _v2f(layout, va):
    for vaddr, off, filesz in layout["segs"]:
        if vaddr <= va < vaddr + filesz:
            return off + (va - vaddr)
    return None


def _sym_stname(path, dynstr, sym):
    """在 .dynstr 里找符号名的偏移（st_name）。

    车机 PATH 里 /bin/grep 是 busybox：没有 -b（GNU grep 才有）。所以顺序是：
      1. /usr/bin/grep（GNU grep，有 -a -b -o -F -m1）→ 直接拿字节偏移
      2. 车机 busybox strings -t d -n N，awk 按名字精确匹配取偏移
      3. od 全段 hex + awk index 找名字的 hex（最后兜底，慢但一定行）
    返回 (st_name, err)。
    """
    q = sym
    ok, o, _ = ssh_ok("if [ -x /usr/bin/grep ] && /usr/bin/grep --version 2>/dev/null | grep -q GNU; "
                      "then /usr/bin/grep -a -b -o -F -m1 '%s' %s 2>/dev/null | head -1; fi"
                      % (q, path), timeout=120)
    line = (o or "").strip()
    if line and ":" in line:
        try:
            hit = int(line.split(":", 1)[0])
            if dynstr["off"] <= hit < dynstr["off"] + dynstr["size"]:
                return hit - dynstr["off"], None
        except ValueError:
            pass
    # busybox strings：在 .dynstr 里扫（名字长度 = len(sym)+1，能漏掉别处更长的同名串）
    n = max(len(q), 8)
    cmd = ("tail -c +%d %s 2>/dev/null | head -c %d | LC_ALL=C strings -t d -n %d "
           "| awk -v s='%s' '$2==s{print $1; exit}'"
           % (dynstr["off"] + 1, path, dynstr["size"], n, q))
    ok, o, _ = ssh_ok(cmd, timeout=180)
    s = (o or "").strip()
    if s.isdigit() and int(s) < dynstr["size"]:
        return int(s), None
    # 最后兜底：od 全段 hex → 找符号名 ASCII 的 hex
    hexpat = q.encode().hex()
    cmd = ("tail -c +%d %s 2>/dev/null | head -c %d | od -An -v -tx1 | tr -d ' \\n' "
           "| awk -v p=%s '{i=index($0,p); if(i>0){print int((i-1)/2); exit}}'"
           % (dynstr["off"] + 1, path, dynstr["size"], hexpat))
    ok, o, _ = ssh_ok(cmd, timeout=180)
    s = (o or "").strip()
    if s.isdigit() and int(s) < dynstr["size"]:
        return int(s), None
    return None, "在 %s 的 .dynstr 里找不到符号名 %s" % (path, sym)


def _sym_off(path, lay, sym):
    """符号名 → 文件偏移的入口地址 + 原始 6 字节。

    返回 (dict, err)。dict = {"off", "old", "size", "vaddr", "sym"}。
    """
    dynstr = lay["secs"].get(".dynstr")
    dynsym = lay["secs"].get(".dynsym")
    if not dynstr or not dynsym:
        return None, "%s 缺 .dynstr / .dynsym（被 strip 过？）" % path
    st_name, err = _sym_stname(path, dynstr, sym)
    if st_name is None:
        return None, err
    pat = struct.pack("<I", st_name).hex()
    cmd = ("dd if=%s bs=1 skip=%d count=%d 2>/dev/null | od -An -v -tx1 "
           "| tr -d ' \\n' | fold -w 48 "
           "| awk -v p=%s 'index($0,p)==1{print NR-1; exit}'"
           % (path, dynsym["off"], dynsym["size"], pat))
    ok, o, _ = ssh_ok(cmd, timeout=180)
    idx_s = (o or "").strip()
    if not idx_s.isdigit():
        return None, "%s 在 %s 的 .dynsym 里找不到对应的符号记录" % (sym, path)
    rec = _rd(path, dynsym["off"] + int(idx_s) * 24, 24)
    if not rec or len(rec) < 24:
        return None, "读 .dynsym 记录失败（%s）" % sym
    st_shndx = struct.unpack_from("<H", rec, 6)[0]
    st_value, st_size = struct.unpack_from("<QQ", rec, 8)
    if st_shndx == 0 or not st_value:
        return None, "%s 是未定义符号（不是本文件定义的）" % sym
    off = _v2f(lay, st_value)
    if off is None:
        return None, "%s 的地址 0x%X 不在任何 PT_LOAD 段内" % (sym, st_value)
    old = _rd(path, off, 6)
    if old is None or len(old) < 6:
        return None, "读 %s 入口字节失败" % sym
    return {"off": off, "old": old.hex(), "size": st_size, "vaddr": st_value,
            "sym": sym}, None


def _gui_locate(syms=None, path=None):
    """按动态符号名定位函数入口（文件偏移）。

    默认定位 GUI 里的 has / enabled / webs（WebcamSwitch::updateSwitch）；
    syms 是 [(key, mangled)]，path 可改成别的二进制（QtCarServer 等）。
    """
    path = path or GUI_LIB
    lay = _elf_layout(path)
    if lay is None:
        return {"ok": False, "msg": "读取 %s 的 ELF 头/节表失败（文件不在或格式不对）" % path}
    syms = syms or [("has", SYM_GUI_HAS), ("en", SYM_GUI_EN), ("webs", SYM_GUI_WS)]
    out = {}
    for key, sym in syms:
        r, err = _sym_off(path, lay, sym)
        if r is None:
            return {"ok": False, "msg": err}
        out[key] = r
    return dict(ok=True, **out)


def _gui_meta():
    """读 /var/car-menu/gui_guard.json（两处补丁的偏移 + 原/新字节）。"""
    ok, o, _ = ssh_ok("cat %s 2>/dev/null" % GUI_GUARD, timeout=30)
    s = (o or "").strip()
    if not ok or not s:
        return None
    try:
        m = json.loads(s)
    except Exception:
        return None
    if not isinstance(m, dict) or "has_off" not in m or "en_off" not in m:
        return None
    return m


def _gui_cn_jcc(off, fsize):
    """在函数体里找 `cmp …, 0x434e`（CN）紧跟的条件跳转 → 改无条件跳。

    r211 资料里的改法，只是不依赖 capstone：
    直接按字节模板匹配（81 /7 imm32 = cmp r/m32, imm32；3d imm32 = cmp eax, imm32）。
    """
    n = min((fsize or 0x100) + 32, 512)
    b = _rd(GUI_LIB, off, n)
    if not b:
        return None
    for i in range(len(b) - 8):
        if b[i] == 0x81 and (b[i + 1] & 0x38) == 0x38 and b[i + 2:i + 6] == b"\x4e\x43\x00\x00":
            j = i + 6
        elif b[i] == 0x3D and b[i + 1:i + 5] == b"\x4e\x43\x00\x00":
            j = i + 5
        else:
            continue
        if j + 1 < len(b) and 0x70 <= b[j] <= 0x7F:
            return {"off": off + j, "old": b[j:j + 2].hex(),
                    "new": "eb" + b[j + 1:j + 2].hex()}
        if j + 5 < len(b) and b[j] == 0x0F and 0x80 <= b[j + 1] <= 0x8F:
            # 6 字节 0F 8x rel32 → 90 E9 rel32（前补 NOP 保持长度 6B 且跳转目标 RIP_next=off+6 不变）
            return {"off": off + j, "old": b[j:j + 6].hex(),
                    "new": "90e9" + b[j + 2:j + 6].hex()}
    return None


def gui_guard_active():
    """副本上是否还留着 A 区 GUI 守卫的补丁字节（car_patch 回滚时据此保留副本/挂载）。

    兼容旧版只记了 has/en 两处的 gui_guard.json。
    """
    ents = _gui_entries(_gui_meta())
    if not ents:
        return False
    cur = _gui_bytes_any(ents)
    return all(cur[i] == ents[i][2] for i in range(len(ents)))


def _cg_patches_in_use():
    """B 区库补丁组是否还有 CG（libQtCarGUI）补丁字节在生效（决定能不能卸挂载）。"""
    try:
        from . import lib_groups as car_patch
    except Exception:
        return True
    ids = [g for g in car_patch.ALL_IDS if car_patch.KINDS[g] == "lib"]
    d, _err = car_patch._probe(ids)
    if d is None:
        return True
    for gid in ids:
        for i, p in enumerate(car_patch.BY_ID[gid]["patches"]):
            if p["var"] != "CG":
                continue
            cur = (d["bt"].get("%s_%d" % (gid, i)) or "").lower()
            if cur == p["new"].lower():
                return True
    return False


GUI_PATCHES = 3   # has 跳转 / enabled 入口 / WebcamSwitch premium 跳转


def _gui_three(meta):
    """从 gui_guard.json 记录取三处（off, old, new）；旧 2 处记录 / 缺字段返回 None。"""
    if not meta:
        return None
    try:
        offs = [int(meta["has_off"]), int(meta["en_off"]), int(meta["ws_off"])]
        news = [(meta.get("has_new") or "").lower(), (meta.get("en_new") or "").lower(),
                (meta.get("ws_new") or "").lower()]
        olds = [(meta.get("has_old") or "").lower(), (meta.get("en_old") or "").lower(),
                (meta.get("ws_old") or "").lower()]
    except Exception:
        return None
    for i in range(3):
        if not news[i] or not olds[i] or len(news[i]) != len(olds[i]):
            return None
    return offs, news, olds


def _gui_entries(meta):
    """从记录里取「存在的」补丁项 [(off, old, new)]（兼容旧版只记 has/en 两处的记录）。"""
    if not meta:
        return []
    out = []
    for k in ("has", "en", "ws"):
        try:
            off = int(meta[k + "_off"])
        except Exception:
            continue
        new = (meta.get(k + "_new") or "").lower()
        old = (meta.get(k + "_old") or "").lower()
        if new and old and len(new) == len(old):
            out.append((off, old, new))
    return out


def _gui_bytes_any(entries):
    """读若干 (off, new) 处字节 → 同长度 hex 列表。"""
    parts = []
    for i, (off, _old, new) in enumerate(entries):
        parts.append("echo G%d $(od -An -v -tx1 -j %d -N %d %s 2>/dev/null | tr -d ' \\n')"
                     % (i, off, len(new) // 2, GUI_COPY))
    ok, o, _ = ssh_ok("; ".join(parts), timeout=40)
    got = [None] * len(entries)
    if not ok:
        return got
    for line in (o or "").splitlines():
        p = line.split()
        if len(p) == 2 and p[0].startswith("G") and p[0][1:].isdigit():
            i = int(p[0][1:])
            if i < len(got):
                got[i] = p[1].lower()
    return got


def _gui_bytes3(offs, news):
    """一次 ssh 读三处字节 → [hex, hex, hex]；读不到返回 None 列表。"""
    parts = []
    for i in range(3):
        parts.append("echo G%d $(od -An -v -tx1 -j %d -N %d %s 2>/dev/null | tr -d ' \\n')"
                     % (i, offs[i], len(news[i]) // 2, GUI_COPY))
    ok, o, _ = ssh_ok("; ".join(parts), timeout=40)
    if not ok:
        return [None, None, None]
    got = [None, None, None]
    for line in (o or "").splitlines():
        p = line.split()
        if len(p) == 2 and p[0] in ("G0", "G1", "G2"):
            got[int(p[0][1])] = p[1].lower()
    return got


def _gui_ws_jcc(off, fsize):
    """WebcamSwitch::updateSwitch 里「没 premium 就禁用开关」的那条 je。

    r211 资料里的改法：抹成 nop（74 xx → 90 90）。
    不反汇编，按字节模板：
      首选  call …; test al,al; je xx  （call 的就是 hasPremiumConnectivity）
      兜底  test r,r; je（向后跳，跨度 ≥ 0x10）
    """
    n = min((fsize or 0x100) + 16, 256)
    b = _rd(GUI_LIB, off, n)
    if not b:
        return None
    # 首选：e8 rel32 84 c0 74 xx
    for i in range(5, len(b) - 4):
        if b[i] == 0x84 and b[i + 1] == 0xC0 and b[i + 2] == 0x74 and b[i - 5] == 0xE8:
            return {"off": off + i + 2, "old": b[i + 2:i + 4].hex(), "new": "9090"}
    # 兜底：test reg,reg + 向后 je
    for i in range(len(b) - 4):
        if b[i] in (0x84, 0x85) and b[i + 1] >= 0xC0 and b[i + 2] == 0x74:
            rel = b[i + 3] if b[i + 3] < 0x80 else b[i + 3] - 0x100
            if rel <= -0x10:
                return {"off": off + i + 2, "old": b[i + 2:i + 4].hex(), "new": "9090"}
    return None


def _apply_gui(do_restart=True):
    """GUI 守卫（3 处）：hasMobile 的 CN 跳转改无条件 + enabled 入口恒 true +
    WebcamSwitch 跳过 premium（实时画面开关不被禁用）。挂载并重启 qtcar。"""
    steps, checks = [], []
    meta = _gui_meta() or {}
    toffs = tnew = told = None

    # 0) 读共享副本（与 B 区库补丁组共用的 /var/car-menu/libGUI.patch）
    ok, o, e = ssh_ok(
        "mkdir -p /var/car-menu; if [ ! -f %s ]; then cp -f %s %s && chmod 644 %s; fi; echo ok"
        % (GUI_COPY, GUI_LIB, GUI_COPY, GUI_COPY), timeout=180)
    steps.append({"step": "准备 libQtCarGUI 副本", "ok": ok, "detail": (o or e).strip()[:200]})
    if not ok:
        return steps, checks, False

    # 先看上次记录（重复 apply 时 GUI_LIB 已是挂载后的副本，重定位会读成 eb 而误判）
    prev = _gui_three(meta)
    if prev:
        moff, mnew, mold = prev
        cur = _gui_bytes3(moff, mnew)
        if all(cur[i] in (mold[i], mnew[i]) for i in range(3)):
            toffs, tnew, told = moff, mnew, mold
            steps.append({"step": "定位 libQtCarGUI 三处入口（用上次记录）", "ok": True,
                          "detail": "has@0x%X / enabled@0x%X / webs@0x%X"
                                    % (toffs[0], toffs[1], toffs[2])})

    if toffs is None and meta.get("has_off") and meta.get("en_off") and meta.get("ws_off") is None:
        # 旧版只记了 2 处（has/en）：沿用旧记录，只补定位 WebcamSwitch
        loc = _gui_locate([("webs", SYM_GUI_WS)])
        steps.append({"step": "定位 WebcamSwitch 入口（按符号名）", "ok": bool(loc.get("ok")),
                      "detail": ("webs@0x%X" % loc["webs"]["off"]) if loc.get("ok")
                                else loc.get("msg", "")})
        if not loc.get("ok"):
            return steps, checks, False
        wj = _gui_ws_jcc(loc["webs"]["off"], loc["webs"]["size"])
        if wj is None:
            steps.append({"step": "定位 WebcamSwitch 的 premium 跳转", "ok": False,
                          "detail": "函数体里没找到 call+test+je 模板（固件重构？）"})
            return steps, checks, False
        toffs = [int(meta["has_off"]), int(meta["en_off"]), wj["off"]]
        tnew = [(meta.get("has_new") or "").lower(), (meta.get("en_new") or "").lower(), wj["new"]]
        told = [(meta.get("has_old") or "").lower(), (meta.get("en_old") or "").lower(), wj["old"]]
        steps.append({"step": "沿用上次记录的 has/en 两处", "ok": True,
                      "detail": "has@0x%X / enabled@0x%X" % (toffs[0], toffs[1])})

    if toffs is None:
        # 首次（或记录不符）：按动态符号名定位
        loc = _gui_locate()
        steps.append({"step": "定位 libQtCarGUI 三处入口（按符号名）",
                      "ok": bool(loc.get("ok")),
                      "detail": ("has@0x%X / enabled@0x%X / webs@0x%X"
                                 % (loc["has"]["off"], loc["en"]["off"], loc["webs"]["off"]))
                                if loc.get("ok") else loc.get("msg", "")})
        if not loc.get("ok"):
            return steps, checks, False
        # hasMobileDashcamViewer：函数体里 CN 比较后的 jcc → jmp（保留非 CN 分支）；
        # 找不到 CN 比较（固件重构）才退回入口恒 true。
        hj = _gui_cn_jcc(loc["has"]["off"], loc["has"]["size"])
        if hj is None:
            hj = {"off": loc["has"]["off"], "old": loc["has"]["old"], "new": GUI_ENTRY_NEW}
        ep = {"off": loc["en"]["off"], "old": loc["en"]["old"], "new": GUI_ENTRY_NEW}
        wj = _gui_ws_jcc(loc["webs"]["off"], loc["webs"]["size"])
        if wj is None:
            steps.append({"step": "定位 WebcamSwitch 的 premium 跳转", "ok": False,
                          "detail": "函数体里没找到 call+test+je 模板（固件重构？）"})
            return steps, checks, False
        toffs = [hj["off"], ep["off"], wj["off"]]
        tnew = [hj["new"], ep["new"], wj["new"]]
        told = [hj["old"], ep["old"], wj["old"]]

    # 1) 核对副本字节：只允许「原版」或「已打过」
    cur = _gui_bytes3(toffs, tnew)
    bad = []
    names = ("has 跳转", "enabled 入口", "webs 跳转")
    for i in range(3):
        if cur[i] != told[i] and cur[i] != tnew[i]:
            bad.append("%s @0x%X 实得 %s（期望 %s 或 %s）"
                       % (names[i], toffs[i], cur[i], told[i], tnew[i]))
    if not bad:
        n_new = sum(1 for i in range(3) if cur[i] == tnew[i])
        n_old = sum(1 for i in range(3) if cur[i] == told[i])
        det = "已打过" if n_new == 3 else ("原版" if n_old == 3 else "原版/已打过混合")
    else:
        det = "；".join(bad)
    steps.append({"step": "核对副本字节", "ok": not bad, "detail": det})
    if bad:
        return steps, checks, False

    # 3) 打补丁 + 回读
    cmds = [hexdd_at(GUI_COPY, toffs[i], tnew[i]) for i in range(3)]
    ok, o, e = ssh_ok(" && ".join(cmds), timeout=60)
    steps.append({"step": "写入 GUI 补丁（3 处）", "ok": ok, "detail": (o or e).strip()[-200:]})
    if not ok:
        return steps, checks, False
    got = _gui_bytes3(toffs, tnew)
    checks = [
        {"id": 4, "expect": tnew[0], "got": got[0] or "", "ok": got[0] == tnew[0]},
        {"id": 5, "expect": tnew[1], "got": got[1] or "", "ok": got[1] == tnew[1]},
        {"id": 6, "expect": tnew[2], "got": got[2] or "", "ok": got[2] == tnew[2]},
    ]
    okc = all(x["ok"] for x in checks)
    steps.append({"step": "回读校验 GUI 补丁字节", "ok": okc,
                  "detail": "has %s / enabled %s / webs %s"
                            % tuple("ok" if c["ok"] else "BAD" for c in checks)})
    if not okc:
        return steps, checks, False

    # 4) bind-mount（已挂着就不叠第二层，同 car_patch）
    ok, o, e = ssh_ok(
        "if awk -v t=%s '$2==t' /proc/mounts | grep -q .; then echo mounted; "
        "else mount --bind %s %s && mount -o remount,bind,exec,nosuid,nodev %s 2>/dev/null "
        "&& awk -v t=%s '$2==t{print \"mounted\"}' /proc/mounts; fi"
        % (GUI_LIB, GUI_COPY, GUI_LIB, GUI_LIB, GUI_LIB), timeout=60)
    steps.append({"step": "bind-mount libQtCarGUI", "ok": ok and "mounted" in (o or ""),
                  "detail": (o or e).strip()})
    if not (ok and "mounted" in (o or "")):
        return steps, checks, False

    # 5) 重启 qtcar（GUI），已映射旧库的进程要重启才生效
    if do_restart:
        ok, o, e = ssh_ok("sv restart %s 2>/dev/null || sv start %s 2>/dev/null; "
                          "sleep 8; sv status %s 2>/dev/null | head -1"
                          % (GUI_SVC, GUI_SVC, GUI_SVC), timeout=90)
        steps.append({"step": "重启 qtcar（GUI）", "ok": ok, "detail": (o or e).strip()})

    # 6) 记录偏移 + 原/新字节（回滚时用）
    m = json.dumps({"has_off": toffs[0], "has_old": told[0], "has_new": tnew[0],
                    "en_off": toffs[1], "en_old": told[1], "en_new": tnew[1],
                    "ws_off": toffs[2], "ws_old": told[2], "ws_new": tnew[2]},
                   separators=(",", ":"))
    ok, o, e = ssh_ok("printf '%%s' '%s' > %s; echo ok" % (m, GUI_GUARD), timeout=30)
    steps.append({"step": "记录 GUI 守卫偏移", "ok": ok, "detail": (o or e).strip()})
    return steps, checks, ok


def _umount_all(target, tries=8):
    """把 target 上的 bind-mount 逐层卸干净。

    真机上 umount 报 EBUSY 的根因：库/二进制还被进程映射着（服务没停）。
    所以调用方要先停服务，再进来逐层卸；每轮失败就 umount -l 兜底 + sleep 1 重试。
    返回 (ok, detail)。
    """
    cmd = ("i=0; while [ $i -lt %d ]; do "
           "n=$(awk -v t=%s '$2==t' /proc/mounts | wc -l | tr -d ' '); "
           "[ \"$n\" = 0 ] && break; "
           "umount %s 2>/dev/null || { umount -l %s 2>/dev/null; sleep 1; }; "
           "i=$((i+1)); done; "
           "n=$(awk -v t=%s '$2==t' /proc/mounts | wc -l | tr -d ' '); echo \"left=$n\""
           % (tries, target, target, target, target))
    ok, o, e = ssh_ok(cmd, timeout=120)
    left = ""
    for line in (o or "").splitlines():
        line = line.strip()
        if line.startswith("left="):
            left = line[5:].strip()
    return (left == "0"), ((o or e).strip()[-200:] or "left=?")


def _revert_gui(stop_svc=True):
    """还原 GUI 三处补丁字节；副本没人用了就停 qtcar → 卸挂载 → 删副本 → 起 qtcar。"""
    steps = []
    m = _gui_meta()
    ents = _gui_entries(m)
    if not ents:
        steps.append({"step": "还原 GUI 侧补丁", "ok": True, "detail": "无 GUI 守卫记录，跳过"})
        return steps
    cur = _gui_bytes_any(ents)
    cmds = []
    for i, (off, old, new) in enumerate(ents):
        if cur[i] == new and old:
            cmds.append(hexdd_at(GUI_COPY, off, old))
    if cmds:
        ok, o, e = ssh_ok(" && ".join(cmds), timeout=60)
        steps.append({"step": "还原 GUI 原字节（%d 处）" % len(cmds), "ok": ok,
                      "detail": (o or e).strip()[-200:]})
    else:
        steps.append({"step": "还原 GUI 原字节", "ok": True, "detail": "已无守卫字节"})

    if _cg_patches_in_use():
        steps.append({"step": "保留 libQtCarGUI 副本", "ok": True,
                      "detail": "B 区库补丁组还在用这份副本/挂载"})
    else:
        if stop_svc:
            ssh_ok("sv stop %s 2>/dev/null; sleep 2; echo stopped" % GUI_SVC, timeout=30)
        uok, udet = _umount_all(GUI_LIB)
        if uok:
            ok, o, e = ssh_ok("rm -f %s %s; echo cleaned" % (GUI_COPY, GUI_GUARD), timeout=60)
        else:
            ok, o, e = False, "", "卸载失败，保留副本以免产生已删 inode 挂载"
        steps.append({"step": "卸载并清理 libQtCarGUI 副本", "ok": uok and ok,
                      "detail": "%s；%s" % (udet, (o or e).strip()[:120])})

    ok, o, e = ssh_ok("sv restart %s 2>/dev/null || sv start %s 2>/dev/null; sleep 6; "
                      "sv status %s 2>/dev/null | head -1"
                      % (GUI_SVC, GUI_SVC, GUI_SVC), timeout=90)
    steps.append({"step": "重启 qtcar（GUI）", "ok": ok, "detail": (o or e).strip()})
    return steps


# ---------------------------------------------------------------- 实时画面（Live Camera）

# 实时画面还差两步（车机侧）
#   1) hermes-livestream 的 run 里有 `if is-factory-gated ... fi` 门控 —— eom fuse 未烧的
#      车会被挡下（服务直接 exit），云端推流指令没人接。去掉这一段 → bind-mount 覆盖 run → sv up。
#   2) DataValue GUI_mobileCameraAccessEnabled 得是 true（WebcamSwitch 那个开关）。
# 加上 QtCarServer 的 hasWebcamFeature 恒 true（上报 webcam_supported / webcam_available）。
_AWK_STRIP_FACTORY = (
    r"'BEGIN{st=0} "
    r"/^if \/usr\/bin\/is-factory-gated/ {st=1; next} "
    r"st==1 && /^fi$/ {st=2; next} "
    r"st==1 {next} "
    r"st==2 && /^[[:space:]]*$/ {st=0; next} "
    r"st==2 {st=0} "
    r"{print}'"
)


def _apply_live(do_restart=True):
    """实时画面：hermes-livestream 去 factory 门控 + bind-mount + sv up + 打开摄像头 DataValue。"""
    steps = []

    # 1) 备份原 run（只在第一次），生成去掉 factory 门控的副本
    cmd = ("if [ ! -f %s ]; then cp -f %s %s; fi; "
           "awk %s %s > %s 2>/dev/null && chmod 755 %s; "
           "n=$(awk '$2==\"%s\"' /proc/mounts | wc -l); "
           "echo \"orig=$([ -f %s ] && echo yes || echo no) left=$n\""
           % (HL_ORIG, HERMES_RUN, HL_ORIG, _AWK_STRIP_FACTORY, HL_ORIG,
              HL_PATCHED, HL_PATCHED, HERMES_RUN, HL_ORIG))
    ok, o, e = ssh_ok(cmd, timeout=60)
    steps.append({"step": "生成 hermes-livestream run 补丁副本", "ok": ok and "orig=yes" in (o or ""),
                  "detail": (o or e).strip()[-200:]})
    if not (ok and "orig=yes" in (o or "")):
        return steps, False

    # 2) 确认副本确实没有门控了（去掉后不应再有 is-factory-gated 行）
    ok, o, e = ssh_ok("LC_ALL=C grep -c 'is-factory-gated' %s 2>/dev/null; "
                      "grep -c 'RunSandbox' %s 2>/dev/null" % (HL_PATCHED, HL_PATCHED), timeout=30)
    nums = [x for x in (o or "").split() if x.isdigit()]
    gate_left = int(nums[0]) if len(nums) > 0 else -1
    has_run = int(nums[1]) if len(nums) > 1 else 0
    okp = gate_left == 0 and has_run >= 1
    steps.append({"step": "核对 hermes-livestream 副本", "ok": okp,
                  "detail": "门控残留 %s 行 / RunSandbox %s 行" % (gate_left, has_run)})
    if not okp:
        return steps, False

    # 3) bind-mount（已挂着就不叠层；显式 remount,bind,exec 防 /tmp 为 noexec）
    ok, o, e = ssh_ok(
        "if awk -v t=%s '$2==t' /proc/mounts | grep -q .; then echo mounted; "
        "else mount --bind %s %s && (mount -o remount,bind,exec,nosuid,nodev %s 2>/dev/null || true) && "
        "awk -v t=%s '$2==t{print \"mounted\"}' /proc/mounts; fi"
        % (HERMES_RUN, HL_PATCHED, HERMES_RUN, HERMES_RUN, HERMES_RUN), timeout=60)
    steps.append({"step": "bind-mount hermes-livestream run", "ok": ok and "mounted" in (o or ""),
                  "detail": (o or e).strip()})
    if not (ok and "mounted" in (o or "")):
        return steps, False

    # 4) 拉起服务
    if do_restart:
        ok, o, e = ssh_ok("sv up %s 2>/dev/null; sv restart %s 2>/dev/null; sleep 3; "
                          "sv status %s 2>/dev/null | head -1"
                          % (HERMES_SVC, HERMES_SVC, HERMES_SVC), timeout=60)
        steps.append({"step": "启动 hermes-livestream", "ok": ok, "detail": (o or e).strip()})

    # 5) 打开摄像头的 DataValue（Debug 服务可能刚起，带重试）；写前先记原值
    ok_s, o_s, e_s = ssh_ok(_snap_sdv_cmd([CAM_DV]), timeout=30)
    steps.append({"step": "记录 %s 原值（用于回滚）" % CAM_DV, "ok": ok_s, "detail": (o_s or e_s).strip()[-80:]})
    cmd = ("i=0; ok=0; while [ $i -lt 10 ]; do "
           "sdv %s true >/dev/null 2>&1; sleep 1; "
           "v=$(lv %s 2>/dev/null); case \"$v\" in *true*) ok=1; break;; esac; "
           "i=$((i+1)); done; echo \"cam=$ok\"" % (CAM_DV, CAM_DV))
    ok, o, e = ssh_ok(cmd, timeout=60)
    steps.append({"step": "打开 %s" % CAM_DV, "ok": "cam=1" in (o or ""),
                  "detail": (o or e).strip()[-120:]})
    return steps, "cam=1" in (o or "")


def _revert_live():
    """回滚实时画面：停 hermes-livestream → 卸 run 的挂载 → 删临时副本 → 关摄像头开关。"""
    steps = []
    ok, o, e = ssh_ok("sv down %s 2>/dev/null; sleep 1; echo done" % HERMES_SVC, timeout=30)
    steps.append({"step": "停止 hermes-livestream", "ok": ok, "detail": (o or e).strip()})
    if _is_mounted(HERMES_RUN):
        uok, udet = _umount_all(HERMES_RUN)
        steps.append({"step": "卸载 hermes-livestream run", "ok": uok, "detail": udet})
    ok, o, e = ssh_ok("rm -f %s %s; echo cleaned" % (HL_PATCHED, HL_ORIG), timeout=30)
    steps.append({"step": "清理 hermes-livestream 副本", "ok": ok, "detail": (o or e).strip()})
    ok, o, e = ssh_ok(_restore_sdv_cmd([CAM_DV]), timeout=30)
    steps.append({"step": "还原 %s 原值" % CAM_DV, "ok": ok, "detail": (o or e).strip()[-80:]})
    return steps


def _is_mounted(target):
    ok, o, _ = ssh_ok("awk -v t=%s '$2==t{print 1}' /proc/mounts 2>/dev/null" % target, timeout=30)
    return bool((o or "").strip())


# ---------------------------------------------------------------- 状态

def _status():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"}

    cmd = (
        "echo '__BEGIN__';"
        "echo \"xpin=$(cat %s 2>/dev/null || echo NA)\";"
        "echo \"bin=$(ls -l %s 2>/dev/null | awk '{print $5}')\";"
        "echo \"patched=$(ls -l %s 2>/dev/null | awk '{print $5}')\";"
        "echo \"mounted=$(awk '$2==\"%s\"{print \"yes\"}' /proc/mounts)\";"
        "echo \"flag=$([ -e %s ] && echo yes || echo no)\";"
        "echo \"svc=$(sv status %s 2>/dev/null | head -1)\";"
        "echo \"sv=$(sv list 2>/dev/null | grep -c . )\";"
        "echo \"hlmount=$(awk '$2==\"%s\"{print \"yes\"}' /proc/mounts)\";"
        "echo \"hlrun=$(sv status %s 2>/dev/null | head -1)\";"
        "echo \"camdv=$(lv %s 2>/dev/null || echo NA)\";"
        "sdv 2>/dev/null | grep -E 'CamViewerServiceEnabled' || true;"
        "echo '__END__'"
    ) % (XPIN, BINPATH, PATCHED, BINPATH, FLAG, SVC, HERMES_RUN, HERMES_SVC, CAM_DV)

    ok, o, e = ssh_ok(cmd, timeout=40)
    if not ok or "__BEGIN__" not in o:
        return {"ok": False, "msg": "读取车机状态失败：%s" % (e or "无输出")}

    body = o.split("__BEGIN__", 1)[1].split("__END__", 1)[0]
    d = {}
    flags = {}
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip()
    flags["xpin_off"] = d.get("xpin") == "0"
    flags["bind_mounted"] = bool(d.get("mounted"))
    flags["flag_file"] = d.get("flag") == "yes"
    flags["patched_bin"] = bool(d.get("patched"))

    # GUI 守卫状态：副本两处补丁字节在，且已挂到原库上
    m = _gui_meta()
    gui_ok = gui_guard_active()
    okg, og, _ = ssh_ok("awk -v t=%s '$2==t{print 1}' /proc/mounts 2>/dev/null" % GUI_LIB,
                        timeout=30)
    flags["gui_mounted"] = bool((og or "").strip())
    flags["gui_guarded"] = gui_ok and flags["gui_mounted"]
    d["gui"] = "yes" if gui_ok else "no"
    d["guimount"] = "yes" if flags["gui_mounted"] else "no"

    # 实时画面：hermes-livestream 门控副本已挂上 + 摄像头 DataValue 为 true
    flags["live_gated_off"] = bool(d.get("hlmount"))
    cam = (d.get("camdv") or "").strip().strip('"').strip("'").lower()
    flags["live_cam_dv"] = cam == "true"
    flags["live_ready"] = flags["live_gated_off"] and flags["live_cam_dv"]

    missing = []
    if d.get("bin") in (None, "", "0"):
        missing.append("找不到 %s（这台车机可能不是 Ryzen MCU3）" % BINPATH)

    return {"ok": True, "raw": d, "flags": flags, "missing": missing,
            "firmware_note": "偏移与固件版本强相关；升级后需用「定位偏移」重新核对"}


# ---------------------------------------------------------------- 启用

def _apply(patches=None, do_restart=True):
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"}
    patches = list(patches or DEFAULT_PATCHES)

    steps = []

    # 1) 关 xpin：bind-mount 覆盖可执行文件会被 xpin 拒（buried_kind="verity"）
    ok, o, e = ssh_ok("echo 0 > %s && cat %s" % (XPIN, XPIN), timeout=20)
    steps.append({"step": "关闭 xpin", "ok": ok, "detail": (o or e).strip()})
    if not ok:
        return {"ok": False, "msg": "关闭 xpin 失败：%s" % e, "steps": steps}

    # 2) 停服务再复制，避免 "Text file busy"
    ok, o, e = ssh_ok("sv stop %s 2>/dev/null; echo stopped" % SVC, timeout=30)
    steps.append({"step": "停止 QtCarServer", "ok": ok, "detail": (o or e).strip()})

    def _restart_on_fail():
        if do_restart:
            ssh_ok("sv start %s 2>/dev/null || sv restart %s 2>/dev/null" % (SVC, SVC), timeout=30)

    # 2b) 之前挂过的层先卸干净（否则后续定位与 cp 读到的都是旧补丁副本，而且还会叠层）
    if _is_mounted(BINPATH):
        uok, udet = _umount_all(BINPATH)
        steps.append({"step": "卸掉 QtCarServer 旧挂载层", "ok": uok, "detail": udet})
        if not uok:
            _restart_on_fail()
            return {"ok": False, "msg": "卸载 QtCarServer 旧挂载层失败：%s" % udet, "steps": steps}

    # 2c) 实时画面能力：在卸掉旧挂载（露出原版 BINPATH）后再动态定位 hasWebcamFeature
    loc = _gui_locate([("webcam", SYM_BIN_WEBCAM)], path=BINPATH)
    if loc.get("ok"):
        w = loc["webcam"]
        got_ok, got_o, _ = ssh_ok(
            "od -An -v -tx1 -j %d -N %d %s 2>/dev/null | tr -d ' \\n'"
            % (w["off"], len(w["old"]) // 2, BINPATH), timeout=30)
        got = (got_o or "").strip().lower()
        if got == GUI_ENTRY_NEW:
            steps.append({"step": "定位 hasWebcamFeature 入口", "ok": True,
                          "detail": "@0x%X 已是恒 true（跳过）" % w["off"]})
        elif got == w["old"]:
            web = {"id": 7, "what": "hasWebcamFeature 入口（实时画面能力上报）",
                   "offset": w["off"], "old": w["old"], "new": GUI_ENTRY_NEW}
            patches.append(web)
            steps.append({"step": "定位 hasWebcamFeature 入口", "ok": True,
                          "detail": "@0x%X（%s → %s）" % (w["off"], w["old"], GUI_ENTRY_NEW)})
        else:
            steps.append({"step": "定位 hasWebcamFeature 入口", "ok": False,
                          "detail": "字节不符：实得 %s（期望 %s）—— 跳过 webcam 能力补丁"
                                    % (got, w["old"])})
    else:
        steps.append({"step": "定位 hasWebcamFeature 入口", "ok": True,
                      "detail": "找不到符号，跳过 webcam 能力补丁：%s" % loc.get("msg", "")})

    # 3) 写前逐处核对原字节，再复制 + patch（防止固件不符时盲写）
    bad_pre = []
    for p in patches:
        if p.get("old"):
            ok_pre, o_pre, _ = ssh_ok(
                "od -An -v -tx1 -j %d -N %d %s 2>/dev/null | tr -d ' \\n'"
                % (p["offset"], len(p["old"]) // 2, BINPATH), timeout=20)
            got_pre = (o_pre or "").strip().lower()
            if not ok_pre or (got_pre != p["old"].lower() and got_pre != p["new"].lower()):
                bad_pre.append("#%s@0x%X(期望%s得%s)" % (p.get("id"), p["offset"], p["old"], got_pre or "空"))
    if bad_pre:
        steps.append({"step": "写前字节核对", "ok": False, "detail": "; ".join(bad_pre[:6])})
        _restart_on_fail()
        return {"ok": False, "msg": "原版字节与预期不符（固件版本不同？），已中止：" + "; ".join(bad_pre[:4]), "steps": steps}

    cmds = ["cp %s %s" % (BINPATH, PATCHED), "chmod 755 %s" % PATCHED]
    for p in patches:
        cmds.append(hexdd(p["offset"], p["new"]))
    ok, o, e = ssh_ok(" && ".join(cmds), timeout=60)
    steps.append({"step": "复制并打补丁（%d 处）" % len(patches), "ok": ok,
                  "detail": (o or e).strip()[-400:]})
    if not ok:
        _restart_on_fail()
        return {"ok": False, "msg": "打补丁失败：%s" % e, "steps": steps}

    # 4) 回读校验：确认每处字节都真的变了；不通过直接中止（不挂载）
    checks = []
    for p in patches:
        c = "dd if=%s bs=1 skip=%d count=%d 2>/dev/null | od -An -tx1 | tr -d ' \\n'" % (
            PATCHED, p["offset"], len(p["new"]) // 2)
        ok2, o2, _ = ssh_ok(c, timeout=20)
        got = (o2 or "").strip().lower()
        checks.append({"id": p["id"], "expect": p["new"].lower(), "got": got,
                       "ok": got == p["new"].lower()})
    all_checked = all(x["ok"] for x in checks)
    steps.append({"step": "回读校验补丁字节", "ok": all_checked,
                  "detail": "; ".join("#%d %s" % (x["id"], "ok" if x["ok"] else
                                                  "期望%s得%s" % (x["expect"], x["got"]))
                                      for x in checks)})
    if not all_checked:
        _restart_on_fail()
        return {"ok": False, "msg": "回读校验失败，未挂载补丁副本（已重启原服务）",
                "steps": steps, "checks": checks}

    # 5) bind-mount（显式 remount,bind,exec 防 /tmp 为 noexec）
    ok, o, e = ssh_ok(
        "mount --bind %s %s && (mount -o remount,bind,exec,nosuid,nodev %s 2>/dev/null || true) && "
        "awk '$2==\"%s\"{print \"mounted\"}' /proc/mounts"
        % (PATCHED, BINPATH, BINPATH, BINPATH), timeout=40)
    steps.append({"step": "bind-mount 覆盖", "ok": ok and "mounted" in o,
                  "detail": (o or e).strip()})
    if not (ok and "mounted" in o):
        _restart_on_fail()
        return {"ok": False, "msg": "bind-mount 失败（xpin 未关闭或文件系统只读）：%s" % e,
                "steps": steps}

    # 6) 起服务
    if do_restart:
        ok, o, e = ssh_ok("sv start %s 2>/dev/null || sv restart %s 2>/dev/null; "
                          "sleep 8; sv status %s 2>/dev/null | head -1"
                          % (SVC, SVC, SVC), timeout=60)
        steps.append({"step": "重启 QtCarServer", "ok": ok, "detail": (o or e).strip()})

    # 6b) GUI 守卫：GUI 里第三份 mobileDashcamViewerEnabled 也打恒 true，
    #     否则 remoteFeaturesChanged 会把标志文件 clearSentinel 删掉（标志文件变灰）
    gsteps, gchecks, gok = apply_gui(do_restart=do_restart)
    steps.extend(gsteps)
    checks.extend(gchecks)
    if not gok:
        return {"ok": False,
                "msg": "GUI 守卫失败（QtCarServer 部分已打上）：%s"
                       % ", ".join(s["step"] for s in gsteps if not s["ok"]),
                "steps": steps, "checks": checks}

    # 7) 标志文件必须在服务起来之后建，否则被重启清掉
    ok, o, e = ssh_ok(
        "mkdir -p /tmp/dashcam && printf '\\n' > %s && chown tesla:tesla %s "
        "&& chmod 770 %s && echo created" % (FLAG, FLAG, FLAG), timeout=30)
    steps.append({"step": "创建远程录像标志文件", "ok": ok and "created" in o,
                  "detail": (o or e).strip()})

    # 8) 持久开关（写前先记录原值，回滚/清理时精确还原）
    ok, o, e = ssh_ok(_snap_sdv_cmd(SDV_SENTRY_KEYS) + "; sdv FEATURE_CamViewerServiceEnabled true; "
                      "sdv GUI_CamViewerServiceEnabled true; echo sdv_ok", timeout=40)
    steps.append({"step": "持久开关（sdv，已记录原值）", "ok": ok, "detail": (o or e).strip()[-300:]})

    # 9) 实时画面（Live Camera）：hermes-livestream 去 factory 门控 + GUI_mobileCameraAccessEnabled
    lsteps, lok = apply_live(do_restart=do_restart)
    steps.extend(lsteps)
    if not lok:
        return {"ok": False,
                "msg": "实时画面部分失败（哨兵回放已打上）：%s"
                       % ", ".join(s["step"] for s in lsteps if not s["ok"]),
                "steps": steps, "checks": checks}

    bad = [s for s in steps if not s["ok"]]
    return {"ok": not bad,
            "msg": "已启用。请在手机上完全退出 Tesla App 再重开 → 安全页 → 行车记录仪查看器；"
                   "实时画面需开哨兵模式 + 手机端 LSPosed 模块"
                   if not bad else "有步骤失败：%s" % ", ".join(s["step"] for s in bad),
            "steps": steps, "checks": checks}


# ---------------------------------------------------------------- 回滚

def _revert():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"}
    steps = []
    # 先还原 GUI 侧（要在删标志文件之前；不然 qtcar 重启后可能又把它删了）
    steps.extend(revert_gui())
    steps.extend(revert_live())

    # 卸载 QtCarServer 的 bind-mount：先停服务（进程映射着 → EBUSY），再逐层卸 + -l 兜底
    ok, o, e = ssh_ok("sv stop %s 2>/dev/null; sleep 2; echo stopped" % SVC, timeout=30)
    steps.append({"step": "停止 QtCarServer", "ok": ok, "detail": (o or e).strip()})
    uok, udet = _umount_all(BINPATH)
    steps.append({"step": "卸载 QtCarServer bind-mount", "ok": uok, "detail": udet})

    cmds = [
        ("删除补丁文件", "rm -f %s; echo removed" % PATCHED),
        ("删除标志文件", "rm -f %s; echo removed" % FLAG),
        ("恢复 xpin", "echo 1 > %s; cat %s" % (XPIN, XPIN)),
        ("重启用原版", "sv start %s 2>/dev/null || sv restart %s 2>/dev/null; sleep 6; "
                   "sv status %s 2>/dev/null | head -1" % (SVC, SVC, SVC)),
        ("还原配置开关（原值）", _restore_sdv_cmd(SDV_SENTRY_KEYS)),
    ]
    for name, c in cmds:
        ok, o, e = ssh_ok(c, timeout=60)
        steps.append({"step": name, "ok": ok, "detail": (o or e).strip()[-300:]})
    bad = [s for s in steps if not s["ok"]]
    return {"ok": not bad,
            "msg": "已回滚，车机恢复原版 QtCarServer / libQtCarGUI" if not bad
                   else "回滚有未完成步骤：%s" % ", ".join(s["step"] for s in bad),
            "steps": steps}


def emit(o):
    """CLI 输出：一行 JSON（ensure_ascii=False，便于中文提示直接阅读）。"""
    print(json.dumps(o, ensure_ascii=False))


# ---------------------------------------------------------------- 只读门禁（启用前强制）

def preflight(transport=None):
    """只读探针：核对 QtCarServer 存在且默认补丁表的每一处字节都是「原版」或「已打过」。

    任何一处既不是原版字节也不是补丁字节 → ok=False，调用方（API）必须阻断启用，
    提示先运行定位器。不做任何写入。
    """
    with tr.using(transport):
        steps = []
        if not tunnel_up():
            return {"ok": False, "msg": tr.OFFLINE_MSG, "steps": steps, "mismatches": []}
        ok, out, err = ssh_ok("stat -c %%s %s 2>/dev/null || echo 0" % BINPATH, timeout=30)
        try:
            size = int((out or "0").strip().splitlines()[0])
        except ValueError:
            size = 0
        steps.append({"step": "QtCarServer 存在", "ok": size > 0, "detail": "%s %d 字节" % (BINPATH, size)})
        if size <= 0:
            return {"ok": False, "msg": "找不到 %s（这台车机可能不是 Ryzen MCU3，或系统版本不支持）" % BINPATH,
                    "steps": steps, "mismatches": []}
        lines = ["echo __P__"]
        for i, p in enumerate(DEFAULT_PATCHES):
            n = len(p["old"]) // 2
            lines.append("echo B%d $(od -An -v -tx1 -j %d -N %d %s 2>/dev/null | tr -d ' \\n')"
                         % (i, p["offset"], n, BINPATH))
        lines.append("echo __E__")
        ok, out, err = ssh_ok("; ".join(lines), timeout=60)
        if not ok or "__P__" not in (out or ""):
            return {"ok": False, "msg": "读取原始字节失败：%s" % (err or "无输出"), "steps": steps, "mismatches": []}
        body = out.split("__P__", 1)[1].split("__E__", 1)[0]
        got = {}
        for line in body.splitlines():
            p = line.split()
            if len(p) == 2 and p[0].startswith("B") and p[0][1:].isdigit():
                got[int(p[0][1:])] = p[1].lower()
        mismatches = []
        for i, p in enumerate(DEFAULT_PATCHES):
            cur = got.get(i, "")
            # 内置表里 #1/#2 是 1 字节 jcc（old "75" → new "eb"），#3 是 6 字节入口
            if cur not in (p["old"].lower(), p["new"].lower()):
                mismatches.append({"id": p["id"], "offset": p["offset"], "expect": p["old"],
                                   "or_new": p["new"], "got": cur or "?"})
        steps.append({"step": "核对 QtCarServer 三处原字节", "ok": not mismatches,
                      "detail": "全部匹配" if not mismatches else "；".join(
                          "@0x%X 实得 %s（期望 %s 或 %s）" % (m["offset"], m["got"], m["expect"], m["or_new"])
                          for m in mismatches[:3])})
        if mismatches:
            return {"ok": False, "steps": steps, "mismatches": mismatches,
                    "msg": "QtCarServer 原字节与内置偏移表不符（固件不是 2026.26.200.11？）—— 请先在「车机补丁 → 定位偏移」运行定位器并核对，已阻断启用"}
        return {"ok": True, "steps": steps, "mismatches": [], "size": size,
                "firmware_note": "内置偏移仅适用 2026.26.200.11；换固件先运行定位器"}


# ---------------------------------------------------------------- 对外 API（统一传输上下文）

def status(transport=None):
    with tr.using(transport):
        return _status()


def apply(patches=None, do_restart=True, transport=None):
    with tr.using(transport):
        return _apply(patches, do_restart)


def revert(transport=None):
    with tr.using(transport):
        return _revert()


def apply_gui(do_restart=True, transport=None):
    with tr.using(transport):
        return _apply_gui(do_restart)


def revert_gui(stop_svc=True, transport=None):
    with tr.using(transport):
        return _revert_gui(stop_svc)


def apply_live(do_restart=True, transport=None):
    with tr.using(transport):
        return _apply_live(do_restart)


def revert_live(transport=None):
    with tr.using(transport):
        return _revert_live()


def pull_bin(transport=None):
    with tr.using(transport):
        return _pull_bin()


# ---------------------------------------------------------------- 定位

def locate(binpath):
    """本地定位 QtCarServer 偏移（纯本地、不访问车机）。

    委托给同包的 patches.qtcar_locator（原来的独立脚本已并入包内）；缺 capstone /
    pyelftools 时定位器回落到内置表并用文件实际字节核对，不符即返回 ok=False。
    """
    from . import qtcar_locator
    return qtcar_locator.locate(binpath)


def _pull_bin():
    """从车机拉 QtCarServer 到本机临时目录（走当前传输的 scp）。"""
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"}
    dst = os.path.join(tempfile.gettempdir(), "QtCarServer")
    res = tr.current().copy_from(BINPATH, dst, timeout=180)
    if not res.get("ok"):
        return {"ok": False, "msg": res.get("msg") or "拉取失败"}
    return {"ok": True, "path": dst, "size": res.get("size", 0)}


def main(argv=None):
    ap = argparse.ArgumentParser(description="A 区：哨兵回放 / GUI 守卫 / 实时画面")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", action="store_true")
    ap.add_argument("--live", action="store_true", help="只做实时画面（hermes-livestream + 摄像头 DV）")
    ap.add_argument("--live-revert", action="store_true", help="回滚实时画面")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--locate", action="store_true", help="拉取车机二进制并定位偏移")
    ap.add_argument("--bin", help="已在本地的 QtCarServer 路径")
    ap.add_argument("--patches", help="JSON 数组，自定义补丁表（仅本地调试用；API 不使用）")
    ap.add_argument("--preflight", action="store_true", help="只读门禁：核对原字节")
    tr.add_cli_args(ap)
    a = ap.parse_args(argv)
    via = tr.from_args(a)

    if a.preflight:
        emit(preflight(transport=via))
    elif a.status:
        emit(status(transport=via))
    elif a.live:
        st, ok = apply_live(do_restart=not a.no_restart, transport=via)
        emit({"ok": ok, "steps": st,
              "msg": "实时画面已启用（需开哨兵模式；手机端要 LSPosed 模块 + patched.bundle）" if ok
                     else "实时画面有步骤失败：%s" % ", ".join(s["step"] for s in st if not s["ok"])})
    elif a.live_revert:
        emit({"ok": True, "steps": revert_live(transport=via), "msg": "已回滚实时画面"})
    elif a.revert:
        emit(revert(transport=via))
    elif a.locate:
        if a.bin:
            r = locate(a.bin)
            r["local_bin"] = a.bin
            emit(r)
        else:
            pr = pull_bin(transport=via)
            if not pr.get("ok"):
                emit(pr)
                return
            r = locate(pr["path"])
            r["local_bin"] = pr["path"]
            emit(r)
    elif a.apply:
        patches = json.loads(a.patches) if a.patches else DEFAULT_PATCHES
        emit(apply(patches, do_restart=not a.no_restart, transport=via))
    else:
        emit({"ok": False, "msg": "需要 --preflight / --status / --apply / --revert / --live / --locate 之一"})


if __name__ == "__main__":
    main()
