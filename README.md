# Tesla Root Ultra

把两条特斯拉车机研究路线合并成的一套本地工具：**U 盘 Root 写入 + Tailscale 入口 + 反向 SSH 通道 + 车机二进制补丁引擎**，macOS / Windows / Linux 通用，纯 Python 标准库 + 单文件 Web UI，零编译。界面采用极简全出血设计语言，支持**自动 / 浅色 / 深色**三态主题一键切换。

- **U 盘 Root 写入**：自动识别外置 USB 磁盘，按条件逐项预检，构造 512 字节 Intel ISM 负载，一键备份原扇区并写入整盘 `N-2`，写入后逐字节回读校验，可一键恢复。支持 **512 B 传统盘与 4Kn（4096 B 逻辑块）盘**（整块读改写），并可在无 U 盘时导出**离线镜像**。
- **车机 Tailscale 入口**：车机 root 之后，生成安装命令、打包离线安装包、给出三种安装方式。
- **车机 Root SSH**：一键制作触发 U 盘并启动 HTTP / 反向 SSH 通道；隧道连通后提供 **① 通道 · ② 车机配置开关（320 项候选）· ③ 自定义命令 · ④ 文件管理 · ⑤ AI 帮改 · ⑥ 车机补丁**。
- **⑥ 车机补丁引擎**：A 哨兵回放与实时画面、B 七组库补丁（vent / theater / drivemodes / otahide / summon / fsd / noelon）、C SR 显示增强与路口鸟瞰。所有写操作都经由统一传输层（默认动态密钥隧道，可切 Tailscale 主机），启用前强制只读探针，不匹配直接阻断。
- **后路（还原与清理）**：「① U 盘 / SSH 通道」第 4 张卡片可先只读检查、再一键清理车机并还原到 Root 前——按首次 root 时的快照还原或删除被覆盖的 ssh 文件、卸掉补丁挂载与残留、按 `.sdv_originals` 还原配置原值、移除 Root 通道与（可选的）Tailscale 自启项，最后恢复 U 盘原扇区并 `reboot`。流程、自检清单与 OTA 升级前步骤见 [docs/restore-and-ota.md](docs/restore-and-ota.md)。

> 请仅对**自有或获明确授权**的车辆与设备操作，并遵守所在地区法律法规。该 U 盘触发路径在 `2026.38.5.13` 已修复；工具只在隔离虚拟机（原厂 `2026.26.6.5` 用户空间）中验证过固定标记命令以 UID 0 执行，**不代表某版本以下的所有实车都能直接获得 root**，请以实车固件规则核对为准。

## 固件兼容矩阵

| 能力 | `2026.26.6.5` | `2026.26.200.11` | `2026.26.300.12` | `2026.38.5.13` |
| --- | --- | --- | --- | --- |
| U 盘 `REMOVE_CMD` 触发 | 隔离 VM 验证（标记命令 UID 0） | 规则含该路径（以实车核对） | 规则已移除该路径 | **已修复** |
| A 区 哨兵回放 / 实时画面（内置偏移） | — | 真车验证过的补丁逻辑（合并后需复测） | — | 不适用 |
| B 区 七组库补丁 | — | 真车验证过的偏移表（合并后需复测） | — | 不适用 |
| C 区 SR 增强 + 路口鸟瞰 | — | 真车验证过的构建 / 哈希门禁（合并后需复测） | — | 不适用 |
| A 区 GUI 守卫 / hasWebcamFeature | 按动态符号定位（`.dynstr`→`.dynsym`→`PT_LOAD`），跨固件可用 | 同左 | 同左 | 未验证 |
| QtCarServer 三处偏移定位器 | 需 `capstone` + `pyelftools` | 内置表，字节自动核对 | 需定位器 | 需定位器 |

**合并后的验证边界**：补丁引擎的字节改动逻辑在 `2026.26.200.11` 真车上验证过；并入本仓库后，「动态密钥隧道 + 补丁引擎」联动、Tailscale 传输通道、4Kn 真盘写入**尚未在真车 / 真盘上复测**。首次使用请驻车，先「读取现状 / 只读探针」，确认固件版本与哈希后再写入。补丁均为 bind-mount 覆盖，**车机重启后失效需重跑**。

## 界面预览

