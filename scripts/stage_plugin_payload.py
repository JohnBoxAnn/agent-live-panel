#!/usr/bin/env python3
"""Stage built EXE and license material into the npm plugin directory.

The staged files are ignored by Git. CI runs this script after building and
publishing authentication/packaging then consumes the same payload.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT / "plugins" / "dsh-agent-panel-bundle"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--plugin", type=Path, default=PLUGIN_DIR)
    args = parser.parse_args(argv)

    dist = args.dist.resolve()
    plugin = args.plugin.resolve()
    executable = dist / "agent-live-panel.exe"
    sidecar = dist / "agent-live-panel.exe.sha256"
    notices = ROOT / "THIRD_PARTY_NOTICES.md"
    licenses = ROOT / "licenses"

    for path in (executable, sidecar, notices, licenses):
        if not path.exists():
            print(f"missing release payload: {path}", file=sys.stderr)
            return 2
    if not plugin.is_dir():
        print(f"plugin directory not found: {plugin}", file=sys.stderr)
        return 2

    fields = sidecar.read_text(encoding="utf-8").strip().split()
    expected = fields[0].lower() if fields else ""
    digest = sha256(executable)
    if expected != digest:
        print(f"SHA-256 mismatch: sidecar={expected or 'missing'} actual={digest}", file=sys.stderr)
        return 1

    staged_exe = plugin / "agent-live-panel.exe"
    staged_sidecar = plugin / "agent-live-panel.exe.sha256"
    staged_notices = plugin / "THIRD_PARTY_NOTICES.md"
    staged_licenses = plugin / "licenses"

    shutil.copy2(executable, staged_exe)
    shutil.copy2(sidecar, staged_sidecar)
    shutil.copy2(notices, staged_notices)
    if staged_licenses.exists():
        shutil.rmtree(staged_licenses)
    shutil.copytree(licenses, staged_licenses)

    if sha256(staged_exe) != digest:
        print("staged EXE hash does not match the built artifact", file=sys.stderr)
        return 1
    print(json.dumps({
        "ok": True,
        "plugin": str(plugin),
        "executable": str(staged_exe),
        "bytes": staged_exe.stat().st_size,
        "sha256": digest,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
