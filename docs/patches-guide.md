# 车机补丁引擎指南（patches/）

本文说明第⑥页「车机补丁」背后的实现：三类补丁各改了什么、为什么需要这些门禁、如何只读核对、如何回滚、换固件后怎么办，以及命令行用法与排障。所有内容对应仓库内 `patches/` 源码，字段名、路径、偏移、哈希与代码一致。

> **固件边界**：A 区 QtCarServer 内置三处偏移、B 区七组偏移、C 区 SR 增强 / 路口鸟瞰的哈希门禁都只对 `2026.26.200.11` 做过验证。`2026.38.5.13` 已修复 U 盘 `REMOVE_CMD` 路径。车机重启后所有 bind-mount 补丁失效，需要重跑；只有 `sdv` 配置开关是持久的。

## 1. 执行模型与传输层

- 补丁引擎不直接持有 SSH 私钥或端口：`patches/transport.py` 提供 `Target` 与 `Transport`。
- 默认 `tunnel`：`root@127.0.0.1:2200`，私钥在调用时从 `rootssh_kit.key_paths()["tesla"]` 读取（`rootssh_runtime/keys/id_tesla`，首次生成，0600），走「车机 Root SSH」页建立的反向隧道。该模式下 host / port / key / user 固定，**不接受**外部覆盖。
- 可选 `tailscale`：`root@<host>:22`（默认 `tesla-mcu`），使用系统默认密钥（或 `--key` 指定的私钥），`StrictHostKeyChecking=accept-new`，known_hosts 写到 `rootssh_runtime/known_hosts_patch`。host 只允许 `[A-Za-z0-9._-]`，端口 1–65535，用户名 `[a-z_][a-z0-9_-]*`。
  · 特例：port=**2222**（工具部署在车机上的 `sshd_tesla`）且未显式给 key 时，自动使用 `rootssh_runtime/keys/id_tesla` —— 走 Tailscale userspace 转发的 `尾网IP:2222`，不需要 tailnet 的 SSH ACL；`port:22` 才是 Tailscale 自带 SSH（要在 Access controls 里允许 ssh root）。v1.1.6 起同一「执行通道」也适用于 ② 配置开关 / ③ 自定义命令 / ④ 文件管理 / ⑤ AI 帮改 / 清理（`rootssh_ops.ops_transport()`）——UI 在⑥页顶部切换，②~⑤ 的 `rsApi()` 自动带 `transport` 字段。
- 运行数据目录：源码运行时默认 `<仓库>/rootssh_runtime/`（`keys/id_tesla` 等），冻结包或设置了 `TESLA_ROOT_DATA` 时为 `<data_root>/rootssh_runtime/`（见 `runtime_paths.py`）；`ROOTSSH_RUNTIME` 仍可单独覆盖。
- 活动传输放在 `ContextVar` 里（`tr.using(transport)`）。API 每次请求构造 `Target` 传入；模块嵌套调用（`apply` → `apply_gui`）不传时沿用外层。测试用实现 `run / run_ok / check` 的替身即可。
- 每个子模块的命令行入口：`python3 -m patches.mcu_sentry ...`、`python3 -m patches.lib_groups ...`、`python3 -m patches.sr_enhance ...`、`python3 -m patches.qtcar_locator ...`；公共参数 `--transport tunnel|tailscale --host HOST --port PORT --key PATH`。

## 2. A 区：哨兵回放与实时画面（`patches/mcu_sentry.py`）

### 2.1 改了什么

