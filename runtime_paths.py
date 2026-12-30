"""运行目录解析：区分只读资源根与可写数据根（源码运行 / PyInstaller 冻结包通用）。

* ``BUNDLE_ROOT`` —— 只读资源（``ui/``、``car/``、``rootssh/``、``docs/``）所在目录。
  源码运行时是仓库根（本文件所在目录）；PyInstaller 冻结运行时是 ``sys._MEIPASS``。
* ``data_root()`` —— 可写运行数据（``backups/``、``exports/``、``rootssh_runtime/``、``car/dist``）
  所在目录。优先级：
    1. 环境变量 ``TESLA_ROOT_DATA``（源码与冻结包都生效）；
    2. 冻结包：平台用户数据目录
         macOS   ~/Library/Application Support/TeslaRootSuite
         Windows %APPDATA%\\TeslaRootSuite
         Linux   ~/.local/share/tesla-root-suite（或 $XDG_DATA_HOME 下）
    3. 源码运行：仓库根（与合并前的布局完全一致）。
* ``runtime_dir(name)`` —— ``data_root()/name``，自动创建并收紧权限。

冻结模式下 ``__file__`` 指向只读的临时解包目录（onefile）或 .app 内部，**不能**把
``backups/`` / ``exports/`` / ``rootssh_runtime/`` 写在那里；所以要经本模块取可写根。
"""
from __future__ import annotations

import os
import platform
import shutil
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
_SRC_ROOT = Path(__file__).resolve().parent
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", _SRC_ROOT)) if FROZEN else _SRC_ROOT
DATA_ENV = "TESLA_ROOT_DATA"


def data_root() -> Path:
    """可写运行数据根（见模块说明）。可能尚不存在，调用方负责 mkdir。"""
    raw = (os.environ.get(DATA_ENV) or "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else p.resolve()
    if not FROZEN:
        return _SRC_ROOT
    system = platform.system()
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "TeslaRootSuite"
    if system == "Windows":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "TeslaRootSuite"
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "tesla-root-suite"


def runtime_dir(name: str, mode: int = 0o700) -> Path:
    """可写运行数据目录 data_root()/name（自动 mkdir，权限 0700）。"""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError("runtime_dir 只接受单级目录名")
    path = data_root() / name
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return path


def writable_kit_dir(src_dir) -> Path:
    """Tailscale 部署脚本目录的可写版本。

    源码运行时直接返回 ``src_dir``（保持 ``car/dist`` 布局不变）。冻结运行时
    ``car/`` 位于只读解包目录，而离线打包会把 ``dist/`` 写到 ``kit_dir`` 下，所以把
    脚本复制到 ``data_root()/car/`` 再交给 car_kit 使用（内容变化时才重拷）。
    """
    src = Path(src_dir)
    if not FROZEN:
        return src
    dst = data_root() / "car"
    dst.mkdir(parents=True, exist_ok=True)
    try:
        items = sorted(p for p in src.iterdir() if p.is_file())
    except OSError:
        return dst
    for item in items:
        target = dst / item.name
        try:
            if not target.exists() or target.read_bytes() != item.read_bytes():
                tmp = dst / f".{item.name}.{os.getpid()}.tmp"
                try:
                    shutil.copy2(item, tmp)
                    mode = 0o755 if item.suffix == ".sh" else 0o644
                    try:
                        os.chmod(tmp, mode)
                    except OSError:
                        pass
                    if target.exists():
                        try:
                            os.chmod(target, 0o644)
                        except OSError:
                            pass
                    os.replace(tmp, target)
                finally:
                    if tmp.exists():
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
        except OSError:
            pass
    return dst
