#!/bin/sh
# Tesla Root Suite · 车机侧「后路」脚本：把车机还原到 Root 之前
#
#   在车机上以 root 运行（Web UI「车机 Root SSH → ① 通道 → 还原与清理」会自动下发）：
#     sh /tmp/.tesla-unroot.sh                 # 只读检查（dry-run）：列出要清理/还原的项目，不改任何东西
#     sh /tmp/.tesla-unroot.sh --apply         # 真正执行
#     sh /tmp/.tesla-unroot.sh --apply --keep-tailscale   # 保留 Tailscale kit
#     sh /tmp/.tesla-unroot.sh --apply --tailscale-dir /your/dir   # Tailscale kit 不在默认候选目录时
#
#   做完的事（按顺序；最后才停 Root 通道，清理脚本本身用 setsid 脱离会话继续跑完）：
#     1. 停掉即将被卸载的服务（apviz / qtcar* / hermes-livestream / noelon 桩掉的服务）
#     2. 逐层 umount 补丁引擎的 bind-mount（umount 失败用 umount -l 兜底，最多 8 轮）
#     3. 把补丁写过的 sdv 开关还原成 /var/car-menu/.sdv_originals 里记录的原值（没记录按 false）
#     4. 删除补丁残留：/var/car-menu、/var/lib/mcu-root-utils/no_elon、/tmp 下的 .patched/.orig 与哨兵标志文件
#     5. 恢复 xpin/enforce = 1
#     6. 卸载 Tailscale kit（停止 tailscaled、清 systemd/rc.local/cron/local.d 自启、删安装目录）—— --keep-tailscale 可跳过
#     7. 移除 Root 通道：停 revwatch / 反向 ssh / sshd_tesla；用 /home/tesla/.tesla-root-backup 还原
#        authorized_keys(.home/.root)、sshd_tesla.conf、id_rev、fixip.sh、revwatch.sh；删除其余通道文件
#     8. 重启刚才停掉的服务，打印剩余挂载层数；建议随后 reboot
#
#   只用于自有/获授权车辆。dry-run 是默认行为，不加 --apply 不会改任何东西。
#
#   测试专用（真车不要传）：--root DIR 把文件系统路径前缀成 DIR、--mounts FILE 指定假的 /proc/mounts；
#   设了 --root 后不会扫描 /proc 杀进程。
set -u
PATH="$PATH:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

APPLY=0
KEEP_TAILSCALE=0
R="${TESLA_UNROOT_ROOT:-}"
MOUNTS_FILE="${TESLA_UNROOT_MOUNTS:-${R}/proc/mounts}"
MOUNTINFO_FILE="${R}/proc/self/mountinfo"
TS_EXTRA_DIR=""

usage() { sed -n '2,28p' "$0" 2>/dev/null; }