> 截图使用界面内置的**演示模式**（`?demo=1` 或直接打开 `ui/index.html`），全部为模拟数据，不会触碰真实磁盘或车机。右上角支持 **自动 / 浅色 / 深色** 主题实时切换。

**「U 盘 Root 写入」（深色 / 浅色双主题）**：设备预检、命令配置、负载预览（十六进制 / ASCII / SHA-256）、一键写入与恢复。

![U 盘 Root 写入界面（深色）](docs/screenshots/usb-root.png)

![U 盘 Root 写入界面（浅色）](docs/screenshots/usb-root-light.png)

**「车机 Tailscale 入口」**：填表生成带字节进度条的 stage-1 命令，一键打包离线包。

![车机 Tailscale 入口界面](docs/screenshots/car-tailscale.png)

**「车机 Root SSH」**：①~⑤ 通道、车机配置开关、自定义命令、文件管理与 AI 帮改。

![车机 Root SSH · U 盘 / SSH 通道](docs/screenshots/rootssh-channel.png)

![车机 Root SSH · 车机配置开关](docs/screenshots/rootssh-config.png)

![车机 Root SSH · AI 帮改](docs/screenshots/rootssh-ai.png)

**「车机 Root SSH · ⑥ 车机补丁」**：传输通道切换、A/B/C 三区卡片、每项「读取现状 / 启用 / 回滚」、演示模式 Mock 状态。

![车机 Root SSH · 车机补丁](docs/screenshots/patches-sentry.png)

## 快速开始

环境要求：Python 3.9+（macOS / Linux 通常自带；Windows 从 python.org 安装并勾选 Add to PATH）。界面与核心功能只用标准库；`asyncssh`（反向 SSH 服务）与 `capstone` + `pyelftools`（跨固件定位器）为可选依赖，可在界面一键安装到 `rootssh_runtime/pydeps/`，不修改系统 Python。

| 系统 | 双击这个文件 | 说明 |
| --- | --- | --- |
| macOS | `启动 Tesla Root Suite.command` | 首次若被拦截：右键 → 打开，或终端 `chmod +x` 后运行 |
| Windows | `启动 Tesla Root Suite.bat` | 需要系统自带 `powershell.exe`（Win10/11 默认有）与 OpenSSH 客户端 |
| Linux | `python3 app.py` | 写入时通过 `pkexec` 弹授权；没有则 `sudo python3 app.py` |

```bash
python3 app.py                  # 默认 http://127.0.0.1:8686/ ，端口被占用自动顺延
python3 app.py --view car       # 直接打开「车机 Tailscale 入口」
python3 app.py --view rootssh   # 直接打开「车机 Root SSH」；深链 ?view=rootssh&sub=patches
python3 app.py --no-browser --port 9000
```

运行时数据位置：源码运行时默认在仓库根目录的 `backups/`、`exports/`、`rootssh_runtime/`（均已 `.gitignore`），可用环境变量 `TESLA_ROOT_DATA` 改到别处；PyInstaller 冻结包自动改用平台用户数据目录（macOS `~/Library/Application Support/TeslaRootSuite`、Windows `%APPDATA%\TeslaRootSuite`、Linux `~/.local/share/tesla-root-suite`），只读资源仍从包内解包目录读取（见 `runtime_paths.py`）。

界面与 API **只监听 `127.0.0.1`**，并校验 `Host` / `Origin` / `Sec-Fetch-Site` 与页面注入的随机请求头 `X-Tesla-Root-Token`（每次启动重新生成）。**不要用 `file://` 直接双击 `ui/index.html` 当正式界面**（那种打开方式只进入静态演示模式）。

## 目录结构

