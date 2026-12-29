# Root 之后的后路：还原、卸载与 OTA 升级

本文回答两个问题：**Root 之后能不能还原干净？** 以及 **要 OTA / 升级车机前该怎么做？** 每一条都对应仓库里的真实文件与脚本；"可还原 / 需重启 / 不可逆"是三级不同的结论，请按表格区分对待。

> 适用前提：车机是你自有或获明确授权的设备。`2026.38.5.13` 已修复 U 盘 `REMOVE_CMD` 路径——升级到该版本或更高之后，这一条 root 入口就不再可用（这是固件修复，不是 bug）。

## 一、结论先说

| 层面 | 能否还原 | 结论 |
| --- | --- | --- |
| **U 盘 N-2 扇区** | ✅ 可逐字节还原 | 写入前自动整块/整扇区备份，UI「恢复 U 盘原扇区」或手工写回 `backups/<op>/original_sector.bin` 并核对 `original_sha256` |
| **车机 Root 通道**（`/home/tesla/fixip.sh`、`revwatch.sh`、`.ssh/*`、被覆盖的 `authorized_keys`） | ✅ 可还原 | `fixip.sh` 首次运行先把会被覆盖的 6 个文件快照到 `/home/tesla/.tesla-root-backup/`；`rootssh/unroot.sh --apply` 按快照还原或删除，再停进程、清 `/tmp` |
| **补丁引擎留下的东西** | ✅ 可还原 | `bind-mount` 重启即消失；`xpin`/`/tmp` 重启复位；`/var/car-menu` 与 noelon 桩/odin 副本由 `unroot.sh` 删除；`sdv` 三个开关的原值在首次启用时记进 `/var/car-menu/.sdv_originals`，回滚/清理按记录还原 |
| **Tailscale kit（可选）** | ✅ 可卸载 | `unroot.sh`（或 `car/install.sh --uninstall`）停进程、清 systemd / rc.local / cron / local.d 自启、删安装目录；**tailnet 管理后台里的设备要手动删** |
| **车机配置（② 页改过的 `sdv` 键）** | ✅ 可还原 | 初读值保存在电脑端 `rootssh_runtime/backups/initial_config.json`，「一键还原初读值」逐项写回并回读 |
| **固件本身 / OTA 升级后的版本** | ❌ 不可逆 | 升级到 `2026.38.5.13+` 后这条 root 路径失效；补丁偏移/哈希只对 `2026.26.200.11` 有效 |
| **"和出厂逐字节一致"** | ⚠️ 做不到承诺 | 本工具不写 `/usr` 原件（只用 bind-mount），但会在 `/home/tesla`、`/var/car-menu`、`/var/lib/mcu-root-utils`、`/tmp` 留文件；清理后可能留下空目录与正常的服务重启记录。没有原厂镜像级基线，只能保证「本工具加的东西全部撤掉」 |

**"完美还原"的边界**：
- 车机侧清理的是**本工具添加或覆盖的东西**；你在此之前用别的工具改过的内容，本工具不管。
- 旧版 `fixip.sh`（本次更新之前就已经 root 过的车）没有首运快照：`unroot.sh` 会把被覆盖的 `authorized_keys` 当生成物删除，而不是还原未知原件。若你的车在 root 前 `authorized_keys` 里本来就有别的公钥，请先手工备份再清理，或先重新跑一次新版 `fixip.sh`（它会在 `/home/tesla/.tesla-root-backup/` 还没有 `.captured` 时拍快照——但此时拍到的已经是旧通道的文件，仍不是真正的原件）。
- OTA 服务端是否会对已 root 车辆做额外校验、升级会不会保留 `/home` 与 `/var` 下的文件，**未在真车上验证**；下面的流程按最保守的做法写：升级前先清理到基线并重启。

## 二、Root 到底改了车机什么（清单）

### 2.1 持久（重启后仍在，需要主动清理）

