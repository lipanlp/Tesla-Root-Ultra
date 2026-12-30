"""车机补丁引擎的统一 SSH 传输层。

两条通道：
  * ``tunnel``    —— 默认。走 rootssh_kit 动态生成的密钥（rootssh_runtime/keys/id_tesla）
                     与回环端点 127.0.0.1:2200（反向 SSH 隧道，由「车机 Root SSH」页建立）。
  * ``tailscale`` —— 可选。走 Tailscale 网络里的车机主机（默认 root@tesla-mcu:22），
                     使用系统默认密钥或用户显式指定的私钥，known_hosts 记在
                     rootssh_runtime/known_hosts_patch（TOFU：首次接受，之后变更即拒绝）。

补丁模块里的所有车机读写都经由本模块：模块内不出现硬编码私钥、端口或主机。
测试时用任一实现了 ``run / run_ok / check`` 的对象替换活动传输即可（见 tests/test_patches.py）。
"""
from __future__ import annotations

import contextvars
import os
import platform
import re
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import rootssh_kit as rsk

MODES = ("tunnel", "tailscale")
DEFAULT_TAILSCALE_HOST = "tesla-mcu"
DEFAULT_SSH_PORT = 22
RESULT_MARKER = "__TRS_OK__"
OFFLINE_MSG = "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"

_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,253}$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_ENV_MODE = "TESLA_PATCH_TRANSPORT"
_ENV_HOST = "TESLA_PATCH_HOST"
_ENV_PORT = "TESLA_PATCH_SSH_PORT"


class TransportError(Exception):
    """可展示给用户的传输层错误。"""


@dataclass(frozen=True)
class Target:
    mode: str            # tunnel | tailscale
    host: str
    port: int
    user: str
    key: str = ""        # 仅本机路径；tunnel 模式恒为 rootssh_runtime/keys/id_tesla

    def public(self) -> dict:
        """可安全展示 / 写入日志的字段（不含私钥路径）。"""
        return {"mode": self.mode, "host": self.host, "port": self.port, "user": self.user}


# --------------------------------------------------------------------------- #
# 目标解析
# --------------------------------------------------------------------------- #
def tunnel_target() -> Target:
    """本地反向 SSH 隧道：密钥与端口都在调用时从 rootssh_kit 动态读取。"""
    keys = rsk.key_paths()
    return Target(mode="tunnel", host=rsk.TUNNEL_HOST, port=int(rsk.TUNNEL_PORT),
                  user=rsk.SSH_USER, key=str(keys["tesla"]))


def _validate_host(host: str) -> str:
    host = str(host or "").strip()
    if not _HOST_RE.match(host):
        raise TransportError("Tailscale 主机名无效：只能包含字母、数字、点、下划线和连字符，且不能以连字符开头")
    return host


def _validate_port(port) -> int:
    if port in (None, ""):
        return DEFAULT_SSH_PORT
    if isinstance(port, bool):
        raise TransportError("端口必须是 1–65535 的整数")
    try:
        value = int(port)
    except (TypeError, ValueError):
        raise TransportError("端口必须是 1–65535 的整数") from None
    if not 1 <= value <= 65535:
        raise TransportError("端口必须是 1–65535 的整数")
    return value


def tailscale_target(host: str = DEFAULT_TAILSCALE_HOST, port=None, key=None, user: str = "root") -> Target:
    host = _validate_host(host or DEFAULT_TAILSCALE_HOST)
    port = _validate_port(port)
    user = str(user or "root").strip()
    if not _USER_RE.match(user):
        raise TransportError("SSH 用户名无效")
    key_s = ""
    if key:
        candidate = Path(str(key)).expanduser()
        if not candidate.is_file():
            raise TransportError("指定的私钥文件不存在或不是普通文件")
        key_s = str(candidate)
    return Target(mode="tailscale", host=host, port=port, user=user, key=key_s)