```text
tesla-root-suite/
├── README.md  LICENSE  .gitignore  .github/workflows/ci.yml
├── 启动 Tesla Root Suite.command / 启动 Tesla Root Suite.bat
├── app.py                 # 本地 HTTP 服务 + REST API（仅 127.0.0.1 + Token 鉴权）
├── usb_core.py            # 负载构造、三平台枚举与预检（512B / 4Kn）、备份索引、离线镜像、提权调用
├── helper.py              # 特权辅助程序：整块读-改-写 + 严格回读校验 + Win32 错误诊断
├── car_kit.py             # Tailscale 入口后端（stage-1 命令生成、离线包构建）
├── rootssh_kit.py         # Root SSH 通道后端（动态密钥、HTTP+Token、asyncssh、隔离依赖安装）
├── rootssh_ops.py         # 运维业务层（配置开关、自定义命令、文件管理、AI 帮改）
├── runtime_paths.py       # 只读资源根（BUNDLE_ROOT）与可写数据根（data_root）拆分：源码 / PyInstaller 冻结包通用
├── patches/               # 车机二进制补丁引擎
│   ├── transport.py       # 统一 SSH 传输：动态密钥隧道（默认）/ Tailscale 主机
│   ├── mcu_sentry.py      # A 区：哨兵回放 + GUI 守卫 + 实时画面 + preflight
│   ├── qtcar_locator.py   # A 区：QtCarServer 跨固件定位器（capstone / pyelftools 可选）
│   ├── lib_groups.py      # B 区：七组库补丁（共享副本 + 引用计数回滚）+ preflight
│   └── sr_enhance.py      # C 区：SR 显示增强 + 路口鸟瞰（车机原地构建）+ 车道平滑数据
├── car/                   # Tailscale 车机部署脚本包
├── rootssh/               # catalog.tsv（320 项候选表）、fixip.template.sh（首运快照 + ListenAddress 127.0.0.1）、unroot.sh（车机侧还原/清理脚本）、README.md
├── ui/index.html          # 单文件前端（内联 CSS/JS，无外部依赖）
├── docs/                  # 逆向分析归档 + patches-guide.md + restore-and-ota.md + screenshots/
├── packaging/             # PyInstaller 统一打包说明与 spec 骨架（可选）
└── tests/                 # 单元测试（含 test_patches.py、test_unroot.py，共 257 项；1 项在缺少 asyncssh 时跳过）
```

## 一、U 盘 Root 写入

1. 准备专用、已备份的 U 盘：逻辑块 512 B 或 4Kn、MBR 分区表、末尾保留未分配空间。界面「如何准备符合要求的 U 盘？」有一键复制命令（会清空整块 U 盘）。
2. 插入 U 盘 → 选中 → 确认四枚预检全绿（外置 USB / 512 B 或 4Kn 逻辑扇区 / MBR / 尾部未分配）。
3. 选择固定标记命令或自定义命令（≤474 字节可打印 ASCII），查看负载预览。
4. 勾选确认 →「备份并一键写入 U 盘」→ 系统授权 → 等待回读校验。
5. 驻车后插入车机 USB 口，等 3~5 秒再拔出；同一次启动中检查 `cat /run/usb-cmd-marker`（期望 `usb-cmd-ok`）与 `ls -ln /run/usb-cmd-marker`（属主 UID 0）。
6. 验证后点「立即恢复原扇区」，核对原始 SHA-256。

**4Kn 盘**：载荷语义不变，仍写「按 512 字节计的总扇区数 - 2」那个 512 字节区间（`offset = (total_bytes // 512 - 2) * 512`）。helper 会读出整个 4096 字节逻辑块 → 整块备份 → 只替换块内对应 512 字节 → 整块写回（Windows 带 `FILE_FLAG_WRITE_THROUGH`）→ 关闭句柄重开整块回读校验；恢复兼容旧版 512 字节备份（读-改-写切片）与整块备份。Windows 错误诊断为中文：写保护、设备占用、4Kn 参数错误、容量虚标等。

**离线镜像（不写物理盘）**：界面「U 盘 Root 写入 → 高级 · 导出离线镜像」或命令行：

```bash
python3 usb_core.py --image exports/tesla-root-64mb.img --size-mb 64
python3 usb_core.py --hex --command '/bin/sh -c "printf usb-cmd-ok >/run/usb-cmd-marker"'
```

生成稀疏镜像：LBA0 MBR（FAT32 LBA 0x0C）→ LBA 2048.. FAT32 分区（含 `TeslaCam/{RecentClips,SavedClips,SentryClips}`）→ 尾部 2048 扇区未分配 → `N-2` 为 512 字节载荷 → `N-1` 留空。可用 `dd if=… of=/dev/rdiskN bs=1m` 或 Rufus 写入专用盘（会清空整盘）。参数：`--size-mb` 36–4096，`--label` A-Z0-9_ 最多 11 字符。

## 二、车机 Tailscale 入口