| 目标 | 位置 | 改动 |
| --- | --- | --- |
| `QtCarServer`（`/usr/tesla/UI/bin/QtCarServer`） | 文件偏移 `0xC183F7` / `0xC1852C` | 1 字节 `75 → eb`：`hasMobileDashcamViewer` / `mobileDashcamViewerEnabled` 里 `cmp …,0x434e`（"CN"）后面的条件跳转变为无条件，保留非 CN 分支 |
| 同上 | `0xC184F0` | 入口 6 字节 `55 53 48 8d 35 c7 → b8 01 00 00 00 c3`（`mov eax,1; ret`） |
| 同上 | `hasWebcamFeature` 入口（动态符号 `_ZN12VehicleUtils16hasWebcamFeatureEv`） | 同样改 `b801000000c3`，让 `VehicleConfig.webcam_supported` / `VehicleState.webcam_available` 上报 true；找不到符号只记一条警告，不挡主流程 |
| `libQtCarGUI.so.1.0.0` | 三处运行时定位（`.dynstr → .dynsym → st_value 经 PT_LOAD 换算`） | ① `hasMobileDashcamViewer`：函数体里 `cmp …,0x434e` 紧跟的 jcc → 无条件跳（找不到才退回入口恒 true）；② `mobileDashcamViewerEnabled` 入口恒 true；③ `WebcamSwitch::updateSwitch` 里 `call …; test al,al; je` 的 `je` 抹成 `90 90`（无 premium 时不再禁用实时画面开关） |
| `/etc/sv/hermes-livestream/run` | 用 `awk` 生成去掉 `if /usr/bin/is-factory-gated … fi` 段的副本 `/tmp/hl_run.patched` | bind-mount 覆盖 run 并 `sv up hermes-livestream`；原件备份到 `/tmp/hl_run.orig` |
| `sdv` | `FEATURE_CamViewerServiceEnabled true`、`GUI_CamViewerServiceEnabled true`、`GUI_mobileCameraAccessEnabled true`（10 次重试 + `lv` 回读确认） | 持久配置开关；**写前先把原值记进 `/var/car-menu/.sdv_originals`**（`_snap_sdv_cmd`，只在首次记录），回滚时 `_restore_sdv_cmd` 按记录还原，没记录/unknown 才回 `false` |
| 标志文件 | `/tmp/dashcam/remote_dashcam_enabled`（`chown tesla:tesla`，`chmod 770`） | 必须在服务拉起之后创建，否则会被重启清掉 |

`QtCarServer` 的补丁副本在 `/tmp/QtCarServer.patched`，`bind-mount` 前先 `echo 0 > /sys/kernel/security/xpin/enforce`（否则 xpin 会拒绝挂载），停 `qtcar-carserver` → 复制并 `dd` 打补丁 → 逐处 `od` 回读 → `mount --bind` → `sv start`；GUI 部分同理操作 `qtcar`，并把三处偏移 / 原字节 / 新字节记进 `/var/car-menu/gui_guard.json`（下次启用直接沿用，换固件时才重新按符号定位）。

**共享副本**：A 区 GUI 守卫与 B 区库补丁组共用 `/var/car-menu/libGUI.patch`。`gui_guard_active()` 读 `gui_guard.json` 并确认三处补丁字节仍在副本上；B 区回滚时据此决定是否保留副本与挂载。A 区回滚 GUI 守卫时用 `lib_groups` 探测 B 区是否还有 CG 补丁字节在生效。

### 2.2 回滚顺序（不能乱）

`revert()` 的顺序是：先还原 GUI 守卫与实时画面（要在删标志文件之前，否则 `qtcar` 重启后又可能把标志文件删掉）→ 停 `qtcar-carserver` → `_umount_all(BINPATH)` 逐层卸载 → 删 `/tmp/QtCarServer.patched` 与标志文件 → `echo 1 > xpin/enforce` → 用原版重启 `qtcar-carserver` → 把两个 `CamViewerServiceEnabled` 写回 false。

`_umount_all(target, tries=8)`：每轮统计 `/proc/mounts` 中该目标的层数，`umount` 失败就 `umount -l` + `sleep 1`，循环至多 8 轮，最后输出 `left=N` 并要求 `left=0`。调用方必须先停对应服务（进程映射着文件时普通 `umount` 会 EBUSY，残层会留在 `/proc/mounts`）。

### 2.3 只读门禁 `preflight()`

1. 要求通道可用（`tr.current().check()`）；离线返回 `未连通`。
2. `stat -c %s /usr/tesla/UI/bin/QtCarServer` > 0，否则 `找不到 …（可能不是 Ryzen MCU3）`。
3. 用 `od -An -v -tx1 -j <offset> -N <len>` 读取内置表三处的当前字节，每一处必须是原版（`old`）或已打过（`new`）之一，否则返回 `ok=false`、`mismatches=[…]`，消息提示「先运行定位器」，API 返回 **412** 并阻断启用。
4. 全程不写任何字节（单元测试断言没有 `dd` / `printf` 命令）。

API 的执行顺序固定为：`OPS_LOCK` → `preflight` → `apply`；`apply` 内部还会重新读取并核对一遍 GUI 三处字节（只允许原版或已打过）。定位器与 `--locate` 不持锁，因为它对车机只读。