| 路径 | 来源 | 是什么 | 怎么还原 |
| --- | --- | --- | --- |
| `/home/tesla/fixip.sh` | Root 通道 `fixip.sh` | 通道安装脚本：含 `id_tesla` 公钥、**`id_rev` 私钥**、电脑 IP/MAC 与分发 token 链接 | `unroot.sh --apply` 用快照还原或删除 |
| `/home/tesla/revwatch.sh`、`revwatch.log`、`revwatch.out` | 同上 | 反向隧道守护脚本与日志 | 同上 |
| `/home/tesla/.ssh/authorized_keys`、`/root/.ssh/authorized_keys` | 同上 | 被**覆盖**为 `id_tesla` 公钥（`/root` 是从 `/home/tesla` 复制过去的） | 首运快照 `authorized_keys.home` / `authorized_keys.root`（或 `.absent` 标记）还原/删除 |
| `/home/tesla/.ssh/id_rev`、`sshd_tesla.conf` | 同上 | 反向隧道私钥、只监听 `127.0.0.1:2222` 的 sshd 配置 | 快照或删除（目录权限 700 不变） |
| `/home/tesla/.tesla-root-backup/` | 同上（首次运行） | 上述文件的 Root 前快照 + `.captured` 标记 | `unroot.sh` 用完即删 |
| `/var/car-menu/` | 补丁引擎 | `libGUI.patch`/`libVAPI.patch`/`libUtils.patch`、`libApVizGodot.*`、`ap_visualization.*`、`odin/`、`gui_guard.json`、`.sdv_originals` | `unroot.sh` 先卸挂载、还原 `sdv`，再整目录删除 |
| `/var/lib/mcu-root-utils/no_elon/disabled.run` | 补丁 noelon | 17 个后台服务的 sleep 桩脚本 | `unroot.sh` 删除 |
| `/etc/systemd/system/tailscale-kit.service`、`/etc/rc.local` 中 `# tailscale-kit` 行、crontab 中 `# tailscale-kit` 行、`/etc/local.d/tailscale-kit.start`、安装目录（默认 `/var/lib/tailscale-kit`，也可能是 `/var/opt`、`/data`、`/opt`、`/home`、`/var`、`/root/.tailscale-kit`） | Tailscale 入口 `car/install.sh`（可选步骤） | Tailscale 二进制/状态/脚本与开机自启 | `unroot.sh`（手动：`sh car/install.sh --uninstall`）；管理后台删除设备；吊销 auth key |
| `sdv` 三个键：`FEATURE_CamViewerServiceEnabled`、`GUI_CamViewerServiceEnabled`、`GUI_mobileCameraAccessEnabled` | 补丁 A 区 | A 区启用时写成 `true` | 原值在 `/var/car-menu/.sdv_originals`；`mcu_sentry.revert*` 与 `unroot.sh` 都按记录还原；旧版本无记录时回 `false` |
| 你在 ② 页改过的 `sdv` 键、④ 页上传/编辑的文件（含 `.bak`） | Root SSH 业务层 | 持久配置 / 文件 | ② 页「还原此项 / 一键还原初读值」；文件手工还原 `.bak` 或删除上传物 |

### 2.2 只在本次开机有效（重启即复位）

- 补丁的 bind-mount：`QtCarServer`、`libQtCarGUI/VAPI/Utils`、`libApVizGodot`、`ap_visualization.zip`、`/etc/sv/hermes-livestream/run`、noelon 的 17 个 `/etc/sv/<svc>/run`、odin 三个脚本。
- `xpin/enforce = 0`（补丁挂载前临时关闭完整性校验）；`unroot.sh` 会写回 `1`。
- `/tmp` 下的运行文件：`/tmp/QtCarServer.patched`、`/tmp/hl_run.orig/.patched`、`/tmp/dashcam/remote_dashcam_enabled`、`/tmp/rev_res.txt`、`/tmp/sshd_tesla.log`、`/tmp/revwatch.pid`、`/tmp/sshd_tesla.pid`、`/tmp/revwatch.trim`。
- 进程：`sshd -f /home/tesla/.ssh/sshd_tesla.conf`（只监听车机 `127.0.0.1:2222`）、`revwatch.sh` 及其 `ssh -R` 子进程、Tailscale `tailscaled`（userspace 模式）。

> 重要：`/tmp` 会清空，但 `/home/tesla` 与 `/var/car-menu` 的持久文件**不会**自动消失。只重启不清理，车机仍留着 Root 通道文件（只是进程没起来）。

### 2.3 电脑侧

| 路径 | 内容 | 建议 |
| --- | --- | --- |
| `backups/<op>/original_sector.bin` + `meta.json` | U 盘原扇区备份（4Kn 是整块 4096 B） | **不要删**，直到你确认 U 盘已恢复；可拷一份到离线介质 |
| `rootssh_runtime/keys/{id_tesla,id_rev,host_rev_key}` | 车机 root 私钥 / 隧道私钥 / 本机主机密钥（仅本机，0600） | 清理完车机后可以整体删除 `rootssh_runtime/`；下次 root 会重新生成 |
| `rootssh_runtime/backups/initial_config.json`、`config_changes.csv` | 车机配置初读值与改动流水 | 还原配置后可作为记录保留；对外分享前检查是否含敏感值 |
| `rootssh_runtime/fixip.sh`、`fixip_token`、日志 | 分发给车机的脚本与 token | 停止服务后可删 |
| `exports/` | 配置 CSV / 离线镜像 | 自行保管 |