车机 root 后，把 Tailscale 装进车机可写持久目录，以 userspace 模式运行 `tailscaled`（不依赖 `/dev/net/tun`、不改路由与 DNS），通过 Tailscale SSH 获得 `ssh root@tesla-mcu`。界面可填 auth key 生成 stage-1 命令、打包脚本包 / 完整离线包。**本工具不内置任何远程安装脚本地址**：`car/install.sh` 的 HTTPS 地址请填你自行托管的位置；离线包（`./car/offline-bundle.sh --scripts-only` 或含官方静态二进制的完整包）见 [car/README.md](car/README.md)。

## 三、车机 Root SSH

双击启动器 →「车机 Root SSH」：选同网段网卡与专用 U 盘 →「一键制作 U 盘并启动 SSH」→ 车机插拔 U 盘 → 状态栏「车机隧道 2200 已连通」→ 使用 ②~⑥ 页。

- 本机 HTTP `所选网卡IP:8000` 只对带随机 `?t=` token 的 `GET /fixip.sh` 响应；反向 SSH `:2222` 只接受 `rev` 用户 + 本机生成的 `id_rev` 公钥，转发的目标白名单仅 `127.0.0.1/::1` 的 `2200/2201`；车机侧独立 sshd 只监听 `127.0.0.1:2222`。
- 密钥首次制作 U 盘时生成、放在 `rootssh_runtime/keys/`（已 `.gitignore`，权限 0600）；**重新制作 U 盘**才会轮换 `id_rev`，「停止后台服务 → 只启动 SSH 通道」不会轮换，车机上的隧道会自动重连。仓库内**没有任何私钥**。
- 配置写入只允许内置 320 项候选表中的键，写入后立即 `lv` 回读；文件保存前备份 `.bak`；AI 只能给候选与建议值，写入需确认并回读校验。
- 详细步骤、端口表、排障见 [rootssh/README.md](rootssh/README.md) 与 [rootssh/catalog.tsv](rootssh/catalog.tsv)。

**执行通道（②~⑥ 通用）**：默认走本地反向 SSH 隧道 `127.0.0.1:2200`（电脑和车机同一 Wi‑Fi/热点）。在「⑥ 车机补丁 → 执行通道（②~⑥ 通用）」切到 **Tailscale 主机** 后，② 配置开关、③ 自定义命令、④ 文件管理、⑤ AI 帮改、⑥ 补丁、清理车机全部改走 Tailscale：端口填 **2222**（本工具装在车机上的 `sshd_tesla`，后端自动用 `rootssh_runtime/keys/id_tesla`，不用改 tailnet ACL，推荐）或 **22**（Tailscale 自带 SSH，需要在 Tailscale 后台 Access controls 里有允许 ssh 到 `root` 的规则）。选了 Tailscale 而主机不可达时会明确报错，不会悄悄回落到隧道。

## 四、车机补丁引擎（⑥ 车机补丁）

完整原理、哈希门禁与回滚手册见 **[docs/patches-guide.md](docs/patches-guide.md)**。要点：

**执行通道**：默认 `tunnel` —— 读取 `rootssh_kit` 动态生成的 `rootssh_runtime/keys/id_tesla` 与回环端点 `127.0.0.1:2200`；可选 `tailscale` —— `root@<host>:22`（默认 `tesla-mcu`），使用系统默认密钥，known_hosts 记在 `rootssh_runtime/known_hosts_patch`（首次接受，之后变更即拒绝）。`tunnel` 模式不接受外部覆盖 host/port/key/user。