## 3. B 区：七组库补丁（`patches/lib_groups.py`）

### 3.1 共享副本模型

| 变量 | 车机原件 | 共享副本 | 服务 |
| --- | --- | --- | --- |
| `CG` | `/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0` | `/var/car-menu/libGUI.patch` | `qtcar` |
| `CV` | `/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0` | `/var/car-menu/libVAPI.patch` | `qtcar-vehicle` |
| `CU` | `/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0` | `/var/car-menu/libUtils.patch` | `qtcar-vehicle` |

六组二进制补丁（`vent` 2 处、`theater` 12 处、`drivemodes` 24 处、`otahide` 4 处、`summon` 3 处、`fsd` 24 处，共 69 处）全部只改这三份副本上的「绝对目标字节」，只 `mount --bind` 覆盖 `/usr` 原件、不动原件。副本不存在时才从原件复制；之后一直复用。启用时：对每个涉及变量读 `stat` 与 `od` → 逐处核对「原版或已打过」→ `dd` 写入新字节 → 再 `od` 回读 → 已挂载就不叠层，未挂载才 `mount --bind` + `remount,bind,exec,nosuid,nodev` → `sv restart`。

**`noelon`** 是纯 shell 分支：把 17 个后台 / 日志 / 直播服务的 `run` 换成 `/var/lib/mcu-root-utils/no_elon/disabled.run`（含标记 `#__no_elon_stub__`，`exec /bin/sleep 2147483647` 挂住不退出）再 `sv restart`；把 odin 三个网络脚本（`ICE_INFO_EXECUTE-SCRIPT.py` / `ICE_INFO_SV-COMMAND.py` / `CID_EXEC.py`）复制到 `/var/car-menu/odin/` 并用 `sed` 改写参数名（`inputScript.value→inputScriptX.value`、`inputAction.value→inputActionX.value`、`path.value→pathX.value`）后 bind-mount 覆盖原件，重启 `odin-engine`。

### 3.2 状态与分类

`status(ids)` 一次 SSH 拿回：副本 / 原件大小、每个变量是否挂载、xpin、每处补丁字节的 `od` 结果、noelon 的桩数与 odin 计数。`_classify()`：全部 `new` → `on`；全部 `old` → `off`；有未知字节 → `unknown`（固件不符）；old/new 混合且无未知 → `partial`。`_state_lib()` 在 `on` 但未挂载时降级为 `staged`。`_state_noelon()`：`n_stub>=17` 且三个 odin 脚本都含新名字 → `on`；`n_stub==0` 且都没改 → `off`；否则 `partial`。

### 3.3 只读门禁 `preflight(ids)`

- 对每个 lib 组的每个变量：`[ -f 副本 ] && T=副本 || T=原件`，读取 `T` 大小与原件的 `stat`，并在 `T` 上按每处偏移 `od` 读当前字节。
- 原件不存在或副本/原件都读不到 → `missing`，`ok=false`。
- 任一处字节既不是 `old` 也不是 `new` → `mismatches`，`ok=false`（消息：读到的字节与 2026.26.200.11 原版字节不符或文件缺失，已阻断启用）。
- `noelon`：统计 `/etc/sv/<名>/run` 存在数量（≥1）与三个 odin 脚本都存在（=3）。
- 不创建副本、不写任何字节。

### 3.4 回滚与引用计数

`revert(group_id)`：在副本上把本组字节为 `new` 的位置写回 `old` → 探测其它六组（`_probe`）→ 对每个涉及的变量，若（`CG` 且 `gui_guard_active()`）或任一其它组的对应字节仍为 `new`，保留挂载与副本；否则先 `sv stop` 该变量服务，`_umount_all(原件路径)`，`rm -f 副本` → `sv restart` 服务。若探测其它组失败，回滚**中止并保留**所有挂载与副本（返回 `ok=false`，消息 `探测其他补丁组失败`），宁可不卸也不误卸。

## 4. C 区：SR 显示增强与路口鸟瞰（`patches/sr_enhance.py`）

### 4.1 哈希门禁

