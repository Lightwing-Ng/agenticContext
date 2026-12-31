"""Application package.

Code version: v1.0.3-codex.0
"""

import sys

# Direct module and maintenance commands can bypass the application launchers.
if sys.version_info[:2] < (3, 14):
    raise RuntimeError("agenticContext requires Python 3.14 or newer.")

import PIL  # noqa: E402


# CVE-2026-137940. Block both routes to the affected operators before
# any application component or spawned image worker can process input.
if PIL.__version__ == "13.0.0":
    for _module in ("ImageMath", "_imagingmath"):
        if (
            _module in vars(PIL)
            or sys.modules.setdefault(f"PIL.{_module}", None) is not None
        ):
            raise RuntimeError(
                f"PIL.{_module} was loaded before the Pillow safety guard"
            )