while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --keep-tailscale) KEEP_TAILSCALE=1 ;;
    --tailscale-dir) [ $# -ge 2 ] || { echo "缺少参数：$1" >&2; exit 2; }; shift; TS_EXTRA_DIR="$1" ;;
    --root) [ $# -ge 2 ] || { echo "缺少参数：$1" >&2; exit 2; }; shift; R="$1"; MOUNTS_FILE="${R}/proc/mounts"; MOUNTINFO_FILE="${R}/proc/self/mountinfo" ;;
    --mounts) [ $# -ge 2 ] || { echo "缺少参数：$1" >&2; exit 2; }; shift; MOUNTS_FILE="$1" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：${1}（--help 看用法）" >&2; exit 2 ;;
  esac
  shift
done
# 去掉 --root 末尾的 /
while [ "${R%/}" != "$R" ]; do R="${R%/}"; done

# --apply 模式下忽略 SIGHUP，防止交互式跑在 SSH 隧道里时杀掉 sshd_tesla 导致脚本中途被中断
[ "$APPLY" = 1 ] && trap '' HUP

# 只读检查（不加 --apply）不需要 root：只读 /proc/mounts 与 crontab -l，不改任何东西
if [ "$APPLY" = 1 ] && [ -z "$R" ] && [ "$(id -u 2>/dev/null || echo 1)" != "0" ]; then
  echo "需要 root 权限运行（--apply 才会清理；不加参数只做只读检查）" >&2
  exit 1
fi

MODE_LABEL="只读检查（dry-run，不改任何东西；加 --apply 才真正执行）"
[ "$APPLY" = 1 ] && MODE_LABEL="执行模式（--apply）"
echo "== Tesla Root Suite · 车机还原 =="
echo "模式：$MODE_LABEL"
[ "$KEEP_TAILSCALE" = 1 ] && echo "Tailscale：保留（不卸载）"
[ -n "$R" ] && echo "测试前缀：$R"

# 文件/命令辅助：dry-run 只打印，apply 才真的动
say() { echo "$*"; }
do_rm() {
  [ $# -gt 0 ] || return 0
  say "  删除：$*"
  [ "$APPLY" = 1 ] || return 0
  rm -rf "$@" 2>/dev/null || true
}
do_cmd() {
  if [ "$APPLY" = 1 ]; then say "  执行：$*"; "$@" >/dev/null 2>&1 || true
  else say "  将执行：$*"; fi
}

# ── 1. 找出补丁引擎的 bind-mount 挂载点 ────────────────────────────────────────
our_mounts() {
  # 真实 Linux 上 /proc/mounts 第 1 列是底层块设备而不是 bind-mount 源路径；
  # 优先读取 /proc/self/mountinfo（第 4 列为 bind 源路径，第 5 列为挂载点）以准确捕获 no_elon 等动态挂载。
  if [ -z "${TESLA_UNROOT_MOUNTS:-}" ] && [ -r "$MOUNTINFO_FILE" ]; then
    while read -r _id _pid _dev mroot mnt _rest; do
      case "$mroot" in
        /var/car-menu/*|/var/lib/mcu-root-utils/no_elon/*|/tmp/QtCarServer.patched|/tmp/hl_run.patched)
          echo "$mnt"; continue ;;
      esac
    done < "$MOUNTINFO_FILE"
  fi
  [ -r "$MOUNTS_FILE" ] || return 0
  while read -r src mnt rest; do
    case "$src" in
      "$R"/var/car-menu/*|"$R"/var/lib/mcu-root-utils/no_elon/*|"$R"/tmp/QtCarServer.patched|"$R"/tmp/hl_run.patched)
        echo "$mnt"; continue ;;
    esac
    case "$mnt" in
      "$R"/usr/tesla/UI/bin/QtCarServer|"$R"/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0|\
      "$R"/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0|"$R"/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0|\
      "$R"/usr/tesla/UI/lib/libApVizGodot.so.1.0.0|\
      "$R"/usr/tesla/UI/assets/ap_visualization.zip|"$R"/etc/sv/hermes-livestream/run)
        echo "$mnt" ;;
    esac
  done < "$MOUNTS_FILE"
}

MOUNTS_BEFORE="$(our_mounts | sort -u)"
N_MOUNTS="$(printf '%s\n' "$MOUNTS_BEFORE" | grep -c . || true)"
echo
echo "[1/7] 补丁 bind-mount：$N_MOUNTS 层"
if [ "$N_MOUNTS" = 0 ]; then
  echo "  （没有发现补丁挂载层）"
else
  printf '%s\n' "$MOUNTS_BEFORE" | while read -r m; do [ -n "$m" ] && echo "  - $m"; done
  # 需要先停掉的服务：被覆盖的 sv 服务（hermes-livestream / noelon 桩）与几个固定服务
  SVC_LIST="apviz qtcar-carserver qtcar-vehicle qtcar"
  for m in $MOUNTS_BEFORE; do
    case "$m" in
      "$R"/etc/sv/*/run)
        n="${m#"$R"/etc/sv/}"; n="${n%/run}"
        case " $SVC_LIST " in *" $n "*) ;; *) SVC_LIST="$SVC_LIST $n" ;; esac ;;
    esac
  done
  for svc in $SVC_LIST; do
    do_cmd sv stop "$svc"
  done
  i=0
  while [ "$i" -lt 8 ]; do
    left="$(our_mounts | sort -u | grep -c . || true)"
    [ "$left" = 0 ] && break
    for m in $(our_mounts | sort -u); do
      if [ "$APPLY" = 1 ]; then
        umount "$m" 2>/dev/null || { umount -l "$m" 2>/dev/null || true; sleep 1; }
      else
        say "  umount ${m}（失败则 umount -l 兜底）"
      fi
    done
    i=$((i+1))
    [ "$APPLY" = 1 ] || break
  done
