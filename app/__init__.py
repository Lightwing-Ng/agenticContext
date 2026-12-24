"""Application package.

Code version: v1.0.1-codex.0
"""

import sys

import PIL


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
