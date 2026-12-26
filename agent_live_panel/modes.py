"""Display-mode availability, including the local opt-in for extra modes.

The public build exposes only the general-purpose modes. Extra local-build
modes stay in the codebase but are disabled unless the same switch is set in
every participating process (service, renderer, CLI and DSH plugin).
"""
from __future__ import annotations

import os

PUBLIC_MODES = ("debug", "agent", "concise")
ALL_MODES = ("debug", "reasoning", "agent", "game", "concise")
EXTRA_MODES_ENV = "AGENT_PANEL_ENABLE_EXTRA_MODES"


def extra_modes_enabled() -> bool:
    """Return whether the local extra-mode switch is explicitly enabled."""
    value = os.environ.get(EXTRA_MODES_ENV, "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def available_modes() -> tuple[str, ...]:
    """Modes selectable by this process (all-mode order is preserved)."""
    return ALL_MODES if extra_modes_enabled() else PUBLIC_MODES