fi

# ── 2. 还原 sdv 开关 ─────────────────────────────────────────────────────────
echo
echo "[2/7] sdv 配置开关（还原到 .sdv_originals 里记录的原值；没记录按 false）"
SDVF="${R}/var/car-menu/.sdv_originals"
for key in FEATURE_CamViewerServiceEnabled GUI_CamViewerServiceEnabled GUI_mobileCameraAccessEnabled; do
  val="false"
  if [ -r "$SDVF" ]; then
    v="$(grep "^${key}=" "$SDVF" 2>/dev/null | tail -1 | cut -d= -f2)"
    case "$v" in true|false) val="$v" ;; esac
  fi
  do_cmd sdv "$key" "$val"
done

# ── 3. 删除补丁残留 ──────────────────────────────────────────────────────────
echo
echo "[3/7] 删除补丁残留文件"
do_rm "$R/var/car-menu"
do_rm "$R/var/lib/mcu-root-utils/no_elon"
do_rm "$R/tmp/QtCarServer.patched" "$R/tmp/hl_run.orig" "$R/tmp/hl_run.patched"
do_rm "$R/tmp/dashcam/remote_dashcam_enabled"
if [ "$APPLY" = 1 ] && [ -d "$R/tmp/dashcam" ]; then rmdir "$R/tmp/dashcam" 2>/dev/null || true; fi

echo
echo "[4/7] 恢复 xpin/enforce = 1（若该节点存在）"
if [ -e "$R/sys/kernel/security/xpin/enforce" ]; then
  say "  写 1 到 $R/sys/kernel/security/xpin/enforce"
  [ "$APPLY" = 1 ] && { echo 1 > "$R/sys/kernel/security/xpin/enforce" 2>/dev/null || true; }
else
  echo "  （没有 xpin 节点，跳过；重启后内核策略同样会复位）"
fi

# ── 4. Tailscale kit ─────────────────────────────────────────────────────────
echo
echo "[5/7] Tailscale kit"
if [ "$KEEP_TAILSCALE" = 1 ]; then
  echo "  --keep-tailscale：跳过卸载"
