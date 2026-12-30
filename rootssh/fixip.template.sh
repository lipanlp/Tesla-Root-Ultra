#!/bin/sh
# 车机开机自动拉起：独立 sshd 2222 + 反向 SSH 隧道守护
# 放在 /home/tesla/fixip.sh（/home 重启后保留），由 U 盘命令 "sh /home/tesla/fixip.sh" 触发
# 密钥与 IP/MAC 在电脑端运行时注入。
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"
export PATH
RES=/tmp/rev_res.txt
: > "$RES"
log(){ echo "$@" >> "$RES"; }
log "=== fixip setup $(date) ==="
log "uid=$(id)"

mkdir -p /home/tesla/.ssh /root/.ssh /var/run/sshd /tmp
chmod 755 /var/run/sshd 2>/dev/null

# ── 后路：第一次运行时先快照会被覆盖的原始文件（只做一次）──────────────────────
# 备份目录 /home/tesla/.tesla-root-backup/，由 rootssh/unroot.sh --apply 用来还原。
# 已有 .captured 标记就不再拍快照，避免把本工具写的文件当成「原件」。
BK=/home/tesla/.tesla-root-backup
mkdir -p "$BK" 2>/dev/null
chmod 700 "$BK" 2>/dev/null
if [ ! -f "$BK/.captured" ]; then
  snap() {  # snap <原路径> <备份名>；不存在则留 .absent 标记，还原时据此删除
    if [ -e "$1" ]; then cp -p "$1" "$BK/$2" 2>/dev/null || cp "$1" "$BK/$2" 2>/dev/null; else : > "$BK/$2.absent" 2>/dev/null; fi
  }
  snap /home/tesla/.ssh/authorized_keys authorized_keys.home
  snap /root/.ssh/authorized_keys authorized_keys.root
  snap /home/tesla/.ssh/sshd_tesla.conf sshd_tesla.conf
  snap /home/tesla/.ssh/id_rev id_rev
# fixip.sh 是触发命令刚 curl 下来的本工具脚本（不是 Root 前就有的文件），不快照，清理时直接删除
  snap /home/tesla/revwatch.sh revwatch.sh
  : > "$BK/.captured" 2>/dev/null
fi

cat > /home/tesla/.ssh/authorized_keys <<'EOF'
__TESLA_AUTH_PUBKEY__
EOF
cp /home/tesla/.ssh/authorized_keys /root/.ssh/authorized_keys
chmod 700 /home/tesla/.ssh /root/.ssh
chmod 600 /home/tesla/.ssh/authorized_keys /root/.ssh/authorized_keys

cat > /home/tesla/.ssh/id_rev <<'EOF'
__REV_PRIVATE_KEY__
EOF
chmod 600 /home/tesla/.ssh/id_rev

cat > /home/tesla/.ssh/sshd_tesla.conf <<'EOF'
Port 2222
ListenAddress 127.0.0.1
HostKey /var/etc/ssh/ssh_host_ed25519_key
HostKey /var/etc/ssh/ssh_host_ecdsa_key
PermitRootLogin yes
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthorizedKeysFile /home/tesla/.ssh/authorized_keys
StrictModes no
PidFile /tmp/sshd_tesla.pid
Subsystem sftp internal-sftp
EOF
chmod 600 /home/tesla/.ssh/sshd_tesla.conf
chown -R tesla:tesla /home/tesla/.ssh

cat > /home/tesla/revwatch.sh.new <<'EOF'
#!/bin/sh
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"
export PATH
PIDFILE=/tmp/revwatch.pid
if [ -f "$PIDFILE" ]; then
  P=$(cat "$PIDFILE" 2>/dev/null)
  if [ -n "$P" ] && kill -0 "$P" 2>/dev/null; then exit 0; fi
