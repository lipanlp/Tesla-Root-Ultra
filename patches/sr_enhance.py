"""C 区：SR 显示增强（libApVizGodot + ap_visualization.zip）+ 路口鸟瞰（patches.sr_enhance）。

在车机上原地构建，不搬 155 MB 资源包：
  · lib：读 8 KB ELF 头（算段表布局）→ 车机上 cp 一份副本 → dd 打 28 处补丁
    （18 处 dd 补丁 + 10 处 hook）→ 追加段表页 + 代码页（base64，约 8 KB）；
  · zip：只读中央目录 + 4 个目标条目（shader + 三套配色）→ 本机改完把新压缩字节
    与头部字段 dd 写回副本，155 MB 不动；
  · apviz 全程照常跑，只在最后「停 → 换挂载 → 起」那几秒是断的。
启用前校验原版哈希（仅 2026.26.200.11）与相机区哈希（开路口鸟瞰时），不改任何字节先核对。
车机重启后挂载失效，需重跑。

只包含数据与构建逻辑；lane_smooth 已编译代码页、符号地址、路口鸟瞰决策块/跳板已并入本模块。

子命令：
  python3 -m patches.sr_enhance --status
  python3 -m patches.sr_enhance --preflight [--side 2]
  python3 -m patches.sr_enhance --apply [--side 2] [--no-restart]
  python3 -m patches.sr_enhance --revert
  python3 -m patches.sr_enhance --build --lib X --zip Y [--side 2]   （纯本地离线构建，不碰车机）
  --transport tailscale --host tesla-mcu 可切到 Tailscale 通道。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import struct
import sys
import zipfile
import zlib

from . import transport as tr

# ============================================================================
# 车道平滑：已编译代码页 + 符号地址 + 路口鸟瞰数据
# ============================================================================
# 代码页按 x86_64-linux-gnu / -ffreestanding -mavx -Oz 编译并链接到固定虚拟地址：
# .code 位于 0x280300、.state 位于 0x243aa0。固化成数据是为了让工具自带原版库即可
# 离线生成，不依赖 zig 工具链。只有原版库 SHA == ORIG_SHA 时才可用（换固件要重新核）。

ORIG_SHA = "2b302656634bd2acfbfc0e7c4e16c07c253bddf3503e00a7b60e6acda98faa6d"
PH = 0x280000          # 新段表所在页
CODE = 0x280300        # .code 虚拟地址
STATE = 0x243aa0       # .state 虚拟地址
STATE_SIZE = 143072
CODE_SIZE = 5648

SYMBOLS = {
    'weights': 0x28030b,
    'side': 0x280326,
    'ego': 0x280334,
    'ego_right': 0x28032c,
    'map_side': 0x280342,
    'gold': 0x280353,
    'second': 0x280371,
    'draw_frame': 0x280d33,
}

CODE_B64 = (
    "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"
    "AAAAAAA="
)


def code_bytes() -> bytes:
    return base64.b64decode(CODE_B64)


# ── 路口鸟瞰（keystone 汇编后固化为数据；运行时不需要 keystone）
# 0x141b10 的 129 字节决策块 + 0x142992 / 0x14193b 两处跳板；原版校验区
# 0x140540..0x141caf 的 SHA 为 CAMERA_HASH。side_min = 左右车道数之和的门限
# （2 或 3），只改代码块里 cmp dword [rax+0x2c84], N 的那一个立即数字节。
JUNC_HASH = "c632c862d35a48efeb0a9647298362e4e56553e7729424da1aba32e068a5bfc8"
JUNC_LO, JUNC_HI = 0x140540, 0x141caf
JUNC_VA = 0x141b10
JUNC_IMM = 22
JUNC_CODE_B64 = (
    "w0HGhWIbAAAASIuDCAcAAIO4hCwAAAJ8M8X6EIAoLAAAxfBXycX4LsF2IboAAMhBxfluysX4LsFz"
    "EkHGhWIbAAABvhMAAADpnQkAAIA9RtcPAADpMQ4AAEGA/AEPhB/6//+DvWz///8TD4QS+v//g7to"
    "GwAAEw+EBfr//+m0/f//"
)
JUNC_TRAMPOLINES = [
    (0x142992, "e97af1ffff9090"),
    (0x14193b, "e9280200009090909090"),
]
JUNC_NEW_SHA = "abfd2767deb40648d5a44ca13d1edcb7cdd85c99d646232eb8528c27f71dba72"


def junc_code(side_min=2):
    """路口鸟瞰决策块字节（side_min=2/3 只改立即数字节）。"""
    if side_min not in (2, 3):
        raise ValueError("side_min 只能是 2 或 3")
    b = bytearray(base64.b64decode(JUNC_CODE_B64))
    b[JUNC_IMM] = side_min
    return bytes(b)


def junc_writes(side_min=2):
    """[(file_off, bytes)]：三块写入（file_off = va - 0x1000）。"""
    out = [(JUNC_VA - 0x1000, junc_code(side_min))]
    for va, hexb in JUNC_TRAMPOLINES:
        out.append((va - 0x1000, bytes.fromhex(hexb)))
    return out


# ============================================================================
# SR 增强：车机侧常量 / 补丁表 / 构建逻辑
# ============================================================================
CM = "/var/car-menu"
LIB = "/usr/tesla/UI/lib/libApVizGodot.so.1.0.0"
ZIP = "/usr/tesla/UI/assets/ap_visualization.zip"
CA = CM + "/libApVizGodot.patch"
CZ = CM + "/ap_visualization.patch"
NA = CM + "/libApVizGodot.new"
NZ = CM + "/ap_visualization.new"
SVC = "apviz"
XPIN = "/sys/kernel/security/xpin/enforce"

CODE_SIZE, STATE_SIZE = CODE_SIZE, STATE_SIZE
LIB_NEW_SIZE = CODE + CODE_SIZE          # 2 627 856
ZIP_NEW_SIZE = 162966704                 # 参考产物的尺寸

ORIG_LIB = "2b302656634bd2acfbfc0e7c4e16c07c253bddf3503e00a7b60e6acda98faa6d"
ORIG_ZIP = "c87b77f94d0cb5871e52e81ac01ff29b68f5fd1f41a77a7e33fe004ced9eabf0"
# 参考产物的哈希（对账用：zlib 版本不同会让 zip 字节略有差异，不硬性要求）
NEW_LIB = "cd80f22434d5922971b8c1aad18a90baf776e4a26618845fba998fe38c0a624b"
NEW_ZIP = "c03c44875e2a05d2a00d4e99fad0d77129499fb23cba277245d37e66726dacd9"

# dd 补丁表（文件偏移 + 原字节 + 新字节）
DDPATCH = [
    ("20 showBev",   1439984, "80bf492c000000c5f857c074", "b80000803f660f6ec0c39090"),
    ("22 C1a",       1353217, "0f97c2", "b20190"),
    ("22 C1b",       1353220, "83f001", "83c801"),
    ("23 C2",        1670048, "0f869d000000", "e99e00000090"),
    ("24 D",         1473216, "e80b37f3ff", "c5f857c090"),
    ("25 B1",        1582881, "743d", "9090"),
    ("25 B2",        2049900, "83f001", "31c090"),
    ("25 B3",        2049950, "0f84ac040000", "909090909090"),
    ("25 B4",        1968243, "7529", "9090"),
    ("25 B5",        2246032, "740a", "9090"),
    ("25 B6",        2245214, "0fb60573e60100", "b8010000009090"),
    ("26 cam1",      577496, "000000000000fc3f", "6666666666660040"),
    ("26 cam2",      577600, "000000000000f43f", "9a9999999999f53f"),
    ("26 cam3",      577384, "000000000000f83f", "333333333333fb3f"),
    ("28 Y1",        1928631, "742d", "eb2d"),
    ("32 truck",     2251260, "0f845e030000", "909090909090"),
    ("33 gate1",     1478682, "7624", "9090"),
    ("33 gate2",     1478749, "7621", "9090"),
]

# hook 点（虚拟地址, 原字节, 代码页符号, 是否 jmp, 调用后要补回的
# 原指令）。weights 那处必须补回 `mov rdi,[r15+0x708]`（reload scene）—— start_frame
# 返回时 rdi 已被它当临时寄存器用过，不补回去后面那次调用会拿野指针访问内存 → 崩。
HOOKS = [
    (0x14b2f0, "415741564155", "draw_frame", True, ""),
    (0x14b50f, "e8bc0ef5ff498bbf08070000c5fa11442478e8ba0ef5ff498bbf08070000c5fa11442454",
     "weights", False, "498bbf08070000"),
    (0x14b8df, "c5f828d3ffd0", "side", False, ""),
    (0x14c29a, "c5f828d3ffd0", "side", False, ""),
    (0x14c0d4, "c5fa7e4c242841ffd3", "ego", False, ""),
    (0x14c11c, "c5fa7e4c241841ffd3", "ego_right", False, ""),
    (0x14ca5c, "4c89fe41ffd2", "map_side", False, ""),
    (0x14cdaf, "4c89fe41ffd2", "map_side", False, ""),
    (0x1896f0, "488bbe08070000", "gold", False, ""),
    (0x189792, "c5f8292424", "second", False, ""),
]

# 关键字节表：落位后回读自检
KEYCHECKS = [
    (1439984, 12, "b80000803f660f6ec0c39090"),   # #20 showBev
    (1473216, 5, "c5f857c090"),                 # #24 laneHealth
    (1607408, 7, "e85e6c0f009090"),             # gold hook
    (2251260, 6, "909090909090"),               # #32 truck
    (1478682, 2, "9090"),                       # #33 gate1
    (1478749, 2, "9090"),                       # #33 gate2
]

# 路口鸟瞰（side_min=2/3）的 4 处关键字节：决策块头、决策块里的立即数、两处跳板
JUNC_KEYHEAD = "c341c685621b0000"


def _keylist(side=2):
    """基础 6 处 + 路口鸟瞰 4 处（side=0 时不含）。"""
    ks = list(KEYCHECKS)
    if side:
        off = JUNC_VA - 0x1000
        ks += [(off, 8, JUNC_KEYHEAD),
               (off + JUNC_IMM, 1, "%02x" % side),
               (0x141992, 3, "e97af1"),
               (0x14093b, 5, "e928020000")]
    return ks


SHADER_KEY = "shaders/spline_segment.shader"
SKIN_RE = r"skins/m3_(day|night|daydark)_colors\.tres"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def q(s):
    return "'" + s.replace("'", "'\\''") + "'"


def tunnel_up():
    return tr.current().check(timeout=10)


def ssh_ok(cmd, timeout=90):
    return tr.current().run_ok(cmd, timeout=timeout)


# ---------------------------------------------------------------- 写入表（纯本地算）

def _records():
    """[(name, off, old, new)]：先 18 处 dd 补丁，后 10 处 hook，old/new 等长。"""
    recs = []
    for name, off, oldhex, newhex in DDPATCH:
        old, new = bytes.fromhex(oldhex), bytes.fromhex(newhex)
        if len(old) != len(new):
            raise ValueError("%s 的 old/new 长度不等" % name)
        recs.append((name, off, old, new))
    for va, expect_hex, name, jump, after in HOOKS:
        src = bytes.fromhex(expect_hex)
        to = SYMBOLS[name]
        dst = (b"\xe9" if jump else b"\xe8") + struct.pack("<i", to - va - 5) + bytes.fromhex(after)
        if len(dst) > len(src):
            raise ValueError("hook %s 太长：%d > %d" % (name, len(dst), len(src)))
        recs.append((name, va - 0x1000, src, dst + b"\x90" * (len(src) - len(dst))))
    return recs


def _elf_writes(head, size):
    """原版 ELF 头（≥8 KB）+ 文件长度 → 新段表 / 代码页写入 [(off, bytes)]。
    约束与参考构建逻辑一致，不符就抛错（换固件时不会改坏文件）。"""
    if len(head) < 64 or head[:4] != b"\x7fELF" or head[4] != 2:
        raise ValueError("不是 64 位 ELF")
    e_phoff = struct.unpack_from("<Q", head, 32)[0]
    e_phentsize, e_phnum = struct.unpack_from("<HH", head, 54)
    ph = struct.Struct("<IIQQQQQQ")
    if e_phentsize != ph.size:
        raise ValueError("e_phentsize=%d 不是预期值" % e_phentsize)
    if e_phoff + e_phnum * ph.size > len(head):
        raise ValueError("段表超出已取回的头部（%d 字节）" % len(head))
    if e_phnum <= 0:
        raise ValueError("ELF 没有程序头（e_phnum=0）")
    headers = [list(ph.unpack_from(head, e_phoff + i * ph.size)) for i in range(e_phnum)]
    hsize = (e_phnum + 1) * ph.size
    if not (size < PH and PH + hsize <= CODE and 0 < STATE_SIZE <= PH - STATE):
        raise ValueError("段表/代码页布局超出预期（文件 %d 字节）" % size)
    headers[0][2:7] = [PH, PH, PH, hsize, hsize]
    rw = [h for h in headers if h[0] == 1][-1]
    if rw[1] != 6:
        raise ValueError("最后一个 PT_LOAD 不是 RW")
    if rw[3] + rw[6] != STATE:
        raise ValueError("RW 段尾 0x%x 与 .state 0x%x 不符" % (rw[3] + rw[6], STATE))
    rw[6] += STATE_SIZE
    headers.append([1, 5, PH, PH, PH, CODE + CODE_SIZE - PH, CODE + CODE_SIZE - PH, 4096])
    table = b"".join(ph.pack(*h) for h in headers)
    return [(32, struct.pack("<Q", PH)),
            (56, struct.pack("<H", e_phnum + 1)),
            (PH, table),
            (CODE, code_bytes())]


def _junc_check_region(buf):
    """原版相机区（0x140540..0x141caf）哈希必须等于 CAMERA_HASH。buf 是整库或该区字节。"""
    return sha(buf) == JUNC_HASH


def build_lib(stock, side=2):
    """原版 libApVizGodot → SR 增强后的字节（side=0 不含路口鸟瞰）。返回 (bytes, log)。"""
    if sha(stock) != ORIG_LIB:
        raise ValueError("原版库哈希不符（需要 2026.26.200.11）：%s" % sha(stock)[:16])
    lo, hi = JUNC_LO, JUNC_HI   # 这是对字节数组切片：文件偏移，不减 0x1000
    if not _junc_check_region(stock[lo:hi]):
        raise ValueError("原版相机区哈希不符（固件版本不对？）：%s" % sha(stock[lo:hi])[:16])
    d = bytearray(stock)
    log = []
    for name, off, old, new in _records():
        cur = bytes(d[off:off + len(old)])
        if cur == new:
            log.append("%s 已打过" % name)
            continue
        if cur != old:
            raise ValueError("%s@%d 原字节不符：期望 %s 实得 %s"
                             % (name, off, old.hex(), cur.hex()))
        d[off:off + len(new)] = new
        log.append("%s ok" % name)
    writes = _elf_writes(bytes(d[:8192]), len(d))
    need = max(o + len(b) for o, b in writes)
    if len(d) < need:
        d.extend(bytes(need - len(d)))
    for o, blob in writes:
        d[o:o + len(blob)] = blob
    if side:
        for off, blob in junc_writes(side):
            d[off:off + len(blob)] = blob
        log.append("路口鸟瞰 side_min=%d（3 块）" % side)
    log.append("代码页 %d 字节；hook %d 处；产物 %d 字节" % (CODE_SIZE, len(HOOKS), len(d)))
    return bytes(d), log


# ---------------------------------------------------------------- 资源包（纯本地）

def _shading(shader):
    """shader 改写逻辑（原样移植）。"""
    begin = shader.index(b"vec3 point(")
    end = shader.index(b"vec3 worldPos", begin)
    new = shader[:begin] + b"""