## 三、怎么还原（推荐顺序）

### 3.1 一键：UI「还原与清理（后路）」（v1.1.2）

「车机 Root SSH → ① U 盘 / SSH 通道 → 第 4 张卡片『还原与清理（后路）』」：

1. 先点 **「只读检查残留」**（dry-run）：列出将卸载的挂载层、将还原的 `sdv` 键、将删除的补丁/通道文件、Tailscale 自启项。不会改任何东西。
2. 如需要保留 Tailscale 就勾选「保留 Tailscale（不卸载）」。
3. 点 **「清理车机并还原」**：把 `rootssh/unroot.sh` 以 base64 写到车机 `/tmp/.tesla-unroot.sh`，再 `setsid sh /tmp/.tesla-unroot.sh --apply[ --keep-tailscale] > /tmp/tesla-unroot.log 2>&1 &`。脚本**先**清理补丁 / 还原 `sdv` / 卸载 Tailscale，**最后**才停 `revwatch`、隧道 `ssh -R` 与 `sshd_tesla`——所以本页隧道会断开，这是预期行为；后台脚本会继续跑完（`setsid`）。
4. 本工具在启动清理后会同时停掉电脑端 HTTP:8000 与反向 SSH:2222 服务。
5. 等 10–30 秒后在车机侧确认（如果隧道已断，用「停车 → 重新插拔带 U 盘的触发」或 Service Shell 检查）：`cat /tmp/tesla-unroot.log` 看最后是否 `剩余补丁挂载层：0`，然后 **`reboot`**。
6. 电脑端回到「U 盘 Root 写入」或「① 通道」点 **「恢复 U 盘原扇区」**，核对恢复后的 SHA-256。
7. 不再需要 root 时：删除电脑端 `rootssh_runtime/`（旧 U 盘随之失效，下次需要重新制作）。

> 脚本本身与日志写在 `/tmp`，重启自动清空。Tailscale 管理后台里的设备、auth key 需要你去后台处理（脚本无法代做）。

### 3.2 手动等价步骤（车机上以 root 执行，BusyBox 兼容）

没有 UI 或想逐步确认时：

```sh
# 0) 先把脚本放到车机（④ 文件管理上传到 /tmp/unroot.sh，或在电脑上 base64 后粘贴解码）
chmod 700 /tmp/unroot.sh
sh /tmp/unroot.sh              # 只读检查，确认要清理的项目
sh /tmp/unroot.sh --apply      # 执行；想保留 Tailscale 加 --keep-tailscale
reboot
```

或者按部分来做：

```sh
# 只回滚补丁（在电脑上，走补丁引擎自己的回滚，含 sdv 原值还原）
python3 -m patches.mcu_sentry --revert
python3 -m patches.lib_groups --revert --id vent      # 其余组同理：theater / drivemodes / otahide / summon / fsd / noelon
python3 -m patches.sr_enhance --revert
# 只卸载 Tailscale
sh install.sh --uninstall          # install.sh 不在车机上时用 unroot.sh（会做同样的停止/清自启/删目录）
# 只清理 Root 通道
sh /tmp/unroot.sh --apply --keep-tailscale   # 仍会处理补丁与配置；只想验看就先 dry-run
```

「② 车机配置开关」里手工改过的键：点 **「一键还原初读值」**（只看已改动项）。
「④ 文件管理」里编辑/上传过的文件：逐项「还原 .bak」或删除上传物。

### 3.3 重启后自检清单

在车机 Service Shell 或一条自定义命令里执行（或直接看「读取现状」）：

```sh
# 1) 没有补丁挂载层（应无输出）
grep -E 'car-menu|mcu-root-utils/no_elon|QtCarServer\.patched|hl_run\.patched|/etc/sv/.*/run' /proc/mounts
# 2) 没有 Root 通道监听（应无 2222）
ss -lnt 2>/dev/null | grep ':2222 ' || echo "no sshd_tesla"
# 3) 通道文件与补丁残留不存在（应都 no）
for p in /home/tesla/fixip.sh /home/tesla/revwatch.sh /home/tesla/.ssh/sshd_tesla.conf \
         /home/tesla/.ssh/id_rev /home/tesla/.tesla-root-backup /var/car-menu /tmp/QtCarServer.patched; do
  [ -e "$p" ] && echo "STILL THERE: $p" || echo "ok: $p"
done
# 4) /root 的 authorized_keys 恢复成 Root 前内容（或按快照删除）
cat /root/.ssh/authorized_keys 2>/dev/null || echo "authorized_keys absent (as before root)"
# 5) xpin 回到 1（或文件不存在）
cat /sys/kernel/security/xpin/enforce 2>/dev/null || echo "no xpin node"
# 6) 关键服务在跑原版
sv status qtcar qtcar-carserver qtcar-vehicle apviz 2>/dev/null
# 7) 没有 revwatch / sshd_tesla / tailscaled 进程
ps | grep -E 'revwatch|sshd_tesla|tailscaled' | grep -v grep || echo "no leftover processes"
```