| 区域 | 内容 | 关键门禁 |
| --- | --- | --- |
| **A 哨兵回放与实时画面** | `QtCarServer`：三处内置偏移（两处 CN 判断 `75→eb`、入口恒 true）+ 按符号动态定位 `hasWebcamFeature` 入口恒 true；`libQtCarGUI` 三处守卫（has 的 CN 跳转改无条件 / enabled 入口恒 true / `WebcamSwitch::updateSwitch` 跳过 premium）；`hermes-livestream` 的 run 去掉 `is-factory-gated` 门控并 bind-mount；`sdv GUI_mobileCameraAccessEnabled true` 并回读；建 `/tmp/dashcam/remote_dashcam_enabled`；`FEATURE_CamViewerServiceEnabled` / `GUI_CamViewerServiceEnabled` | preflight 核对 `QtCarServer` 存在且三处字节 ∈ {原版, 已打过}；GUI 三处按 `.dynstr→.dynsym→PT_LOAD` 动态定位（优先沿用 `gui_guard.json` 记录）；`GUI_mobileCameraAccessEnabled` 置 true（GUI 开关） |
| **B 七组库补丁** | `vent`（2 处）· `theater`（12 处）· `drivemodes`（24 处）· `otahide`（4 处）· `summon`（3 处）· `fsd`（24 处，GUI+VAPI 各 12）· `noelon`（17 个服务 sleep 桩 + odin 三脚本改写）。六组二进制补丁共用 `/var/car-menu/libGUI.patch` / `libVAPI.patch` / `libUtils.patch` 副本，每组只改自己的字节；回滚一组时若其它组或 A 区 GUI 守卫仍在使用该副本则保留挂载 | 启用前 preflight 对「将被打补丁的文件（已有副本用副本，否则用原件）」逐处核对 old/new，不符 412 阻断；启用时逐处回读校验后才 mount；回滚后回读 |
| **C SR 显示增强与路口鸟瞰** | `libApVizGodot`：18 处 dd 补丁 + 10 处 hook + 追加段表页 / 代码页（`.code` 0x280300，5648 B）；`ap_visualization.zip`：shader + 三套配色（`m3_day/night/daydark`）原地改写 4 个条目；`side ∈ {0,2,3}` 控制路口鸟瞰门限（决策块 0x141b10 + 两处跳板） | preflight：lib/zip 存在；未挂载补丁层时 lib/zip 必须等于 `ORIG_LIB` / `ORIG_ZIP`（2026.26.200.11），开启路口鸟瞰还须相机区 `0x140540..0x141caf` 哈希 == `JUNC_HASH`；apply 内再次清层核对原版哈希、核对 ELF 布局约束、产物尺寸 2,627,856 B 与 6/10 处关键字节，失败自动拉起 apviz |

**安全护栏**：所有 `/api/patches/*` 写接口持与 U 盘写入共用的 `OPS_LOCK`（互斥，冲突返回 409）；启用前必跑 preflight，不通过返回 **412** 并带探针明细；客户端只能选 `area / id / side / restart / transport`，不能传偏移、字节或命令；`groups` 的 `id` 必须在七组白名单内；`side` 只允许 0/2/3；`transport` 的 host / port / user / key 经严格校验。**回滚**：单组只还原本组字节；共享副本引用计数（含 A 区 GUI 守卫）归零才停服务、逐层 `umount`（失败 `umount -l` 兜底，最多 8 轮）并删除副本。

**定位器**：`python3 -m patches.qtcar_locator --bin /path/QtCarServer`。没有 `capstone` + `pyelftools` 时回落到内置偏移表，并**用文件实际字节核对**三处，不符即拒绝并提示安装依赖（界面「⑥ 车机补丁 → 安装 capstone + pyelftools」装到 `rootssh_runtime/pydeps/`）。

**演示模式**：`?demo=1` 或直接打开 `ui/index.html` 时，第⑥页自动拉取一次 Mock 现状（三区状态、点启用 / 回滚只改内存里的模拟状态，日志与探针明细齐全），不会发起任何真实请求。深链示例：`http://127.0.0.1:8686/?view=rootssh&sub=patches`。

## 安全设计

- **服务端不信任前端**：`/api/write`、`/api/restore` 只收设备标识与命令文本，写入前重新枚举并预检；扇区位置、负载内容由服务端重算。
- **本地 API 防跨站**：`/api/*` 只接受 `Host` 为 `127.0.0.1:<端口>` / `localhost:<端口>` 的同源请求（校验 `Origin` / `Sec-Fetch-Site`），并必须带页面注入的随机 `X-Tesla-Root-Token`。
- **特权步骤二次复核**：`helper.py` 以管理员权限独立检查逻辑块（512 / 4096）、512 单位总扇区数、目标恰为 `N-2`、扇区 0 带 `0x55AA` 的 MBR、拒绝 GPT 保护性分区 `0xEE`、目标不落在任何主分区（主分区表项按逻辑块换算）内。
- **只改一个 512 字节区间**：4Kn 上也只是整块读-改-写，其余字节原样并在回读时整块比对；分区表、分区数据、GPT 备份区不触碰。
- **备份先行 + 防重复覆盖**：写前整块备份（0600 + 回读 SHA-256）；同一设备存在 `written` / `needs_restore` 记录时拒绝再次写入，必须先恢复。
- **补丁安全**：见上一节（OPS_LOCK、preflight、白名单、只读探针；`tunnel` 目标固定回环；Tailscale 用 `accept-new` + 专用 known_hosts；动态密钥，不落盘到仓库）。
- **依赖隔离**：`asyncssh` / `capstone` / `pyelftools` 只装到 `rootssh_runtime/pydeps/`（已 `.gitignore`）。

