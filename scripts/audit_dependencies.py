"""Check the full pip-audit report with a time-limited Pillow mitigation.

Code version: v1.0.1-codex.0
"""

from __future__ import annotations

import argparse
from datetime import UTC, date, datetime
from importlib import import_module
import json
from pathlib import Path
import subprocess
import sys


ADVISORY = "CVE-2026-137940"
EXPIRES = date(2027, 1, 7)
SOURCES = {"requirements": ["-r", "requirements.txt"], "local": ["--local"]}


def imagemath_blocked() -> bool:
    """Exercise the application's actual import policy before accepting the finding."""
    import_module("app")
    pillow = import_module("PIL")
    if pillow.__version__ != "13.0.0":
        return False
    for name in ("ImageMath", "_imagingmath"):
        module = f"PIL.{name}"
        if name in vars(pillow) or sys.modules.get(module, False) is not None:
            return False
        try:
            import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name != module:
                return False
        else:
            return False
    return True


def audit_passes(report: dict, status: int, today: date) -> bool:
    """Reject incomplete scans and any additional finding, including on Pillow."""
    dependencies = report.get("dependencies")
    if not isinstance(dependencies, list) or not dependencies:
        return False
    findings = []
    for package in dependencies:
        if (
            not isinstance(package, dict)
            or not package.get("name")
            or not package.get("version")
            or "skip_reason" in package
            or not isinstance(package.get("vulns"), list)
        ):
            return False
        for vulnerability in package["vulns"]:
            if not isinstance(vulnerability, dict):
                return False
            findings.append((package["name"], package["version"], vulnerability))
            print(
                f"{package['name']} {package['version']} {vulnerability.get('id')} "
                f"fixes={vulnerability.get('fix_versions')}",
                file=sys.stderr,
            )
    if not findings:
        return status == 0
    if status != 1 or len(findings) != 1 or today >= EXPIRES:
        return False
    name, version, finding = findings[0]
    if (
        name != "pillow"
        or version != "13.0.0"
        or finding.get("id") != ADVISORY
        or finding.get("fix_versions") != []
        or not imagemath_blocked()
    ):
        return False
    print(
        f"::warning::{ADVISORY} on Pillow 13.0.0 remains open. "
        f"ImageMath is disabled. Exception expires {EXPIRES} UTC.",
        file=sys.stderr,
    )
    return True


def main() -> int:
    if sys.version_info[:2] != (3, 14):
        raise SystemExit("Quality checks require Python 3.14.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=SOURCES)
    source = parser.parse_args().source
    path = Path("test-results") / f"pip-audit-{source}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip_audit",
            *SOURCES[source],
            "--strict",
            "--progress-spinner",
            "off",
            "--format",
            "json",
        ],
        stdout=subprocess.PIPE,
    )
    path.write_bytes(result.stdout)
    print(f"Original pip-audit report saved to {path}", file=sys.stderr)
    try:
        report = json.loads(result.stdout)
    except (ValueError, UnicodeError):
        print("No valid pip-audit report was produced.", file=sys.stderr)
        return 1
    if not isinstance(report, dict) or not audit_passes(
        report, result.returncode, datetime.now(UTC).date()
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