| 常量 | 值 |
| --- | --- |
| `ORIG_LIB` | `2b302656634bd2acfbfc0e7c4e16c07c253bddf3503e00a7b60e6acda98faa6d` |
| `ORIG_ZIP` | `c87b77f94d0cb5871e52e81ac01ff29b68f5fd1f41a77a7e33fe004ced9eabf0` |
| `NEW_LIB`（参考产物，对账用） | `cd80f22434d5922971b8c1aad18a90baf776e4a26618845fba998fe38c0a624b` |
| `NEW_ZIP`（参考产物，对账用） | `c03c44875e2a05d2a00d4e99fad0d77129499fb23cba277245d37e66726dacd9` |
| `JUNC_HASH`（相机区 `0x140540..0x141caf`） | `c632c862d35a48efeb0a9647298362e4e56553e7729424da1aba32e068a5bfc8` |

`preflight(side)`：通道可用 → `_stat_raw()`（`stat` 尺寸、`sha256sum`、`/proc/mounts` 层数、`sv status apviz`、xpin）→ lib / zip 必须存在 → 未挂载补丁层时 `lib` 哈希必须等于 `ORIG_LIB`、`zip` 必须等于 `ORIG_ZIP`；`side∈{2,3}` 且未挂载时再读 6 KB 相机区核对 `JUNC_HASH`。已存在补丁挂载层时返回 `ok=true, mounted=true` 并在消息里说明 apply 会先停 apviz、清层、重新核对原版哈希（防重复点击卡死）。

### 4.2 lib 构建（`build_lib(stock, side=2)`）

1. 校验 `sha256(stock)==ORIG_LIB`，否则 `ValueError: 原版库哈希不符（需要 2026.26.200.11）`。
2. 校验相机区哈希（`stock[JUNC_LO:JUNC_HI]`）。
3. 依次应用 `_records()` 的 28 处写入：18 处 `dd` 补丁（`DDPATCH`）+ 10 处 hook（`HOOKS`，文件偏移 = 虚拟地址 `va - 0x1000`，`call/jmp rel32` 指向 `.code` 中符号地址，`weights` 必须在调用后补回 `mov rdi,[r15+0x708]` 的 7 字节，否则 `start_frame` 会拿野指针崩溃）。已打过的处跳过；原字节不符即抛错。
4. `_elf_writes(head8K, size)`：解析 ELF64 程序头，要求 `size < PH(0x280000)`、`PH + 新表长度 <= CODE(0x280300)`、`0 < STATE_SIZE <= PH - STATE`、最后一个 `PT_LOAD` 是 RW 且 `p_vaddr+p_memsz == STATE(0x243aa0)`；把段 0 的 `p_offset/p_vaddr/p_paddr/p_filesz/p_memsz` 改成新段表页，把 RW 段 `p_memsz += STATE_SIZE(143072)`，追加一个 RX 段（`CODE..CODE+CODE_SIZE(5648)`），写回 `e_phoff` 与 `e_phnum+1`，并把新表写到 `PH`、代码页写到 `CODE`。
5. 产物补齐到 2,627,856 字节；`side∈{2,3}` 时再写路口鸟瞰三块：决策块 `0x141b10` 129 字节（只改第 22 字节的立即数）、跳板 `0x142992`（7 字节）与 `0x14193b`（10 字节）。

`_keylist(side)`：基础 6 处关键字节（showBev、laneHealth、gold hook、truck、两处 gate）+ `side>0` 时 4 处（决策块头 8 字节、立即数字节、两处跳板前缀）。

### 4.3 zip 构建（`build_zip(stock)`）

校验 `sha256(stock)==ORIG_ZIP`；只读中央目录与 4 个条目（`shaders/spline_segment.shader`、`skins/m3_day_colors.tres`、`m3_night_colors.tres`、`m3_daydark_colors.tres`）；`_shading()` 改写 shader（rim/vertex/alpha/fade 等），`_palette()` 改两行 `Color(…)`（白天 `0.03137/0.70` 与 `0/0.50`，夜间 `0.96078/1` 与 `0.85490/1`）；原地替换压缩数据与本地头/中央目录的 CRC、压缩大小、原始大小，重压缩后不得比原版大；重建后用 `zipfile.testzip()` 与逐条内容比对。

### 4.4 车机原地构建 `apply(side)`

