"""Exercise worker selection without importing a service or invoking a launcher.

Code version: v1.0.3-codex.0
"""

import os
from pathlib import Path
import runpy
import shutil
import subprocess

import pytest


# Load only the standalone selector, without application package initialization.
_SELECTOR = Path(__file__).resolve().parents[1] / "app/core/worker_python.py"
select_worker_python = runpy.run_path(str(_SELECTOR))["select_worker_python"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH search and home expansion.")
@pytest.mark.parametrize("selection", ["miss", "hit", "relative", "absolute", "home"])
def test_explicit_worker_name_needs_a_path_match(tmp_path, monkeypatch, selection):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    local = tmp_path / "chosen"
    local.touch(mode=0o700)
    search = tmp_path / "bin"
    search.mkdir()
    if selection == "hit":
        (search / "chosen").touch(mode=0o700)
    configured, expected = {
        "miss": ("chosen", None),
        "hit": ("chosen", str(search / "chosen")),
        "relative": ("./chosen", str(local)),
        "absolute": (str(local), str(local)),
        "home": ("~/chosen", str(local)),
    }[selection]
    calls = []

    def probe(path):
        calls.append(path)
        return True

    result = select_worker_python(
        configured, platform="darwin",
        which=lambda name: shutil.which(name, path=str(search)), probe=probe,
    )
    assert calls == ([] if expected is None else [expected])
    assert result == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH search and home expansion.")
@pytest.mark.parametrize("configured", [None, "python3", "~/bin/python3"])
def test_worker_keeps_literal_tilde_in_path_hits(tmp_path, monkeypatch, configured):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    for root in (tmp_path / "~", home):
        (root / "bin").mkdir(parents=True)
        (root / "bin/python3").touch(mode=0o700)
    calls = []
    selected = select_worker_python(
        configured, platform="darwin",
        which=lambda name: shutil.which(name, path="~/bin"),
        probe=lambda path: calls.append(path) or True,
    )
    expected = home if configured == "~/bin/python3" else tmp_path / "~"
    assert calls == [str(expected / "bin/python3")]
    assert selected == calls[0]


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink and parent directory traversal.")
@pytest.mark.parametrize("relative", [True, False])
def test_worker_respects_symlinked_directory_before_parent_segment(tmp_path, monkeypatch, relative):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "real" / "child").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(tmp_path / "real" / "child", target_is_directory=True)
    (tmp_path / "python").touch(mode=0o700)
    base = tmp_path / "base"
    base.touch(mode=0o700)
    launcher = tmp_path / "real" / "python"
    launcher.symlink_to(base)
    configured = (Path() if relative else tmp_path) / "alias" / ".." / "python"
    calls = []

    def probe(path):
        calls.append(path)
        return True

    selected = select_worker_python(
        str(configured), platform="darwin", which=lambda _: None, probe=probe,
    )
    assert calls == [selected]
    assert Path(selected).is_absolute()
    assert Path(selected).is_symlink()
    assert Path(selected).parent.samefile(launcher.parent)


@pytest.mark.skipif(os.name == "nt", reason="POSIX paths require every directory to exist.")
@pytest.mark.parametrize("configured", ["missing/../python", "python/", "python/.", "python\x00"])
def test_invalid_worker_path_never_selects_a_local_lookalike(tmp_path, monkeypatch, configured):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "python").touch(mode=0o700)
    assert select_worker_python(
        configured, platform="darwin", which=lambda _: None, probe=lambda _: pytest.fail("Invalid probe"),
    ) is None


@pytest.mark.parametrize("error", [OSError("missing"), ValueError("invalid")])
def test_worker_lookup_error_does_not_escape_or_fall_back(error):
    def which(name):
        assert name == "explicit"
        raise error

    assert select_worker_python(
        "explicit", platform="darwin", which=which, probe=lambda _: pytest.fail("Unexpected fallback"),
    ) is None
