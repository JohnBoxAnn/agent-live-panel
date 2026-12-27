# Agent Live Panel 单文件 EXE

当前公开版本：**Agent Live Panel 0.1.1**（0.1.0 为首个公开版本）。构建产物是 `agent-live-panel.exe`（Windows x64 单文件，约 16.9 MiB）及同名 `.sha256` 文件。它内嵌 CPython 3.13、HTTP/SSE 服务、CLI 与 Pillow/pywin32 渲染器，目标机不需要安装 Python、项目文件或虚拟环境。

**源码仓库不保存 EXE、SHA-256 或构建目录。** 正式产物由 [发布工作流](../.github/workflows/release.yml) 从版本标签对应的提交构建：产物先作为 GitHub Actions artifact 保存，再上传到 GitHub Release，并在 npm 发布时放入 `@dealcard/dsh-agent-panel` 包中。两个渠道使用同一次构建的结果。插件加载时的失败降级与托盘选项见 [DSH 插件技术说明](../plugins/dsh-agent-panel-bundle/docs/DETAIL.md)。

## 运行方式

| 命令 | 行为 |
|---|---|
| `agent-live-panel.exe` | 冻结态默认命令为 `start`：启动后台服务，随后启动托盘渲染器，输出 JSON 后返回。 |
| `agent-live-panel.exe start` | 与无参数相同；`--no-overlay` 只启动后台服务。`--reset-ui` 重置渲染器外观状态。 |
| `agent-live-panel.exe serve` | 在当前进程前台运行 HTTP/SSE 服务，stdout/stderr 留在调用终端；Ctrl+C 可退出。 |
| `agent-live-panel.exe --version` | 输出 `agent-live-panel.exe 0.1.1`。 |
| `agent-live-panel.exe status/publish/snapshot/events/heartbeat/mode/stop` | 与源码 CLI 相同的接口和参数。 |

`--home` 和 `--url` 是全局参数，要写在子命令之前；`--port` 属于 `start`/`serve`，写在子命令之后。默认状态目录仍是 `%LOCALAPPDATA%\AgentPanel`，`AGENT_PANEL_HOME` 环境变量可覆盖。

```powershell
.\dist\agent-live-panel.exe
.\dist\agent-live-panel.exe start --no-overlay
.\dist\agent-live-panel.exe serve
.\dist\agent-live-panel.exe --home D:\PanelState --url http://127.0.0.1:32179 status
.\dist\agent-live-panel.exe --home D:\PanelState --url http://127.0.0.1:32179 stop
```

`serve` 是前台阻塞进程，适合观察日志或交给自己的进程管理器；没有自动重启或 Windows Service 注册。需要无头后台常驻时用 `start --no-overlay`。如果托管环境没有终端，可把 stdout/stderr 重定向到日志文件。客户端只允许连接 `127.0.0.1` 或 `localhost` 的 HTTP 地址；携带令牌的请求不会发送到其他主机。

## 冻结态实现

- 入口仍是 `scripts/agent_panel.py`，由 PyInstaller 打成 console-subsystem 的 onefile EXE。`sys.frozen` 为真时：
  - 无参数归一为 `start`；
  - `start` 通过 `sys.executable` 以 `serve` 启动同一 EXE 的后台服务，通过内部 `overlay` 子命令启动同一 EXE 的托盘渲染器；
  - `overlay` 在 argparse 之前处理器分发，渲染器仍复用原有 `scripts/agent_panel_overlay.py` 和全部界面逻辑。
- PyInstaller onefile 默认把重新调用 `sys.executable` 的进程当成共享解包目录的 worker。后台子进程会比启动器活得久，因此 `_child_env()` 为它们设置 `PYINSTALLER_RESET_ENVIRONMENT=1`，强制各自成为新的顶层实例、使用独立 `_MEI*` 目录并各自清理；这也避免了启动器退出后共享临时文件被回收。
- `start --port N` 会让健康检查、后台服务绑定和渲染器 URL 都使用端口 `N`；不传 `--port` 时由 `--url` 或 `service.json` 推导，避免读取旧端口。`serve` 不传 `--port` 时保持独立默认端口 `32178`。
- 构建启用 `--hide-console hide-early`。PyInstaller 的 console bootloader 会在程序独占 console 时（双击或后台启动）尽早隐藏窗口；从已有终端启动时不会隐藏用户的终端，CLI 输出仍可用。后台服务/渲染器以及独立启动器在验收中均无可见 `ConsoleWindowClass` 窗口。
- `--onefile --console --noupx` 构建包含原服务、CLI、Pillow、pywin32 与渲染器模块；版本资源和图标位于 `build/pyinstaller/agent-live-panel.version_info.txt` / `agent-live-panel.ico`。构建脚本会自动生成图标、写版本资源、调用 PyInstaller、计算 SHA-256。

