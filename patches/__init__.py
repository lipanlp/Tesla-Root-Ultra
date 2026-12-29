"""车机二进制补丁引擎（从原独立项目抽离重构，统一走 rootssh_kit 动态密钥 / 可选 Tailscale 传输）。

分区：
  * mcu_sentry     A 区：远程哨兵回放 + GUI 守卫 + 实时画面（QtCarServer / libQtCarGUI / hermes-livestream）
  * qtcar_locator  A 区：跨固件 ELF 反汇编定位器（可选依赖 capstone + pyelftools，装在 rootssh_runtime/pydeps）
  * lib_groups     B 区：vent / theater / drivemodes / otahide / summon / fsd / noelon 七组
  * sr_enhance     C 区：SR 显示增强（libApVizGodot + ap_visualization.zip）+ 路口鸟瞰，车机上原地构建

所有写操作函数都接受 ``transport=`` 参数；不传时使用 transport.current()（默认本地反向 SSH 隧道）。
所有模块都保留 ``python3 -m patches.<module> ...`` 命令行入口，方便调试。
"""
from __future__ import annotations

__all__ = ["transport", "mcu_sentry", "qtcar_locator", "lib_groups", "sr_enhance"]

VERSION = "1.1.6"
FIRMWARE_TESTED = "2026.26.200.11"
FIRMWARE_FIXED_ROOT = "2026.38.5.13"


def areas() -> list[dict]:
    """静态分区说明（不触发导入 / 不访问车机）。"""
    return [
        {"id": "sentry", "title": "A · 哨兵回放与实时画面",
         "desc": "QtCarServer 三处字节 + libQtCarGUI 三处守卫 + hasWebcamFeature / hermes-livestream；bind-mount 覆盖，车机重启后失效。"},
        {"id": "groups", "title": "B · 库补丁组（7 组）",
         "desc": "vent / theater / drivemodes / otahide / summon / fsd / noelon；共享 /var/car-menu 副本，可组合启用、逐组回滚。"},
        {"id": "sr", "title": "C · SR 显示增强与路口鸟瞰",
         "desc": "libApVizGodot 28 处 dd 补丁 + 代码页 + ap_visualization.zip 条目改写；在车机上原地构建。"},
    ]


def groups() -> list[dict]:
    """七组补丁的静态清单（id / title / desc / kind / patches 数）。"""
    from . import lib_groups as lg
    return [{"id": gid, "title": lg.TITLES[gid], "desc": lg.DESCS[gid], "kind": lg.KINDS[gid],
             "patches": len(lg.BY_ID[gid]["patches"]) if gid in lg.BY_ID else 17 + len(lg.ODIN_FILES)}
            for gid in lg.ALL_IDS]
