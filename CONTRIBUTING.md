# Contributing

Thanks for helping improve Agent Live Panel. Issues and focused pull requests are welcome.

## Development setup

Use Windows 10/11 x64, Python 3.13 x64 and Node.js 24 or newer. From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-release.txt -e ".[build]"
.\.venv\Scripts\python.exe scripts\run_tests.py
```

The runner accepts `--node PATH` if Node.js is not on `PATH`. After building the EXE, run the additional packaged smoke test with `--packaged`.

## Pull requests

- Keep the change focused and explain the user-visible effect.
- Add or update regression tests for behaviour changes.
- Do not commit build outputs (`dist/`, `build/`, plugin EXE or checksum), internal development logs, `results/`, `logs/`, local state or credentials. The repository uses a default-deny `.gitignore`.
- Protocol or identity changes must update `docs/AGENT_PANEL_PROTOCOL.md` and, where relevant, `docs/MULTI_AGENT_CHANNELS.md`.
- Run `scripts/check_release_version.py` when changing a version number.

By contributing, you agree that your contribution is licensed under the project's Apache-2.0 `LICENSE`.
