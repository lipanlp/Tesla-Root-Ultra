"""B 区：七组车机库补丁（patches.lib_groups）。

数据来源：多份公开的车机研究（bin 偏移表），偏移逐条整理为「绝对目标字节」。
六组二进制补丁（vent / theater / drivemodes / otahide / summon / fsd）共用
/var/car-menu 下的同一份副本 + bind-mount 覆盖 /usr 原件：每组只改自己的那几处字节，
启用 / 回退互不影响，也不动 /usr 原件。noelon 是纯 shell 分支：17 个后台服务换成 sleep 桩，
并把 odin 的三个网络脚本参数名改写（远程执行面封堵）。

六组补丁只适用固件 2026.26.200.11；每处带 old（原版字节），启用前在副本/原件上核对，
不符即中止。任何写操作前都必须先经本模块 preflight() 只读核对原字节。

子命令：
  python3 -m patches.lib_groups --list
  python3 -m patches.lib_groups --status [--id ID]
  python3 -m patches.lib_groups --preflight [--id ID]
  python3 -m patches.lib_groups --apply  --id ID
  python3 -m patches.lib_groups --revert --id ID
  --transport tailscale --host tesla-mcu 可切到 Tailscale 通道。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import transport as tr


def emit(o):
    print(json.dumps(o, ensure_ascii=False))


def _sentry():
    """延迟导入 mcu_sentry（复用其 _umount_all / gui_guard_active，避免模块级循环导入）。"""
    from . import mcu_sentry
    return mcu_sentry


OFFLINE_MSG = "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"


def tunnel_up():
    return tr.current().check(timeout=10)


def ssh_ok(cmd, timeout=90):
    return tr.current().run_ok(cmd, timeout=timeout)


FILES = {
    "CG": {"path": "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0",
           "copy": "/var/car-menu/libGUI.patch", "svc": "qtcar"},
    "CV": {"path": "/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0",
           "copy": "/var/car-menu/libVAPI.patch", "svc": "qtcar-vehicle"},
    "CU": {"path": "/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0",
           "copy": "/var/car-menu/libUtils.patch", "svc": "qtcar-vehicle"},
}

XPIN = "/sys/kernel/security/xpin/enforce"

GROUPS = [
    {
        "id": 'vent',
        "title": '副驾出风关闭 / 车辆欢迎动画',
        "desc": '把 VehicleUtils::supportsVentShutoff() / supportsVehicleIntro() 改成恒 true，中国区也能关副驾出风、上车播欢迎动画。',
        "patches": [
            {"sub": 'supportsVentShutoff 恒 true（副驾出风关闭）', "var": 'CG', "off": 63942000, "old": 'e9ab8360fe', "new": 'b001c39090'},
            {"sub": 'supportsVehicleIntro 恒 true（欢迎动画）', "var": 'CG', "off": 63839056, "old": '55534883', "new": 'b001c390'},
        ],
    },
    {
        "id": 'theater',
        "title": '剧场 / 全档位视频 / 剧场全屏 / 个性喇叭',
        "desc": '放开剧场可点与全档位视频播放、挡内剧场全屏按钮、Boombox 个性喇叭的挡位/通话限制。',
        "patches": [
            {"sub": '剧场可点 + 全档播放', "var": 'CG', "off": 47288112, "old": '415455534883ec2064488b2c2528', "new": 'b001c39090909090909090909090'},
            {"sub": '剧场可点 + 全档播放', "var": 'CG', "off": 53530928, "old": '4156534883ec', "new": 'b801000000c3'},
            {"sub": '剧场挡内全屏（左上角全屏/还原按钮）', "var": 'CG', "off": 63853440, "old": '4156534883ec', "new": 'b001c3909090'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48202226, "old": 'e879e655ff', "new": 'b801000000'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48202363, "old": 'e8f0e555ff', "new": 'b801000000'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48202385, "old": 'e8dae555ff', "new": 'b801000000'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48202661, "old": 'e8c6e455ff', "new": 'b801000000'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48203656, "old": 'e8e3e055ff', "new": 'b801000000'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48057770, "old": 'e8a11a58ff', "new": '31c0909090'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48058333, "old": 'e86e1858ff', "new": '31c0909090'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48058341, "old": '7504', "new": 'eb59'},
            {"sub": '个性喇叭 Boombox（9 处：5 立即数 / 2 恒 0 / 1 跳转 / 1 换调用）', "var": 'CG', "off": 48203909, "old": 'e8e6f155ff', "new": 'e8c6f155ff'},
        ],
    },
    {
        "id": 'drivemodes',
        "title": '加速模式 / 牵引力控制 / TLSSC / 自动换挡 / AP 限速 / USS 十区',
        "desc": '加速模式多一档、牵引力控制滑块恒显示、TLSSC 红绿灯（GUI+VAPI）、自动换挡、AP 速度限制、USS 十区显示。',
        "patches": [
            {"sub": '加速模式多档位（4 处）', "var": 'CG', "off": 66735133, "old": '0f85bd000000', "new": '909090909090'},
            {"sub": '加速模式多档位（4 处）', "var": 'CG', "off": 66735205, "old": 'e866303bfe', "new": 'e9e9020000'},
            {"sub": '加速模式多档位（4 处）', "var": 'CG', "off": 66641082, "old": 'be03000000', "new": 'be02000000'},
            {"sub": '加速模式多档位（4 处）', "var": 'CG', "off": 66641136, "old": '400fb6f68d4602c3', "new": 'b8020000009090c3'},
            {"sub": '牵引力控制滑块恒显示（2 处）', "var": 'CG', "off": 68907263, "old": 'e89c1b1afe', "new": 'b801000000'},
            {"sub": '牵引力控制滑块恒显示（2 处）', "var": 'CG', "off": 68910466, "old": 'e8190f1afe', "new": 'b801000000'},
            {"sub": 'TLSSC · GUI 侧（5 处，含国家位图加 CN）', "var": 'CG', "off": 63998624, "old": '55534883ec28', "new": 'b001c3909090'},
            {"sub": 'TLSSC · GUI 侧（5 处，含国家位图加 CN）', "var": 'CG', "off": 63998800, "old": '415455534883ec20', "new": 'b001c39090909090'},
            {"sub": 'TLSSC · GUI 侧（5 处，含国家位图加 CN）', "var": 'CG', "off": 63998976, "old": '4883ec08', "new": 'b001c390'},
            {"sub": 'TLSSC · GUI 侧（5 处，含国家位图加 CN）', "var": 'CG', "off": 63866224, "old": '55534883ec28', "new": 'b001c3909090'},
            {"sub": 'TLSSC · GUI 侧（5 处，含国家位图加 CN）', "var": 'CG', "off": 64092203, "old": '48', "new": '68'},
            {"sub": 'TLSSC · VAPI 侧（5 处）', "var": 'CV', "off": 7697056, "old": '55534883ec28', "new": 'b001c3909090'},
            {"sub": 'TLSSC · VAPI 侧（5 处）', "var": 'CV', "off": 7697232, "old": '415455534883ec20', "new": 'b001c39090909090'},
            {"sub": 'TLSSC · VAPI 侧（5 处）', "var": 'CV', "off": 7697408, "old": '4883ec08', "new": 'b001c390'},
            {"sub": 'TLSSC · VAPI 侧（5 处）', "var": 'CV', "off": 7564656, "old": '55534883ec28', "new": 'b001c3909090'},
            {"sub": 'TLSSC · VAPI 侧（5 处）', "var": 'CV', "off": 7666624, "old": '4883ec08', "new": 'b001c390'},
            {"sub": '自动换挡 · GUI 侧（2 处）', "var": 'CG', "off": 63861024, "old": '4883ec08', "new": 'b001c390'},
            {"sub": '自动换挡 · GUI 侧（2 处）', "var": 'CG', "off": 63861072, "old": '55534883', "new": 'b001c390'},
            {"sub": '自动换挡 · VAPI 侧（2 处）', "var": 'CV', "off": 7559456, "old": '4883ec08', "new": 'b001c390'},
            {"sub": '自动换挡 · VAPI 侧（2 处）', "var": 'CV', "off": 7559504, "old": '55534883', "new": 'b001c390'},
            {"sub": 'AP 速度限制（2 处）', "var": 'CV', "off": 7900101, "old": '83e07f', "new": '83c880'},
            {"sub": 'AP 速度限制（2 处）', "var": 'CV', "off": 7932238, "old": '83e001', "new": '31c090'},
            {"sub": 'USS 十区 · VAPI 侧（2 处）', "var": 'CV', "off": 10066855, "old": '0f85e3000000', "new": '909090909090'},
            {"sub": 'USS 十区 · VAPI 侧（2 处）', "var": 'CV', "off": 10068915, "old": '01f33e00', "new": '091e3f00'},
        ],
    },
    {
        "id": 'otahide',
        "title": '关闭 OTA / 屏蔽更新弹窗与图标',
        "desc": 'canUpdate 恒返回 0（挡住倒计时与 gostaged），并屏蔽更新弹窗与状态栏更新图标。',
        "patches": [
            {"sub": 'SoftwareInstallPopup::canUpdate 恒 0（唯一门控点）', "var": 'CG', "off": 40052272, "old": '41564155', "new": '31c0c390'},
            {"sub": '屏蔽更新弹窗与状态栏图标（3 处）', "var": 'CG', "off": 40704503, "old": '0f95c2', "new": '31d290'},
            {"sub": '屏蔽更新弹窗与状态栏图标（3 处）', "var": 'CG', "off": 55252345, "old": '400f9fc6', "new": '31f69090'},
            {"sub": '屏蔽更新弹窗与状态栏图标（3 处）', "var": 'CG', "off": 44677392, "old": '41554154', "new": 'c3909090'},
        ],
    },
    {
        "id": 'summon',
        "title": '智能召唤距离限值 1000m / 配置变化不自动重启',
        "desc": 'readDasSmartSummonMessage 把 Travel/Proximity 限值固定 1000.0f；配置变化触发器恒真，改配置不再重启 QtCar 进程。',
        "patches": [
            {"sub": '智能召唤限值 1000m（2 处 float 写 1000.0f）', "var": 'CG', "off": 47460321, "old": 'c5f857c06685c90f85b2010000c5fa114318', "new": 'c7431800007a449090909090909090909090'},
            {"sub": '智能召唤限值 1000m（2 处 float 写 1000.0f）', "var": 'CG', "off": 47460353, "old": 'c5f857c06685c90f8582010000c5fa11431c', "new": 'c7431c00007a449090909090909090909090'},
            {"sub": '配置变化不自动重启 · libQtCarUtils', "var": 'CU', "off": 4706215, "old": 'e8a474e3ff', "new": 'b801000000'},
        ],
    },

    {
        "id": 'fsd',
        "title": 'FSD 控制权 / FSD 全能力放开',
        "desc": 'VehicleUtils / DasUtils 共 12 个 FSD 相关判定恒 true（GUI + VAPI 各 12 处，'
                '共 24 处）：FSD 控制权、批准区域、FSD 应用、允许 FSD 控制、允许自动启用 FSD、'
                '驻车启动 FSD、FSD 面板启动、驻车启动偏好、FSD 目的地行为、DAS 驻车启动、'
                'DAS 全自动驾驶、DAS 全自动驾驶启用。',
        "patches": [
            {"sub": 'VehicleUtils::hasFSDControl 恒 true（FSD 控制权）', "var": 'CG', "off": 63995552, "old": '4157415641', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::hasFSDControl 恒 true（FSD 控制权）', "var": 'CV', "off": 7693984, "old": '4157415641', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::isCarLocalizedToFsdApprovedRegion 恒 true（FSD 批准区域）', "var": 'CG', "off": 63981584, "old": '4155415455', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::isCarLocalizedToFsdApprovedRegion 恒 true（FSD 批准区域）', "var": 'CV', "off": 7680016, "old": '4155415455', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::hasFsdApp 恒 true（FSD 应用）', "var": 'CG', "off": 63857824, "old": '4154555348', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::hasFsdApp 恒 true（FSD 应用）', "var": 'CV', "off": 7556256, "old": '4154555348', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::allowFSDControl 恒 true（允许 FSD 控制）', "var": 'CG', "off": 64005184, "old": '4883ec08e8', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::allowFSDControl 恒 true（允许 FSD 控制）', "var": 'CV', "off": 7703616, "old": '4883ec08e8', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::allowAutoEnableFsd 恒 true（允许自动启用 FSD）', "var": 'CG', "off": 63860672, "old": '4154555348', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::allowAutoEnableFsd 恒 true（允许自动启用 FSD）', "var": 'CV', "off": 7559104, "old": '4154555348', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::hasStartFsdFromPark 恒 true（驻车启动 FSD）', "var": 'CG', "off": 64004080, "old": '4154555348', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::hasStartFsdFromPark 恒 true（驻车启动 FSD）', "var": 'CV', "off": 7702512, "old": '4154555348', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::startFsdFromFsdPanelEnabled 恒 true（FSD 面板启动）', "var": 'CG', "off": 64004512, "old": '4154555348', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::startFsdFromFsdPanelEnabled 恒 true（FSD 面板启动）', "var": 'CV', "off": 7702944, "old": '4154555348', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::enableStartFsdFromParkPreference 恒 true（驻车启动偏好）', "var": 'CG', "off": 64004352, "old": '4156534883', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::enableStartFsdFromParkPreference 恒 true（驻车启动偏好）', "var": 'CV', "off": 7702784, "old": '4156534883', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::hasFsdDestinationBehavior 恒 true（FSD 目的地行为）', "var": 'CG', "off": 64004672, "old": '4155415455', "new": 'b001c39090'},
            {"sub": 'VehicleUtils::hasFsdDestinationBehavior 恒 true（FSD 目的地行为）', "var": 'CV', "off": 7703104, "old": '4155415455', "new": 'b001c39090'},
            {"sub": 'DasUtils::startFsdFromParkEnabled 恒 true（DAS 驻车启动）', "var": 'CG', "off": 47042240, "old": '4155415455', "new": 'b001c39090'},
            {"sub": 'DasUtils::startFsdFromParkEnabled 恒 true（DAS 驻车启动）', "var": 'CV', "off": 7968896, "old": '4155415455', "new": 'b001c39090'},
            {"sub": 'DasUtils::hasFullSelfDriving 恒 true（DAS 全自动驾驶）', "var": 'CG', "off": 47040880, "old": '55534883ec', "new": 'b001c39090'},
            {"sub": 'DasUtils::hasFullSelfDriving 恒 true（DAS 全自动驾驶）', "var": 'CV', "off": 7967536, "old": '55534883ec', "new": 'b001c39090'},
            {"sub": 'DasUtils::fullSelfDrivingEnabled 恒 true（DAS 全自动驾驶启用）', "var": 'CG', "off": 47041008, "old": '55534883ec', "new": 'b001c39090'},
            {"sub": 'DasUtils::fullSelfDrivingEnabled 恒 true（DAS 全自动驾驶启用）', "var": 'CV', "off": 7967664, "old": '55534883ec', "new": 'b001c39090'},
        ],
    },
]

BY_ID = {g["id"]: g for g in GROUPS}



# ---------------------------------------------------------------- no-elon 常量
NOELON_SVCS = [
    "hermes-teleforce", "service-shell", "screenshare", "hermes-grablogs",
    "hermes-eventlogs", "hermes-historylogs", "hermes-livestream",
    "hermes-dynamic-triggers", "data-upload-manager", "canlogs",
    "urgent-canlogs", "gtw-logger", "drmlognotify", "paniclognotify",
    "crashlognotify", "shell-history-monitor", "bwlogger",
]
NE_STUB = "/var/lib/mcu-root-utils/no_elon/disabled.run"
NE_MARK = "#__no_elon_stub__"
ODIN_W = "/var/car-menu/odin"
ODIN_FILES = [
    ("/opt/odin/odin_bundle/odin_bundle/networks/Common/lib/ICE_INFO_EXECUTE-SCRIPT.py",
     "ICE_INFO_EXECUTE-SCRIPT.py", "inputScript.value", "inputScriptX.value"),
    ("/opt/odin/odin_bundle/odin_bundle/networks/Common/lib/ICE_INFO_SV-COMMAND.py",
     "ICE_INFO_SV-COMMAND.py", "inputAction.value", "inputActionX.value"),
    ("/opt/odin/odin_bundle/odin_bundle/networks/Gen3/lib/CID_EXEC.py",
     "CID_EXEC.py", "path.value", "pathX.value"),
]

ALL_IDS = [g["id"] for g in GROUPS] + ["noelon"]
TITLES = dict([(g["id"], g["title"]) for g in GROUPS])
TITLES["noelon"] = "禁用后台服务 / 封堵远程执行面"
DESCS = dict([(g["id"], g["desc"]) for g in GROUPS])
DESCS["noelon"] = ("把 17 个后台 / 日志 / 直播服务的 run 换成 sleep 桩，"
                   "并改写 odin 三个网络脚本的参数名，让远程执行链失效。")
KINDS = dict([(g["id"], "lib") for g in GROUPS])
KINDS["noelon"] = "noelon"


def _hexdd(copy_path, off, hexs):
    esc = "".join("\\x" + hexs[i:i + 2] for i in range(0, len(hexs), 2))
    return "printf '%s' | dd of=%s bs=1 seek=%d conv=notrunc 2>/dev/null" % (esc, copy_path, off)


# ---------------------------------------------------------------- 探测（一次 ssh 拿全）

def _probe(ids):
    """一次 ssh 取回所有组需要的字节与挂载状态。返回 (dict, err)。"""
    lib_ids = [i for i in ids if KINDS[i] == "lib"]
    vars_ = sorted({p["var"] for i in lib_ids for p in BY_ID[i]["patches"]})
    lines = ["echo __B__"]
    for var in vars_:
        f = FILES[var]
        # 状态读取目标：共享副本已生成就用副本，否则回落到 /usr 原件（只读）。
        # 副本是在第一次启用需要它的组时才创建的；不回落到原件的话，drivemodes/summon/fsd
        # 这类用到 libVAPI / libUtils 副本的组在首次启用前会被误判成「字节不符（unknown）」。
        lines.append('PV_%s=%s; [ -f "$PV_%s" ] || PV_%s=%s'
                     % (var, f["copy"], var, var, f["path"]))
        lines.append("printf 'SZ %%s %%s\\n' %s \"$(stat -c %%s %s 2>/dev/null)\""
                     % (var, f["copy"]))
        lines.append("printf 'OG %%s %%s\\n' %s \"$(stat -c %%s %s 2>/dev/null)\""
                     % (var, f["path"]))
        lines.append("printf 'MT %%s %%s\\n' %s \"$(awk -v t=%s '$2==t{print 1}' /proc/mounts "
                     "2>/dev/null)\"" % (var, f["path"]))
    if lib_ids:
        lines.append("printf 'XP %%s\\n' \"$(cat %s 2>/dev/null || echo NA)\"" % XPIN)
    for gid in lib_ids:
        for i, p in enumerate(BY_ID[gid]["patches"]):
            n = len(p["new"]) // 2
            lines.append("printf 'BT %%s %%s %%s\\n' %s %d \"$(od -An -tx1 -j %d -N %d \"$PV_%s\" "
                         "2>/dev/null | tr -d ' \\n')\""
                         % (gid, i, p["off"], n, p["var"]))
    if "noelon" in ids:
        lines.append("printf 'NS %%s\\n' \"$(grep -l '%s' /etc/sv/*/run 2>/dev/null | wc -l "
                     "| tr -d ' ')\"" % NE_MARK)
        lines.append("printf 'NK %%s\\n' \"$([ -f %s ] && echo 1)\"" % NE_STUB)
        for _, base, _o, new in ODIN_FILES:
            lines.append("printf 'NO %%s %%s %%s\\n' %s \"$(grep -c '%s' %s/%s 2>/dev/null)\" "
                         "\"$(grep -c '%s' %s 2>/dev/null)\""
                         % (base, new, ODIN_W, base, new,
                            [x[0] for x in ODIN_FILES if x[1] == base][0]))
    lines.append("echo __E__")
    ok, o, e = ssh_ok("; ".join(lines), timeout=120)
    if not ok or "__B__" not in o:
        return None, (e or "无输出")
    body = o.split("__B__", 1)[1].split("__E__", 1)[0]
    return _parse_probe_body(body), ""


def _parse_probe_body(body):
    """解析 _probe 的输出（__B__ … __E__ 之间）。"""
    d = {"sz": {}, "og": {}, "mt": {}, "bt": {}, "no": {}}
    for line in (body or "").splitlines():
        p = line.split()
        if not p:
            continue
        tag = p[0]
        if tag == "SZ" and len(p) >= 3:
            d["sz"][p[1]] = p[2]
        elif tag == "OG" and len(p) >= 3:
            d["og"][p[1]] = p[2]
        elif tag == "MT" and len(p) >= 3:
            d["mt"][p[1]] = p[2]
        elif tag == "BT" and len(p) >= 4:
            d["bt"]["%s_%s" % (p[1], p[2])] = p[3] if p[3] != "-" else ""
        elif tag == "XP" and len(p) >= 2:
            d["xpin"] = p[1]
        elif tag == "NS" and len(p) >= 2:
            d["n_stub"] = p[1]
        elif tag == "NK" and len(p) >= 2:
            d["stub_file"] = p[1]
        elif tag == "NO" and len(p) >= 4:
            d["no"][p[1]] = (p[2], p[3])
    return d


def _classify(g, d):
    """off / on / staged / partial / unknown"""
    news = olds = unk = 0
    for i, p in enumerate(g["patches"]):
        cur = (d["bt"].get("%s_%d" % (g["id"], i)) or "").lower()
        if cur == p["new"].lower():
            news += 1
        elif cur == p["old"].lower():
            olds += 1
        else:
            unk += 1
    n = len(g["patches"])
    if news == n:
        return "on"
    if olds == n:
        return "off"
    if unk:
        return "unknown"
    return "partial"


def _state_lib(gid, d):
    g = BY_ID[gid]
    st = _classify(g, d)
    vars_ = sorted({p["var"] for p in g["patches"]})
    mounted = all(bool(d["mt"].get(v)) for v in vars_)
    if st == "on" and not mounted:
        st = "staged"
    return {"state": st, "patches": len(g["patches"]), "vars": vars_,
            "mounted": mounted, "xpin_off": d.get("xpin") == "0"}


def _state_noelon(d):
    n = int(d.get("n_stub") or 0)
    odin_done = True
    for _, base, _o, _n in ODIN_FILES:
        cur, _orig = d["no"].get(base, ("0", "0"))
        if (cur or "0") in ("0", ""):
            odin_done = False
    if n >= 17 and odin_done:
        st = "on"
    elif n == 0 and not odin_done:
        st = "off"
    else:
        st = "partial"
    return {"state": st, "patches": 17 + len(ODIN_FILES), "svc_stubbed": n,
            "odin_patched": odin_done, "mounted": st == "on"}


def _status(ids):
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做① U 盘 Root，再启动服务）"}
    d, err = _probe(ids)
    if d is None:
        return {"ok": False, "msg": "读取车机状态失败：%s" % err}
    lib_ids = [i for i in ids if KINDS[i] == "lib"]
    miss = []
    for var in sorted({p["var"] for i in lib_ids for p in BY_ID[i]["patches"]}):
        if d["og"].get(var) in (None, "", "0"):
            miss.append("找不到 %s" % FILES[var]["path"])
    out = {"ok": True, "xpin_off": d.get("xpin") == "0", "missing": miss, "groups": {}}
    for gid in ids:
        out["groups"][gid] = _state_lib(gid, d) if KINDS[gid] == "lib" else _state_noelon(d)
    return out


# ---------------------------------------------------------------- 启用（库组）

def _apply_lib(gid):
    g = BY_ID[gid]
    steps = []

    ok, o, e = ssh_ok("echo 0 > %s && cat %s" % (XPIN, XPIN), timeout=20)
    steps.append({"step": "关闭 xpin", "ok": ok, "detail": (o or e).strip()})
    if not ok:
        return {"ok": False, "msg": "关闭 xpin 失败：%s" % e, "steps": steps}

    # 副本不存在才从原版复制（之后一直复用同一份，六组叠加）
    vars_ = sorted({p["var"] for p in g["patches"]})
    ens = ["mkdir -p /var/car-menu"]
    for var in vars_:
        f = FILES[var]
        ens.append("[ -f %s ] || { cp -f %s %s && chmod 644 %s; }"
                   % (f["copy"], f["path"], f["copy"], f["copy"]))
    ok, o, e = ssh_ok(" && ".join(ens), timeout=180)
    steps.append({"step": "准备副本（%s）" % " / ".join(vars_), "ok": ok,
                  "detail": (o or e).strip()[:200]})
    if not ok:
        return {"ok": False, "msg": "复制副本失败：%s" % e, "steps": steps}

    # 逐处核对：必须是「原版」或「已打过」之一，否则说明固件不符，中止
    d, err = _probe([gid])
    if d is None:
        return {"ok": False, "msg": "读取副本失败：%s" % err, "steps": steps}
    bad = []
    for i, p in enumerate(g["patches"]):
        cur = (d["bt"].get("%s_%d" % (gid, i)) or "").lower()
        if cur != p["old"].lower() and cur != p["new"].lower():
            bad.append("%s@%d 期望 %s 或 %s，实得 %s"
                       % (p["var"], p["off"], p["old"], p["new"], cur or "空"))
    if bad:
        return {"ok": False, "steps": steps,
                "msg": "有 %d 处字节与预期不符（固件版本不同？），已中止" % len(bad),
                "checks": [{"id": k + 1, "expect": b, "got": "", "ok": False}
                           for k, b in enumerate(bad[:8])]}

    cmds = [_hexdd(FILES[p["var"]]["copy"], p["off"], p["new"]) for p in g["patches"]]
    ok, o, e = ssh_ok(" && ".join(cmds), timeout=90)
    steps.append({"step": "写入补丁（%d 处）" % len(g["patches"]), "ok": ok,
                  "detail": (o or e).strip()[-200:]})
    if not ok:
        return {"ok": False, "msg": "写补丁失败：%s" % e, "steps": steps}

    d2, err2 = _probe([gid])
    checks = []
    if d2 is not None:
        for i, p in enumerate(g["patches"]):
            got = (d2["bt"].get("%s_%d" % (gid, i)) or "").lower()
            checks.append({"id": i + 1, "expect": p["new"].lower(), "got": got,
                           "ok": got == p["new"].lower()})
    allok = bool(checks) and all(x["ok"] for x in checks)
    steps.append({"step": "回读校验", "ok": allok,
                  "detail": "%d/%d 处一致" % (sum(1 for x in checks if x["ok"]), len(checks))})
    if not allok:
        return {"ok": False, "msg": "回读字节不符，已中止（未挂载）", "steps": steps,
                "checks": checks}

    for var in vars_:
        f = FILES[var]
        # 已经挂着的别再挂一层：叠加第二组时 mount --bind 同一对会再叠一层，
        # 回滚时只卸一次就留下残层（后面 umount 又会踩到它）。
        ok, o, e = ssh_ok("if awk -v t=%s '$2==t' /proc/mounts | grep -q .; then echo mounted; "
                          "else mount --bind %s %s && mount -o remount,bind,exec,nosuid,nodev %s "
                          "2>/dev/null && awk -v t=%s '$2==t{print \"mounted\"}' /proc/mounts; fi"
                          % (f["path"], f["copy"], f["path"], f["path"], f["path"]), timeout=60)
        steps.append({"step": "bind-mount %s" % var, "ok": ok and "mounted" in o,
                      "detail": (o or e).strip()})
        if not (ok and "mounted" in o):
            return {"ok": False, "msg": "bind-mount 失败（xpin 未关或只读）：%s" % e,
                    "steps": steps}

    for svc in sorted({FILES[v]["svc"] for v in vars_}):
        ok, o, e = ssh_ok("sv restart %s 2>/dev/null || sv start %s 2>/dev/null; sleep 6; "
                          "sv status %s 2>/dev/null | head -1" % (svc, svc, svc), timeout=90)
        steps.append({"step": "重启 %s" % svc, "ok": ok, "detail": (o or e).strip()})

    return {"ok": True,
            "msg": "已启用「%s」。车机重启后挂载失效，需回本页重跑。" % TITLES[gid],
            "steps": steps, "checks": checks}


# ---------------------------------------------------------------- 回滚（库组）

def _revert_lib(gid):
    g = BY_ID[gid]
    steps = []
    d, err = _probe([gid])
    if d is None:
        return {"ok": False, "msg": "读取副本失败：%s" % err, "steps": steps}

    cmds = []
    for i, p in enumerate(g["patches"]):
        cur = (d["bt"].get("%s_%d" % (gid, i)) or "").lower()
        if cur == p["new"].lower():
            cmds.append(_hexdd(FILES[p["var"]]["copy"], p["off"], p["old"]))
    if cmds:
        ok, o, e = ssh_ok(" && ".join(cmds), timeout=90)
        steps.append({"step": "还原原版字节（%d 处）" % len(cmds), "ok": ok,
                      "detail": (o or e).strip()[-200:]})
    else:
        steps.append({"step": "还原原版字节", "ok": True, "detail": "已无本组补丁字节"})

    # 还有别的组在用这份副本 → 保留挂载；没有 → 卸挂载 + 删副本
    others = [x for x in ALL_IDS if KINDS[x] == "lib" and x != gid]
    d2, d2err = _probe(others) if others else ({"bt": {}}, "")
    if d2 is None:                              # 探测失败时保守处理：不卸载、不删副本
        steps.append({"step": "探测其他补丁组", "ok": False,
                      "detail": "无法确认其它组是否仍在使用副本（%s），已保留挂载与副本" % (d2err or "无输出")})
        return {"ok": False, "msg": "回滚未完成：探测其他补丁组失败，已保留副本与挂载", "steps": steps}
    gui_guard = _sentry().gui_guard_active()   # A 区哨兵回放的 GUI 守卫也在用 CG 副本
    for var in sorted({p["var"] for p in g["patches"]}):
        still = (var == "CG" and gui_guard)
        for gid2 in others:
            for i, p in enumerate(BY_ID[gid2]["patches"]):
                if p["var"] != var:
                    continue
                cur = (d2["bt"].get("%s_%d" % (gid2, i)) or "").lower()
                if cur == p["new"].lower():
                    still = True
        f = FILES[var]
        if still:
            steps.append({"step": "保留 %s 挂载" % var, "ok": True,
                          "detail": "还有其它组或 A 区 GUI 守卫在用这份副本"})
            continue
        # 先停用这份库的服务（进程还映射着 → umount EBUSY），再逐层卸（含 -l 兜底）
        svcs_using = sorted({FILES[v]["svc"] for v in {p["var"] for p in g["patches"]}})
        for _sv in svcs_using:
            ssh_ok("sv stop %s 2>/dev/null; sleep 1; echo stopped" % _sv, timeout=30)
        uok, udet = _sentry()._umount_all(f["path"])
        if uok:
            ok, o, e = ssh_ok("rm -f %s; echo cleaned" % f["copy"], timeout=60)
        else:
            ok, o, e = False, "", "卸载失败，保留副本以免产生已删 inode 挂载"
        steps.append({"step": "卸载并清理 %s" % var, "ok": uok and ok,
                      "detail": ("%s；%s" % (udet, (o or e).strip()))[:200]})

    for svc in sorted({FILES[v]["svc"] for v in {p["var"] for p in g["patches"]}}):
        ok, o, e = ssh_ok("sv restart %s 2>/dev/null; sleep 5; sv status %s 2>/dev/null | head -1"
                          % (svc, svc), timeout=90)
        steps.append({"step": "重启 %s" % svc, "ok": ok, "detail": (o or e).strip()})

    all_ok = all(s["ok"] for s in steps)
    return {"ok": all_ok,
            "msg": ("已回滚「%s」" % TITLES[gid]) if all_ok else ("回滚「%s」未完全成功，请看明细" % TITLES[gid]),
            "steps": steps}


# ---------------------------------------------------------------- no-elon

def _apply_noelon():
    steps = []
    ok, o, e = ssh_ok("echo 0 > %s && cat %s" % (XPIN, XPIN), timeout=20)
    steps.append({"step": "关闭 xpin", "ok": ok, "detail": (o or e).strip()})
    if not ok:
        return {"ok": False, "msg": "关闭 xpin 失败：%s" % e, "steps": steps}

    # 桩脚本：四行结构（echo 提示 + sleep 2147483647 挂住不退出）
    stub_lines = [
        "#!/bin/sh",
        NE_MARK,
        "exec 2>&1",
        'echo "no_elon: this service is disabled"',
        "exec /bin/sleep 2147483647",
    ]
    svcs = " ".join(NOELON_SVCS)
    # printf '%s\n' 'line' ... 逐行写，避免 %s 没参数 → 空文件
    write_stub = ("printf '%s\\n' "
                  + " ".join(_q(x) for x in stub_lines)
                  + " > " + NE_STUB)
    script = (
        "mkdir -p /var/lib/mcu-root-utils/no_elon; "
        + write_stub + "; chmod 755 " + NE_STUB + "; "
        "for s in " + svcs + "; do [ -f /etc/sv/$s/run ] && ( grep -q '" + NE_MARK +
        "' /etc/sv/$s/run || { mount --bind " + NE_STUB + " /etc/sv/$s/run && "
        "mount -o remount,bind,exec /etc/sv/$s/run; } ); done; "
        "for s in " + svcs + "; do sv restart $s 2>/dev/null; done; "
        "grep -l '" + NE_MARK + "' /etc/sv/*/run 2>/dev/null | wc -l"
    )
    ok, o, e = ssh_ok("sh -c " + _q(script), timeout=180)
    n = (o or "").strip().splitlines()[-1].strip() if ok and (o or "").strip() else "0"
    steps.append({"step": "禁用 17 个后台服务（桩脚本）", "ok": ok and n == "17",
                  "detail": "已桩化 %s 个" % n})

    ens = ["mkdir -p %s" % ODIN_W]
    for orig, base, old, new in ODIN_FILES:
        copy = "%s/%s" % (ODIN_W, base)
        # 已 bind-mount 时 orig 与 copy 是同一 inode，直接 cp -f 会报 same file；先判断挂载
        ens.append(
            "(awk -v t=%s '$2==t' /proc/mounts | grep -q . || (cp -f %s %s && chmod 644 %s)) && "
            "(grep -q '%s' %s || sed -i 's/%s/%s/' %s) && grep -c '%s' %s"
            % (orig, orig, copy, copy, new, copy, old.replace(".", "\\."), new, copy, new, copy)
        )
    ok, o, e = ssh_ok(" && ".join(ens), timeout=120)
    steps.append({"step": "改写 odin 三个网络脚本", "ok": ok,
                  "detail": (o or e).strip().splitlines()[-1][:80] if ok and (o or e).strip() else (e or "")[:120]})

    if ok:
        mounts = " && ".join(
            "(awk -v t=%s '$2==t' /proc/mounts | grep -q . || mount --bind %s/%s %s)"
            % (orig, ODIN_W, b, orig)
            for orig, b, _o, _n in ODIN_FILES
        )
        ok2, o2, e2 = ssh_ok(mounts + " && (sv restart odin-engine 2>/dev/null || true)", timeout=90)
        steps.append({"step": "bind-mount odin 脚本并重启 odin-engine", "ok": ok2,
                      "detail": (o2 or e2).strip()[-120:]})

    st = _status(["noelon"])
    good = bool(st.get("ok")) and st["groups"]["noelon"]["state"] == "on"
    return {"ok": good,
            "msg": "已禁用 17 个后台服务并封堵 odin 远程执行面" if good
                   else "部分步骤未完成，请看明细",
            "steps": steps}


def _revert_noelon():
    steps = []
    svcs = " ".join(NOELON_SVCS)
    ok, o, e = ssh_ok("sh -c " + _q(
        "for s in %s; do while awk -v t=/etc/sv/$s/run '$2==t' /proc/mounts | grep -q .; do "
        "umount /etc/sv/$s/run 2>/dev/null || umount -l /etc/sv/$s/run 2>/dev/null || break; done; "
        "sv restart $s 2>/dev/null; done; echo done"
        % svcs), timeout=180)
    steps.append({"step": "恢复 17 个服务（卸桩并重启）", "ok": ok, "detail": (o or e).strip()[-80:]})
    cmds = [
        "while awk -v t=%s '$2==t' /proc/mounts | grep -q .; do "
        "umount %s 2>/dev/null || umount -l %s 2>/dev/null || break; done"
        % (orig, orig, orig)
        for orig, _b, _o, _n in ODIN_FILES
    ]
    cmds += ["rm -f %s/%s" % (ODIN_W, b) for _o2, b, _o, _n in ODIN_FILES]
    ok, o, e = ssh_ok("; ".join(cmds) + "; sv restart odin-engine 2>/dev/null; echo done",
                      timeout=120)
    steps.append({"step": "恢复 odin 三个脚本", "ok": ok, "detail": (o or e).strip()[-80:]})
    all_ok = all(s["ok"] for s in steps)
    return {"ok": all_ok,
            "msg": "已恢复后台服务与 odin 脚本" if all_ok else "恢复后台服务/odin 未完全成功，请看明细",
            "steps": steps}


def _q(s):
    """单引号包裹（内嵌单引号转义）。"""
    return "'" + s.replace("'", "'\\''") + "'"




# ---------------------------------------------------------------- 只读门禁（启用前强制）

def _preflight_probe_lines(lib_ids):
    """生成只读探针的 shell 片段（echo __PF__ … echo __E__）。

    输出协议（每行空格分隔）：
      FS <var> <副本或原件大小> <原件大小> <路径>
      PB <group_id> <补丁下标> <当前字节 hex>
    """
    vars_ = sorted({p["var"] for i in lib_ids for p in BY_ID[i]["patches"]})
    lines = ["echo __PF__"]
    for var in vars_:
        f = FILES[var]
        lines.append(
            "if [ -f %s ]; then T=%s; else T=%s; fi; "
            "printf 'FS %s %%s %%s %%s\\n' \"$(stat -c %%s \"$T\" 2>/dev/null)\" "
            "\"$(stat -c %%s %s 2>/dev/null)\" \"$T\""
            % (f["copy"], f["copy"], f["path"], var, f["path"]))
        for gid in lib_ids:
            for i, p in enumerate(BY_ID[gid]["patches"]):
                if p["var"] != var:
                    continue
                n = len(p["old"]) // 2
                lines.append("printf 'PB %%s %%s %%s\\n' %s %d \"$(od -An -v -tx1 -j %d -N %d \"$T\" "
                             "2>/dev/null | tr -d ' \\n')\"" % (gid, i, p["off"], n))
    lines.append("echo __E__")
    return vars_, lines


def _parse_preflight_body(body):
    """解析 _preflight_probe_lines 的输出：返回 ({var: [tsz, osz, path]}, {"gid_idx": hex})。"""
    fs, pb = {}, {}
    for line in (body or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "FS" and len(parts) >= 5:
            # 协议是 FS <var> <tsz> <osz> <path>：var 在第 2 列，必须用它做 key
            fs[parts[1]] = parts[2:]
        elif parts[0] == "PB" and len(parts) >= 4:
            pb["%s_%s" % (parts[1], parts[2])] = parts[3].lower()
    return fs, pb


def preflight(ids=None, transport=None):
    """只读探针：核对将被打补丁的文件（已有副本用副本，否则用原件）上每一处字节都是 old 或 new。

    不创建副本、不写任何字节。返回 {ok, groups: {id: {ok, mismatches, missing}}}。
    """
    ids = list(ids) if ids else list(ALL_IDS)
    with tr.using(transport):
        bad_ids = [i for i in ids if i not in KINDS]
        if bad_ids:
            return {"ok": False, "msg": "未知的组：%s" % ", ".join(bad_ids), "groups": {}}
        if not tunnel_up():
            return {"ok": False, "msg": OFFLINE_MSG, "groups": {}}
        lib_ids = [i for i in ids if KINDS[i] == "lib"]
        out = {"ok": True, "groups": {}, "missing": []}
        if lib_ids:
            vars_, lines = _preflight_probe_lines(lib_ids)
            ok, o, e = ssh_ok("; ".join(lines), timeout=120)
            if not ok or "__PF__" not in (o or ""):
                return {"ok": False, "msg": "读取副本/原件字节失败：%s" % (e or "无输出"), "groups": {}}
            body = o.split("__PF__", 1)[1].split("__E__", 1)[0]
            fs, pb = _parse_preflight_body(body)
            for gid in lib_ids:
                miss, mism = [], []
                for var in sorted({p["var"] for p in BY_ID[gid]["patches"]}):
                    sizes = fs.get(var) or ["", "", ""]
                    try:
                        tsz = int(sizes[0] or 0)
                        osz = int(sizes[1] or 0)
                    except (ValueError, IndexError):
                        tsz = osz = 0
                    if tsz <= 0 and osz <= 0:
                        miss.append(FILES[var]["path"])
                    elif osz <= 0:
                        miss.append(FILES[var]["path"])
                for i, p in enumerate(BY_ID[gid]["patches"]):
                    cur = pb.get("%s_%d" % (gid, i), "")
                    if cur not in (p["old"].lower(), p["new"].lower()):
                        mism.append({"var": p["var"], "offset": p["off"], "expect": p["old"],
                                     "or_new": p["new"], "got": cur or "?"})
                good = not miss and not mism
                out["groups"][gid] = {"ok": good, "missing": miss, "mismatches": mism}
                if not good:
                    out["ok"] = False
                out["missing"].extend(miss)
        if "noelon" in ids:
            lines = ["echo __NF__"]
            lines.append("echo SVCS $(for s in %s; do [ -f /etc/sv/$s/run ] && echo 1; done | wc -l | tr -d ' ')" % " ".join(NOELON_SVCS))
            lines.append("echo ODIN $(for f in %s; do [ -f \"$f\" ] && echo 1; done | wc -l | tr -d ' ')"
                         % " ".join(_q(o[0]) for o in ODIN_FILES))
            lines.append("echo __NE__")
            ok, o, e = ssh_ok("; ".join(lines), timeout=60)
            nsvc = nodin = -1
            if ok and "__NF__" in (o or ""):
                for line in o.split("__NF__", 1)[1].split("__NE__", 1)[0].splitlines():
                    p = line.split()
                    if len(p) == 2 and p[0] == "SVCS":
                        nsvc = int(p[1]) if p[1].isdigit() else -1
                    elif len(p) == 2 and p[0] == "ODIN":
                        nodin = int(p[1]) if p[1].isdigit() else -1
            good = nsvc >= 1 and nodin == len(ODIN_FILES)
            out["groups"]["noelon"] = {"ok": good, "services_found": nsvc, "odin_found": nodin,
                                       "mismatches": [], "missing": [] if good else ["odin / 后台服务"]}
            if not good:
                out["ok"] = False
        if not out["ok"]:
            out["msg"] = "读到的字节与固件 2026.26.200.11 的原版字节不符（或文件缺失）—— 已阻断启用，请核对固件版本"
        return out


# ---------------------------------------------------------------- 对外 API（统一传输上下文）

def list_groups():
    return {"ok": True, "groups": [
        {"id": i, "title": TITLES[i], "desc": DESCS[i], "kind": KINDS[i],
         "patches": len(BY_ID[i]["patches"]) if i in BY_ID else 17 + len(ODIN_FILES)}
        for i in ALL_IDS]}


def status(ids=None, transport=None):
    with tr.using(transport):
        if not tunnel_up():
            return {"ok": False, "msg": OFFLINE_MSG}
        return _status(list(ids) if ids else list(ALL_IDS))


def apply(group_id, transport=None):
    """启用一组：group_id ∈ ALL_IDS。"""
    if group_id not in KINDS:
        return {"ok": False, "msg": "未知的组：%s（可用：%s）" % (group_id, ", ".join(ALL_IDS))}
    with tr.using(transport):
        if not tunnel_up():
            return {"ok": False, "msg": OFFLINE_MSG}
        return _apply_noelon() if KINDS[group_id] == "noelon" else _apply_lib(group_id)


def revert(group_id, transport=None):
    """回滚一组：只还原本组字节；副本没人用了才卸载并删除。"""
    if group_id not in KINDS:
        return {"ok": False, "msg": "未知的组：%s（可用：%s）" % (group_id, ", ".join(ALL_IDS))}
    with tr.using(transport):
        if not tunnel_up():
            return {"ok": False, "msg": OFFLINE_MSG}
        return _revert_noelon() if KINDS[group_id] == "noelon" else _revert_lib(group_id)


# ---------------------------------------------------------------- 入口

def main(argv=None):
    ap = argparse.ArgumentParser(description="B 区：七组车机库补丁")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--preflight", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", action="store_true")
    ap.add_argument("--id")
    tr.add_cli_args(ap)
    a = ap.parse_args(argv)
    via = tr.from_args(a)

    if a.list:
        emit(list_groups())
        return
    if a.id and a.id not in KINDS:
        emit({"ok": False, "msg": "未知的组：%s（可用：%s）" % (a.id, ", ".join(ALL_IDS))})
        return
    if a.preflight:
        emit(preflight([a.id] if a.id else None, transport=via))
        return
    if a.status:
        emit(status([a.id] if a.id else None, transport=via))
        return
    if a.apply:
        if not a.id:
            emit({"ok": False, "msg": "需要 --id"})
            return
        emit(apply(a.id, transport=via))
        return
    if a.revert:
        if not a.id:
            emit({"ok": False, "msg": "需要 --id"})
            return
        emit(revert(a.id, transport=via))
        return
    emit({"ok": False, "msg": "需要 --list / --status / --preflight / --apply / --revert 之一"})


if __name__ == "__main__":
    main()
