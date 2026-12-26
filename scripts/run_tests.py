#!/usr/bin/env python3
"""Run the Python and Node regression suites; optionally smoke-test a built EXE."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent

PYTHON_TESTS = (
    "test_agent_panel.py",
    "test_panel_motion.py",
    "test_overlay_dirty_region.py",
    "test_panel_watchdog_replay.py",
    "test_multi_agent_backend.py",
    "test_multi_agent_render.py",
)

NODE_TESTS = (
    "test_agent_panel_watchdog.mjs",
    "test_agent_panel_autostart.mjs",
    "test_agent_panel_session_follow.mjs",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--node",
        default=os.environ.get("NODE", "node"),
        help="path to Node.js 24+ (default: NODE env var or node on PATH)",
    )
    parser.add_argument(
        "--packaged",
        action="store_true",
        help="also run test_packaged_exe.py against dist/agent-live-panel.exe",
    )
    args = parser.parse_args(argv)

    node = shutil.which(args.node)
    if not node:
        print(f"Node.js was not found: {args.node!r}. Install Node.js 24+ or pass --node PATH.", file=sys.stderr)
        return 2

    commands = [
        (name, [sys.executable, str(ROOT / "scripts" / name)]) for name in PYTHON_TESTS
    ]
    commands += [(name, [node, str(ROOT / "scripts" / name)]) for name in NODE_TESTS]

    if args.packaged:
        packaged_script = ROOT / "scripts" / "test_packaged_exe.py"
        output = ROOT / "build" / "exe-packaging-acceptance.json"
        commands.append((
            "packaged EXE smoke test",
            [sys.executable, str(packaged_script), "--output", str(output)],
        ))

    for name, command in commands:
        print(f"\n==> {name}", flush=True)
        completed = subprocess.run(command, cwd=ROOT)
        if completed.returncode != 0:
            print(f"FAILED: {name} (exit {completed.returncode})", file=sys.stderr)
            return completed.returncode

    print(f"\nAll {len(commands)} test commands passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