1. `_stat_raw()`，要求两文件存在；记下当前挂载层数。
2. 有旧挂载层 → `_svc_restart(wait=2)` 停 apviz → `_clear_layers()` 普通 `umount` 逐层清 LIB/ZIP → 核对清层后 `sha256sum` 必须等于原版哈希，再重读尺寸（清层前看到的是被挂载覆盖后的尺寸，拿它套原版 ELF 约束必然失败）。
3. 只读：取 ELF 头 8 KB → `_elf_writes`；`side>0` 时读相机区核对 `JUNC_HASH`；`_zip_plan()` 只读 zip 四个条目 → 本机改写 → 得到 dd 写入表。此时 apviz 照常运行。
4. `cp` 原件到 `/var/car-menu/libApVizGodot.new` 与 `ap_visualization.new`（`chmod 644`）。
5. 分批 `base64 -d | dd of=… bs=1 seek=… conv=notrunc`：28 处补丁 → 段表 + 代码页 → 路口鸟瞰三块 → zip 4 条目（每批命令行 ≤ 12000 字符）。
6. 校验副本尺寸（2,627,856 / 162,966,704）与关键字节（6 或 10 处）。
7. 落位（`mv -f` 成 `.patch`）→ `sv stop apviz` → bind-mount lib + zip → `sv restart apviz`（失败则立即 `sv restart` 把 apviz 拉回）→ 对 `/usr` 路径再跑关键字节、哈希回读（等于 `.patch` 文件的 sha256、且不等于原版）。

### 4.5 回滚

`revert()`：`sv stop apviz` + `sleep 2` → `_clear_layers()` 普通逐层 `umount` → `rm -f` 四个 `.patch`/`.new` 文件 → `sv restart apviz` → `_stat_raw()` 核对 lib/zip 哈希回到原版哈希，否则返回 `ok=false` 并列出两个哈希让你手工核对。

## 5. 只读定位器（`patches/qtcar_locator.py`）

`locate(path)` 用 `pyelftools` 找 `.dynsym` / `.symtab` 中含 `hasMobileDashcamViewer`、`mobileDashcamViewerEnabled` 的符号，`capstone` 在函数体内找 `cmp reg, 0x434e` 后紧跟的条件跳转（2 字节 `7x → eb xx` 或 6 字节 `0f 8x → e9 rel32`），再给出 enabled 入口 6 字节。ET_REL 支持按节区偏移换算。

没有依赖时回落到 `KNOWN["2026.26.200.11"]`（同一张表，`mcu_sentry.DEFAULT_PATCHES` 与之一致，单元测试断言），但**先用文件实际字节核对三处**：任何一处既不是 old 也不是 new 就返回 `ok=false, missing_deps=true`，提示安装 `capstone + pyelftools` 后重新定位；三处都对得上才返回 `ok=true, source=builtin, verified_bytes=true`。

GUI 三处与 `hasWebcamFeature` 不走这个定位器，由 `mcu_sentry` 在车机上用 `.dynstr → .dynsym → PT_LOAD` 自行定位（车机 grep 是 busybox 无 `-b`：先确认 `/usr/bin/grep` 是 GNU 才用 `-b`，否则 busybox `strings -t d` 精确匹配，最后 `od -An -v -tx1` 全段 hex + awk 兜底）。

## 6. API 契约（`app.py`）

| 路由（POST，需 Token） | 请求体 | 说明 |
| --- | --- | --- |
| `/api/patches/status` | `{area: sentry\|groups\|sr, id?, ids?, transport?}` | 只读现状，直接返回模块 `status()` 结果 + `area` + `transport`（脱敏） |
| `/api/patches/preflight` | 同上 + `side?` | 只读探针 |
| `/api/patches/groups/list` | `{}` | 七组静态清单 |
| `/api/patches/groups/apply` · `/revert` | `{id, transport?}` | 应用 / 回滚一组 |
| `/api/patches/sentry/apply` · `/revert` | `{restart?, transport?}` | A 区整体 |
| `/api/patches/sentry/live/apply` · `/live/revert` | `{restart?, transport?}` | 仅实时画面 |
| `/api/patches/sentry/locate` | `{bin?, transport?}` | 本地二进制或经传输拉取后定位（只读） |
| `/api/patches/sr/apply` · `/revert` | `{side?, restart?, transport?}` | C 区，`side ∈ {0,2,3}` |
| `/api/rootssh/install-patch-deps` | `{}` | 安装 `capstone` + `pyelftools` 到 `rootssh_runtime/pydeps/` |
| `/api/image/build` | `{size_mb?, command?, label?, filename?}` | 生成离线镜像到 `exports/`，与打包任务共用 `BUNDLE_LOCK` |

