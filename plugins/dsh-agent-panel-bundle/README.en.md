# Agent Live Panel bridge

[简体中文](README.md) | English

Agent Live Panel bridge is a third-party plugin for DeepSeek Harness (DSH). As you build a project or process files in batches, an always-on-top overlay shows progress updates and results from your agents. When several agents work in parallel, you can focus on messages from a single subagent.

Both the plugin and the bundled panel are currently at version **0.1.1**. Version 0.1.0 was the first public release; 0.1.1 adds DSH 0.4 compatibility and fixes Session title synchronization when no main-view Session is selected.

[![npm version](https://img.shields.io/npm/v/%40dealcard%2Fdsh-agent-panel?label=npm&style=flat-square)](https://www.npmjs.com/package/@dealcard/dsh-agent-panel)
[![npm downloads](https://img.shields.io/npm/dm/%40dealcard%2Fdsh-agent-panel?label=npm%20downloads&style=flat-square)](https://www.npmjs.com/package/@dealcard/dsh-agent-panel)
[![DSH](https://img.shields.io/badge/DSH-%5E0.3.0--rc.5%20%7C%7C%20%5E0.4.0--rc.1-2563eb?style=flat-square)](package.json)
![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078D4?style=flat-square)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square)](LICENSE)

> The panel UI and the reference docs linked from the project's main README are currently in Simplified Chinese. English translations of on-screen labels appear in parentheses.

| Component | Version or requirement |
| --- | --- |
| DSH plugin | `@dealcard/dsh-agent-panel` 0.1.1 |
| Bundled panel | `agent-live-panel.exe` 0.1.1 |
| DeepSeek Harness | `^0.3.0-rc.5 \|\| ^0.4.0-rc.1`, as specified in [package.json](package.json) |
| Operating system | Windows 10/11 x64 |

## Compatibility

| DSH version tested | Result |
| --- | --- |
| `0.3.0-rc.5` | Installs, boots, and loads in an isolated Web runtime; Session route and watchdog initialization succeed |
| `0.4.0-rc.1` | Live load; both Agent tools, watchdog, Session route, and Session following work |

`engines.dsh` uses the bounded SemVer union `^0.3.0-rc.5 || ^0.4.0-rc.1`, declaring support only for the 0.3 and 0.4 minor lines; the concrete versions tested are listed above. DSH 0.5.0 and later are rejected until the range is updated after re-verification. We intentionally do not use the open-ended `>0.3.0-rc.5`: under SemVer prerelease rules it rejects `0.4.0-rc.1` itself, while claiming every future stable major and minor version.

## Installation

On the DSH plugins page, install the plugin by its package name, `@dealcard/dsh-agent-panel`. You can also run the following command in PowerShell. Set `--profile` to the name of your active profile, such as `desktop` for the desktop app or `web` for the web client.

```powershell
dsh plugin --profile desktop add "@dealcard/dsh-agent-panel@0.1.1"
```

Alternatively, ask a DSH agent to call `plugin_manager` with the `install_bundle` action and `target` set to `@dealcard/dsh-agent-panel`. If DSH prompts you to restart, follow the prompt and reopen your session.

You don't need to install Python separately. **The bundled EXE is unsigned.** Windows SmartScreen may display a warning. Only run files from a source you trust. To verify the executable, use the `agent-live-panel.exe.sha256` checksum file included in the release package. The same file is available from the GitHub Release.

## Usage

### Follow task progress

By default, the plugin makes one attempt to start the panel when it loads. If the service and tray icon are already running, the plugin reuses them. Left-click the tray icon to show or collapse the panel. Right-click it to switch modes.

The panel follows the session selected in the main DSH view and displays its title. The channel button appears only in `agent` mode and only when more than one channel is available. Click it to select an agent from the hierarchy of parent agents and subagents, or choose **全部** (All) for a combined view. If you select a channel manually, the panel keeps that selection until you switch sessions, even if you rename the current session.

The plugin includes the [`agent-live-panel` skill](skills/agent-live-panel/SKILL.md) and adds a reminder to the system prompt asking agents to report progress, problems, and results. You can also specify what to report when you give the agent a task in chat.

> Check this project for broken links. Show your progress on the panel as you scan. When you're done, tell me how many broken links you found.

The plugin sends a separate heartbeat for each agent. If a task is still running and the agent hasn't sent a new report, the panel may show **正在处理当前任务** (Working on the current task). This message refreshes every 8 seconds by default.

If a task ends without an explicit result, the panel shows **未汇报** (No result reported) when at least one of the following is true.

- The agent reported progress.
- The agent used another tool.
- The task ran for at least 15 seconds.

### Publish progress

Use `agent_panel_publish` to send a public summary to the panel.

| Parameter | Description |
| --- | --- |
| `text` | Required. Describe progress or results in one or two sentences. Aim for 80 characters or fewer. You can submit up to 1200 characters. The tool limits the published summary to 160 characters, trimming at punctuation when possible. |
| `status` | `in_progress` (work underway), `completed` (finished), `partial` (partially complete), or `blocked` (unable to proceed). |
| `channel` | The message topic. Choose `agent.activity`, `agent.plan`, `agent.result`, or `agent.rationale`. In `debug` mode, `agent.rationale` shows the public explanation for a decision. |
| `title` | An optional short title of up to 120 characters. |
| `kind` | `event` (the default, recorded in sequence), `state` (updates the state in the same slot), or `message`. |
| `priority` | `low`, `normal` (default), `high`, or `critical`. |

- If you omit `channel`, the tool sends `in_progress` updates to `agent.activity` and all other statuses to `agent.result`. A `completed` report always goes to `agent.result`, even if you specify another topic.
- If you omit `status`, the default is `completed` for `agent.result` and `in_progress` in all other cases.

For example, an agent checking links can send a progress update and then report the result.

```json
{"status": "in_progress", "text": "Checking the images and links in the documentation."}
```

```json
{"status": "completed", "text": "Checked 42 links. Found 2 broken links."}
```

DSH supplies `agent_id` and `agent_name` for the current agent and adds `parent_agent_id` for subagents. The tool doesn't accept these fields as arguments. Setting `channel` changes only the message topic. It doesn't change which agent you see in the panel.

In the response, `chars` gives the number of characters published and `condensed` indicates whether the tool shortened the text. If the same agent publishes identical content again within a short time, `deduplicated` is `true` and `matched_seq` identifies the original event by sequence number.

### Switch display modes

Use `agent_panel_mode` to control the display mode for the entire panel. Every call requires an `action`. Set it to `request` to switch modes, `status` to check the current mode, or `release` to end a lease. For `request`, you must also specify `mode`.

| Mode | What you can do |
| --- | --- |
| `agent` (default) | Switch between channels to follow agents' progress, plans, and results. |
| `concise` | Show a one- or two-line summary of each message during demos or screen recordings. |
| `debug` | Inspect the latest 9 public events as diagnostic cards with sequence, source/channel, identity, status, time, and wrapped text. |

This request switches the panel to `concise` mode for two minutes.

```json
{"action": "request", "mode": "concise", "requester": "dsh.agent", "ttl_ms": 120000}
```

To return to the previous mode before the lease expires, release it using the same `requester`.

```json
{"action": "release", "requester": "dsh.agent"}
```

The default `requester` is `dsh.agent`, and the default `ttl_ms` is `120000` milliseconds. A new request from the same requester replaces its previous lease. The most recent active lease determines the display mode. When it expires or is released, the panel falls back to the newest remaining lease, or to `agent` mode if none remain.

## Configuration

### Environment variables

| Variable | Purpose and default |
| --- | --- |
| `AGENT_PANEL_HOME` | Sets the state directory for service information, the token, history, and logs. The default is `%LOCALAPPDATA%\AgentPanel`. The plugin and the panel should use the same directory. |
| `AGENT_PANEL_URL` | Overrides the panel's base URL. Use `http://127.0.0.1` or `http://localhost` with an optional port. If unset, the plugin reads the port from `service.json` in the state directory. If it can't find the port, it uses `http://127.0.0.1:32178`. |
| `AGENT_PANEL_EXE` | Specifies the path to the EXE to start automatically. If unset, the plugin looks for the bundled `agent-live-panel.exe` first. Only development setups that run from source or use a linked plugin fall back to the repository's `dist\agent-live-panel.exe`. |

**`AGENT_PANEL_URL` accepts only HTTP base URLs on the local loopback interface.** Omit the path, query string, username, and password. The plugin enforces these restrictions when it starts the panel automatically and on every request that carries the token. It never sends credentials to an address that fails these checks.

### Plugin options

The plugin ID is `dsh-agent-panel`. Set these options in the plugin's `config` object.

| Option | Default | Description |
| --- | --- | --- |
| `autoStart` | `true` | Set to `false` to disable automatic startup. The plugin can still connect to a running panel. |
| `autoStartWaitMs` | `30000` | Maximum time in milliseconds to wait for `GET /health` to confirm the service is ready. |
| `autoStartPollMs` | `250` | Time in milliseconds between service status checks during startup. |
| `tag` | `dsh` | Value written to `data.session_public_tag` for events an agent publishes explicitly. |

The timing options for heartbeats and automatic reports are `startGraceMs`, `autoIntervalMs`, `autoStateTtlMs`, `heartbeatIntervalMs`, `tickMs`, `substantiveMs`, and `requestTimeoutMs`. See `DEFAULTS` in [watchdog.js](watchdog.js) for their default values.

## Stop and uninstall

The panel can keep running independently after you close DSH or disable or uninstall the plugin. To remove everything, follow these steps in order.

1. Disable or uninstall `@dealcard/dsh-agent-panel` on the DSH plugins page. Setting `autoStart` to `false` only disables automatic startup. The plugin stays installed.
2. Right-click the tray icon and choose **停止服务并退出** (Stop service and exit), or run `agent-live-panel.exe stop`. If you use a custom `--home` or `--url`, place the option before `stop`. Use `status` or `Get-Process agent-live-panel -ErrorAction SilentlyContinue` to confirm that the process has exited. Stopping the service disconnects all DSH sessions and scripts that share it.
3. Delete the state directory. The default is `%LOCALAPPDATA%\AgentPanel`. If you set `AGENT_PANEL_HOME` or used `--home`, delete the directory you specified instead. It contains event history, `write_token.txt`, UI settings, and logs. **Deletion is permanent and invalidates the old token.** Back up any history you want to keep first.
4. Delete any standalone copies of the EXE and its `.sha256` file. Remove any environment variables you set for the panel, including `AGENT_PANEL_EXE`, `AGENT_PANEL_URL`, and `AGENT_PANEL_HOME`. If you installed the plugin through DSH, uninstall it from the plugins page.

The panel doesn't register a Windows service, create a scheduled task, or add itself to Windows startup. There's no need to clean up system services or edit the registry. Always stop the process before deleting files. Otherwise, Windows may prevent you from deleting files that are in use, or you may leave a process running.

## Troubleshoot connection problems

If a tool returns `independent panel service unavailable`, the plugin can't connect to the panel. The DSH task can continue.

1. Run `.\agent-live-panel.exe status` in the directory containing the EXE. If the service has stopped, run `.\agent-live-panel.exe start` or reload the plugin with automatic startup enabled.
2. Check that the plugin and panel use the same state directory and port. If you set `AGENT_PANEL_EXE`, make sure it points to the correct executable.
3. Check `plugin_watchdog.log` in the state directory for a missing EXE, a startup timeout, or a failure to sync the session.

## Privacy and security boundaries

- Agents submit public summaries through the tool. The plugin generates automatic updates from the task's running state, the start and end times of each turn, tool names, and error flags. It doesn't automatically forward chat messages, prompts, private reasoning, tool arguments, or tool output. Keep credentials and other sensitive information out of summaries.
- The Web Client uses DSH's authenticated, same-origin `POST /agent-panel/session-context` endpoint to sync the selected session and details from the session list. These details include session IDs, titles, fallback titles, and the parent IDs of subagents. The Host uses the local token to forward this information to the panel. The Web Client never receives the panel token. Check the session titles before sharing your screen.
- The panel listens only on `127.0.0.1` and is intended for a trusted, single-user environment. All endpoints except `GET /health` share one local token. Any process that can read `write_token.txt` can view all events and publish as any valid agent. Channels provide no access control. Never share the token or the `panel.sqlite3` database.

## Related documentation

The plugin package includes [technical notes](docs/DETAIL.md). The source repository contains the full protocol reference in `docs/AGENT_PANEL_PROTOCOL.md` and instructions for building from source in the root README. Neither document ships with the npm package. If you build from source, you're responsible for compatibility on your platform.

## License

The plugin is licensed under [Apache-2.0](LICENSE). Components bundled in the EXE, including CPython, Pillow, pywin32, and PyInstaller, are covered by their respective licenses. The release package includes `THIRD_PARTY_NOTICES.md` and the `licenses/` directory. You can also find these third-party license materials at the root of the source repository.