## 本地构建与打包

要求 Windows 10/11 x64。`pyproject.toml` 支持 Python 3.10+；已验证的发布环境是 Python 3.13.0 x64、PyInstaller 6.22.3。发布构建使用固定版本文件 [requirements-release.txt](../requirements-release.txt)，避免依赖漂移。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-release.txt -e ".[build]"
.\.venv\Scripts\python.exe scripts\check_release_version.py
.\.venv\Scripts\python.exe scripts\build_exe.py
.\.venv\Scripts\python.exe scripts\stage_plugin_payload.py
```

产物：

- `dist/agent-live-panel.exe`
- `dist/agent-live-panel.exe.sha256`（`<sha256>  agent-live-panel.exe`）
- `build/pyinstaller/`（PyInstaller 工作文件、自动生成的 `.spec`、图标和版本资源）
- 运行 `stage_plugin_payload.py` 后，`plugins/dsh-agent-panel-bundle/` 中出现本次 EXE、校验文件、`THIRD_PARTY_NOTICES.md` 和 `licenses/`。这些均为本地暂存、已被 `.gitignore` 忽略，不能提交；CI 在临时工作区执行同一步骤后发布 npm 包。

当前 EXE 未做代码签名，首次在其他机器上运行可能出现 SmartScreen 提示；单文件运行时会在 `%TEMP%` 下解包到 `_MEI*`。实际发布文件的大小和哈希以对应 GitHub Release 的 `.sha256` 以及 npm 包内文件为准。

## 验收

```powershell
.\.venv\Scripts\python.exe scripts\run_tests.py --node C:\path\to\node.exe --packaged
```

或只运行 EXE 冒烟测试：

```powershell
.\.venv\Scripts\python.exe scripts\test_packaged_exe.py --output build\exe-packaging-acceptance.json
```

脚本把 EXE 复制到临时目录，使用临时状态目录、随机空闲 loopback 端口，并移除 `PYTHONPATH`/`PYTHONHOME`/`VIRTUAL_ENV`、把 `PATH` 仅保留 Windows 系统目录。它不会访问默认端口或用户的 `%LOCALAPPDATA%\AgentPanel`。验收记录写入被忽略的 `build/` 或 `results/`，不进入源码仓库；CI 会将其作为 workflow artifact 保存。

1. `--version` 可用，版本为 `0.1.1`。
2. 前台 `serve` 的 `/health` 返回 `service:"agent-live-panel"`、`protocol:"agent_panel.v1"`、版本 `0.1.1` 与 `features.dsh_session_follow:true`；自动创建 token 和 SQLite 数据库，无可见 console 窗口。
3. 打包版 CLI 的 `publish`（含 `agent_id`/`agent_name`）、`snapshot`、`events`、模式请求/释放均正常。
4. `stop` 后重启同一状态目录：事件数、token、已发布状态保留。
5. `start --no-overlay` 的启动器退出后服务仍存活；打包版 `status` 正常；日志显示服务在隐藏 console 中运行。
6. 完整 `start` 启动服务与真实 Win32 分层窗口/托盘；`renderer.log` 包含 `renderer ready`、`control ready` 和托盘成功，运行时报告窗口句柄和 `last_error:null`；通过打包 CLI 发布实时消息后渲染器 `message_count` 增长；服务与渲染器均无可见 console 窗口，`stop` 后两者退出。
7. 所有测试进程和临时目录清理完成（`cleanup.remaining_owned_processes: 0`）。

完整回归与版本校验见 [README](../README.md#测试)；版本号与分发流程由 `.github/workflows/release.yml` 执行。

## 边界

- 该 EXE 是用户态桌面程序，不是 Windows Service，不会自行安装开机启动项。它只监听 `127.0.0.1`，沿用 bearer token、公开内容过滤和身份逻辑。
- 一个 EXE 内同时包含服务与渲染器，但运行中的服务与渲染器仍是独立进程；`stop` 通过本地 token 关闭服务并写 `renderer.stop` 优雅关闭渲染器。
- 单文件构建绑定 Windows x64；未生成 ARM64/x86 构建，也未签名。
- 验收证明的是打包后的真实启动/通信/显示路径；界面与 DSH 跟随细节由自动化回归覆盖。
- 二进制分发附带 [第三方许可说明](../THIRD_PARTY_NOTICES.md) 和 `licenses/`；改动依赖版本时需同步更新。
