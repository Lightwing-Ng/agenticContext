"""Select a local Python launcher using a worker-specific capability probe.

Code version: v1.0.0-codex.0
"""

from collections.abc import Callable
import os
from pathlib import Path
import subprocess


def select_worker_python(
    configured: str | None,
    *,
    platform: str,
    which: Callable[[str], str | None],
    probe: Callable[[str], bool],
) -> str | None:
    """Preserve each environment's launcher when probing and starting a worker."""
    candidates = [configured] if configured else ["python3", "python3.14"]
    if not configured and platform == "darwin":
        candidates.extend((
            "/usr/local/bin/python3",
            "/opt/homebrew/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
        ))

    checked = set()
    for candidate in candidates:
        found = which(candidate) or configured
        if not found:
            continue
        # Distinct venv launchers can share a symlink target but load different packages.
        executable = os.path.abspath(os.path.expanduser(found))
        if executable in checked:
            continue
        checked.add(executable)
        if not Path(executable).is_file() or not os.access(executable, os.X_OK):
            continue
        try:
            if probe(executable):
                return executable
        except (OSError, subprocess.SubprocessError):
            continue
    return None