`transport` 形如 `{mode: "tunnel"}` 或 `{mode: "tailscale", host: "tesla-mcu", port: 22, key: "/path/to/key"}`（key 只接受本机已存在的普通文件）。**客户端不能传偏移、字节、命令或脚本**。状态码：`200` 请求已处理（`ok` 字段看结果）；`400` 参数 / 白名单 / side 非法或执行返回 `ok=false`；`409` `OPS_LOCK` 被占用（U 盘写入 / 恢复 / 其它补丁写操作进行中）或镜像打包忙；`412` 启用前只读探针未通过，响应带 `preflight` 明细；`500` 引擎内部异常（锁在 `finally` 中释放，已由测试覆盖）；`403` Host / Origin / Token 校验失败（由统一 HTTP 层处理）。

## 7. 命令行速查

```bash
# A 区
python3 -m patches.mcu_sentry --status
python3 -m patches.mcu_sentry --preflight
python3 -m patches.mcu_sentry --apply [--no-restart]
python3 -m patches.mcu_sentry --revert
python3 -m patches.mcu_sentry --live | --live-revert
python3 -m patches.mcu_sentry --locate [--bin /local/QtCarServer]
# 经 Tailscale
python3 -m patches.mcu_sentry --status --transport tailscale --host tesla-mcu

# B 区
python3 -m patches.lib_groups --list
python3 -m patches.lib_groups --status [--id vent]
python3 -m patches.lib_groups --preflight [--id fsd]
python3 -m patches.lib_groups --apply --id otahide
python3 -m patches.lib_groups --revert --id fsd

# C 区
python3 -m patches.sr_enhance --status
python3 -m patches.sr_enhance --preflight --side 2
python3 -m patches.sr_enhance --apply --side 2
python3 -m patches.sr_enhance --revert
python3 -m patches.sr_enhance --build --lib libApVizGodot.so.1.0.0 --zip ap_visualization.zip --side 2   # 纯本地离线构建
python3 -m patches.qtcar_locator --bin /tmp/QtCarServer [--human]
```

CLI 的 `--apply` 不做 API 层那层 preflight 预检（直接调模块，模块内部仍会核对原版字节 / 哈希后才写入）；正式使用请走 Web UI / API，或在 CLI 先跑 `--preflight`。`mcu_sentry --patches <JSON>` 仅用于本地调试自定义补丁表，API 不接受该参数。

## 8. 换固件的流程

1. 驻车，通道连通，先「读取现状」记录原始哈希 / 尺寸。
2. **A 区**：`--locate`（或用 `--bin` 指向本地 QtCarServer）拿新的三处偏移与字节；缺依赖先装（⑥ 页「安装 capstone + pyelftools」）。GUI 三处与 `hasWebcamFeature` 动态定位不需要改表。定位结果与内置表不同时，需要把新偏移更新到 `qtcar_locator.KNOWN` 与 `mcu_sentry.DEFAULT_PATCHES`（两处保持一致，测试会检查）。
3. **B 区**：七组偏移与 old 字节全部绑定固件；任何一处不符 preflight 会 412 阻断，不要绕过。
4. **C 区**：`ORIG_LIB` / `ORIG_ZIP` / `JUNC_HASH` 不符时 preflight 与 `build_lib` / `build_zip` 都会拒绝；需要重新分析并更新哈希、偏移与关键字节表。
5. 更新后先跑单元测试（`python3 -m unittest tests.test_patches`）再上车只读验证。

> 想一次性把补丁、Root 通道与 Tailscale 都撤掉：用「① 通道 → 还原与清理（后路）」或车机上的 `rootssh/unroot.sh --apply`，详见 [restore-and-ota.md](restore-and-ota.md)。

## 9. 排障