电脑端：U 盘原扇区恢复后的 SHA-256 与备份记录一致；`rootssh_runtime/tailscale` 不存在或已备份删除。

## 四、OTA / 升级车机版本

### 4.1 升级前（P0，驻车）

1. **回滚补丁**：⑥ 车机补丁 → A/B/C 各区「回滚」，或直接跑 3.1 的一键清理。至少保证重启后 `grep -E 'car-menu|QtCarServer\.patched' /proc/mounts` 为空。`otahide` 组在挂载期间会挡住更新检查/弹窗，必须先回滚或重启。
2. **还原配置**：② 页「一键还原初读值」，确保补丁写过的三个 `sdv` 键也回到原值（`unroot.sh`/`revert` 会按 `.sdv_originals` 还原）。
3. **清理 Root 通道与 Tailscale**：3.1 / 3.2 的一键清理（保留 Tailscale 仅在升级后仍需要它时考虑；多数 OTA 不需要车机上有 root 通道）。
4. **恢复 U 盘原扇区**（并验证 SHA-256）。把 U 盘单独收好，不要再插到尚在旧固件上的车机。
5. **`reboot` 车机**，按 3.3 自检。
6. 备份电脑端数据：`backups/`（U 盘原扇区备份）、`docs/` 记录、`rootssh_runtime/backups/`。需要再次 root 时这些是你唯一的"原始状态"。
7. 记录当前固件版本、补丁表适用的版本（`2026.26.200.11`）、OTA 前 `udev` 规则的哈希，供升级后比对（见 `docs/patches-guide.md` §8）。

### 4.2 升级后

- **升到 `2026.38.5.13` 或更高**：U 盘 `REMOVE_CMD` 入口已修复——本工具的 U 盘 root 不再生效（标记/服务都不会起）。不要在不匹配的固件上硬套补丁偏移：`patches/` 的 preflight 会用原字节 / 原版哈希拦住（412），GUI 三处与 `hasWebcamFeature` 走动态符号定位，但 B 区偏移表、C 区哈希都只对 `2026.26.200.11` 有效。
- 补丁相关的哈希与偏移表失效时，按 `docs/patches-guide.md` §8 重新定位/核对后再用；未核对前不要绕过 preflight。
- 如果你在升级前没有清理：`/home/tesla` 下的通道文件可能依然存在（升级是否保留 `/home` 未实测），但已无 sshd 进程；下次再触发旧 U 盘会重新 `curl PC:8000`，PC 端服务没开则会失败。所以仍建议先清理。
- 升级后如需再次评估 root：重复"先只读、后写入"的流程；并且先重新记录 `udev` 规则、`libblkid.so.1.1.0`、`QtCarServer`、`libQtCarGUI`、`libApVizGodot`、`ap_visualization.zip` 的版本与 SHA-256。

### 4.3 关于 OTA 是否会被"挡住"

- 已知的一处是补丁 `otahide`：它通过 bind-mount 让 `canUpdate` 恒 0、屏蔽更新弹窗与状态栏图标——**只在挂载期间**；回滚或重启即恢复原版。
- 本工具对 `/usr` 原件不做持久写入（全是 bind-mount）、不写内核模块、不改分区表；持久化的只有 `/home/tesla`、`/var/car-menu`（及可选 Tailscale kit 的自启项）与 `sdv` 配置。这些是否影响 OTA 的完整性校验、升级包安装或重启后的服务，**没有在真车上验证**；把车机清理回基线再升级是把风险降到最低的做法。
- Tailscale kit 往 `/etc/rc.local`、crontab、`/etc/systemd/system` 写自启项；如保留它，升级后确认这些条目仍有效（或重新 `install.sh`）。

## 五、Root 之后的风险清单（以及怎么降）