## 运行测试

```bash
cd tesla-root-suite
python3 -m unittest discover -s tests -v
```

测试用临时稀疏文件模拟 512 B 与 4Kn 磁盘、用 `MockTransport` 模拟车机 SSH，不会触碰真实设备或网络。覆盖：负载格式、预检、Windows 输出解析、模拟磁盘写入/恢复/4Kn 整块读改写、离线镜像、HTTP 安全、API 流程、启动器、car 脚本、Root SSH 通道/业务/API、补丁引擎（状态解析、umount 命令、偏移不重叠、原字节不符阻断、ELF 段表写入、哈希门禁、定位器回落核对、API 门禁与锁）。CI 见 [.github/workflows/ci.yml](.github/workflows/ci.yml)：Ubuntu + macOS 双平台、`compileall`、`unittest`、UI 脚本 `node --check`、shell `sh -n`。

## 独立可执行包（可选，未在本机构建验证）

本轮不交付 `.exe` / `.dmg`。如需给非技术用户分发，用 **PyInstaller 从这一套代码统一打包**（不要恢复原生壳）：说明与 spec 骨架见 [packaging/README.md](packaging/README.md)。

## 许可协议

本项目采用 **MIT + NO CLAUDE License (MITNC-1.0)**（SPDX：`LicenseRef-MITNC-1.0`，source-available，非 OSI 开源），全文见 [LICENSE](LICENSE)。对非排除对象：可免费使用、复制、修改、合并、发布、分发、再许可和销售，需保留版权声明、许可声明与第 2 节排除条款；再分发或衍生作品必须继续受第 2 节约束。排除对象与完整条文以 `LICENSE` 为准。

`patches/` 内的补丁偏移、哈希与固化为数据的代码页来自公开车机研究资料，本项目不主张对原始数据的独占权利，也不对其上游条款作任何重新许可；对外发布前请自行复核相关条款。

## 变更记录