else
  set -- "$TS_EXTRA_DIR" "$R/var/lib/tailscale-kit" "$R/var/opt/tailscale-kit" "$R/data/tailscale-kit" "$R/opt/tailscale-kit" "$R/home/tailscale-kit" "$R/var/tailscale-kit" "$R/root/.tailscale-kit"
  found_ts=0
  for d in "$@"; do
    [ -n "$d" ] || continue
    [ -d "$d/bin" ] && [ -f "$d/config.env" ] || continue
    found_ts=$((found_ts+1))
    say "  发现 Tailscale kit：$d"
    do_cmd sh "$d/bin/stop-tailscaled.sh"
    if [ -f "$R/etc/systemd/system/tailscale-kit.service" ]; then
      command -v systemctl >/dev/null 2>&1 && do_cmd systemctl stop tailscale-kit.service
      do_cmd rm -f "$R/etc/systemd/system/tailscale-kit.service"
      command -v systemctl >/dev/null 2>&1 && do_cmd systemctl daemon-reload
    fi
    if [ -f "$R/etc/rc.local" ] && grep -q '# tailscale-kit' "$R/etc/rc.local" 2>/dev/null; then
      say "  从 /etc/rc.local 去掉 # tailscale-kit 行"
      if [ "$APPLY" = 1 ]; then
        _grc=0
        grep -v '# tailscale-kit' "$R/etc/rc.local" > "$R/etc/rc.local.unroot.$$" 2>/dev/null || _grc=$?
        if [ "$_grc" -le 1 ]; then
          cat "$R/etc/rc.local.unroot.$$" > "$R/etc/rc.local" 2>/dev/null || true
        fi
        rm -f "$R/etc/rc.local.unroot.$$" 2>/dev/null || true
      fi
    fi
    if command -v crontab >/dev/null 2>&1; then
      cur="$(crontab -l 2>/dev/null || true)"
      if printf '%s\n' "$cur" | grep -q '# tailscale-kit' 2>/dev/null; then
        say "  从 crontab 去掉 # tailscale-kit 行（其余任务保留）"
        if [ "$APPLY" = 1 ]; then
          rest="$(printf '%s\n' "$cur" | grep -v '# tailscale-kit' || true)"
          if [ -n "$rest" ]; then printf '%s\n' "$rest" | crontab - 2>/dev/null || true
          else crontab -r 2>/dev/null || true; fi
        fi
      fi
    fi
    do_rm "$R/etc/local.d/tailscale-kit.start"
    if [ "$APPLY" = 1 ] && [ -z "$R" ] && [ -r /proc/mounts ]; then
      while grep -q " $d/bin " /proc/mounts 2>/dev/null; do
        umount "$d/bin" 2>/dev/null || umount -l "$d/bin" 2>/dev/null || break
      done
    fi
    do_rm "$d"
  done
  [ "$found_ts" = 0 ] && echo "  （没有发现 tailscale-kit 安装目录）"
fi

# ── 5. Root 通道：进程与文件 ─────────────────────────────────────────────────
echo
echo "[6/7] Root 通道（revwatch / sshd_tesla / 密钥 / 脚本）"
BK="${R}/home/tesla/.tesla-root-backup"
proc_pids() {  # 仅真实车机（R 为空）扫描 /proc；打印 cmdline 含给定子串的 pid
  [ -z "$R" ] || return 0
  for f in /proc/[0-9]*/cmdline; do
    [ -r "$f" ] || continue
    c="$(tr '\0' ' ' < "$f" 2>/dev/null || true)"
    case "$c" in
      *"$1"*) pid="${f#/proc/}"; pid="${pid%/cmdline}"; [ "$pid" != "$$" ] && echo "$pid" ;;
    esac
  done
}
kill_pidfile() {  # kill_pidfile <pidfile>
  [ -r "$1" ] || return 0
  p="$(cat "$1" 2>/dev/null | tr -dc '0-9')"
  [ -n "$p" ] || return 0
  say "  停止进程（pidfile $1 → ${p}）"
  [ "$APPLY" = 1 ] && kill "$p" 2>/dev/null || true
}
kill_list() {
  for p in "$@"; do
    [ -n "$p" ] || continue
    [ "$p" = "$$" ] && continue
    say "  停止进程 $p"
    [ "$APPLY" = 1 ] && kill "$p" 2>/dev/null || true
  done
}
# 先停 revwatch（它会每隔几秒把 sshd / 隧道重新拉起来），再停隧道 ssh 与 sshd_tesla
kill_pidfile "$R/tmp/revwatch.pid"
kill_list $(proc_pids '/home/tesla/revwatch.sh')
kill_list $(proc_pids 'ssh -N -T -i /home/tesla/.ssh/id_rev')
if [ "$APPLY" = 1 ] && [ -z "$R" ]; then
  sleep 1
  for p in $(proc_pids '/home/tesla/revwatch.sh') $(proc_pids 'ssh -N -T -i /home/tesla/.ssh/id_rev'); do
    kill -9 "$p" 2>/dev/null || true
  done
