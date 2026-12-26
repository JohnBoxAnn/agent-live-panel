"""Build the self-contained Windows executable for Agent Live Panel.

The resulting one-file executable embeds the Python runtime, service,
CLI and GUI renderer. It needs no project checkout, virtual environment or
system Python installation at runtime.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel.service import SERVICE_NAME, SERVICE_VERSION  # noqa: E402
from agent_live_panel.tray import TrayIcon  # noqa: E402


def _version_quad(version: str) -> tuple[int, int, int, int]:
    parts = [int(x) for x in re.findall(r"\d+", version)[:4]]
    if len(parts) < 3:
        raise ValueError(f"invalid service version: {version!r}")
    return tuple((parts + [0, 0, 0, 0])[:4])  # type: ignore[return-value]


def _version_file(version: str) -> str:
    quad = _version_quad(version)
    strings = {
        "CompanyName": "Agent Live Panel",
        "FileDescription": "Agent Live Panel - local live agent information panel",
        "FileVersion": f"{quad[0]}.{quad[1]}.{quad[2]}",
        "InternalName": "agent-live-panel",
        "OriginalFilename": "agent-live-panel.exe",
        "ProductName": "Agent Live Panel",
        "ProductVersion": f"{quad[0]}.{quad[1]}.{quad[2]}",
    }
    entries = ",\n".join(
        f"        StringStruct({json.dumps(k)}, {json.dumps(v)})" for k, v in strings.items()
    )
    return f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={quad!r}, prodvers={quad!r},
    mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('040904B0', [
{entries}
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_versions() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    if not match or match.group(1) != SERVICE_VERSION:
        raise SystemExit(
            f"version mismatch: pyproject.toml={match.group(1) if match else 'missing'} "
            f"service={SERVICE_VERSION}"
        )


def build(output_dir: Path, work_dir: Path, *, extra_modes: bool = False) -> dict:
    if os.name != "nt":
        raise SystemExit("Agent Live Panel EXE must be built on Windows")
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise SystemExit(
            'PyInstaller is missing. Install build dependencies with: '
            '.\\.venv\\Scripts\\python.exe -m pip install -e ".[build]"'
        ) from None
    _check_versions()

    output_dir = output_dir.resolve()
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    icon = work_dir / "agent-live-panel.ico"
    TrayIcon.make_icon(icon)
    version_info = work_dir / "agent-live-panel.version_info.txt"
    version_info.write_text(_version_file(SERVICE_VERSION), encoding="utf-8")
    runtime_hook = None
    if extra_modes:
        # Local variants only: enable the optional modes retained in the code.
        # The public release build never passes this flag and stays on the
        # default public mode list.
        runtime_hook = work_dir / "enable-extra-modes.py"
        runtime_hook.write_text(
            'import os\nos.environ["AGENT_PANEL_ENABLE_EXTRA_MODES"] = "1"\n',
            encoding="utf-8",
        )

    # A previous one-file output is locked while its process runs; PyInstaller
    # would otherwise fail late with a less actionable permission error.
    target = output_dir / "agent-live-panel.exe"
    if target.exists():
        try:
            target.unlink()
        except PermissionError:
            raise SystemExit(
                f"cannot replace {target}: an EXE instance is still running; stop it and retry"
            ) from None

    command = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--console",
        # Hybrid console behavior: keep output when launched from an existing
        # terminal, but hide a console owned by the app (double-click or a
        # DETACHED background child). Onefile's internal bootloader child can
        # otherwise allocate a fresh visible console even under CREATE_NO_WINDOW.
        "--hide-console", "hide-early",
        "--name", "agent-live-panel",
        "--distpath", str(output_dir),
        "--workpath", str(work_dir),
        "--specpath", str(work_dir),
        "--paths", str(ROOT),
        "--hidden-import", "scripts.agent_panel_overlay",
        "--icon", str(icon),
        "--version-file", str(version_info),
        "--log-level", "WARN",
        "--noupx",
    ]
    if runtime_hook is not None:
        command += ["--runtime-hook", str(runtime_hook)]
    command.append(str(ROOT / "scripts" / "agent_panel.py"))
    env = os.environ.copy()
    env.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
    completed = subprocess.run(command, cwd=ROOT, env=env)
    if completed.returncode != 0:
        raise SystemExit(f"PyInstaller failed with exit code {completed.returncode}")
    if not target.is_file():
        raise SystemExit(f"PyInstaller reported success but {target} is missing")

    digest = _sha256(target)
    (output_dir / "agent-live-panel.exe.sha256").write_text(
        f"{digest}  {target.name}\n", encoding="utf-8"
    )
    result = {
        "ok": True,
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "artifact": str(target),
        "bytes": target.stat().st_size,
        "sha256": digest,
        "build_tool": f"PyInstaller {getattr(PyInstaller, '__version__', 'unknown')}",
        "python": sys.version.split()[0],
        "icon": str(icon),
        "version_info": str(version_info),
        "extra_modes": bool(extra_modes),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--work-dir", type=Path, default=ROOT / "build" / "pyinstaller")
    parser.add_argument("--enable-extra-modes", action="store_true",
                        help="build a local variant with the optional extra viewing modes enabled")
    args = parser.parse_args(argv)
    build(args.output_dir, args.work_dir, extra_modes=args.enable_extra_modes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