- **1.2.0（Tesla Root Ultra）**：品牌更名为 **Tesla Root Ultra**，重构整套单文件 Web UI 视觉体系 —— 全出血暖灰（浅色 `#e3e3e0`）与哑光深灰（深色 `#1d1d21`）双主题 + 顶栏「自动 / 浅色 / 深色」一键切换、无边框大圆角色调卡片、反色浮动胶囊导航栏、圆角胶囊按钮与高对比终端/十六进制预览面板；同步更新全部演示截图。
- **1.1.6**：**执行通道 ②~⑥ 通用** —— 「⑥ 车机补丁 → 执行通道」的隧道 / Tailscale 选择现在对 ② 配置开关、③ 自定义命令、④ 文件管理、⑤ AI 帮改、「清理车机」同样生效（各 API 的 `transport` 字段；`rootssh_ops` 加了 `ops_transport()` ContextVar 与 `_run_ssh/_ssh_raw/_remote_up` 包装，③ 的后台线程显式继承通道）。Tailscale 模式新增端口输入（默认 **2222** = 工具自己的 sshd_tesla，自动用 `rootssh_runtime/keys/id_tesla`，**不需要改 tailnet ACL**；填 22 = Tailscale SSH，需 ACL 允许 ssh root）。选了 Tailscale 而不可达时直接报「执行通道不可达」而不回落隧道。
- **1.1.5**：Tailscale kit 适配真车 —— ① 真车 `/var`、`/home` 是 `noexec` 挂载，新增 `ensure_bin_exec`，并让生成的 `ts` 包装器与 `start-tailscaled.sh` 在执行前自检：不能执行时把 `$INSTALL_DIR/bin` 自 bind-mount 并 `remount,bind,exec`（重启后脚本自动重挂）；② 该车 rootfs 只读、用 runit，没有 systemd / 可写 rc.local / cron / local.d，kit 装不了开机自启（安装输出 `开机自启 : none`）；`fixip.sh` 末尾现在会在检测到已安装的 Tailscale kit 时顺带拉起 `tailscaled`（重新插拔 U 盘重建 Root 通道时，Tailscale 一起恢复）。
- **1.1.4**：修「② 车机配置开关」在真实车机上的回读误报 —— 车机 `ldvs` 输出是 `Name,Value` CSV（值里可再含逗号/等号），原 `parse_ldvs` 只按 `=` 切分，导致 `read_live()` 拿不到值、`sdv` 写入成功后回读为空被误报「写入失败」，初读值也存成了无效条目；现在 CSV 与 `key=value` 两种格式都支持（以行内最先出现的 `,` 或 `=` 为分隔符，跳过 `Name,Value` 表头）。
- **1.1.3**：修两个实车使用中暴露的问题 —— ① 补丁组「读取现状」在共享副本还没生成时（drivemodes / summon / fsd 首次启用前）只读 `/var/car-menu` 副本，被误判成「字节不符（unknown）」→ 现在副本缺失时回落到 `/usr` 原件只读核对（preflight 不变）；② `service_start()` 原来每次启动服务都轮换 `id_rev`，导致「停止后台服务 → 只启动 SSH 通道」或重启本工具后，车机上已在跑的 revwatch 认证一直失败 → 现在只有「一键制作 U 盘」（`fresh_keys=True`）才轮换；另修 `find_port()` 未设 `SO_REUSEADDR` 导致刚退出旧进程后端口被误判占用而顺延的问题。
- **1.1.2**：给「后路」补齐工具与文档 —— `fixip.sh` 首次运行先把会被覆盖的 6 个文件快照到 `/home/tesla/.tesla-root-backup/`；补丁 A 区在写 sdv 开关前把原值记进 `/var/car-menu/.sdv_originals`，回滚/清理按记录还原；新增车机侧 `rootssh/unroot.sh`（默认 dry-run，`--apply` 才动手：停服务 → 逐层卸载 → 还原 sdv → 删补丁残留 → 还原 xpin → 卸载 Tailscale → 还原本工具覆盖的 ssh 文件/通道 → 重启服务）、`POST /api/rootssh/unroot` 与「① 通道 → 还原与清理（后路）」卡片；新增 [docs/restore-and-ota.md](docs/restore-and-ota.md)（还原边界、逐项清单、自检、OTA 前流程、风险）。
- **1.1.1**：修复审查发现的 4 个实车/真盘必现问题 —— B 区 preflight 的 `FS` 输出协议（var 必须在第 2 列，否则 6 组全部被误报文件缺失）、A 区 `locate()` 引用已删除脚本与未定义 `ROOT`、A 区 CLI 缺少 `emit()`、helper 在 4Kn 设备上按 512 字节读 MBR（EINVAL / WinError 87）、Windows 4Kn 几何返回的单位（应为 512 字节单位）。补齐对应回归测试（含把探针命令交给真实 `sh` 执行的用例、给 helper 套「只允许整块 I/O」守卫的 4Kn 用例）；测试不再向仓库根写 `rootssh_runtime/`；新增 `runtime_paths.py` 拆分只读资源与可写数据目录。

## 已知限制

- 仅支持 **USB 总线**磁盘（`BusType=USB` / `lsblk TRAN=usb`）；雷电、SATA、NVMe、SD 卡不列出。Linux 不自动卸载卷，请先手动 `umount`；Windows「卸载卷」会临时移除盘符，需重新插拔恢复。
- 4Kn 支持由单元测试（模拟 4096 B 逻辑块）覆盖，尚未在真实 4Kn U 盘上端到端验证；Windows 的写入分支（UAC、`CreateFileW + FILE_FLAG_WRITE_THROUGH`、整块 I/O）由单元测试与代码审查覆盖，未在 Windows 实机 U 盘上端到端验证。
- 车机 Root SSH 通道、补丁引擎合并后的动态密钥 / Tailscale 联动、4Kn 真盘写入均未在真车 / 真盘上复测；车机与电脑需在同一可互通局域网（无 AP 隔离），公共 Wi-Fi 不要使用。
- 补丁偏移只适用于 `2026.26.200.11`（GUI 守卫与 `hasWebcamFeature` 为动态符号定位）；换固件先用定位器与只读探针核对。车机重启后所有 bind-mount 补丁失效，需要重跑。
- AI 帮改仅在你填写并点击后访问你配置的 OpenAI 兼容中转；API Key 明文保存在本机 `rootssh_runtime/ai_config.json`。
