#!/usr/bin/env python3
"""Verify that release tags and all version-bearing project metadata agree."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="release tag to verify, for example v0.1.0")
    args = parser.parse_args(argv)

    service_text = (ROOT / "agent_live_panel" / "service.py").read_text(encoding="utf-8")
    match = re.search(r'(?m)^SERVICE_VERSION\s*=\s*"([^"]+)"', service_text)
    if not match:
        print("cannot read SERVICE_VERSION from agent_live_panel/service.py", file=sys.stderr)
        return 2
    service_version = match.group(1)
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    pyproject_match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject_text)
    pyproject_version = pyproject_match.group(1) if pyproject_match else "missing"
    plugin_version = json.loads(
        (ROOT / "plugins" / "dsh-agent-panel-bundle" / "package.json").read_text(encoding="utf-8")
    )["version"]

    versions = {
        "agent_live_panel/service.py": service_version,
        "pyproject.toml": pyproject_version,
        "plugins/dsh-agent-panel-bundle/package.json": plugin_version,
    }
    errors = [f"{name}: {version}" for name, version in versions.items() if version != service_version]
    if args.tag is not None and args.tag not in (service_version, f"v{service_version}"):
        errors.append(f"tag {args.tag!r} does not match version {service_version!r} (expected v{service_version})")
    if errors:
        print("version mismatch:\n  " + "\n  ".join(errors), file=sys.stderr)
        return 1

    tag = f" (tag {args.tag})" if args.tag else ""
    print(f"release version {service_version} is consistent{tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