fi
echo $$ > "$PIDFILE"
trap 'rm -f "$PIDFILE"' EXIT
LOG=/home/tesla/revwatch.log
SSH=/usr/bin/ssh
KEY=/home/tesla/.ssh/id_rev
CONF=/home/tesla/.ssh/sshd_tesla.conf
echo "=== revwatch start $(date) ===" >> "$LOG"
while true; do
  mkdir -p /var/run/sshd
  chmod 755 /var/run/sshd 2>/dev/null
  if ! ss -lnt 2>/dev/null | grep -q ':2222 '; then
    /usr/sbin/sshd -f "$CONF" -E /tmp/sshd_tesla.log >> "$LOG" 2>&1
  fi
  # 优先用 IPv4 ARP 表里电脑 MAC 对应的当前 IP，避免误选 IPv6 fe80:: 链路本地地址
  CAND=""
  IPMAC=$(ip -4 neigh 2>/dev/null | awk '$5=="__PC_MAC__" && $1 ~ /^[0-9.]+$/ {print $1}' | head -1)
  [ -n "$IPMAC" ] && CAND="$IPMAC "
  CAND="$CAND __PC_IPS__ 192.168.137.1"
  for H in $CAND; do
    [ -n "$H" ] || continue
    echo "$(date) try $H" >> "$LOG"
    "$SSH" -N -T -i "$KEY" -p __REV_PORT__ \
      -o BatchMode=yes \
      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
      -o PreferredAuthentications=publickey -o PubkeyAuthentication=yes \
      -o ConnectTimeout=4 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 \
      -o ExitOnForwardFailure=yes \
      -R 127.0.0.1:2200:127.0.0.1:2222 "rev@$H" >> "$LOG" 2>&1
    sleep 1
  done
  # 日志太大就截短
  if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 120000 ]; then
    tail -200 "$LOG" > /tmp/revwatch.trim && cat /tmp/revwatch.trim > "$LOG"
  fi
  sleep 3
done
EOF
chmod 755 /home/tesla/revwatch.sh.new
chown tesla:tesla /home/tesla/revwatch.sh.new
mv -f /home/tesla/revwatch.sh.new /home/tesla/revwatch.sh

# 重跑 fixip.sh 时重启旧 revwatch（及其反向 ssh 子进程），确保新的 IP/MAC/端口/id_rev 立即生效
if [ -f /tmp/revwatch.pid ]; then
  OLD_PID=$(cat /tmp/revwatch.pid 2>/dev/null)
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    log "restarting watchdog old_pid=$OLD_PID"
    kill "$OLD_PID" 2>/dev/null || true
    for f in /proc/[0-9]*/cmdline; do
      [ -r "$f" ] || continue
      c=$(tr '\0' ' ' < "$f" 2>/dev/null || true)
      case "$c" in *"ssh -N -T -i /home/tesla/.ssh/id_rev"*)
        p=${f#/proc/}; p=${p%/cmdline}; kill "$p" 2>/dev/null || true ;;
      esac
    done
    sleep 1
    kill -9 "$OLD_PID" 2>/dev/null || true
  fi
  rm -f /tmp/revwatch.pid 2>/dev/null || true
fi
setsid /bin/sh /home/tesla/revwatch.sh >/home/tesla/revwatch.out 2>&1 </dev/null &
log "watchdog launched pid=$!"
sleep 1
log "sshd2222=$(ss -lnt 2>/dev/null | grep ':2222 ' | head -1)"

# 如果车机上装过 Tailscale kit，顺便把 tailscaled 拉起来：真车 rootfs 只读（runit，无 rc.local/cron/systemd），
# kit 装不了开机自启；每次插拔 U 盘重建 Root 通道时，让 Tailscale 入口一起恢复。
for tsd in /var/lib/tailscale-kit /var/opt/tailscale-kit /data/tailscale-kit /opt/tailscale-kit /home/tailscale-kit /var/tailscale-kit /root/.tailscale-kit; do
  if [ -f "$tsd/config.env" ] && [ -f "$tsd/bin/start-tailscaled.sh" ]; then
    sh "$tsd/bin/start-tailscaled.sh" >> "$RES" 2>&1 || true
    break
  fi
done
log "done $(date)"
exit 0