| 现象 | 可能原因 / 处理 |
| --- | --- |
| 状态返回「SSH 通道未连通」 | 隧道模式：先在「车机 Root SSH → ①」建立隧道（状态栏 2200 已连通）；Tailscale 模式：确认主机名解析、车机 `tailscaled --ssh` 已运行、本机密钥可用 |
| 启用返回 412 且消息提到原字节 / 原版哈希 | 固件不是 `2026.26.200.11` 或文件已被改过；先「读取现状 / 定位偏移」核对，不要继续 |
| 启用返回 409 | 有 U 盘写入 / 恢复或其它补丁写操作在进行；等它结束后重试（同一把 `OPS_LOCK`） |
| A 区提示「GUI 守卫失败（QtCarServer 部分已打上）」 | `libQtCarGUI` 三处定位或字节核对失败；`--status` 看 `gui_guarded`，重新读取后再试或直接回滚 |
| 实时画面步骤失败但回放已打上 | 看 `steps` 里哪一步失败：`hermes-livestream` 的 run 结构变了（要求仍有 `RunSandbox` 且去掉后无 `is-factory-gated`）或 `sdv GUI_mobileCameraAccessEnabled true` 回读不是 true（Debug 服务未起，10 次重试后放弃） |
| 回滚后 `/proc/mounts` 里仍有残层 | `_umount_all` 返回 `left=N`；先确认对应服务已停，再重试回滚（每轮最多 8 层，含 `umount -l` 兜底） |
| B 区某组显示「字节不符 (unknown)」 | 该组偏移处既不是 old 也不是 new：固件不同或副本被别的工具改过；不要启用，核对固件 / 手工检查副本 |
| C 区提示「副本尺寸不对」或「关键字节自检没过」 | 产物与预期不符（固件不同或构建异常）；未切换挂载，apviz 仍在跑原版，可安全重试 |
| C 区「清完挂载后文件不是原版哈希」 | 车机上 lib/zip 已被其它方式改过；工具不会盲改，先手工核对 |
| 车机重启后状态回到未挂载 | 正常：bind-mount 不持久，回第⑥页重跑；配置类开关（`sdv`）仍保留 |
| 定位器返回 `missing_deps` | 点「安装 capstone + pyelftools」（联网，装到 `rootssh_runtime/pydeps/`，不污染系统 Python） |
| `apt` 等系统 Python 无 pip 导致安装失败 | 用带 pip 的 python.org 安装或 `python3 -m ensurepip` 后重试；界面会显示 pip 的原始输出 |

## 10. 测试对照（`tests/test_patches.py`）

- `TransportTests`：tunnel 动态密钥 / 端口读取、tunnel 不接受外部改向、tailscale 默认值与非法输入、环境变量回退、两种模式 ssh 选项、`using` 嵌套、Target→Transport 转换、CLI 解析、check 语义。
- `SentryTests`：状态解析（含离线、缺二进制）、`_umount_all` 命令生成与残层判定、`hexdd` 命令格式、preflight 通过 / 原字节不符阻断（且无写命令）/ 缺二进制 / 离线。
- `LibGroupsDataTests` / `LibGroupsLogicTests`：七组 id 与数量、69 处补丁 old/new 等长、同库偏移不重叠、FSD 24 处、路径与共享副本一致、`_classify` / `_state_lib` / `_state_noelon`、`_apply_lib` 字节不符时不发 dd、已打过时写 2 处并 mount、`_revert_lib` 探测失败保留挂载、preflight（通过 / 不符 / 离线 / 未知名 / noelon）。
- `SrDataTests`：28 处写入表与 18+10 数量、关键字节 6/10 处、路口鸟瞰数据与立即数、哈希门禁、合成 ELF 段表写入与非法布局、配色改写、zip 分发、preflight（原版哈希 / 缺文件 / 相机区哈希 / 已挂载 / side 非法 / 离线）、状态解析、`_keycheck`。
- `LocatorTests`：内置表结构且与 `DEFAULT_PATCHES` 一致、缺依赖时字节核对、缺文件、`human()`。
- `PatchApiTests` / `ImageApiTests` / `UiAndRootsshKitTests`：路由注册、参数与白名单校验、`OPS_LOCK` 冲突 409、启用前 preflight 强制 412、成功路径传参、异常后锁释放、回滚不需要 preflight、Tailscale 目标透传、镜像导出与非法输入 / 忙、UI 第⑥页元素与无硬编码密钥、依赖安装器参数。
- 回归用例（v1.1.1）：`test_preflight_probe_command_uses_real_fs_protocol_in_shell`（把 B 区探针命令交给真实 `sh` 执行并把输出喂回 preflight）、`test_locate_delegates_to_in_package_locator` / `test_cli_entrypoint_emits_json_without_undefined_names`（A 区定位与 CLI）、`RuntimePathsTests`（只读资源根与可写数据根拆分）、`tests/test_tesla_usb_root.py` 的 `test_4kn_raw_device_rejects_sub_block_reads` 与 `test_windows_geometry_returns_512byte_units_for_4kn`（4Kn MBR 整块读、Windows 扇区单位）。