def resolve_target(spec: dict | None = None) -> Target:
    """把 API / CLI 传来的目标描述解析成 Target。

    * 空 → 读环境变量 TESLA_PATCH_TRANSPORT / TESLA_PATCH_HOST / TESLA_PATCH_SSH_PORT，缺省 tunnel
    * mode=tunnel → 固定回环隧道（host/port/key/user 不接受外部覆盖）
    * mode=tailscale → host 默认 tesla-mcu，port 默认 22，key 可空（用系统默认密钥）
      · 特例：port=2222（工具自己的 sshd_tesla 端口）且未显式给 key 时，用 rootssh_kit 生成的
        id_tesla 密钥 —— 走「Tailscale IP + 2222 + id_tesla」，不依赖 tailnet 的 SSH ACL；
        22 端口则仍是 Tailscale SSH（需要 tailnet ACL 里有允许 root 的 ssh 规则）。
    """
    spec = spec if isinstance(spec, dict) else {}
    mode = str(spec.get("mode") or os.environ.get(_ENV_MODE) or "tunnel").strip().lower()
    if mode not in MODES:
        raise TransportError(f"未知的传输方式：{mode}（可选 tunnel / tailscale）")
    if mode == "tunnel":
        return tunnel_target()
    host = spec.get("host") or os.environ.get(_ENV_HOST) or DEFAULT_TAILSCALE_HOST
    port = spec.get("port")
    if port in (None, ""):
        port = os.environ.get(_ENV_PORT) or DEFAULT_SSH_PORT
    key = spec.get("key") or None
    if not key and _validate_port(port) == int(rsk.CAR_SSHD_PORT):
        # 2222 是本工具部署在车机上、只监听车机回环的 sshd_tesla；Tailscale userspace 转发会把它带到 tailnet IP:2222
        key = str(rsk.key_paths()["tesla"])
    return tailscale_target(str(host), port, key, str(spec.get("user") or "root"))


# --------------------------------------------------------------------------- #
# 传输实现
# --------------------------------------------------------------------------- #
def _null_dev() -> str:
    return "NUL" if platform.system() == "Windows" else "/dev/null"


def _find_exe(name: str) -> str:
    exe = shutil.which(name)
    if exe:
        return exe
    if platform.system() == "Windows":
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        candidate = Path(root) / "System32" / "OpenSSH" / f"{name}.exe"
        if candidate.exists():
            return str(candidate)
    raise TransportError(f"未找到 {name}：请确认本机已安装 OpenSSH 客户端（Windows 10/11 在 设置→可选功能 里启用）")



class Transport:
    """基于本机 OpenSSH 客户端的传输实现（无额外 Python 依赖）。"""

    def __init__(self, target: Target | None = None):
        self.target = target or resolve_target(None)

    # ---- 命令行拼装 ----
    def _options(self, port_flag: str = "-p") -> list[str]:
        t = self.target
        if t.mode == "tunnel":
            return [
                "-i", t.key, port_flag, str(t.port),
                "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={_null_dev()}",
                "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "LogLevel=ERROR",
            ]
        opts = [port_flag, str(t.port)]
        if t.key:
            opts += ["-i", t.key, "-o", "IdentitiesOnly=yes"]
        known = rsk.runtime_dir() / "known_hosts_patch"
        known_opt = f'UserKnownHostsFile="{known}"' if " " in str(known) else f"UserKnownHostsFile={known}"
        return opts + [
            "-o", "StrictHostKeyChecking=accept-new", "-o", known_opt,
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "LogLevel=ERROR",
        ]

    def _dest(self) -> str:
        return f"{self.target.user}@{self.target.host}"

    def describe(self) -> str:
        t = self.target
        if t.mode == "tunnel":
            return f"隧道 {t.user}@{t.host}:{t.port}（动态密钥 {t.key}）"
        return f"Tailscale {t.user}@{t.host}:{t.port}"

    def argv(self, cmd: str, exe: str | None = None) -> list[str]:
        """等价的 ssh 命令行（供需要自己 Popen 的调用方，例如 ③ 自定义命令的流式执行）。"""
        exe = exe or _find_exe("ssh")
        return [exe, *self._options("-p"), self._dest(), cmd]

    # ---- 执行 ----
    def run_bytes(self, cmd: str, timeout: float = 90, input_bytes: bytes | None = None):
        """执行远程命令，返回 (rc, stdout_bytes, stderr_bytes)。不抛异常。"""
        try:
            exe = _find_exe("ssh")
        except TransportError as exc:
            return 127, b"", str(exc).encode("utf-8")
        argv = [exe, *self._options("-p"), self._dest(), cmd]
        try:
            proc = subprocess.run(argv, input=input_bytes, capture_output=True, timeout=timeout)
            return proc.returncode, proc.stdout or b"", proc.stderr or b""
        except FileNotFoundError as exc:
            return 127, b"", f"未找到 ssh：{exc}".encode("utf-8")
        except subprocess.TimeoutExpired:
            return 124, b"", f"执行超时（{timeout:g} 秒，SSH 通道可能未连通）".encode("utf-8")
        except OSError as exc:
            return 126, b"", f"无法启动 ssh：{exc}".encode("utf-8")

    def run(self, cmd: str, timeout: float = 90):
        """执行远程命令，返回 (rc, stdout_text, stderr_text)。"""
        rc, out_b, err_b = self.run_bytes(cmd, timeout=timeout)
        return rc, out_b.decode("utf-8", "replace"), err_b.decode("utf-8", "replace")

    def run_ok(self, cmd: str, timeout: float = 90):
        """执行并要求返回码 0，返回 (ok, stdout, err)；err 在成功时为空串。"""
        rc, out, err = self.run(cmd, timeout=timeout)
        return rc == 0, out, ("" if rc == 0 else (err.strip() or f"rc={rc}"))

    def check(self, timeout: float = 8) -> bool:
        """通道可用性：远程执行 echo 并核对标记。"""
        ok, out, _ = self.run_ok(f"echo {RESULT_MARKER}", timeout=timeout)
        return ok and RESULT_MARKER in out

    def copy_from(self, remote_path: str, local_path, timeout: float = 300) -> dict:
        """把车机上的文件拉回本机（走同一条 SSH 通道流式读取，不依赖车机 sftp-server/scp）。"""
        remote_path = str(remote_path)
        if not remote_path.startswith("/") or any(c in remote_path for c in "\r\n\x00"):
            return {"ok": False, "msg": "远程路径必须是绝对路径"}
        rc, data, err_b = self.run_bytes("cat -- " + rsk.shq(remote_path), timeout=timeout)
        if rc != 0:
            err = err_b.decode("utf-8", "replace").strip()
            return {"ok": False, "msg": "拉取失败：" + (err[-300:] or f"ssh rc={rc}")}
        dst = Path(local_path)
        tmp = dst.with_name(f"{dst.name}.{os.getpid()}.tmp")
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            os.replace(tmp, dst)
        except OSError as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            return {"ok": False, "msg": f"写入本地文件失败：{exc}"}
        return {"ok": True, "path": str(dst), "size": len(data)}