fi
kill_pidfile "$R/tmp/sshd_tesla.pid"
kill_list $(proc_pids 'sshd -f /home/tesla/.ssh/sshd_tesla.conf')

# 还原被 fixip.sh 覆盖过的文件：有快照用快照；快照标明「原来不存在」就删除；没有快照（旧版通道）也删除
restore_file() {  # restore_file <目标> <备份名>
  dst="$1"; name="$2"
  if [ -f "$BK/$name" ]; then
    say "  还原：$dst ← 备份 $name"
    if [ "$APPLY" = 1 ]; then mkdir -p "$(dirname "$dst")" 2>/dev/null; cp -p "$BK/$name" "$dst" 2>/dev/null || cp "$BK/$name" "$dst" 2>/dev/null || true; fi
  elif [ -f "$BK/$name.absent" ]; then
    say "  删除：${dst}（Root 前不存在）"
    [ "$APPLY" = 1 ] && rm -f "$dst" 2>/dev/null || true
  else
    say "  删除：${dst}（没有 Root 前快照，按本工具生成物处理）"
    [ "$APPLY" = 1 ] && rm -f "$dst" 2>/dev/null || true
  fi
}
restore_file "$R/home/tesla/.ssh/authorized_keys" authorized_keys.home
restore_file "$R/root/.ssh/authorized_keys" authorized_keys.root
restore_file "$R/home/tesla/.ssh/sshd_tesla.conf" sshd_tesla.conf
restore_file "$R/home/tesla/.ssh/id_rev" id_rev
do_rm "$R/home/tesla/fixip.sh"   # 这是触发命令 curl 下来的本工具脚本，没有「Root 前原件」可还原
restore_file "$R/home/tesla/revwatch.sh" revwatch.sh
do_rm "$R/home/tesla/revwatch.log" "$R/home/tesla/revwatch.out"
do_rm "$R/tmp/rev_res.txt" "$R/tmp/sshd_tesla.log" "$R/tmp/sshd_tesla.pid" "$R/tmp/revwatch.pid" "$R/tmp/revwatch.trim"
do_rm "$BK"

# ── 6. 收尾：重启服务、检查残留 ──────────────────────────────────────────────
echo
echo "[7/7] 重启服务并检查残留"
if [ "$N_MOUNTS" != 0 ]; then
  for svc in $SVC_LIST; do
    do_cmd sv start "$svc"
  done
fi
LEFT="$(our_mounts | grep -c . || true)"
echo "  剩余补丁挂载层：$LEFT"
for p in "$R/home/tesla/fixip.sh" "$R/home/tesla/revwatch.sh" "$R/home/tesla/.ssh/sshd_tesla.conf" \
         "$R/home/tesla/.ssh/id_rev" "$R/var/car-menu" "$R/tmp/QtCarServer.patched" "$R/tmp/hl_run.patched"; do
  [ -e "$p" ] && echo "  仍在：$p"
done
echo
if [ "$APPLY" = 1 ]; then
  echo "== 执行完毕（剩余挂载层 ${LEFT}）=="
  echo "  建议立即重启车机：reboot 。重启会清空 /tmp、复位 xpin，并让所有临时进程/挂载消失。"
  echo "  U 盘原扇区请在电脑端「U 盘 / SSH 通道 → 恢复 U 盘原扇区」恢复；Tailscale 设备如仍显示在管理后台请手动删除。"
  [ "$LEFT" = 0 ] || { echo "  注意：仍有 $LEFT 层挂载未卸掉，重启后也会消失；如需立即生效请手工检查 /proc/mounts。" >&2; exit 3; }
else
  echo "== 只读检查完成：以上是「如果加 --apply 会做的事」，没有改动任何文件 =="
fi
exit 0
