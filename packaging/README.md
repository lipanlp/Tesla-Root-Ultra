# 打包为独立可执行文件（可选，未在本机构建验证）

本轮交付的是源码 + 双击启动器（`启动 Tesla Root Suite.command` / `.bat`）。如果仍要给非技术用户发 `.exe` / `.dmg`，**统一从这一套代码用 PyInstaller 打包**，不要恢复两套原生 UI 壳。

## 前置说明（务必先读）

1. **macOS / Windows / Linux 提权写盘**：`usb_core.run_privileged_helper()` 在冻结模式下会执行 `<可执行文件> --helper <子命令> …`（`app.py` 的 `main()` 已识别 `--helper` 并转给 `helper.main()`），这样 `osascript … with administrator privileges` / UAC / pkexec 起的是同一个二进制。若你改了入口逻辑，请保持这条通道可用。
2. **可选依赖无法在冻结包里 `pip install`**：`asyncssh`（反向 SSH 服务）与 `capstone` + `pyelftools`（跨固件定位）必须在**构建机**安装，PyInstaller 才会打进去；运行时界面上的「安装 asyncssh / 安装定位依赖」按钮在冻结包里不可用（`sys.executable -m pip` 不存在）。`rootssh_kit.deps_info()` 检测不到模块时界面会退回离线状态。
3. **只读资源与可写数据已拆开**（`runtime_paths.py`）：`BUNDLE_ROOT` 在源码运行时是仓库根、冻结运行时是 `sys._MEIPASS`，`ui/`、`car/`、`rootssh/` 作为数据文件放在包根即可被找到；`backups/`、`exports/`、`rootssh_runtime/`、离线包 `car/dist` 一律写到 `data_root()`：
   - 环境变量 `TESLA_ROOT_DATA` 优先；
   - 冻结包默认 macOS `~/Library/Application Support/TeslaRootSuite`、Windows `%APPDATA%\TeslaRootSuite`、Linux `~/.local/share/tesla-root-suite`；
   - 源码运行仍是仓库根（布局不变）。
   Tailscale 打包脚本在冻结模式下会先复制到 `data_root()/car/` 再使用（只读解包目录不可写 `dist/`）。onefile 与 onedir 都适用；onedir 启动更快，推荐。
4. 本机未安装 PyInstaller，以下命令与 spec **未在本机构建验证**；首次构建请在一台干净机器上验证：启动、演示模式、真实 U 盘写入（授权弹窗 → helper 回读）、Root SSH 隧道、补丁页读取。

## 步骤

```bash
python3 -m pip install --upgrade pyinstaller asyncssh capstone pyelftools
cd tesla-root-suite

# macOS / Linux（onedir，推荐）
pyinstaller --noconfirm packaging/tesla-root-suite.spec

# Windows（onedir）
py -3 -m PyInstaller --noconfirm packaging\tesla-root-suite.spec
```

产物：`dist/TeslaRootSuite/`（Windows 为 `TeslaRootSuite.exe` 所在目录，macOS 为 `TeslaRootSuite.app` 或同名目录）。把 `ui/`、`car/`、`rootssh/` 一并分发即可（spec 已把它们作为数据打进包）。

## spec 说明

`tesla-root-suite.spec` 做了三件事：

- 入口 `../app.py`，`pathex=['..']`，`hiddenimports` 包含 `patches.*` 全部子模块、`runtime_paths` 与其余顶层模块（它们由 `app.py` 在顶层导入，通常会被自动发现，显式列出更稳）；
- `datas` 加入 `ui/`、`car/`、`rootssh/`（只读资源，运行时从 `sys._MEIPASS` 读取）；
- 输出目录名 `TeslaRootSuite`。

如果要把 `asyncssh` / `capstone` / `pyelftools` 打进包，构建机先安装它们；PyInstaller 会随导入自动收集。没装时不报错，只是这些可选功能在冻结包里显示为未安装。

## Windows 与 macOS 签名

- Windows：未签名 exe 会被 SmartScreen 警告；用你的代码签名证书签 `TeslaRootSuite.exe`（`signtool sign /fd SHA256 …`）。
- macOS：`codesign --deep --force --options runtime --sign "Developer ID Application: …" dist/TeslaRootSuite.app` 后再 `xcrun notarytool submit … --wait` 与 `xcrun stapler staple`。不要使用任何伪造证书脚本。
