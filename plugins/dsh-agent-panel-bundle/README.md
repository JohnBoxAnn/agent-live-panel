# Agent Live Panel bridge

[English](README.en.md) | 简体中文

Agent Live Panel bridge 是 DeepSeek Harness（DSH）的第三方插件。构建项目或批量处理文件时，你可以在置顶浮窗里查看 Agent 发布的进度和结果。多个 Agent 并行工作时，可以单独查看某个子代理的消息。

插件和内置面板的当前版本均为 **0.1.1**。0.1.0 是首个公开版本；0.1.1 增加 DSH 0.4 兼容并修复没有主视图选中会话时的标题同步。

[![npm version](https://img.shields.io/npm/v/%40dealcard%2Fdsh-agent-panel?label=npm&style=flat-square)](https://www.npmjs.com/package/@dealcard/dsh-agent-panel)
[![npm downloads](https://img.shields.io/npm/dm/%40dealcard%2Fdsh-agent-panel?label=npm%20downloads&style=flat-square)](https://www.npmjs.com/package/@dealcard/dsh-agent-panel)
[![DSH](https://img.shields.io/badge/DSH-%5E0.3.0--rc.5%20%7C%7C%20%5E0.4.0--rc.1-2563eb?style=flat-square)](package.json)
![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078D4?style=flat-square)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square)](LICENSE)

| 项目 | 版本或要求 |
| --- | --- |
| DSH 插件 | `@dealcard/dsh-agent-panel` 0.1.1 |
| 内置面板 | `agent-live-panel.exe` 0.1.1 |
| DeepSeek Harness | `^0.3.0-rc.5 \|\| ^0.4.0-rc.1`，见 [package.json](package.json) |
| 操作系统 | Windows 10/11 x64 |

## 兼容性

| 已实测的 DSH 版本 | 验证结果 |
| --- | --- |
| `0.3.0-rc.5` | 独立 Web 运行时可安装、启动并加载插件；会话路由与看门狗初始化正常 |
| `0.4.0-rc.1` | 实时加载；两个 Agent 工具、看门狗、会话路由与会话跟随均正常 |

`engines.dsh` 使用两个有上界的 SemVer 范围 `^0.3.0-rc.5 || ^0.4.0-rc.1`，声明支持的仅是 0.3 与 0.4 次版本线，具体已实测版本见上表；0.5.0 及之后版本会被拒绝，需要重新验证后再更新范围。这里不使用无上界的 `>0.3.0-rc.5`：按 SemVer 预发布规则，它反而不匹配 `0.4.0-rc.1`，却会纳入未来所有稳定的主版本和次版本。

## 安装

在 DSH 插件页按包名 `@dealcard/dsh-agent-panel` 安装，或在 PowerShell 中运行以下命令。请将 `--profile` 指定为当前使用的配置名，例如桌面端的 `desktop` 或网页版的 `web`。

```powershell
dsh plugin --profile desktop add "@dealcard/dsh-agent-panel@0.1.1"
```

也可以让 DSH Agent 调用 `plugin_manager` 的 `install_bundle`，将 `target` 设为 `@dealcard/dsh-agent-panel`。如果 DSH 提示重启，请按提示操作并重新打开会话。

无需另装 Python。内置 EXE 未签名，Windows SmartScreen 可能会显示警告。请只运行来源可信的文件；发布包内附有 `agent-live-panel.exe.sha256`，GitHub Release 也提供同一份校验文件，可用于核对完整性。

## 使用

### 查看任务进度

插件默认在加载时尝试启动一次面板。如果服务和托盘已在运行，插件会复用它们。左键单击托盘图标可显示或收起面板，右键单击可切换模式。

面板会跟随 DSH 主视图中的当前会话，并显示会话标题。只有在 `agent` 模式下存在多个频道时，才会出现频道按钮。点击按钮可按父子关系选择 Agent，或选择「全部」查看汇总。即使会话改名，面板也会保留手动选择的频道，直到下次切换会话。

插件提供 [`agent-live-panel` 技能](skills/agent-live-panel/SKILL.md)，并在系统提示词中提醒 Agent 汇报进展、遇到的问题和结果。你也可以在对话中指定要汇报的内容。

> 请检查项目中的失效链接。在面板上汇报扫描进度，结束时列出失效链接的数量。

插件为每个 Agent 单独发送心跳。任务仍在运行但没有新汇报时，面板可能显示「正在处理当前任务」，默认每 8 秒更新一次。对于已汇报进度、调用过其他工具或运行至少 15 秒的任务，如果结束时没有收到明确结果，面板会显示「未汇报」。

### 发布进度

用 `agent_panel_publish` 发布一条公开摘要。

| 参数 | 说明 |
| --- | --- |
| `text` | 必填。建议用一两句话说明进展或结果，控制在 80 字以内。输入上限为 1200 个字符，长文本会优先在标点处截短，发布的摘要最多 160 个字符 |
| `status` | `in_progress`（进行中）、`completed`（已完成）、`partial`（部分完成）或 `blocked`（受阻） |
| `channel` | 消息主题，可选 `agent.activity`、`agent.plan`、`agent.result` 或 `agent.rationale`。最后一项用于在调试模式下查看公开的判断依据 |
| `title` | 可选短标题，最多 120 个字符 |
| `kind` | `event`（默认，按顺序记录）、`state`（更新同一槽位的状态）或 `message` |
| `priority` | `low`、`normal`（默认）、`high` 或 `critical` |

- 未指定 `channel` 时，`in_progress` 发到 `agent.activity`，其他状态发到 `agent.result`。`completed` 始终发到 `agent.result`。
- 未指定 `status` 时，`agent.result` 主题默认为 `completed`，其余情况默认为 `in_progress`。

检查链接时，Agent 可以先报告进度，再提交结果。

```json
{"status": "in_progress", "text": "正在检查文档中的图片和链接。"}
```

```json
{"status": "completed", "text": "共检查 42 个链接，发现 2 个失效链接。"}
```

DSH 根据当前 Agent 自动填写 `agent_id`、`agent_name` 和子代理的 `parent_agent_id`。工具不接受这些参数。`channel` 只指定消息主题，不会切换面板上选中的 Agent。

返回值中的 `chars` 表示发布的字符数，`condensed` 表示正文是否被缩短。同一 Agent 短时间内重复发布相同内容时，`deduplicated` 为 `true`，`matched_seq` 指向原事件。

### 切换显示模式

用 `agent_panel_mode` 切换全局显示模式。必填参数 `action` 可取 `request`（申请）、`status`（查询）或 `release`（释放）。申请时还需指定 `mode`。

| 模式 | 用途 |
| --- | --- |
| `agent`（默认） | 查看 Agent 的进度、计划和结果，按频道切换 |
| `concise` | 用一两行摘要展示每条消息，适合演示或录屏 |
| `debug` | 以诊断卡片查看最近 9 条公开事件的序号、来源/频道、身份、状态、时间和换行正文 |

以下请求将面板切换到简洁模式，有效期为两分钟。

```json
{"action": "request", "mode": "concise", "requester": "dsh.agent", "ttl_ms": 120000}
```

如需提前恢复原来的模式，用相同的 `requester` 释放租约。

```json
{"action": "release", "requester": "dsh.agent"}
```

`requester` 默认为 `dsh.agent`，`ttl_ms` 默认为 `120000` 毫秒。同一请求方的新请求会替换原租约。最新的有效租约决定当前模式。租约释放或到期后，面板恢复到上一个仍有效的模式，没有有效租约时使用 `agent`。

## 配置

### 环境变量

| 变量 | 用途和默认值 |
| --- | --- |
| `AGENT_PANEL_HOME` | 在 `%LOCALAPPDATA%\AgentPanel` 中保存服务信息、令牌、历史记录和日志。插件与面板应使用同一目录 |
| `AGENT_PANEL_URL` | 覆盖面板地址。仅接受 `http://127.0.0.1` 或 `http://localhost`（可带端口）的基础地址；未设置时从状态目录的 `service.json` 读取端口，未找到时使用 `http://127.0.0.1:32178` |
| `AGENT_PANEL_EXE` | 指定自动启动的 EXE 路径。未指定时优先使用包内的 `agent-live-panel.exe`；仅源码/链接式开发目录会回退查找仓库的 `dist\agent-live-panel.exe` |

**`AGENT_PANEL_URL` 仅允许本机回环 HTTP 地址。** 地址中不能带路径、查询参数或用户名密码；自动启动和所有携带令牌的请求都会拒绝其他地址，不会向其发送凭据。

### 插件选项

插件 ID 为 `dsh-agent-panel`。可在该插件的 `config` 中设置以下选项：

| 选项 | 默认值 | 说明 |
| --- | --- | --- |
| `autoStart` | `true` | 设为 `false` 可关闭自动启动，仍可连接已运行的面板 |
| `autoStartWaitMs` | `30000` | 等待 `GET /health` 确认服务就绪的最长时间，单位为毫秒 |
| `autoStartPollMs` | `250` | 启动时检查服务状态的间隔，单位为毫秒 |
| `tag` | `dsh` | 写入主动发布事件的 `data.session_public_tag` |

心跳和自动汇报的时间参数包括 `startGraceMs`、`autoIntervalMs`、`autoStateTtlMs`、`heartbeatIntervalMs`、`tickMs`、`substantiveMs` 和 `requestTimeoutMs`。默认值见 [watchdog.js](watchdog.js) 中的 `DEFAULTS`。

## 停止与卸载

关闭 DSH 或在插件页停用、卸载插件后，面板仍可独立运行。要彻底清理，请按以下顺序操作：

1. 在 DSH 插件页停用或卸载 `@dealcard/dsh-agent-panel`。仅将 `autoStart` 设为 `false` 只是关闭自动启动，插件仍在。
2. 右键单击托盘图标并选择「停止服务并退出」，或执行 `agent-live-panel.exe stop`；如使用了自定义 `--home` 或 `--url`，将其写在 `stop` 前。用 `status` 或 `Get-Process agent-live-panel -ErrorAction SilentlyContinue` 确认进程已退出。多个 DSH 会话和脚本共用同一个面板服务，停止后都会断开。
3. 删除状态目录：默认是 `%LOCALAPPDATA%\AgentPanel`，或由 `AGENT_PANEL_HOME` / `--home` 指定的目录。该目录保存事件历史、`write_token.txt`、界面状态和日志，删除后无法恢复，旧令牌也会失效。请先备份需要保留的历史。
4. 删除独立复制出来的 EXE 和 `.sha256`，并移除设置过的 `AGENT_PANEL_EXE`、`AGENT_PANEL_URL`、`AGENT_PANEL_HOME` 等环境变量。通过 DSH 安装的插件由插件页卸载。

程序不会注册为 Windows 服务、计划任务或开机启动项，不需要清理系统服务或注册表。务必先停止进程再删除文件，否则可能因文件占用失败，或留下仍在运行的进程。

## 连接故障排查

工具返回 `independent panel service unavailable` 表示插件无法连接面板。DSH 任务仍可继续。

1. 在 EXE 所在目录运行 `.\agent-live-panel.exe status`。如果服务已停止，运行 `.\agent-live-panel.exe start`，或重新加载启用了自动启动的插件。
2. 确认插件和面板使用相同的状态目录和端口。若设置了 `AGENT_PANEL_EXE`，确认它指向正确的文件。
3. 查看状态目录中的 `plugin_watchdog.log`，检查 EXE 是否缺失、启动是否超时或会话同步是否失败。

## 隐私与安全边界

- Agent 通过工具提交公开摘要。插件根据运行状态、每轮任务的起止时间、工具名和出错标记生成自动提示，不会自动转发聊天正文、提示词、私有推理、工具参数或工具输出。请勿在摘要中写入凭据或其他敏感信息。
- 网页端（Web Client）通过 DSH 的同源鉴权接口 `POST /agent-panel/session-context` 同步当前选中的会话，以及会话列表中的 ID、标题、备用标题和子代理的父级 ID。宿主端（Host）使用本机令牌将这些信息转发给面板。网页端不接触面板令牌。共享屏幕前请留意会话标题。
- 面板只监听 `127.0.0.1`，适用于可信的单用户环境。除 `GET /health` 外，所有接口共用一个本机令牌。能读取 `write_token.txt` 的进程可以查看全部事件，也能以任意合法 Agent 身份发布。频道不提供权限隔离。请勿公开令牌和 `panel.sqlite3` 数据库。

## 相关文档

插件包内含[技术说明](docs/DETAIL.md)。完整协议文档和源码构建说明位于项目源码仓库的
`docs/AGENT_PANEL_PROTOCOL.md` 与根目录 README，未随 npm 包分发。从源码构建时，各平台的兼容性由构建者自行维护。

## 许可证

插件采用 [Apache-2.0](LICENSE) 许可证。内置 EXE 中的 CPython、Pillow、pywin32 和 PyInstaller 等组件适用各自的许可证；发布包内附有 `THIRD_PARTY_NOTICES.md` 与 `licenses/`，源码仓库根目录也有同一份第三方许可材料。
