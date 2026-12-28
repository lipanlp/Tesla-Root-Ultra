# 打包为独立可执行文件（可选，未在本机构建验证）

本轮交付的是源码 + 双击启动器（`启动 Tesla Root Suite.command` / `.bat`）。如果仍要给非技术用户发 `.exe` / `.dmg`，**统一从这一套代码用 PyInstaller 打包**，不要恢复两套原生 UI 壳。

## 前置说明（务必先读）

1. **macOS 提权写盘**：`usb_core.run_privileged_helper()` 在冻结模式下会执行 `<可执行文件> --helper <子命令> …`（`app.py` 的 `main()` 已识别 `--helper` 并转给 `helper.main()`），这样 `osascript … with administrator privileges` 起的是同一个二进制。若你改了入口逻辑，请保持这条通道可用。
2. **可选依赖无法在冻结包里 `pip install`**：`asyncssh`（反向 SSH 服务）与 `capstone` + `pyelftools`（跨固件定位）必须在**构建机**安装，PyInstaller 才会打进去；运行时界面上的「安装 asyncssh / 安装定位依赖」按钮在冻结包里不可用（`sys.executable -m pip` 不存在）。`rootssh_kit.deps_info()` 检测不到模块时界面会退回离线状态。
3. **资源路径**：`app.py` 用 `ROOT = Path(__file__).resolve().parent` 找 `ui/`、`car/`、`rootssh/`。spec 把这三个目录作为数据文件放在包根目录，onefile 模式解包后 `__file__` 指向解包目录，路径可直接解析。运行时数据（`backups/`、`rootssh_runtime/`、`exports/`）会写到可执行文件旁边的解包目录或临时目录；onefile 的临时目录每次启动可能变化，**正式分发建议改用 onedir 模式**（把 `--onefile` 换成目录输出，并在 `dist/TeslaRootSuite/` 旁保留数据目录）。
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

- 入口 `../app.py`，`pathex=['..']`，`hiddenimports` 包含 `patches.*` 全部子模块与 `patches.transport`（它们由 `app.py` 在顶层导入，通常会被自动发现，显式列出更稳）；
- `datas` 加入 `ui/`、`car/`、`rootssh/`；
- 输出目录名 `TeslaRootSuite`。

如果要把 `asyncssh` / `capstone` / `pyelftools` 打进包，构建机先安装它们；PyInstaller 会随导入自动收集。没装时不报错，只是这些可选功能在冻结包里显示为未安装。

## Windows 与 macOS 签名

- Windows：未签名 exe 会被 SmartScreen 警告；用你的代码签名证书签 `TeslaRootSuite.exe`（`signtool sign /fd SHA256 …`）。
- macOS：`codesign --deep --force --options runtime --sign "Developer ID Application: …" dist/TeslaRootSuite.app` 后再 `xcrun notarytool submit … --wait` 与 `xcrun stapler staple`。不要使用任何伪造证书脚本。