| 风险 | 说明 | 降低方式 |
| --- | --- | --- |
| **车机持续可被 root 登录** | `/home/tesla/.ssh/authorized_keys` 与 `/root/.ssh/authorized_keys` 被换成 `id_tesla` 公钥；`/home/tesla/.ssh/sshd_tesla.conf` 让 sshd 监听车机 `127.0.0.1:2222`（仅回环，但隧道在就一直可达） | 用完就「清理车机并还原」并重启；不要把 `rootssh_runtime/keys/id_tesla` 发给别人；电脑丢了/疑泄露时立即清理车机并删除运行时目录 |
| **`fixip.sh` 含私钥** | `/home/tesla/fixip.sh` 明文含 `id_rev` 私钥与电脑 IP/MAC（root 可读）；拿到它的人可冒充车机连你的反向 SSH 服务（该服务只给 `rev` 用户 + 只读转发白名单） | 清理即删除；电脑端「停止后台服务」关掉 2222/8000；不用时删除 `rootssh_runtime` |
| **U 盘触发命令残留** | 未恢复的 `N-2` 扇区在旧固件车机上被插拔就会以 root 执行 `curl http://<PC_IP>:8000/fixip.sh?t=…`；若那个 IP:8000 被他人接管，他可返回任意脚本 | 用完立即「恢复 U 盘原扇区」并核对 SHA-256；U 盘单独保管 |
| **离线开启 xpin** | 补丁启用时 `xpin/enforce=0`，完整性校验临时关闭 | 回滚补丁 / 清理脚本会写回 `1`；重启也会复位 |
| **补丁改变车机行为** | `fsd`、`drivemodes`、`theater`、`summon` 等改的是驾驶/视频/召唤相关判定；`noelon` 桩掉 17 个服务（含日志/直播）；`otahide` 挡更新 | 只在驻车时使用；不要边开车边启用；用完回滚/重启；这些行为与合规风险由使用者承担 |
| **Tailscale 暴露面** | 装了 Tailscale kit 并 `--ssh` 时，tailnet 内被授权的设备可 SSH 到车机 root；auth key 若泄露可被他人加入 tailnet | 用最小权限 ACL/tag（如 `tag:car`）、用完吊销 key 并删除设备；不用时 `--keep-tailscale` 之外的一键清理会卸载它 |
| **配置残留** | `sdv` 键持久；误改的 `FEATURE_*`/`GUI_*` 可能影响车机功能或 OTA 行为 | ② 页还原初读值；补丁写的三个键按 `.sdv_originals` 还原 |
| **服务重启抖动** | 启用/回滚会 `sv restart/stop` qtcar、qtcar-carserver、qtcar-vehicle、apviz 等，屏幕/摄像头短时不可用 | 驻车操作；不要在行车或关键录制中操作 |
| **OTA 后的不兼容** | 固件升级会修掉 `REMOVE_CMD`，偏移/哈希全部可能失效 | 升级前按第四节清理；升级后先只读核对再考虑写入；不绕过 preflight |

## 六、常见问题

**Q：只重启不清理行不行？**
补丁 bind-mount、`xpin`、`/tmp` 与进程会复位；但 `/home/tesla` 的 Root 通道文件、`/var/car-menu` 副本与 `sdv` 键还在。下次插 U 盘（未恢复原扇区）会重新拉起通道。要"退根"必须跑清理并恢复 U 盘。

**Q：清理脚本在隧道里跑，会不会把我自己杀掉？**
脚本最后才停 `revwatch` / 隧道 ssh / `sshd_tesla`，且由 `setsid` 脱离当前 SSH 会话；隧道断开会话终止不影响脚本继续执行。日志在 `/tmp/tesla-unroot.log`，重启后 `/tmp` 自动清空。

**Q：清理后还能再 root 吗？**
可以——只要固件仍是还带 `REMOVE_CMD` 路径的版本（如 `2026.26.200.11`）。清理把车机恢复到了 root 前状态，需要重新「一键制作 U 盘并启动 SSH」；新密钥会重新生成。升到 `2026.38.5.13+` 后这条入口已被修复，本工具的 U 盘 root 不可用。

**Q：怎么确认清理干净了？**
按 3.3 的清单逐条过；`unroot.sh --apply` 结束时会打印 `剩余补丁挂载层：N`，非 0 会在重启后消失；重启后再跑一遍清单。

**Q：Root 前我要不要主动备份什么？**
`fixip.sh` 首次运行会自动快照会覆盖的 6 个文件（`/home/tesla/.tesla-root-backup/`）。此外建议在第一次 root 前，用任何能拿到 shell 的方式（Service Shell）先把 `/root/.ssh`、`/home/tesla/.ssh` 的内容与 `ldvs | sha256sum` 记录/备份一份，作为你自己的基线。
