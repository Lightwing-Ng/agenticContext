"""Select a local Python launcher using a worker-specific capability probe.

Code version: v1.0.3-codex.0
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
        try:
            found = which(candidate)
            # A bare name is a PATH lookup. Only an explicit path may be
            # checked directly, including a home-relative launcher.
            if not found and configured and os.path.dirname(configured):
                found = configured
            if not found or os.path.basename(found) in {"", ".", ".."}:
                continue
            # Keep the launcher symlink and let the filesystem interpret '..'
            # after traversing any symlinked directory in the supplied path.
            launcher = Path(found)
            # A literal "~" in a PATH entry is not a home-directory request.
            if candidate.startswith("~") and os.path.dirname(candidate):
                launcher = launcher.expanduser()
            executable = str(launcher.absolute())
        except (OSError, ValueError, RuntimeError):
            continue
        if executable in checked:
            continue
        checked.add(executable)
        try:
            if Path(executable).is_file() and os.access(executable, os.X_OK) and probe(executable):
                return executable
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return None