const float rim=0.35;
void vertex() {
    float lat=VERTEX.x;
    float lon=VERTEX.z+0.5;
    vec3 e=c2-c1;
    vec3 a=c1d+c2d-2.0*e;
    vec3 q=e-c1d-a;
    vec3 p=c1+lon*(c1d+lon*(q+lon*a));
    vec2 t=(c1d+lon*(2.0*q+3.0*lon*a)).xy;
    if(length(t)<0.0001) t=e.xy;
    t=length(t)>0.0001?normalize(t):vec2(1.0,0.0);
    v_uv=vec2(lat,dot(p.xy,t));
    float b=WORLD_MATRIX[3].x;
    if(abs(abs(b)-0.175)>0.001) b=0.0;
    vec2 w=t*(lat*u_weight+b)-vec2(b,0.0);
    if(u_dashed < -6.0) {
        float hw=mix(-6.0-u_dashed,4.0*color.r,lon);
        w=vec2(lat*hw,0.0);
        v_uv.y=1.0-smoothstep(3.0,4.0,hw)*(1.0-smoothstep(0.6,0.9,abs(t.x)));
        if(abs(lon-0.5)>0.499)
            p.xy+=(2.0*lon-1.0)*rim*vec2(1.0,t.y/max(t.x,0.35));
    }
    v_pos=vec4(w.x-p.y,-p.z,-p.x-w.y,1.0);
    """ + shader[end:]
    begin = new.index(b"float factor = smoothstep(")
    end = new.index(b"float feather", begin)
    new = new[:begin] + b"""
    float alpha=1.0;
    if(u_dashed > -1.0) {
        float cut=u_dashed*(1.0-smoothstep(-1.0,-0.5,u_dashed));
        alpha=smoothstep(-0.08,0.08,sin(v_uv.y*0.5+u_distance)-cut);
    }
    """ + new[end:]
    new = new.replace(b"ALPHA = clamp(", b"""
    if (u_dashed < -6.0) {
        float x=abs(v_uv.x);
        feather=v_uv.y*(1.0-0.16*x*x)*(1.0-smoothstep(0.90,1.0,x));
    }
    float z=-v_pos.z;
    float d=clamp(u_span.y/0.97,1.0,200.0);
    float fade=1.0-smoothstep(0.2*d,d,z);
    if(z<0.0 && u_span.y!=0.0) fade=1.0-z/u_span.y;
    float opacity=clamp(""")
    new = new.replace(b"(1.0-(-v_pos.z/u_span.y))", b"fade")
    new = new.replace(b"ALBEDO = color.rgb;", b"""
    if(u_dashed < -6.0){
        float f=smoothstep(-rim,rim,z-c1.x)-smoothstep(-rim,rim,z-c2.x);
        if(f<1.0) opacity=1.0-pow(1.0-opacity,f);
    }
    ALPHA=opacity;
    ALBEDO = (u_dashed < -6.0) ? vec3(color.g) : color.rgb;""")
    new = re.sub(rb"//[^\n]*", b"", new)
    return b"\n".join(i.strip() for i in new.splitlines() if i.strip())


def _palette(src, theme):
    colors = (("0.03137", "0.70"), ("0", "0.50")) if theme == "day" else \
             (("0.96078", "1"), ("0.85490", "1"))
    text = src.decode()
    for name, (v, a) in zip(("disengaged", "unavailable"), colors):
        text, n = re.subn(r"(?m)^lane_line_" + name + r" = Color\(.*?\)",
                          "lane_line_" + name + " = Color( " + v + ", " + v + ", "
                          + v + ", " + a + " )", text)
        if n != 1:
            raise ValueError("配色条目没找到：%s" % name)
    return text.replace(", ", ",").replace(" = ", "=").replace("( ", "(").replace(" )", ")").encode()


def _zip_transform(name, raw):
    """按条目名选改写：shader 走 _shading，三套配色走 _palette。"""
    if name == SHADER_KEY:
        return _shading(raw)
    m = re.fullmatch(SKIN_RE, name)
    if m:
        return _palette(raw, m.group(1))
    raise ValueError("不在改动清单里的条目：%s" % name)


def build_zip(stock):
    """原版 ap_visualization.zip → 改 shader + 三套配色。返回 (bytes, log)。纯本地。"""
    if sha(stock) != ORIG_ZIP:
        raise ValueError("原版 zip 哈希不符（需要 2026.26.200.11）：%s" % sha(stock)[:16])
    z = zipfile.ZipFile(io.BytesIO(stock))
    test = bytearray(stock)
    pos = z.start_dir
    changed, log = {}, []
    for e in z.infolist():
        cd = pos
        pos += 46 + sum(struct.unpack_from("<3H", stock, cd + 28))
        m = re.fullmatch(SKIN_RE, e.filename)
        if e.filename != SHADER_KEY and not m:
            continue
        new = _zip_transform(e.filename, z.read(e))
        changed[e.filename] = new
        off = e.header_offset
        start = off + 30 + sum(struct.unpack_from("<HH", stock, off + 26))
        packed = zlib.compress(new, 9)[2:-4]
        if len(packed) > e.compress_size:
            raise ValueError("%s 压缩后比原版还大，无法原地替换" % e.filename)
        crc = zlib.crc32(new)
        struct.pack_into("<III", test, off + 14, crc, len(packed), len(new))
        struct.pack_into("<III", test, cd + 16, crc, len(packed), len(new))
        test[start:start + len(packed)] = packed
        log.append("%s %d B" % (e.filename, len(packed)))
    with zipfile.ZipFile(io.BytesIO(bytes(test))) as ck:
        bad = ck.testzip()
        if bad:
            raise ValueError("重建后的 zip 校验失败：%s" % bad)
        for f, n in changed.items():
            if ck.read(f) != n:
                raise ValueError("重建后 %s 内容不符" % f)
    log.append("zip 重建 %d 个文件" % len(changed))
    return bytes(test), log


# ---------------------------------------------------------------- 车机侧：读

def _junc_state():
    """读决策块前 23 字节 + 两处跳板，判断路口鸟瞰是否打上（返回 (0/2/3, 原始串)）。"""
    cmd = ("echo __J__; echo J0 $(od -An -tx1 -j %d -N 23 %s 2>/dev/null | tr -d ' \\n'); "
           "echo J1 $(od -An -tx1 -j %d -N 7 %s 2>/dev/null | tr -d ' \\n'); "
           "echo J2 $(od -An -tx1 -j %d -N 10 %s 2>/dev/null | tr -d ' \\n'); echo __E__"
           % (JUNC_VA - 0x1000, LIB, 0x141992, LIB, 0x14093b, LIB))
    ok, o, e = ssh_ok(cmd, timeout=60)
    if not ok or "__J__" not in (o or ""):
        return 0, ""
    body = o.split("__J__", 1)[1].split("__E__", 1)[0]
    d = {}
    for line in body.splitlines():
        p = line.split()
        if len(p) == 2 and p[0] in ("J0", "J1", "J2"):
            d[p[0]] = p[1].lower()
    j0 = d.get("J0", "")
    if not j0.startswith(JUNC_KEYHEAD) or len(j0) < 2 * (JUNC_IMM + 1):
        return 0, j0
    if d.get("J1", "")[:6] != "e97af1" or d.get("J2", "")[:10] != "e928020000":
        return 0, j0
    try:
        sm = int(j0[2 * JUNC_IMM:2 * JUNC_IMM + 2], 16)
    except ValueError:
        return 0, j0
    return (sm if sm in (2, 3) else 0), j0


def _stat_raw():
    """一次 ssh 拿尺寸 / 哈希 / 挂载 / 服务 / xpin。返回 dict 或 None。"""
    cmds = [
        "echo __B__",
        'echo "SZ $(stat -c %%s %s 2>/dev/null)"' % LIB,
        'echo "SZ2 $(stat -c %%s %s 2>/dev/null)"' % ZIP,
        'echo "SH1 $(sha256sum %s 2>/dev/null | cut -d\' \' -f1)"' % LIB,
        'echo "SH2 $(sha256sum %s 2>/dev/null | cut -d\' \' -f1)"' % ZIP,
        'echo "MTA $(awk -v t=%s \'$2==t\' /proc/mounts 2>/dev/null | wc -l)"' % LIB,
        'echo "MTB $(awk -v t=%s \'$2==t\' /proc/mounts 2>/dev/null | wc -l)"' % ZIP,
        'echo "SV $(sv status %s 2>/dev/null | head -1)"' % SVC,
        'echo "XP $(cat %s 2>/dev/null || echo NA)"' % XPIN,
        "echo __E__",
    ]
    ok, o, e = ssh_ok("; ".join(cmds), timeout=60)
    if not ok or "__B__" not in (o or ""):
        return None, (e or "无输出")
    body = o.split("__B__", 1)[1].split("__E__", 1)[0]
    d = {}
    for line in body.splitlines():
        line = line.strip()
        if not line or " " not in line:
            continue
        k, _, v = line.partition(" ")
        if k in ("SZ", "SZ2", "SH1", "SH2", "MTA", "MTB", "SV", "XP"):
            d[k] = v.strip()
    return d, ""


def _read(path, off, length, timeout=300):
    """读车机上 path 的 [off, off+length)（tail -c +N | head -c M | base64）。"""
    cmd = "tail -c +%d %s 2>/dev/null | head -c %d | base64 | tr -d '\\n'" % (off + 1, path, length)
    ok, o, e = ssh_ok(cmd, timeout=timeout)
    if not ok:
        return None, (e or "读取失败")
    try:
        return base64.b64decode((o or "").strip()), ""
    except Exception as ex:
        return None, "base64 解码失败：%s" % ex


def _zip_cd():
    """读 zip 的 EOCD 与中央目录。返回 ({name: dict}, err)。
    注意 CD 里的相对头偏移只是「CD 内偏移」，写回时要加 cd_off。"""
    st, err = _stat_raw()
    if err:
        return None, err
    size = int(st.get("SZ2") or 0)
    if size <= 0:
        return None, "车机上找不到 %s" % ZIP
    tlen = min(size, 65557)
    tail, err = _read(ZIP, size - tlen, tlen)
    if err:
        return None, "读 zip 尾部失败：%s" % err
    i = tail.rfind(b"PK\x05\x06")
    if i < 0:
        return None, "找不到 zip EOCD（zip 不是普通格式？）"
    cd_size, cd_off = struct.unpack_from("<II", tail, i + 12)
    if cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:
        return None, "zip 是 zip64，本工具未支持"
    if cd_off + cd_size > size:
        return None, "zip 中央目录越界（%d+%d > %d）" % (cd_off, cd_size, size)
    cd, err = _read(ZIP, cd_off, cd_size)
    if err:
        return None, "读 zip 中央目录失败：%s" % err
    if len(cd) != cd_size:
        return None, "中央目录长度不符：%d != %d" % (len(cd), cd_size)
    out, p = {}, 0
    while p + 46 <= len(cd) and cd[p:p + 4] == b"PK\x01\x02":
        (_vm, _vn, flags, method, _mt, _md, crc, csize, usize,
         nlen, elen, clen, _disk, _ia, _ea, rel) = struct.unpack_from(
            "<HHHHHHIIIHHHHHII", cd, p + 4)
        name = cd[p + 46:p + 46 + nlen].decode("utf-8", "replace")
        out[name] = {"cd": cd_off + p, "lho": rel, "csize": csize, "usize": usize,
                     "crc": crc, "flags": flags, "method": method, "cd_off": cd_off}
        p += 46 + nlen + elen + clen
    if not out:
        return None, "中央目录里没解析出任何条目"
    return out, ""


def _status():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"}
    st, err = _stat_raw()
    if st is None:
        return {"ok": False, "msg": "读取车机状态失败：%s" % err}
    nl = int(st.get("MTA") or 0)
    nz = int(st.get("MTB") or 0)
    jside, _jraw = _junc_state()
    return {"ok": True, "flags": {
        "lib_present": bool(st.get("SZ")),
        "zip_present": bool(st.get("SZ2")),
        "md_lib": nl > 0,
        "md_zip": nz > 0,
        "svc": "run:" in (st.get("SV") or ""),
        "xpin_off": st.get("XP") == "0",
        "orig_lib_exposed": st.get("SH1") == ORIG_LIB,
        "orig_zip_exposed": st.get("SH2") == ORIG_ZIP,
        "junc": jside in (2, 3),
    }, "raw": {"lib_sha": (st.get("SH1") or "")[:16],
               "junc_side": jside,
               "zip_sha": (st.get("SH2") or "")[:16],
               "lib_size": st.get("SZ") or "", "zip_size": st.get("SZ2") or "",
               "layers_lib": nl, "layers_zip": nz,
               "sv": st.get("SV") or ""}}


# ---------------------------------------------------------------- 车机侧：写

def _dd(path, off, blob):
    b64 = base64.b64encode(blob).decode("ascii")
    return ("printf '%%s' %s | base64 -d | dd of=%s bs=1 seek=%d conv=notrunc 2>/dev/null"
            % (q(b64), path, off))


def _run_dd(path, writes, chunk=12000):
    """把 [(off, blob)] 分批（每批命令行 ≤ chunk 字符）dd 进车机上的 path。"""
    batches, cur, n = [], [], 0
    for off, blob in writes:
        c = _dd(path, off, blob)
        if cur and n + len(c) > chunk:
            batches.append("; ".join(cur))
            cur, n = [], 0
        cur.append(c)
        n += len(c)
    if cur:
        batches.append("; ".join(cur))
    for i, line in enumerate(batches):
        ok, o, e = ssh_ok(line + "; echo __W__", timeout=240)
        if not ok or "__W__" not in (o or ""):
            return False, "第 %d/%d 批失败：%s" % (i + 1, len(batches), (e or "无输出")[:160])
    return True, "%d 批 / %d 处" % (len(batches), len(writes))


def _clear_layers():
    """普通 umount 逐层清 LIB / ZIP 上的绑定层。返回 (层数剩余, lib_sha, zip_sha, err)。"""
    cmd = ("for t in %s %s; do n=$(awk -v t=$t '$2==t' /proc/mounts | wc -l); "
           "while [ \"$n\" -gt 0 ]; do umount $t || break; n=$((n-1)); done; done; "
           "echo LAYERS $(awk -v a=%s -v b=%s '$2==a||$2==b' /proc/mounts | wc -l); "
           "echo STOCK $(sha256sum %s 2>/dev/null | cut -d' ' -f1) "
           "$(sha256sum %s 2>/dev/null | cut -d' ' -f1)"
           % (LIB, ZIP, LIB, ZIP, LIB, ZIP))
    ok, o, e = ssh_ok(cmd, timeout=180)
    if not ok:
        return -1, "", "", (e or "清层失败")[:160]
    nl, hl, hz = -1, "", ""
    for line in (o or "").splitlines():
        p = line.split()
        if p[:1] == ["LAYERS"] and len(p) >= 2:
            nl = int(p[1])
        elif p[:1] == ["STOCK"] and len(p) >= 3:
            hl, hz = p[1], p[2]
    return nl, hl, hz, ""


def _svc_restart(wait=6):
    ok, o, e = ssh_ok("sv restart %s 2>/dev/null; sleep %d; sv status %s 2>/dev/null | head -1"
                      % (SVC, wait, SVC), timeout=120)
    return ok, (o or e).strip()


def _svc_status():
    ok, o, e = ssh_ok("sv status %s 2>/dev/null | head -1" % SVC, timeout=30)
    return (o or e).strip()


def _sha_of(path):
    ok, o, e = ssh_ok("sha256sum %s 2>/dev/null | cut -d' ' -f1" % path, timeout=60)
    return (o or "").strip()


def _zip_plan():
    """读车机 zip 的 4 个目标条目 → 本机改写 → 返回 dd 写入表 [(off, bytes)] 与日志。
    只搬每个条目的压缩数据（shader ~几 KB，三份 tres 各几百 B）。"""
    cd, err = _zip_cd()
    if err:
        return None, None, err
    names = [SHADER_KEY] + [n for n in cd if re.fullmatch(SKIN_RE, n)]
    writes, info = [], []
    for name in names:
        e = cd.get(name)
        if not e:
            return None, None, "zip 里找不到 %s" % name
        if e["flags"] & 0x08:
            return None, None, "%s 带 data descriptor 标志，未支持" % name
        if e["method"] != 8:
            return None, None, "%s 压缩方式 %d 未支持（仅支持 deflate=8）" % (name, e["method"])
        lho, err = _read(ZIP, e["lho"], 30)
        if err:
            return None, None, "读 %s 本地头失败：%s" % (name, err)
        if len(lho) != 30 or lho[:4] != b"PK\x03\x04":
            return None, None, "%s 本地头签名不对（lho=%d）" % (name, e["lho"])
        nlen, elen = struct.unpack_from("<HH", lho, 26)
        start = e["lho"] + 30 + nlen + elen
        packed, err = _read(ZIP, start, e["csize"])
        if err:
            return None, None, "读 %s 压缩数据失败：%s" % (name, err)
        if len(packed) != e["csize"]:
            return None, None, "%s 压缩数据长度不符：%d != %d" % (name, len(packed), e["csize"])
        try:
            raw = packed if e["method"] == 0 else zlib.decompress(packed, -15)
        except Exception as ex:
            return None, None, "%s 解压失败：%s" % (name, ex)
        if zlib.crc32(raw) != e["crc"]:
            return None, None, "%s 原 CRC 不符（读到的数据不对）" % name
        new = _zip_transform(name, raw)
        npk = zlib.compress(new, 9)[2:-4]
        if len(npk) > e["csize"]:
            return None, None, "%s 压缩后比原版还大（%d > %d）" % (name, len(npk), e["csize"])
        crc = zlib.crc32(new)
        writes.append((e["lho"] + 14, struct.pack("<III", crc, len(npk), len(new))))
        writes.append((e["cd"] + 16, struct.pack("<III", crc, len(npk), len(new))))
        writes.append((start, npk))
        info.append("%s %d→%d B" % (name, e["csize"], len(npk)))
    return writes, info, ""


def _keycheck(path=LIB, side=0):
    """回读关键字节（基础 6 处 + 路口鸟瞰 4 处）。返回 (ok, [str])。"""
    keys = _keylist(side)
    cmds = ["echo __K__"]
    for off, n, _exp in keys:
        cmds.append("echo K %d $(od -An -tx1 -j %d -N %d %s 2>/dev/null | tr -d ' \\n')"
                    % (off, off, n, path))
    cmds.append("echo __E__")
    ok, o, e = ssh_ok("; ".join(cmds), timeout=60)
    if not ok or "__K__" not in (o or ""):
        return False, ["回读失败：%s" % ((e or "无输出")[:120])]
    body = o.split("__K__", 1)[1].split("__E__", 1)[0]
    got = {}
    for line in body.splitlines():
        p = line.split()
        if len(p) == 3 and p[0] == "K" and p[1].isdigit():
            got[int(p[1])] = p[2].lower()
    lines, allok = [], True
    for off, _n, exp in keys:
        g = got.get(off, "")
        good = (g == exp)
        allok = allok and good
        lines.append("%s %d %s" % ("ok" if good else "BAD", off, g or "?"))
    return allok, lines


# ---------------------------------------------------------------- 启用 / 回滚

def _fail(steps, msg):
    return {"ok": False, "msg": msg, "steps": steps}


def _apply(do_restart=True, side=2):
    """一键启用。**构建全程 apviz 照常跑**，只有最后换挂载那几秒是停的。
    side = 路口鸟瞰门限（左右车道数之和 2 或 3）；0 = 不开路口鸟瞰。"""
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"}
    steps = []

    def step(name, ok, detail=""):
        steps.append({"step": name, "ok": bool(ok), "detail": str(detail)[:200]})

    st, err = _stat_raw()
    if st is None:
        return _fail(steps, "读取车机状态失败：%s" % err)
    if not st.get("SZ"):
        return _fail(steps, "车机上找不到 %s" % LIB)
    if not st.get("SZ2"):
        return _fail(steps, "车机上找不到 %s" % ZIP)
    size = int(st["SZ"])
    step("读取现状", True, "lib %d B / zip %d B" % (size, int(st["SZ2"])))

    # 1) 清掉旧挂载层（只有真挂过才需要停 apviz；必须 sv stop 而非 restart，否则 umount EBUSY）
    nl = int(st.get("MTA") or 0)
    nz = int(st.get("MTB") or 0)
    if nl or nz:
        ok, o, e = ssh_ok("sv stop %s 2>/dev/null; sleep 2; echo stopped" % SVC, timeout=30)
        step("旧挂载在 → 停 apviz 清层", ok, (o or e).strip()[:120])
    nl2, hl, hz, cerr = _clear_layers()
    if cerr:
        step("清旧挂载", False, cerr)
        if nl or nz:
            _svc_restart(wait=2)
        return _fail(steps, "清旧挂载失败：%s" % cerr)
    step("清旧挂载", True, "剩余层 %d" % nl2)
    if hl != ORIG_LIB or hz != ORIG_ZIP:
        step("核对原版哈希", False, "lib %s / zip %s" % (hl[:16], hz[:16]))
        if nl or nz:
            _svc_restart(wait=2)
        return _fail(steps, "清完挂载后文件不是原版哈希（lib %s / zip %s）—— 车机上已被改过，"
                            "先手工核对，本工具不会盲改" % (hl[:16], hz[:16]))
    step("核对原版哈希", True, "lib / zip 都是原版")

    # 清层后重读尺寸：清层前看到的是被挂载覆盖后的尺寸（上一次已打过补丁的 2,627,856），
    # 拿它去套原版 ELF 的布局约束必然失败 → 重复点「一键启用」永远过不去。
    st, err = _stat_raw()
    if st is None or not st.get("SZ"):
        return _fail(steps, "重读车机状态失败：%s" % (err or "无尺寸"))
    size = int(st["SZ"])
    zip_size0 = int(st.get("SZ2") or 0)
    step("清层后重读尺寸", True, "lib %d B / zip %d B" % (size, zip_size0))

    # 2) 只读地算写入表：ELF 头 8 KB + zip 中央目录 + 4 个条目
    try:
        head, herr = _read(LIB, 0, 8192, timeout=120)
        if herr:
            step("读取 ELF 头", False, herr)
            return _fail(steps, "读取 ELF 头失败：%s" % herr)
        lib_w = _elf_writes(head, size)
    except Exception as ex:
        step("解析 ELF 结构", False, ex)
        return _fail(steps, "ELF 结构不符合预期：%s" % ex)

    # 路口鸟瞰要改相机区（0x140540..0x141caf）——先回读这一小段（约 6 KB）核对
    # CAMERA_HASH，不吻合就说明固件版本不对，此时还没动任何字节。
    if side:
        cam, cerr = _read(LIB, JUNC_LO, JUNC_HI - JUNC_LO, timeout=120)
        if cerr:
            step("回读相机区", False, cerr)
            return _fail(steps, "回读相机区失败：%s" % cerr)
        if len(cam) != JUNC_HI - JUNC_LO or not _junc_check_region(cam):
            step("核对相机区哈希", False, sha(cam)[:16] if cam else "空")
            return _fail(steps, "相机区哈希不符（期望 %s，实得 %s）—— 固件版本不对，未改任何字节"
                                % (JUNC_HASH[:16], (sha(cam)[:16] if cam else "空")))
        step("核对相机区哈希", True, "6 KB 与 CAMERA_HASH 一致")

    zw, zinfo, zerr = _zip_plan()
    if zerr:
        step("解析 zip 条目", False, zerr)
        return _fail(steps, "解析 zip 失败：%s" % zerr)
    step("算写入表", True, "ELF 头 8 KB；zip 4 个条目：%s" % "; ".join(zinfo))

    # 3) 车机上克隆两份副本（拷的是原版，此刻 apviz 还在跑）
    ok, o, e = ssh_ok("mkdir -p %s; cp -f %s %s && chmod 644 %s && "
                      "cp -f %s %s && chmod 644 %s && echo COPIED"
                      % (CM, LIB, NA, NA, ZIP, NZ, NZ), timeout=180)
    step("车机上克隆副本", ok and "COPIED" in (o or ""), (o or e).strip()[:120])
    if not ok:
        return _fail(steps, "在车机上复制副本失败：%s" % e)

    def _cleanup_new():
        ssh_ok("rm -f %s %s" % (NA, NZ), timeout=30)

    # 4) 一路 dd：28 处补丁 → 段表 + 代码页 → zip 4 条目
    pw = [(off, new) for _n, off, _old, new in _records()]
    ok, det = _run_dd(NA, pw)
    step("dd 写 %d 处补丁" % len(pw), ok, det)
    if not ok:
        _cleanup_new()
        return _fail(steps, "写补丁失败：%s" % det)

    ok, det = _run_dd(NA, lib_w)
    step("dd 写段表 + 代码页", ok, det)
    if not ok:
        _cleanup_new()
        return _fail(steps, "写段表/代码页失败：%s" % det)

    if side:
        jw = junc_writes(side)
        ok, det = _run_dd(NA, jw)
        step("dd 写路口鸟瞰 %d 块（side≥%d）" % (len(jw), side), ok, det)
        if not ok:
            _cleanup_new()
            return _fail(steps, "写路口鸟瞰失败：%s" % det)

    ok, det = _run_dd(NZ, zw)
    step("dd 改 zip 4 个条目", ok, det)
    if not ok:
        _cleanup_new()
        return _fail(steps, "改 zip 条目失败：%s" % det)

    # 5) 校验副本（还没挂上去，apviz 一直没停）
    ok, o, e = ssh_ok("echo N $(stat -c %%s %s) $(stat -c %%s %s)" % (NA, NZ), timeout=60)
    p = (o or "").split()
    if len(p) < 3 or not p[1].isdigit() or not p[2].isdigit():
        step("校验副本尺寸", False, "取不到副本尺寸")
        _cleanup_new()
        return _fail(steps, "取不到副本尺寸")
    lib_size, zip_size = int(p[1]), int(p[2])
    if lib_size != LIB_NEW_SIZE or zip_size != ZIP_NEW_SIZE:
        step("校验副本尺寸", False, "lib %d (期望 %d) / zip %d (期望 %d)"
             % (lib_size, LIB_NEW_SIZE, zip_size, ZIP_NEW_SIZE))
        _cleanup_new()
        return _fail(steps, "副本尺寸不对：lib %d / zip %d（期望 %d / %d）"
                           % (lib_size, zip_size, LIB_NEW_SIZE, ZIP_NEW_SIZE))
    step("校验副本尺寸", True, "lib %d B / zip %d B" % (lib_size, zip_size))

    kc_ok, kc_lines = _keycheck(NA, side)
    if not kc_ok:
        step("副本关键字节自检", False, "; ".join(kc_lines)[:180])
        _cleanup_new()
        return _fail(steps, "副本关键字节自检没过（固件版本不对？）：%s" % "; ".join(kc_lines)[:200])
    step("副本关键字节自检", True, "%d/%d 与参考一致%s" % (len(kc_lines), len(kc_lines), "（含路口鸟瞰 side≥%d）" % side if side else ""))

    # 6) 关 xpin + 换挂载：apviz 唯一停着的一段
    ok, o, e = ssh_ok("echo 0 > %s && cat %s" % (XPIN, XPIN), timeout=20)
    step("关闭 xpin", ok, (o or e).strip()[:120])
    if not ok:
        _cleanup_new()
        return _fail(steps, "关闭 xpin 失败：%s" % e)

    ok, o, e = ssh_ok("mv -f %s %s && mv -f %s %s && chmod 644 %s %s && echo MOVED"
                      % (NA, CA, NZ, CZ, CA, CZ), timeout=120)
    step("落位（mv 到 .patch）", ok and "MOVED" in (o or ""), (o or e).strip()[:120])
    if not ok:
        _cleanup_new()
        return _fail(steps, "落位失败：%s" % e)

    ok, o, e = ssh_ok("sv stop %s 2>/dev/null; sleep 2; "
                      "mount --bind %s %s && mount -o remount,bind,exec,nosuid,nodev %s && "
                      "mount --bind %s %s && echo MOUNTED"
                      % (SVC, CA, LIB, LIB, CZ, ZIP), timeout=120)
    step("停 apviz → bind-mount", ok and "MOUNTED" in (o or ""), (o or e).strip()[:120])
    if not (ok and "MOUNTED" in (o or "")):
        # 避免 LIB 挂成功但 ZIP 失败导致半套状态：回退清理挂载再拉起 apviz
        _clear_layers()
        _svc_restart(wait=3)
        return _fail(steps, "bind-mount 失败（已回退并重新拉起 apviz）：%s" % e)

    if do_restart:
        ok, det = _svc_restart(wait=6)
        step("重启 apviz", ok, det)

    # 7) 上挂载后回读：哈希 + 关键字节
    kc_ok, kc_lines = _keycheck(LIB, side)
    step("上挂载后关键字节自检", kc_ok, "; ".join(kc_lines)[:180])
    st2, _ = _stat_raw()
    hl2 = (st2 or {}).get("SH1", "")
    hz2 = (st2 or {}).get("SH2", "")
    ca_sha = _sha_of(CA)
    cz_sha = _sha_of(CZ)
    checks = [
        {"id": 1, "expect": ca_sha[:16], "got": hl2[:16], "ok": hl2 == ca_sha},
        {"id": 2, "expect": cz_sha[:16], "got": hz2[:16], "ok": hz2 == cz_sha},
    ]
    good = bool(kc_ok) and all(x["ok"] for x in checks) and hl2 != ORIG_LIB
    return {"ok": good,
            "msg": "已启用 SR 显示增强（车机重启后挂载失效，需回本页重跑）" if good
                   else "挂载后校验不一致，请看明细",
            "steps": steps, "checks": checks,
            "note": "lib 新哈希 %s（参考产物 %s）；apviz 现状：%s"
                    % (ca_sha[:16], NEW_LIB[:16], _svc_status())}


def _revert():
    """回到原版：停 apviz → 逐层普通 umount → 删副本 → 起 apviz → 核对原版哈希。"""
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"}
    steps = []

    def step(name, ok, detail=""):
        steps.append({"step": name, "ok": bool(ok), "detail": str(detail)[:200]})

    ok, o, e = ssh_ok("sv stop %s 2>/dev/null; sleep 2; echo STOPPED" % SVC, timeout=60)
    step("停 apviz", ok, (o or e).strip()[:80])

    nl, hl, hz, cerr = _clear_layers()
    if cerr:
        step("逐层卸载", False, cerr)
    else:
        step("逐层卸载", True, "剩余层 %d" % nl)

    ok, o, e = ssh_ok("rm -f %s %s %s %s && echo CLEANED" % (CA, CZ, NA, NZ), timeout=60)
    step("删除副本", ok and "CLEANED" in (o or ""), (o or e).strip()[:80])

    ok, det = _svc_restart(wait=6)
    step("起 apviz", ok, det)

    st, _ = _stat_raw()
    sh1 = (st or {}).get("SH1", "")
    sh2 = (st or {}).get("SH2", "")
    good = (sh1 == ORIG_LIB and sh2 == ORIG_ZIP)
    checks = [
        {"id": 1, "expect": ORIG_LIB[:16], "got": sh1[:16], "ok": sh1 == ORIG_LIB},
        {"id": 2, "expect": ORIG_ZIP[:16], "got": sh2[:16], "ok": sh2 == ORIG_ZIP},
    ]
    return {"ok": good,
            "msg": "已回到原版 libApVizGodot + ap_visualization" if good
                   else "已卸载并重启，但文件哈希不是原版（lib %s / zip %s）—— 请手工核对"
                        % (sh1[:16], sh2[:16]),
            "steps": steps, "checks": checks,
            "note": "apviz 现状：%s" % _svc_status()}


# ---------------------------------------------------------------- 只读门禁（启用前强制）

def preflight(side=2, transport=None):
    """只读探针：lib/zip 存在；未挂载补丁层时两者哈希必须等于原版（2026.26.200.11）；
    开了路口鸟瞰且未挂载时，相机区哈希也必须等于 CAMERA_HASH。不做任何写入。"""
    if side not in (0, 2, 3):
        return {"ok": False, "msg": "side 只能是 0 / 2 / 3"}
    with tr.using(transport):
        if not tunnel_up():
            return {"ok": False, "msg": "SSH 通道未连通（隧道模式请先完成「车机 Root SSH」通道；Tailscale 模式请检查主机名 / 网络 / 密钥）"}
        st, err = _stat_raw()
        if st is None:
            return {"ok": False, "msg": "读取车机状态失败：%s" % err}
        nl = int(st.get("MTA") or 0)
        nz = int(st.get("MTB") or 0)
        if not st.get("SZ"):
            return {"ok": False, "msg": "车机上找不到 %s" % LIB, "raw": st}
        if not st.get("SZ2"):
            return {"ok": False, "msg": "车机上找不到 %s" % ZIP, "raw": st}
        mounted = nl > 0 or nz > 0
        sh1, sh2 = st.get("SH1") or "", st.get("SH2") or ""
        if not mounted:
            if sh1 != ORIG_LIB or sh2 != ORIG_ZIP:
                return {"ok": False, "raw": {"lib_sha": sh1[:16], "zip_sha": sh2[:16]},
                        "msg": "原版哈希不符（需要 2026.26.200.11）：lib %s / zip %s —— 车机上已被改过或固件不对，已阻断启用"
                               % (sh1[:16] or "空", sh2[:16] or "空")}
            if side:
                cam, cerr = _read(LIB, JUNC_LO, JUNC_HI - JUNC_LO, timeout=120)
                if cerr:
                    return {"ok": False, "msg": "回读相机区失败：%s" % cerr}
                if len(cam) != JUNC_HI - JUNC_LO or not _junc_check_region(cam):
                    return {"ok": False, "msg": "相机区哈希不符（期望 %s，实得 %s）—— 固件版本不对，已阻断启用"
                                                 % (JUNC_HASH[:16], sha(cam)[:16] if cam else "空")}
            return {"ok": True, "mounted": False, "layers": {"lib": nl, "zip": nz},
                    "msg": "原版 lib / zip 哈希一致"}
        # 已有挂载层：说明之前启用过（或部分成功），apply 会先清层并重新核对原版哈希
        return {"ok": True, "mounted": True, "layers": {"lib": nl, "zip": nz},
                "msg": "检测到已有补丁挂载层（%d/%d）；启用时会先停 apviz、清层并重新核对原版哈希" % (nl, nz)}


# ---------------------------------------------------------------- 对外 API（统一传输上下文）

def status(transport=None):
    with tr.using(transport):
        return _status()


def apply(do_restart=True, side=2, transport=None):
    if side not in (0, 2, 3):
        return {"ok": False, "msg": "side 只能是 0 / 2 / 3"}
    with tr.using(transport):
        return _apply(do_restart, side)


def revert(transport=None):
    with tr.using(transport):
        return _revert()


# ---------------------------------------------------------------- 入口

def main(argv=None):
    ap = argparse.ArgumentParser(description="C 区：SR 显示增强 + 路口鸟瞰")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--preflight", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", action="store_true")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--build", action="store_true", help="只本地构建（需 --lib / --zip）")
    ap.add_argument("--lib")
    ap.add_argument("--zip")
    ap.add_argument("--side", type=int, default=2, choices=(0, 2, 3),
                    help="路口鸟瞰门限：左右车道数之和 ≥ N（默认 2；0 = 不开）")
    tr.add_cli_args(ap)
    a = ap.parse_args(argv)
    via = tr.from_args(a)

    def emit(o):
        print(json.dumps(o, ensure_ascii=False))

    if a.preflight:
        emit(preflight(side=a.side, transport=via))
        return
    if a.status:
        emit(status(transport=via))
        return
    if a.build:
        if not (a.lib and a.zip):
            emit({"ok": False, "msg": "--build 需要 --lib 和 --zip"})
            return
        try:
            with open(a.lib, "rb") as f:
                ln, l1 = build_lib(f.read(), side=a.side)
            with open(a.zip, "rb") as f:
                zn, l2 = build_zip(f.read())
        except Exception as ex:
            emit({"ok": False, "msg": "%s" % ex})
            return
        emit({"ok": True, "lib_sha": sha(ln), "zip_sha": sha(zn),
              "lib_size": len(ln), "zip_size": len(zn), "log": l1 + l2})
        return
    if a.apply:
        emit(apply(do_restart=not a.no_restart, side=a.side, transport=via))
        return
    if a.revert:
        emit(revert(transport=via))
        return
    emit({"ok": False, "msg": "需要 --status / --preflight / --apply / --revert / --build 之一"})


if __name__ == "__main__":
    main()
