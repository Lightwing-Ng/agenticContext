"""Exercise worker selection without importing a service or invoking a launcher.

Code version: v1.0.0-codex.0
"""

import os
from pathlib import Path
import runpy
import subprocess

import pytest


# Load only the standalone selector, without application package initialization.
_SELECTOR = Path(__file__).resolve().parents[1] / "app/core/worker_python.py"
select_worker_python = runpy.run_path(str(_SELECTOR))["select_worker_python"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX virtual environment symlink layout.")
def test_worker_probes_and_returns_the_configured_venv_launcher(tmp_path):
    base = tmp_path / "base"
    base.touch(mode=0o700)
    launcher = tmp_path / "prepared environment" / "bin" / "python"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(base)
    calls = []

    def probe(path):
        calls.append(path)
        return path == str(launcher)

    assert select_worker_python(
        str(launcher), platform="darwin", which=lambda _: None, probe=probe,
    ) == str(launcher)
    assert calls == [str(launcher)]


def test_worker_tries_versioned_path_before_platform_fallback(tmp_path):
    first, second = tmp_path / "python3", tmp_path / "python3.14"
    first.touch(mode=0o700)
    if os.name == "nt":
        second.touch()
    else:
        second.symlink_to(first)
    found = {"python3": str(first), "python3.14": str(second)}
    calls = []

    def probe(path):
        calls.append(path)
        return path == str(second)

    assert select_worker_python(
        None, platform="darwin", which=found.__getitem__, probe=probe,
    ) == str(second)
    assert calls == [str(first), str(second)]


@pytest.mark.parametrize("outcome", ["rejected", "timeout"])
def test_configured_worker_failure_never_uses_a_fallback(tmp_path, outcome):
    configured = tmp_path / "explicit"
    configured.touch(mode=0o700)
    calls = []

    def which(name):
        assert name == "selected"
        return str(configured)

    def probe(path):
        calls.append(path)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(path, 10)
        return False

    assert select_worker_python(
        "selected", platform="darwin", which=which, probe=probe,
    ) is None
    assert calls == [str(configured)]
