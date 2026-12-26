#!/usr/bin/env python3
"""Validate `npm pack --dry-run --json` output for the DSH plugin package."""
from __future__ import annotations

import json
from pathlib import Path
import sys

REQUIRED = {
    "package.json",
    "README.md",
    "README.en.md",
    "LICENSE",
    "index.js",
    "client.js",
    "autostart.js",
    "watchdog.js",
    "cordis.patch.yml",
    "docs/DETAIL.md",
    "skills/agent-live-panel/SKILL.md",
    "locale/en.json",
    "locale/zh.json",
    "agent-live-panel.exe",
    "agent-live-panel.exe.sha256",
    "THIRD_PARTY_NOTICES.md",
    "licenses/Python-3.13.0.txt",
    "licenses/Pillow-13.0.0.txt",
    "licenses/PyInstaller-6.22.3.txt",
}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: check_plugin_pack.py <npm-pack.json>", file=sys.stderr)
        return 2
    payload = json.loads(Path(args[0]).read_text(encoding="utf-8-sig"))
    if isinstance(payload, list):
        entry = payload[0]
    elif isinstance(payload, dict) and isinstance(payload.get("files"), list):
        entry = payload
    elif isinstance(payload, dict) and len(payload) == 1:
        # npm 12 returns {"@scope/name": {..., "files": [...]}}.
        entry = next(iter(payload.values()))
    else:
        raise SystemExit("unrecognized npm pack JSON shape")
    files = {str(item.get("path", "")).replace("\\", "/"): item for item in entry.get("files", [])}
    missing = sorted(REQUIRED - files.keys())
    if missing:
        print("npm package is missing:\n  " + "\n  ".join(missing), file=sys.stderr)
        return 1
    exe = files["agent-live-panel.exe"]
    if int(exe.get("size", 0)) < 1_000_000:
        print("npm package EXE is unexpectedly small", file=sys.stderr)
        return 1
    print(
        f"npm package {entry.get('name')}@{entry.get('version')} includes "
        f"{len(files)} files; bundled EXE {exe.get('size')} bytes"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
