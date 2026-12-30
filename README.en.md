# Agent Live Panel

[简体中文](README.md) | English

Agent Live Panel is a standalone Windows desktop app. Its always-on-top overlay shows progress updates, plans, and results from agents and local scripts in real time.

The current version is **0.1.2**; it runs on Windows 10/11 x64. Version 0.1.0 was the first public release.

![version](https://img.shields.io/badge/version-0.1.2-2563eb?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078D4?style=flat-square)
[![protocol](https://img.shields.io/badge/protocol-agent__panel.v1-555555?style=flat-square)](docs/AGENT_PANEL_PROTOCOL.md)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square)](LICENSE)
[![DSH plugin](https://img.shields.io/npm/v/%40dealcard%2Fdsh-agent-panel?label=DSH%20plugin&style=flat-square)](https://www.npmjs.com/package/@dealcard/dsh-agent-panel)

[Quick start](#quick-start) · [Panel controls](#panel-controls) · [Command line](#command-line) · [Integration protocol](#integration-protocol) · [Configuration and data](#configuration-and-data) · [Build from source](#build-from-source) · [Testing](#testing) · [Stop and remove the panel](#stop-and-remove-the-panel)

> The panel UI and the linked reference docs for the protocol, multi-agent channels, and packaging are currently in Simplified Chinese. English translations of on-screen labels appear in parentheses.

## Use cases

- Track builds, test runs, or batch file processing. If a task stalls, you can see what's blocking it without switching back to the terminal or chat window.
- When several agents work in parallel, follow the main agent and its subagents by session, or select **全部** (All) for a combined view.
- Use `concise` mode to show one- or two-line summaries during demos, screen recordings, or live streams.
- Full-screen apps (such as games) and speech transcription tools can publish messages using the [`agent_panel.v1` protocol](docs/AGENT_PANEL_PROTOCOL.md). The panel doesn't include adapters for full-screen apps or speech recognition.

## Quick start

### Use with DeepSeek Harness (DSH)

To install `@dealcard/dsh-agent-panel` 0.1.2, follow the instructions in the [DSH plugin README](plugins/dsh-agent-panel-bundle/README.en.md) ([简体中文](plugins/dsh-agent-panel-bundle/README.md)). The plugin includes `agent-live-panel.exe` 0.1.2. By default, it starts the panel when it loads or reuses an existing instance.

Agents use `agent_panel_publish` to report progress and `agent_panel_mode` to switch display modes. The bundled `agent-live-panel` skill explains when to send updates and what information is appropriate to share publicly. When you switch sessions in DSH, the panel automatically selects the corresponding channel and displays the session title.

### Run the panel on its own

You can run `agent-live-panel.exe` without installing DSH or Python. From this repository's **Releases** page, download `agent-live-panel.exe` and the `.sha256` checksum file listed alongside it.

The source repository excludes build artifacts. The DSH plugin on npm bundles the EXE from the same release. [Building from source](#build-from-source) produces `dist\agent-live-panel.exe` and `dist\agent-live-panel.exe.sha256` locally.

**The EXE is unsigned.** Windows SmartScreen may display a warning. Only run files from a source you trust. To verify the download, open PowerShell in the directory containing the EXE, run `Get-FileHash .\agent-live-panel.exe -Algorithm SHA256`, and compare the hash with the one in `agent-live-panel.exe.sha256` in the same directory.

Double-click the EXE to start the panel. Running it without arguments is equivalent to running `start`. You can also start the panel and check the service status from PowerShell.

```powershell
.\agent-live-panel.exe start
.\agent-live-panel.exe status
```

This example requests `concise` mode for two minutes, publishes a build update, and reads the build agent's snapshot.

```powershell
.\agent-live-panel.exe mode --action request --mode concise --requester demo --ttl-ms 120000
.\agent-live-panel.exe publish --source example.build --channel agent.activity `
    --kind event --agent-id demo.build --text "Dependencies installed. Compiling now."
.\agent-live-panel.exe snapshot --agent-id demo.build
```

## Panel controls

| Progress card | System tray menu |
| :---: | :---: |
| ![Progress card showing a summary and when it was published](docs/assets/panel-progress.png) | ![System tray menu with display modes and an option to exit](docs/assets/tray-menu.png) |

By default, the overlay appears on the right side of the screen. Clicks pass through the cards to the windows underneath.

- To move the overlay, drag the empty space around the controls. Drag it to the edge of the screen to dock it. Hover over the docked edge to expand it.
- Use the buttons on the right side of the overlay to collapse the panel or switch modes. You can also left-click the tray icon to collapse or expand the panel, or right-click it to change modes.
- To quit, choose **停止服务并退出** (Stop service and exit) from the tray menu or run `.\agent-live-panel.exe stop`. Your local history is preserved.

Closing DSH leaves the panel running. The panel doesn't register itself as a Windows service or add itself to Windows startup.

### Display modes

| Mode | What the panel shows |
| --- | --- |
| `agent` (default) | Progress, plans, and results from agents. If there are multiple channels, you can select one from the hierarchy of agents and subagents. |
| `concise` | Up to three summaries at a time, each no more than two lines long. After 3 seconds without a new message, older summaries start to fade until only the latest one remains. |
| `debug` | Diagnostic cards for the latest 9 public events, with sequence, source and channel, identity, status, received time, and wrapped text; omitted text is marked with the remaining character count. |

Local builds with `--enable-extra-modes` also offer `game`. Its single feed combines `game.*` events with public progress, plans, and results from all agents in arrival order. It shows up to five cards during bursts and keeps the newest three. Each card starts fading 12 seconds after it leaves the newest three. The feed hides routine runtime heartbeats and shows terminal reports such as `unreported`.

The display mode applies to the entire panel. Selecting a channel affects only your local view. If you select a channel manually, the panel keeps that selection until you switch sessions in DSH.

## Command line

Run the following subcommands after `.\agent-live-panel.exe`. Place the global options `--home` and `--url` before the subcommand. Place `--port` after `start` or `serve`.

```powershell
.\agent-live-panel.exe --home "$env:LOCALAPPDATA\AgentPanel" --url http://127.0.0.1:32178 status
```

| Command or option | What it does |
| --- | --- |
| `start` | Starts the background service, overlay, and tray icon, reusing an existing instance if one is running. |
| `start --no-overlay` | Starts only the background service. |
| `start --reset-ui` | Resets the overlay's position, docking state, collapsed state, and channel selection on startup. If the overlay is already running, run `stop` first. |
| `serve` | Runs the HTTP/SSE service in the current terminal without the overlay or tray icon. |
| `status`, `wait --timeout 8` | Checks the service status or waits for the service to become ready. The timeout is in seconds. |
| `stop` | Stops the service and signals the overlay and tray icon to exit. |
| `--version` | Prints the version number. |

### Publish and read updates

The `publish` command requires a source (`--source`), a topic (`--channel`), and the message body (`--text`). You can add a short title with `--title`, set the priority with `--priority`, pass a JSON object with `--data-json`, and group messages from the same task with `--correlation-id`.

- The CLI defaults to `--kind state`. For each combination of agent, source, topic, and slot, the snapshot shows only the latest state. Set the slot with `--slot` (default `main`) and the lifetime in milliseconds with `--ttl-ms`. Expired states remain in the history until cleanup.
- Use `--kind event` to keep every progress update in chronological order. Use `--kind message` to send a message.
- Both `publish` and `heartbeat` accept `--agent-id`, `--agent-name`, and `--parent-agent-id`. Give each agent a stable ID. Names are for display only.
- Use `snapshot` to read the current snapshot and `events` to read the history by sequence number. Both commands let you filter by `--agent-id`.

```powershell
.\agent-live-panel.exe heartbeat --source example.build --agent-id demo.build --state running
.\agent-live-panel.exe events --agent-id demo.build --since-seq 0 --limit 20
.\agent-live-panel.exe heartbeat --source example.build --agent-id demo.build --state idle
```

### Switch modes

Each requester can hold one time-limited lease on a display mode. The most recent active lease determines the display mode. When it expires or is released, the panel falls back to the newest remaining lease, or to `agent` mode if none remain.

The `mode --action request` command requires `--mode`. In the CLI, `--requester` defaults to `agent_panel_cli` and `--ttl-ms` defaults to `60000` milliseconds. To release a lease, specify either `--requester` or `--lease-id`.

```powershell
.\agent-live-panel.exe mode --action status
.\agent-live-panel.exe mode --action release --requester demo
```

## Integration protocol

Local applications publish JSON events over HTTP and subscribe to updates using server-sent events (SSE). See the [`agent_panel.v1` protocol reference](docs/AGENT_PANEL_PROTOCOL.md) for field definitions, length limits, sample requests, and error codes.

The default service address is `http://127.0.0.1:32178`. You can call `GET /health` without authentication to check the service version, port, and supported features. For every other endpoint, read the token from `write_token.txt` in the state directory and include the `Authorization: Bearer <token>` header in your request.

| Endpoint | Purpose |
| --- | --- |
| `POST /api/v1/publish` | Publish one public event. |
| `GET /api/v1/snapshot` | Get the current state, recent events, the list of agents, and the current session. |
| `GET /api/v1/events` | Read past events in batches using `since_seq` and `limit`. |
| `GET /api/v1/stream` | Subscribe to the SSE stream. By default, the service sends a snapshot first. Pass `since_seq` to resume after the specified sequence number. |
| `POST /api/v1/heartbeat` | Mark an agent as running or idle without adding an entry to the event history. |
| `GET /api/v1/mode` | Check the current display mode and leases. |
| `POST /api/v1/mode/request`, `POST /api/v1/mode/release` | Request or release a mode lease. |
| `POST /api/v1/session-context` | Let the DSH plugin sync the current session, its title, and parent–child relationships between agents. |
| `POST /api/v1/shutdown` | Ask the service to shut down. |

### Events and agent identity

Every event requires `source` and `channel`. At least one of `title`, `text`, or `data` must be nonempty. The limit is 1200 characters for `text` and 32 KiB for `data`. When you publish directly over HTTP, `kind` defaults to `event`.

The `channel` field specifies the event topic, such as `agent.activity` or `agent.result`. The panel uses `agent_id` to distinguish local channels. You can view messages from ordinary scripts in `concise` or `debug` mode.

To show task progress in `agent` mode, supply an `agent_id`, set `data.origin` to `explicit_report`, and use one of the topics `agent.activity`, `agent.plan`, or `agent.result`. This example uses the project's [Python client](agent_live_panel/client.py) with the default service address and state directory.

```python
from agent_live_panel.client import publish_once, read_token

publish_once(
    "http://127.0.0.1:32178",
    read_token(),
    source="example.build",
    channel="agent.result",
    agent_id="demo.build",
    agent_name="Build task",
    kind="event",
    text="Compilation finished. All tests passed.",
    data={"origin": "explicit_report", "status": "completed"},
)
```

- If you omit `agent_id` or pass `null`, the service assigns the event to `@legacy`. You can filter snapshots, event history, and SSE streams by `agent_id`.
- If you specify an identity when publishing an event or sending a heartbeat, check the identity fields in the response. Treat the request as failed if any of those fields are missing or don't match. Once you bind an agent to a `parent_agent_id`, include that same parent ID in every subsequent publish request and heartbeat. Omitting or changing it returns HTTP 409.
- The service checks for duplicates separately for each agent. The default window is 30 seconds. If the same agent republishes identical content within that window and the original hasn't expired, the service returns `deduplicated: true` and the original sequence number (`seq`).

## Configuration and data

| Option | Description |
| --- | --- |
| `AGENT_PANEL_HOME`, `--home` | Set the state directory. The default is `%LOCALAPPDATA%\AgentPanel`. The command-line option `--home` takes precedence. |
| `--url` | Set the address of the local service the CLI connects to. By default, the CLI reads the port from `service.json` and falls back to `32178` if it can't read the port. |
| `--port N` | Set the listening port. If you omit this option, `start` uses the port from the service address and `serve` uses `32178`. |
| `serve --host` | Accepts only `127.0.0.1` or `localhost`. |

In the state directory, `panel.sqlite3` stores event history and agent information. The `renderer_ui.json` file records the overlay position and selected channel. For troubleshooting, check `service.log` and `renderer.log`.

For the DSH plugin settings `AGENT_PANEL_URL`, `AGENT_PANEL_EXE`, and `config.autoStart`, see [Plugin configuration](plugins/dsh-agent-panel-bundle/README.en.md#configuration) ([简体中文](plugins/dsh-agent-panel-bundle/README.md#配置)).

## Security boundaries

- The panel listens only on `127.0.0.1` and is intended for a trusted, single-user environment. The same token grants both read and write access. Anyone with the token can read all events, claim any valid `agent_id`, or stop the service. Channels and identity filters provide no access control.
- Limit which users and processes can access the state directory. Never share or commit `write_token.txt` or `panel.sqlite3`. To avoid leaking the token, point `--url` only to a trusted local service.
- The only accepted value for `visibility` is `public`. The service rejects fields such as `reasoning`, `password`, `secret`, and `token` in `data`, but it doesn't remove sensitive information from the message body. Never publish credentials, raw prompts, private reasoning, tool arguments, or raw output.

## Build from source

You'll need Python 3.10 or later. See [pyproject.toml](pyproject.toml) for dependencies. On Windows 10/11 x64, run these PowerShell commands from the repository root to create a virtual environment and install the project.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

To run from source, invoke `scripts\agent_panel.py` with an explicit subcommand. The following command starts the full panel. To run just the service in the foreground, replace `start` with `serve`.

```powershell
.\.venv\Scripts\python.exe scripts\agent_panel.py start
```

To package the panel as a single Windows executable, install the build dependencies and run the packaging script. If a copy of the EXE with the same name is running from `dist`, stop it first.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[build]"
.\.venv\Scripts\python.exe scripts\build_exe.py
```

The script creates `dist\agent-live-panel.exe` and `dist\agent-live-panel.exe.sha256`.

The `dist/` and `build/` directories and the EXE in the plugin directory are local build artifacts. They are listed in `.gitignore` and must never be committed. For official releases, `.github/workflows/release.yml` builds the EXE once from the tagged commit. The same build goes into both the GitHub Release and the npm plugin package. See [Packaging a single Windows executable](docs/EXE_PACKAGING.md) for build, packaging, and verification instructions.

Prebuilt binaries are currently available only for Windows 10/11 x64. Starting the service in the background, displaying the overlay, and using the system tray all require Windows. On macOS, Linux, and other platforms, you can try running `serve` on its own. **If you build from source, you're responsible for compatibility on your platform**, including dependency installation, process management, the graphical interface, and packaging.

## Testing

The full regression suite requires Windows, Python 3.13 x64, and Node.js 24 or later. After creating `.venv` as described above, run this command from the repository root.

```powershell
.\.venv\Scripts\python.exe scripts\run_tests.py
```

If Node.js isn't on your `PATH`, specify its location with `--node C:\path\to\node.exe`. To include an isolated smoke test of the packaged executable, build the EXE first and then add `--packaged`. The tests save their output under `results/` or `build/`, both ignored by Git. They leave tracked source files unchanged.

## Stop and remove the panel

Closing DSH or uninstalling the plugin leaves the panel running. To remove the panel and its data completely, follow these steps in order.

1. **Remove the DSH plugin first.** On the DSH plugins page, disable or uninstall `@dealcard/dsh-agent-panel` so the panel won't start again the next time DSH loads. Setting `autoStart: false` only disables automatic startup. The plugin stays installed.
2. **Stop the service and overlay.** Right-click the tray icon and choose **停止服务并退出** (Stop service and exit), or run `.\agent-live-panel.exe stop` in the directory containing the EXE. If you use a custom state directory or service address, put the corresponding `--home` or `--url` option before `stop`. Confirm that the process has exited with `.\agent-live-panel.exe status` or `Get-Process agent-live-panel -ErrorAction SilentlyContinue`. Stopping the service disconnects every DSH session, script, and adapter that shares it on this computer.
3. **Delete the state directory.** The default is `%LOCALAPPDATA%\AgentPanel`. If you set `AGENT_PANEL_HOME` or used `--home`, delete the directory you specified instead. It contains event history, `write_token.txt`, UI settings, and logs. **Deletion is permanent and invalidates the old token.** Back up any history you want to keep before proceeding.

   ```powershell
   # Run only after confirming the service has stopped and you no longer need this directory.
   Remove-Item -LiteralPath "$env:LOCALAPPDATA\AgentPanel" -Recurse -Force
   ```

4. **Remove the program files and any remaining settings.** You can delete standalone copies of `agent-live-panel.exe` and its `.sha256` file directly. If you installed the plugin through DSH, uninstall it from the plugins page. Remove any environment variables you set for the panel, including `AGENT_PANEL_EXE`, `AGENT_PANEL_URL`, and `AGENT_PANEL_HOME`.

The panel doesn't register a Windows service, create a scheduled task, or add itself to Windows startup. There's no need to run `sc delete` or edit the registry. Always stop the service before deleting files. Otherwise, Windows may prevent you from deleting files that are in use, or you may leave a process running.

## Related documentation

- [Integration protocol](docs/AGENT_PANEL_PROTOCOL.md)
- [Channels and parent–child relationships in multi-agent sessions](docs/MULTI_AGENT_CHANNELS.md)
- [Packaging a single Windows executable](docs/EXE_PACKAGING.md)
- [Security policy](SECURITY.md)
- [Contributing guide](CONTRIBUTING.md)
- [Third-party notices](THIRD_PARTY_NOTICES.md)
- [DSH plugin README](plugins/dsh-agent-panel-bundle/README.en.md) ([简体中文](plugins/dsh-agent-panel-bundle/README.md))
- [DSH plugin technical notes](plugins/dsh-agent-panel-bundle/docs/DETAIL.md)

## License

Agent Live Panel and its companion plugin are licensed under [Apache-2.0](LICENSE). Components bundled in the EXE, including CPython, Pillow, pywin32, and PyInstaller, are covered by their respective licenses. See the [third-party notices](THIRD_PARTY_NOTICES.md) for the license texts and details.
