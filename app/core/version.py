"""Version of the backend build serving requests."""

import os
import subprocess
from pathlib import Path


def resolve_version() -> str:
    configured = os.getenv("TAMP_BACKEND_VERSION", "").strip()
    if configured:
        return configured

    try:
        return subprocess.check_output(
            ["git", "describe", "--tags", "--match", "v[0-9]*", "--always"],
            cwd=Path(__file__).resolve().parents[2],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


BACKEND_VERSION = resolve_version()
