# Agent Live Panel

[English](README.en.md) | 简体中文

Agent Live Panel 是一款独立运行的 Windows 桌面面板。它通过置顶浮窗实时显示 Agent 和本地脚本发布的进度、计划和结果。

当前版本为 **0.1.1**，适用于 Windows 10/11 x64；0.1.0 是首个公开版本。

![version](https://img.shields.io/badge/version-0.1.1-2563eb?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078D4?style=flat-square)
[![protocol](https://img.shields.io/badge/protocol-agent__panel.v1-555555?style=flat-square)](docs/AGENT_PANEL_PROTOCOL.md)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square)](LICENSE)
[![DSH plugin](https://img.shields.io/npm/v/%40dealcard%2Fdsh-agent-panel?label=DSH%20plugin&style=flat-square)](https://www.npmjs.com/package/@dealcard/dsh-agent-panel)

[快速开始](#快速开始) · [面板操作](#面板操作) · [命令行](#命令行) · [接入协议](#接入协议) · [配置与数据](#配置与数据) · [从源码构建](#从源码构建) · [测试](#测试) · [停止与彻底删除](#停止与彻底删除)

## 适用场景

- 构建项目、运行测试或批量处理文件时，在浮窗里查看进度和任务受阻的原因，无需切回终端或对话窗口。
- 多个 Agent 并行工作时，按会话查看主 Agent 和子代理的进展，也可以选择「全部」查看汇总。
- 演示、录屏或直播时，用简洁模式展示一两行摘要。
- 全屏应用（如游戏）场景和语音转写程序可通过 [`agent_panel.v1` 协议](docs/AGENT_PANEL_PROTOCOL.md) 发布消息。面板不含全屏应用或语音识别适配器。

## 快速开始

### 在 DSH 中使用

DeepSeek Harness（DSH）用户可参考 [DSH 插件 README](plugins/dsh-agent-panel-bundle/README.md) 安装 `@dealcard/dsh-agent-panel` 0.1.1。插件内置 `agent-live-panel.exe` 0.1.1，默认在加载时启动面板或复用已运行的实例。

Agent 可以用 `agent_panel_publish` 汇报进度，用 `agent_panel_mode` 切换显示模式。内置的 `agent-live-panel` 技能说明了何时汇报、哪些信息适合公开。切换 DSH 会话时，面板会自动切换到对应的频道并显示会话标题。

### 独立运行

运行 `agent-live-panel.exe` 无需安装 DSH 或 Python。请从本仓库的 **Releases** 页面下载 `agent-live-panel.exe` 及同目录的 `.sha256` 校验文件。源码仓库不提交构建产物；npm 安装的 DSH 插件包会内置同一版本构建的 EXE。[从源码构建](#从源码构建)会在本地生成 `dist\agent-live-panel.exe` 和 `dist\agent-live-panel.exe.sha256`。

EXE 未签名，Windows SmartScreen 可能会显示警告。请只运行来源可信的文件。在 EXE 所在目录打开 PowerShell，可用 `Get-FileHash .\agent-live-panel.exe -Algorithm SHA256` 计算哈希值，与同目录下的 `agent-live-panel.exe.sha256` 核对。

双击 EXE 即可启动面板。也可以在 PowerShell 中运行以下命令，启动面板并查看服务状态。不带参数运行 EXE 等同于 `start`。

```powershell
.\agent-live-panel.exe start
.\agent-live-panel.exe status
```

下面的示例将面板临时切换到简洁模式，发布一条构建进度，再读取该 Agent 的快照。模式请求的有效期为两分钟。

```powershell
.\agent-live-panel.exe mode --action request --mode concise --requester demo --ttl-ms 120000
.\agent-live-panel.exe publish --source example.build --channel agent.activity `
    --kind event --agent-id demo.build --text "依赖已安装，正在编译。"
.\agent-live-panel.exe snapshot --agent-id demo.build
```

## 面板操作

| 进度卡片 | 托盘菜单 |
| :---: | :---: |
| ![显示进度摘要和发布时间的卡片](docs/assets/panel-progress.png) | ![托盘菜单中的显示模式和退出选项](docs/assets/tray-menu.png) |

浮窗默认位于屏幕右侧。卡片支持点击穿透，可以直接操作下方的窗口。

- 拖动控制按钮周围的空白区域可以移动浮窗。拖到屏幕边缘即可停靠，将鼠标移到停靠处可展开。
- 浮窗右侧的按钮可收起面板或切换模式。也可以左键单击托盘图标来收起或展开面板，右键单击图标来切换模式。
- 要退出面板，在托盘菜单中选择「停止服务并退出」，或执行 `.\agent-live-panel.exe stop`。退出后保留本地历史记录。

关闭 DSH 不会停止面板。面板不会自行注册为 Windows 服务或开机启动项。

### 显示模式

| 模式 | 显示内容 |
| --- | --- |
| `agent`（默认） | Agent 的进度、计划和结果。存在多个频道时可按父子关系选择频道 |
| `concise` | 每条摘要最多两行，同时显示最多三条。连续 3 秒没有新消息时，旧消息开始淡出，只留最新一条 |
| `debug` | 最近 9 条公开事件的诊断卡片：序号、来源与频道、身份、状态、接收时间和换行正文；空间不足时标注剩余字数 |

启用扩展模式的本地构建（`--enable-extra-modes`）还提供 `game` 视图。它按到达顺序汇总 `game.*` 消息和所有 Agent 的公开进度、计划与结果。最多同时显示 5 张卡片，最新 3 张常驻，较早的卡片各自保留 12 秒后开始淡出。运行时心跳只显示结束通知（如“未汇报”）。

显示模式对整个面板生效，频道选择只影响本机视图。手动选择频道后，面板会保留该选择，直到下次在 DSH 中切换会话。

## 命令行

以下子命令都可以接在 `.\agent-live-panel.exe` 后。全局参数 `--home` 和 `--url` 放在子命令前，`--port` 放在 `start` 或 `serve` 后。

```powershell
.\agent-live-panel.exe --home "$env:LOCALAPPDATA\AgentPanel" --url http://127.0.0.1:32178 status
```

| 命令或选项 | 用途 |
| --- | --- |
| `start` | 启动后台服务、浮窗和托盘，复用已运行的实例 |
| `start --no-overlay` | 只启动后台服务 |
| `start --reset-ui` | 启动浮窗时重置位置、停靠、收起状态和频道选择。若浮窗已运行，先执行 `stop` |
| `serve` | 在当前终端运行 HTTP/SSE 服务，不启动浮窗和托盘 |
| `status`、`wait --timeout 8` | 查询服务状态，或等待服务就绪。超时单位为秒 |
| `stop` | 停止服务并通知浮窗和托盘退出 |
| `--version` | 显示版本号 |

### 发布和读取

`publish` 必须指定来源 `--source`、主题 `--channel` 和正文 `--text`。`--title` 可加短标题，`--priority` 设置优先级，`--data-json` 传入 JSON 对象，`--correlation-id` 关联同一任务的消息。

- CLI 默认使用 `--kind state`。对于相同的 Agent、来源、主题和槽位（`--slot`，默认 `main`），快照只显示最新状态。可用 `--ttl-ms` 设置有效期（毫秒）。状态过期后，历史记录仍会保留到清理时。
- 需要按时间顺序保留每条进展时，使用 `--kind event`。还可用 `--kind message` 发送消息。
- `publish` 和 `heartbeat` 都接受 `--agent-id`、`--agent-name` 和 `--parent-agent-id`。请为每个 Agent 分配稳定的 ID，名称只用于显示。
- `snapshot` 读取当前快照，`events` 按序号读取历史记录。两者都支持 `--agent-id` 过滤。

```powershell
.\agent-live-panel.exe heartbeat --source example.build --agent-id demo.build --state running
.\agent-live-panel.exe events --agent-id demo.build --since-seq 0 --limit 20
.\agent-live-panel.exe heartbeat --source example.build --agent-id demo.build --state idle
```

### 切换模式

每个请求方可申请一份有时限的模式租约。面板采用最新的有效请求。租约释放或到期后，面板恢复到上一个仍有效的模式。没有有效请求时使用默认的 `agent` 模式。

`mode --action request` 需要指定 `--mode`。CLI 的 `--requester` 默认为 `agent_panel_cli`，`--ttl-ms` 默认为 `60000` 毫秒。释放租约时可指定 `--requester` 或 `--lease-id`。

```powershell
.\agent-live-panel.exe mode --action status
.\agent-live-panel.exe mode --action release --requester demo
```

## 接入协议

本机程序通过 HTTP 发布 JSON 事件，通过 SSE 订阅更新。字段定义、长度限制、请求示例和错误码见 [`agent_panel.v1` 完整协议文档](docs/AGENT_PANEL_PROTOCOL.md)。

默认地址为 `http://127.0.0.1:32178`。`GET /health` 无需鉴权，可查询服务版本、端口和支持的功能。其他接口都需要在请求头中提供 `Authorization: Bearer <令牌>`，令牌从状态目录的 `write_token.txt` 读取。

| 接口 | 用途 |
| --- | --- |
| `POST /api/v1/publish` | 发布一个公开事件 |
| `GET /api/v1/snapshot` | 读取当前状态、近期事件、Agent 列表和当前会话 |
| `GET /api/v1/events` | 通过 `since_seq` 和 `limit` 分批读取历史事件 |
| `GET /api/v1/stream` | 订阅 SSE 流，默认先返回快照。传入 `since_seq` 可从指定序号之后续传 |
| `POST /api/v1/heartbeat` | 更新 Agent 的运行或空闲状态，不写入事件历史 |
| `GET /api/v1/mode` | 查询当前模式和租约 |
| `POST /api/v1/mode/request`、`POST /api/v1/mode/release` | 申请或释放模式租约 |
| `POST /api/v1/session-context` | 供 DSH 插件同步当前会话、标题和父子关系 |
| `POST /api/v1/shutdown` | 请求停止服务 |

### 事件和身份

每个事件都要指定 `source` 和 `channel`。`title`、`text`、`data` 至少有一项非空。`text` 最长 1200 个字符，`data` 最大 32 KiB。直接通过 HTTP 发布时，`kind` 默认为 `event`。

`channel` 表示事件主题，例如 `agent.activity` 或 `agent.result`。面板按 `agent_id` 区分本地频道。普通脚本发布的消息可以在 `concise` 或 `debug` 模式下查看。

要在 `agent` 模式下展示任务进展，请提供 `agent_id`，将 `data.origin` 设为 `explicit_report`，并使用 `agent.activity`、`agent.plan` 或 `agent.result` 主题。以下示例使用项目的 [Python 客户端](agent_live_panel/client.py)，假定服务使用默认地址和状态目录。

```python
from agent_live_panel.client import publish_once, read_token

publish_once(
    "http://127.0.0.1:32178",
    read_token(),
    source="example.build",
    channel="agent.result",
    agent_id="demo.build",
    agent_name="构建任务",
    kind="event",
    text="编译完成，所有测试均已通过。",
    data={"origin": "explicit_report", "status": "completed"},
)
```

- 省略 `agent_id` 或传入 `null` 时，服务将事件归入 `@legacy`。快照、历史记录和 SSE 均支持按 `agent_id` 过滤。
- 发布事件或发送心跳时，如果指定了身份，请核对响应中的身份字段。字段缺失或不匹配时应视为请求失败。首次绑定 `parent_agent_id` 后，每次发布和心跳都要带上同一父级，省略或更改会返回 HTTP 409。
- 服务按 Agent 去重，默认窗口为 30 秒。在窗口内重复发布相同且未过期的内容时，服务返回 `deduplicated: true` 和原序号 `seq`。

## 配置与数据

| 选项 | 说明 |
| --- | --- |
| `AGENT_PANEL_HOME`、`--home` | 状态目录默认为 `%LOCALAPPDATA%\AgentPanel`。命令行指定的 `--home` 优先 |
| `--url` | 指定 CLI 连接的本机服务地址。默认从 `service.json` 读取端口，读取失败时使用 `32178` |
| `--port N` | 指定监听端口。省略时 `start` 根据服务地址确定端口，`serve` 使用 `32178` |
| `serve --host` | 仅接受 `127.0.0.1` 或 `localhost` |

状态目录中的 `panel.sqlite3` 保存事件历史和 Agent 信息，`renderer_ui.json` 保存界面位置和频道选择。排查问题时可查看 `service.log` 和 `renderer.log`。DSH 插件的 `AGENT_PANEL_URL`、`AGENT_PANEL_EXE` 和 `config.autoStart` 见[插件配置](plugins/dsh-agent-panel-bundle/README.md#配置)。

## 安全边界

- 面板只监听 `127.0.0.1`，适用于单用户的可信本机环境。读写共用一个令牌，持有者可以读取全部事件、声明任意合法的 `agent_id` 或停止服务。频道和身份过滤不提供访问控制。
- 限制其他进程和用户访问状态目录。请勿公开或提交 `write_token.txt` 和 `panel.sqlite3`。只将 `--url` 指向可信的本机服务，以免泄露令牌。
- `visibility` 只接受 `public`。服务会拒绝 `data` 中的 `reasoning`、`password`、`secret`、`token` 等字段，但不会自动清除正文中的敏感信息。请勿发布凭据、原始提示词、私有推理、工具参数或原始输出。

## 从源码构建

需要 Python 3.10 或更高版本。依赖见 [pyproject.toml](pyproject.toml)。在 Windows 10/11 x64 上，从仓库根目录运行以下 PowerShell 命令，创建虚拟环境并安装项目。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

从源码运行时，使用 `scripts\agent_panel.py` 并明确指定子命令。以下命令启动完整面板。若只需前台服务，将 `start` 换成 `serve` 即可。

```powershell
.\.venv\Scripts\python.exe scripts\agent_panel.py start
```

要打包为 Windows 单文件 EXE，请安装构建依赖并运行打包脚本。如果已有同名 EXE 正在从 `dist` 目录运行，请先停止该程序。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[build]"
.\.venv\Scripts\python.exe scripts\build_exe.py
```

脚本生成 `dist\agent-live-panel.exe` 和 `dist\agent-live-panel.exe.sha256`。

`dist/`、`build/` 和插件目录里的 EXE 都是本地产物，已被 `.gitignore` 忽略，不能提交。正式发布由 `.github/workflows/release.yml` 从版本标签对应的提交构建一次，再分别上传到 GitHub Release 与 npm 插件包。构建、打包和校验步骤见 [Windows 单文件打包](docs/EXE_PACKAGING.md)。

当前仅提供 Windows 10/11 x64 构建。后台启动、浮窗和托盘依赖 Windows。macOS、Linux 等平台可尝试单独运行 `serve`。**从源码构建时，各平台的兼容性由构建者自行维护**，包括依赖安装、进程管理、图形界面和打包。

## 测试

完整回归需要 Windows、Python 3.13 x64 和 Node.js 24+。按上一节创建 `.venv` 后，从仓库根目录运行：

```powershell
.\.venv\Scripts\python.exe scripts\run_tests.py
```

Node.js 不在 `PATH` 时用 `--node C:\path\to\node.exe` 指定。先构建 EXE，再用 `--packaged` 追加隔离成品冒烟测试。测试会在被忽略的 `results/` 或 `build/` 下写本地验收产物，不会修改跟踪的源文件。

## 停止与彻底删除

关闭 DSH 或卸载插件不会自动停止面板。要彻底移除，请按以下顺序操作。

1. **先移除 DSH 插件。** 在 DSH 插件页停用或卸载 `@dealcard/dsh-agent-panel`，避免下次加载 DSH 时再次自动启动。
   `autoStart: false` 只关闭自动启动，并不等于卸载插件。
2. **停止服务和浮窗。** 右键单击托盘图标并选择「停止服务并退出」，或在 EXE 所在目录执行
   `.\agent-live-panel.exe stop`。如果使用了自定义状态目录或地址，把对应的 `--home`、`--url`
   写在 `stop` 前。可用 `.\agent-live-panel.exe status` 或 `Get-Process agent-live-panel -ErrorAction SilentlyContinue`
   确认进程已经退出。同机共享该服务的 DSH 会话、脚本和适配器都会随之中断。
3. **删除状态目录。** 默认位置是 `%LOCALAPPDATA%\AgentPanel`；如果设置过 `AGENT_PANEL_HOME`
   或使用过 `--home`，请删除对应的目录。这里保存事件历史、`write_token.txt`、界面状态和日志，
   删除后无法恢复，旧令牌也会失效。需要保留历史时请先备份。

   ```powershell
   # 确认服务已停止，并确认路径无需保留后执行
   Remove-Item -LiteralPath "$env:LOCALAPPDATA\AgentPanel" -Recurse -Force
   ```

4. **删除程序本体和遗留配置。** 独立复制的 `agent-live-panel.exe` 和 `.sha256` 可以直接删除；
   通过 DSH 安装的插件由插件页卸载。若设置过 `AGENT_PANEL_EXE`、`AGENT_PANEL_URL`、
   `AGENT_PANEL_HOME` 等环境变量，请一并移除。

本程序不注册 Windows 服务、计划任务或开机启动项，不需要执行 `sc delete` 或清理注册表。
务必先停止服务再删除文件，否则可能因文件占用失败，或留下仍在运行的进程。

## 相关文档

- [接入协议](docs/AGENT_PANEL_PROTOCOL.md)
- [多 Agent 频道与父子关系](docs/MULTI_AGENT_CHANNELS.md)
- [Windows 单文件打包](docs/EXE_PACKAGING.md)
- [安全策略](SECURITY.md)
- [贡献指南](CONTRIBUTING.md)
- [第三方许可材料](THIRD_PARTY_NOTICES.md)
- [DSH 插件 README](plugins/dsh-agent-panel-bundle/README.md)
- [DSH 插件技术说明](plugins/dsh-agent-panel-bundle/docs/DETAIL.md)

## 许可证

项目和配套插件采用 [Apache-2.0](LICENSE) 许可证。EXE 中的 CPython、Pillow、pywin32 和 PyInstaller 等组件适用各自的许可证，相关文本与说明见[第三方许可材料](THIRD_PARTY_NOTICES.md)。
