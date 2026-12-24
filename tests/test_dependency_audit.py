"""Ensure that only the mitigated, unpatched Pillow finding can be accepted.

Code version: v1.0.0-codex.0
"""

from datetime import date
from importlib import import_module
import json
from pathlib import Path
import subprocess
import sys

import PIL
import pytest

from scripts import audit_dependencies as audit


BEFORE = date(2026, 12, 24)


@pytest.fixture
def report():
    return {
        "dependencies": [
            {
                "name": "pillow",
                "version": "13.0.0",
                "vulns": [{"id": "CVE-2026-137940", "fix_versions": []}],
            },
            {"name": "flask", "version": "3.1.0", "vulns": []},
        ]
    }


def test_exception_requires_real_protection_and_stops_at_expiry(report, monkeypatch):
    if PIL.__version__ == "13.0.0":
        assert audit.imagemath_blocked()
        for name in ("PIL.ImageMath", "PIL._imagingmath"):
            with pytest.raises(ModuleNotFoundError):
                import_module(name)
    else:
        assert not audit.imagemath_blocked()
    monkeypatch.setattr(audit, "imagemath_blocked", lambda: True)
    assert audit.audit_passes(report, 1, BEFORE)
    assert not audit.audit_passes(report, 1, date(2027, 1, 7))
    assert not audit.audit_passes(report, 2, BEFORE)
    assert not audit.audit_passes(report, 0, BEFORE)
    monkeypatch.setattr(audit, "imagemath_blocked", lambda: False)
    assert not audit.audit_passes(report, 1, BEFORE)


@pytest.mark.parametrize(
    "change",
    ["version", "package", "id", "fix", "extra", "other", "skipped", "incomplete"],
)
def test_other_findings_and_incomplete_reports_fail(report, change, monkeypatch):
    monkeypatch.setattr(audit, "imagemath_blocked", lambda: True)
    pillow, other = report["dependencies"]
    finding = pillow["vulns"][0]
    if change == "version":
        pillow["version"] = "12.3.0"
    elif change == "package":
        pillow["name"] = "unrelated"
    elif change == "id":
        finding["id"] = "another-advisory"
    elif change == "fix":
        finding["fix_versions"] = ["13.1.0"]
    elif change == "extra":
        pillow["vulns"].append({"id": "another-advisory"})
    elif change == "other":
        other["vulns"].append({"id": "another-advisory"})
    elif change == "skipped":
        other["skip_reason"] = "unavailable"
    else:
        del finding["fix_versions"]
    assert not audit.audit_passes(report, 1, BEFORE)


def test_resolved_findings_do_not_need_the_exception(report):
    report["dependencies"][0].update(version="13.1.0", vulns=[])
    assert audit.audit_passes(report, 0, date(2027, 1, 8))
    assert not audit.audit_passes(report, 1, BEFORE)
    assert not audit.audit_passes({}, 0, BEFORE)


@pytest.mark.parametrize(
    "scope,options",
    [("requirements", ["-r", "requirements.txt"]), ("local", ["--local"])],
)
def test_scan_preserves_raw_evidence_and_errors(
    report, scope, options, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["audit_dependencies", scope])
    raw = json.dumps(report).encode() + b"\n"

    def run(command, **kwargs):
        assert command[:3] == [sys.executable, "-m", "pip_audit"]
        assert "--strict" in command and "--ignore-vuln" not in command
        assert command[3 : 3 + len(options)] == options
        return subprocess.CompletedProcess(command, 2, stdout=raw)

    monkeypatch.setattr(subprocess, "run", run)
    assert audit.main() == 1
    path = Path("test-results") / f"pip-audit-{scope}.json"
    assert path.read_bytes() == raw
    raw = b"invalid"
    assert audit.main() == 1
    assert path.read_bytes() == raw