# --------------------------------------------------------------------------- #
# 当前活动传输（线程 / 上下文隔离）
# --------------------------------------------------------------------------- #
_ACTIVE: contextvars.ContextVar = contextvars.ContextVar("tesla_patch_transport", default=None)
_DEFAULT: Transport | None = None


def get_default() -> Transport:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = Transport(resolve_target(None))
    return _DEFAULT


def set_default(transport) -> None:
    """设置进程级默认传输（测试 / CLI 用）；传 None 恢复按环境变量重建。"""
    global _DEFAULT
    _DEFAULT = transport


def current():
    active = _ACTIVE.get()
    return active if active is not None else get_default()


@contextmanager
def using(transport=None):
    """在 with 块内把活动传输设为 transport；None 表示沿用当前（最外层回落默认隧道）。

    这样嵌套调用（apply → apply_gui）里内层不传 transport 时不会把外层的选择覆盖掉。
    """
    if transport is None:
        yield current()
        return
    if isinstance(transport, Target):
        transport = Transport(transport)
    token = _ACTIVE.set(transport)
    try:
        yield transport
    finally:
        _ACTIVE.reset(token)


def add_cli_args(parser) -> None:
    parser.add_argument("--transport", choices=MODES, default=None,
                        help="tunnel=本地反向 SSH 隧道（默认）；tailscale=经 Tailscale 主机")
    parser.add_argument("--host", default=None, help="Tailscale 模式下车机主机名（默认 tesla-mcu）")
    parser.add_argument("--port", type=int, default=None, help="Tailscale 模式 SSH 端口（默认 22）")
    parser.add_argument("--key", default=None, help="Tailscale 模式使用的私钥文件（默认用系统密钥）")


def from_args(args) -> Transport:
    mode = getattr(args, "transport", None)
    if not mode:
        return Transport(resolve_target(None))
    spec = {"mode": mode}
    if mode == "tailscale":
        if getattr(args, "host", None):
            spec["host"] = args.host
        if getattr(args, "port", None):
            spec["port"] = args.port
        if getattr(args, "key", None):
            spec["key"] = args.key
    return Transport(resolve_target(spec))
