"""Exercise direct interpreter boundaries with synthetic versions and no live inputs.

Code version: v1.3.0-codex.0
"""

import argparse
import ast
import base64
import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from types import SimpleNamespace

import packaging
import pytest

from scripts import (
    audit_dependencies,
    check_coverage,
    check_docs,
    check_python_requirements,
    quality_shards,
)


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def checker_project(tmp_path, monkeypatch):
    root = tmp_path / "sample project"
    scripts = root / "scripts"
    deps = root / "deps"
    scripts.mkdir(parents=True)
    deps.mkdir()
    checker = Path("scripts/check_python_requirements.py")
    (root / checker).write_bytes((ROOT / checker).read_bytes())
    (root / "requirements.txt").write_text("Pillow>=13.0.0,<14.0.0\n", encoding="utf-8")
    # Expose only packaging to -S without inheriting the host's Pillow metadata.
    (deps / "packaging.py").write_text(
        f"__path__ = {[str(Path(packaging.__file__).parent)]!r}\n", encoding="utf-8",
    )
    for module in check_python_requirements.MODE_IMPORTS["quality"]:
        if module != "PIL":
            (deps / f"{module}.py").touch()
    monkeypatch.setenv("PYTHONPATH", "deps")
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    return root


def _metadata(directory, name, version):
    info = directory / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8",
    )
    return info


def _install_synthetic_pillow(directory, version):
    (directory / "PIL.py").write_text(f"__version__ = {version!r}\n", encoding="utf-8")
    return _metadata(directory, "Pillow", version)


def _run_project_python(root, *args):
    return subprocess.run(
        [sys.executable, "-B", "-S", *args], cwd=root, capture_output=True, text=True,
        timeout=60, check=False,
    )


def _check(root, mode="runtime", *flags, cwd=None, options=()):
    return _run_project_python(
        cwd or root, *options, str(root / "scripts/check_python_requirements.py"),
        mode, str(root / "requirements.txt"), *flags,
    )


def _resolve_posix(root, mode, monkeypatch):
    if os.name == "nt":
        pytest.skip("The POSIX resolver requires Bash.")
    resolver = Path("scripts/resolve_python.sh")
    (root / resolver).write_bytes((ROOT / resolver).read_bytes())
    probe = root / "probe"
    probe.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B -S "$@"\n', encoding="utf-8",
    )
    probe.chmod(0o700)
    monkeypatch.setenv("AGENTIC_CONTEXT_PYTHON", str(probe))
    return subprocess.run(
        ["bash", "-c", 'source "$1" && resolve_python_bin "$2"', "resolver", str(root / resolver), mode],
        cwd=root.parent, capture_output=True, text=True, timeout=60, check=False,
    )


def _split_pillow(root, fragment):
    if fragment == "metadata":
        _metadata(root, "Pillow", "13.0.1")
        _install_synthetic_pillow(root / "deps", "12.0.1")
    else:
        (root / "PIL.py").write_text("__version__ = '12.0.1'\n", encoding="utf-8")
        _install_synthetic_pillow(root / "deps", "13.0.1")


@pytest.mark.parametrize("mode", ["runtime", "test", "quality"])
@pytest.mark.parametrize("fragment", ["metadata", "module"])
@pytest.mark.parametrize("entry", ["file", "imports", "posix"])
def test_checker_rejects_split_pillow(checker_project, monkeypatch, mode, fragment, entry):
    root = checker_project
    _split_pillow(root, fragment)
    actual = _run_project_python(
        root, "-c", "import PIL, importlib.metadata as m; print(PIL.__version__, m.version('Pillow'))",
    )
    assert actual.stdout.strip() == "12.0.1 13.0.1", actual.stderr
    if entry == "posix":
        result = _resolve_posix(root, mode, monkeypatch)
    else:
        flags = ["--check-imports"] if entry == "imports" else []
        result = _check(root, mode, *flags)
    assert result.returncode == 1, result.stderr
    assert "Pillow" in result.stderr and "PIL" in result.stderr


@pytest.mark.parametrize("state", [
    "package", "split-record", "no-record", "wrong-record", "empty-record",
    "wrong-hash", "wrong-size", "malformed-record", "missing-module", "ambiguous",
    "split-conflict", "partial-record", "bad-version", "duplicate-record",
])
def test_checker_validates_module_ownership(checker_project, monkeypatch, state):
    root = checker_project
    sources = root / "extra modules"
    sources.mkdir()
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(["deps", "extra modules"]))
    metadata_root = root / "deps" if state.startswith("split-") else sources
    info = _metadata(metadata_root, "Pillow", "13.0.1")
    package = sources / "PIL"
    module = package / "__init__.py"
    if state != "missing-module":
        package.mkdir()
        module.write_text("__version__ = '13.0.1'\n", encoding="utf-8")
    if state == "ambiguous":
        _metadata(sources, "Pillow", "13.0.2")
    if state == "split-conflict":
        _metadata(sources, "Pillow", "12.0.1")
    if state == "bad-version":
        (info / "METADATA").write_text("Name: Pillow\nVersion: broken\n", encoding="utf-8")
    if state not in {"no-record", "missing-module", "ambiguous"}:
        digest = base64.urlsafe_b64encode(hashlib.sha256(module.read_bytes()).digest()).rstrip(b"=")
        name = os.path.relpath(module, info.parent).replace(os.sep, "/")
        row = f'"{name}",sha256={digest.decode()},{module.stat().st_size}\n'
        record = {
            "wrong-record": "PIL/other.py,,\n",
            "empty-record": "",
            "wrong-hash": f"{name},sha256=invalid,\n",
            "wrong-size": f"{name},,9999\n",
            "malformed-record": f"{name},,oops\n",
            "partial-record": f"{name},,\n",
            "duplicate-record": row * 2,
        }.get(state, row)
        (info / "RECORD").write_text(record, encoding="utf-8")
    result = _check(root, "runtime", "--check-imports")
    accepted = state in {"package", "split-record", "no-record", "partial-record"}
    assert result.returncode == (0 if accepted else 1), result.stderr
    if not accepted:
        assert "Pillow" in result.stderr
        if state != "bad-version":
            assert "PIL" in result.stderr
        assert "Traceback" not in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Creating symlinks can require elevated Windows privileges.")
def test_checker_accepts_explicit_symlinked_install(checker_project, monkeypatch):
    root = checker_project
    linked = root / "linked"
    linked.symlink_to(root / "deps", target_is_directory=True)
    monkeypatch.setenv("PYTHONPATH", str(linked))
    info = _metadata(root / "deps", "Pillow", "13.0.1")
    (linked / "source.py").touch()
    (linked / "PIL.py").symlink_to("source.py")
    (info / "RECORD").write_text("PIL.py,,\n", encoding="utf-8")
    result = _check(root, "runtime", "--check-imports", cwd=root.parent)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Creating symlinks can require elevated Windows privileges.")
@pytest.mark.parametrize("layout", ["module", "package", "initializer", "linked-directory"])
@pytest.mark.parametrize("conflict", [False, True])
def test_checker_checks_physical_module_owner(checker_project, layout, conflict):
    root = checker_project
    actual = root / "sources"
    actual.mkdir()
    relative = Path("PIL.py" if layout == "module" else "PIL/__init__.py")
    target = actual / ("__init__.py" if layout == "linked-directory" else relative)
    target.parent.mkdir(exist_ok=True)
    target.write_text("__version__ = '12.0.1'\n" if conflict else "", encoding="utf-8")
    if layout in {"package", "linked-directory"}:
        (root / "PIL").symlink_to(target.parent, target_is_directory=True)
    else:
        (root / relative).parent.mkdir(exist_ok=True)
        (root / relative).symlink_to(target)
    info = _metadata(root, "Pillow", "13.0.1")
    (info / "RECORD").write_text(f"{relative.as_posix()},,\n", encoding="utf-8")
    if conflict:
        _metadata(actual, "Pillow", "12.0.1")
    for flags in ((), ("--check-imports",)):
        result = _check(root, "runtime", *flags)
        assert result.returncode == int(conflict), result.stderr
        if conflict:
            assert "Cannot verify that Pillow" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Creating symlinks can require elevated Windows privileges.")
@pytest.mark.parametrize("layout", ["alias", "alias-only", "separate"])
@pytest.mark.parametrize("mode", ["runtime", "test", "quality"])
def test_checker_counts_physical_distribution_once(checker_project, monkeypatch, layout, mode):
    root = checker_project
    deps = root / "deps"
    installed = _install_synthetic_pillow(deps, "13.0.1")
    (installed / "RECORD").write_text("PIL.py,,\n", encoding="utf-8")
    if layout == "separate":
        visible = _metadata(root, "Pillow", "13.0.1")
        (visible / "RECORD").write_bytes((installed / "RECORD").read_bytes())
    else:
        (root / installed.name).symlink_to(installed, target_is_directory=True)
    if layout != "alias-only":
        (root / "PIL.py").symlink_to(deps / "PIL.py")
    checks = [
        _check(root, mode), _check(root, mode, "--check-imports"),
        _resolve_posix(root, mode, monkeypatch),
    ]
    for result in checks:
        assert result.returncode == int(layout == "separate"), result.stderr
        if layout == "separate":
            assert "Cannot verify that Pillow" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Creating symlinks can require elevated Windows privileges.")
@pytest.mark.parametrize("mode", ["runtime", "test", "quality"])
@pytest.mark.parametrize("claim", ["same-name", "other-name", "intermediate", "unrelated", "alias"])
def test_checker_tracks_compound_package_links(checker_project, monkeypatch, mode, claim):
    root = checker_project
    middle = root / "package source"
    package = middle / "PIL"
    package.mkdir(parents=True)
    payload = root / "implementation" / "PIL" / "__init__.py"
    payload.parent.mkdir(parents=True)
    conflict = claim in {"same-name", "other-name", "intermediate"}
    version = "12.0.1" if conflict else "13.0.1"
    payload.write_text(f"__version__ = {version!r}\n", encoding="utf-8")
    (package / "__init__.py").symlink_to(payload)
    if claim == "intermediate":
        hop = root / "intermediate"
        hop.mkdir()
        (hop / "PIL").symlink_to(package, target_is_directory=True)
        (root / "PIL").symlink_to(hop / "PIL", target_is_directory=True)
        middle = hop
    else:
        (root / "PIL").symlink_to(package, target_is_directory=True)
    selected = _metadata(root, "Pillow", "13.0.1")
    (selected / "RECORD").write_text("PIL/__init__.py,,\n", encoding="utf-8")
    if claim == "alias":
        (middle / selected.name).symlink_to(selected, target_is_directory=True)
    else:
        other = _metadata(middle, "Pillow" if claim == "same-name" else "Other", "12.0.1")
        (middle / "Other").mkdir()
        (middle / "Other/__init__.py").touch()
        name = "Other" if claim == "unrelated" else "PIL"
        (other / "RECORD").write_text(f"{name}/__init__.py,,\n", encoding="utf-8")
    observed = _run_project_python(
        root, "-c", "import PIL, importlib.metadata as m; print(PIL.__version__, m.version('Pillow'))",
    )
    assert observed.stdout.strip() == f"{version} 13.0.1", observed.stderr
    checks = [
        _check(root, mode), _check(root, mode, "--check-imports"),
        _resolve_posix(root, mode, monkeypatch),
    ]
    assert [check.returncode for check in checks] == [int(conflict)] * 3, checks
    if conflict:
        assert all("Cannot verify that Pillow" in check.stderr for check in checks)


@pytest.mark.parametrize("kind", ["absent", "directory", "dangling", "link", "regular"])
def test_checker_distinguishes_absent_and_invalid_record(checker_project, kind):
    root = checker_project
    info = _install_synthetic_pillow(root, "13.0.1")
    record = info / "RECORD"
    if kind == "directory":
        record.mkdir()
    elif kind in {"dangling", "link"}:
        if os.name == "nt":
            pytest.skip("Creating symlinks can require elevated Windows privileges.")
        record.symlink_to("manifest")
        if kind == "link":
            (info / "manifest").write_text("PIL.py,,\n", encoding="utf-8")
    elif kind == "regular":
        record.write_text("PIL.py,,\n", encoding="utf-8")
    result = _check(root, "runtime", "--check-imports")
    invalid = kind in {"directory", "dangling"}
    assert result.returncode == int(invalid), result.stderr
    if invalid:
        assert "Cannot verify that Pillow" in result.stderr
        assert "Traceback" not in result.stderr


@pytest.mark.parametrize("mode", ["runtime", "test", "quality"])
@pytest.mark.parametrize("redirect", [False, True])
def test_posix_checks_loaded_module_location(checker_project, monkeypatch, mode, redirect):
    root = checker_project
    _install_synthetic_pillow(root, "13.0.1")
    if redirect:
        (root / "deps/other.py").touch()
        (root / "PIL.py").write_text("__file__ = 'deps/other.py'\n", encoding="utf-8")
    direct = _check(root, mode, "--check-imports")
    assert direct.returncode == int(redirect), direct.stderr
    resolved = _resolve_posix(root, mode, monkeypatch)
    assert resolved.returncode == direct.returncode, resolved.stderr
    if redirect:
        assert not resolved.stdout and f"Cannot import PIL for {mode}" in resolved.stderr
    else:
        assert Path(resolved.stdout.strip()).samefile(root / "probe")


@pytest.mark.parametrize("mode,count", [("runtime", 7), ("test", 9), ("quality", 12)])
def test_posix_probes_each_module_once(checker_project, monkeypatch, mode, count):
    root = checker_project
    _install_synthetic_pillow(root / "deps", "13.0.1")
    expected = check_python_requirements.MODE_IMPORTS[mode]
    for module in expected:
        (root / "deps" / f"{module}.py").write_text(
            "with open('imports', 'a', encoding='utf-8') as log: print(__name__, file=log)\n",
            encoding="utf-8",
        )
    result = _resolve_posix(root, mode, monkeypatch)
    assert result.returncode == 0, result.stderr
    observed = (root / "imports").read_text(encoding="utf-8").splitlines()
    assert len(observed) == count
    assert set(observed) == set(expected)


@pytest.mark.parametrize("mode,distribution,module", [
    ("runtime", "markdown-it-py", "markdown_it"), ("runtime", "yt-dlp", "yt_dlp"),
    ("test", "beautifulsoup4", "bs4"), ("quality", "pip-audit", "pip_audit"),
    ("quality", "pytest-cov", "pytest_cov"),
])
def test_checker_verifies_distribution_aliases(checker_project, mode, distribution, module):
    root = checker_project
    (root / "requirements.txt").write_text(f"{distribution}>=1\n", encoding="utf-8")
    _metadata(root / "deps", distribution, "1.0")
    (root / "deps/PIL.py").touch()
    normal = _check(root, mode, "--check-imports")
    assert normal.returncode == 0, normal.stderr
    (root / f"{module}.py").touch()
    shadowed = _check(root, mode, "--check-imports")
    assert shadowed.returncode == 1
    assert distribution in shadowed.stderr and module in shadowed.stderr


def test_checker_confirms_imported_file_matches_discovered_module(checker_project):
    root = checker_project
    _install_synthetic_pillow(root, "13.0.1")
    (root / "PIL.py").write_text("__file__ = 'deps/elsewhere.py'\n", encoding="utf-8")
    (root / "deps/elsewhere.py").touch()
    assert _check(root).returncode == 0
    result = _check(root, "runtime", "--check-imports")
    assert result.returncode == 1 and "Cannot import PIL" in result.stderr


@pytest.mark.parametrize("layout", ["single", "unrecorded", "repeated", "alias", "distinct"])
def test_checker_requires_recorded_namespace_entry_point(checker_project, layout, monkeypatch):
    root = checker_project
    monkeypatch.delenv("PYTHONPATH")
    for stub in (root / "deps").glob("*.py"):
        if stub.name != "ruff.py":
            (root / stub.name).write_bytes(stub.read_bytes())
    (root / "PIL.py").touch()
    (root / "requirements.txt").write_text("ruff>=0.17\n", encoding="utf-8")
    namespace = root / "ruff"
    namespace.mkdir()
    (namespace / "__main__.py").touch()
    info = _metadata(root, "ruff", "0.17.8")
    (info / "RECORD").write_text(
        "ruff/other.py,,\n" if layout == "unrecorded" else "ruff/__main__.py,,\n", encoding="utf-8",
    )
    if layout == "repeated":
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), "."]))
    elif layout == "alias":
        if os.name == "nt":
            pytest.skip("Creating symlinks can require elevated Windows privileges.")
        alias = root.parent / "alias"
        alias.symlink_to(root, target_is_directory=True)
        monkeypatch.setenv("PYTHONPATH", str(alias))
    elif layout == "distinct":
        (root / "other/ruff").mkdir(parents=True)
        monkeypatch.setenv("PYTHONPATH", "other")
    result = _check(root, "quality", "--check-imports")
    assert result.returncode == int(layout in {"unrecorded", "distinct"}), result.stderr


@pytest.mark.parametrize("shadow", ["argparse", "pathlib", "csv", "subprocess"])
@pytest.mark.parametrize("version,expected", [("13.0.1", 0), ("12.0.1", 1)])
def test_external_checker_avoids_caller_stdlib_shadows(checker_project, shadow, version, expected):
    root = checker_project
    caller = root.parent
    (caller / "deps").mkdir()
    (caller / "deps" / f"{shadow}.py").write_text(
        "open('caller-imported', 'w').close()\nraise RuntimeError('caller module')\n", encoding="utf-8",
    )
    _install_synthetic_pillow(root / "deps", version)
    result = _check(root, "runtime", "--check-imports", cwd=caller)
    assert not (caller / "caller-imported").exists(), result.stderr
    assert result.returncode == expected, result.stderr
    if expected:
        assert "Pillow 12.0.1 does not satisfy" in result.stderr


@pytest.mark.parametrize("outside", [False, True])
@pytest.mark.parametrize("version,status", [("13.0.1", 0), ("12.0.1", 1)])
def test_checker_keeps_default_stdlib_with_relative_pythonpath(
    checker_project, monkeypatch, outside, version, status,
):
    root = checker_project
    caller = root.parent if outside else root
    _install_synthetic_pillow(root / "deps", version)
    if outside:
        (caller / "deps").mkdir()
        (caller / "deps/argparse.py").write_text(
            "raise RuntimeError('caller shadow')\n", encoding="utf-8",
        )
    try:
        relative = os.path.relpath(sys._stdlib_dir, caller)
    except ValueError:
        pytest.skip("The standard library and the temporary directory are on different drives.")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(("deps", relative)))
    result = _check(root, "runtime", "--check-imports", cwd=caller)
    assert result.returncode == status, result.stderr
    assert "Traceback" not in result.stderr
    if status:
        assert "Pillow 12.0.1 does not satisfy" in result.stderr


@pytest.mark.parametrize("flag", ["-P", "-S"])
def test_checker_import_probes_preserve_path_flags(checker_project, flag):
    root = checker_project
    _install_synthetic_pillow(root / "deps", "13.0.1")
    if flag == "-P":
        (root / "PIL.py").write_text("raise ImportError('unexpected root')\n", encoding="utf-8")
    else:
        (root / "deps/PIL.py").write_text(
            "import sys\nif not sys.flags.no_site: raise ImportError('site enabled')\n", encoding="utf-8",
        )
    result = _check(root, "runtime", "--check-imports", options=(flag,))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("project,caller,expected", [
    ("12.0.1", "13.0.1", 1), ("13.0.1", "12.0.1", 0),
])
def test_checker_resolves_relative_pythonpath_at_launch(checker_project, project, caller, expected):
    root = checker_project
    outside = root.parent / "deps"
    outside.mkdir()
    (outside / "packaging.py").write_bytes((root / "deps/packaging.py").read_bytes())
    _install_synthetic_pillow(outside, caller)
    _install_synthetic_pillow(root / "deps", project)
    result = _check(root, "runtime", "--check-imports", cwd=root.parent)
    assert result.returncode == expected, result.stderr
    if expected:
        assert "Pillow 12.0.1 does not satisfy" in result.stderr


@pytest.mark.parametrize("mode", ["runtime", "test", "quality"])
@pytest.mark.parametrize("first,second", [(".", "scripts"), (".", "deps"), ("deps", "scripts")])
@pytest.mark.parametrize(
    "visible,hidden,expected", [("12.0.1", "13.0.1", 1), ("13.0.1", "12.0.1", 0)],
)
@pytest.mark.parametrize("flags", [(), ("--check-imports",)], ids=["metadata", "imports"])
def test_checker_follows_project_search_order(
    checker_project, mode, first, second, visible, hidden, expected, flags,
):
    root = checker_project
    _install_synthetic_pillow(root / first, visible)
    _install_synthetic_pillow(root / second, hidden)
    (root / "main.py").write_text(
        "import PIL\nfrom importlib.metadata import version\nprint(PIL.__version__, version('Pillow'))\n",
        encoding="utf-8",
    )
    entry = ["main.py"] if mode == "runtime" else ["-m", "main"]
    launched = _run_project_python(root, *entry)
    assert launched.returncode == 0, launched.stderr
    assert launched.stdout.strip() == f"{visible} {visible}"
    result = _run_project_python(
        root, "scripts/check_python_requirements.py", mode, "requirements.txt", *flags,
    )
    assert result.returncode == expected, result.stderr
    if expected:
        assert f"Pillow {visible} does not satisfy" in result.stderr


def test_checker_respects_safe_path_and_explicit_pythonpath(checker_project, monkeypatch):
    root = checker_project
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    _install_synthetic_pillow(root, "12.0.1")
    _install_synthetic_pillow(root / "deps", "13.0.1")
    result = _run_project_python(
        root, "scripts/check_python_requirements.py", "runtime", "requirements.txt", "--check-imports",
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("mode", ["runtime", "test", "quality"])
@pytest.mark.parametrize("state", ["missing", "broken", "healthy"])
def test_checker_requires_project_distribution_and_working_import(checker_project, mode, state):
    root = checker_project
    _install_synthetic_pillow(root / "scripts", "13.0.1")
    if state != "missing":
        _install_synthetic_pillow(root, "13.0.1")
    if state != "healthy":
        # Block fallback to any host installation even if the metadata gate regresses.
        (root / "PIL.py").write_text("raise ImportError('synthetic failure')\n", encoding="utf-8")
    result = _run_project_python(
        root, "scripts/check_python_requirements.py", mode, "requirements.txt", "--check-imports",
    )
    assert result.returncode == (0 if state == "healthy" else 1), result.stderr
    if state == "missing":
        assert "Pillow is not installed" in result.stderr
    elif state == "broken":
        assert f"Cannot import PIL for {mode}" in result.stderr


@pytest.mark.parametrize("module", [check_docs, check_coverage, quality_shards, audit_dependencies])
@pytest.mark.parametrize("version", [(3, 13), (3, 15), (4, 0)])
def test_standalone_quality_commands_reject_other_versions_before_dispatch(
    module, version, monkeypatch,
):
    # Even a missing check can only display help, never start an audit or a shard.
    monkeypatch.setattr(sys, "argv", [module.__name__, "--help"])
    monkeypatch.setattr(sys, "version_info", version)
    with pytest.raises(SystemExit, match=r"Python 3\.14"):
        module.main()


@pytest.mark.parametrize("mode", ["runtime", "test", "quality"])
@pytest.mark.parametrize("version", [(3, 13), (3, 14), (3, 15), (4, 0)])
def test_direct_requirements_check_uses_the_requested_mode(tmp_path, monkeypatch, mode, version):
    path = tmp_path / "requirements.txt"
    path.write_text("# Synthetic empty environment\n", encoding="utf-8")
    monkeypatch.setattr(sys, "version_info", version)
    if version == (3, 14) or (mode == "runtime" and version > (3, 14)):
        assert check_python_requirements.main([mode, str(path)]) == 0
    else:
        with pytest.raises(SystemExit, match=r"Python 3\.14"):
            check_python_requirements.main([mode, str(path)])


@pytest.mark.parametrize("mode,broken", [
    ("runtime", "PIL"), ("test", "bs4"), ("quality", "pytest_cov"), ("quality", "pip_audit"),
])
def test_resolver_imports_must_work_even_with_compatible_metadata(
    checker_project, tmp_path, monkeypatch, mode, broken,
):
    """An installed distribution may still have an unloadable native extension."""
    project = checker_project
    requirements = project / "requirements.txt"
    requirements.write_text("Pillow>=13,<14\npip-audit==2.10.1\n", encoding="utf-8")
    _metadata(project, "Pillow", "13.0.1")
    _metadata(project, "pip-audit", "2.10.1")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(["deps", str(tmp_path)]))
    (tmp_path / f"{broken}.py").write_text("# Only available to the caller\n", encoding="utf-8")
    modules = ["flask", "playwright", "yt_dlp", "pyarrow", "PIL", "markdown_it", "tiktoken"]
    if mode in {"test", "quality"}:
        modules.extend(["pytest", "bs4"])
    if mode == "quality":
        modules.extend(["ruff", "pytest_cov", "pip_audit"])
    for module in modules:
        (project / f"{module}.py").write_text("# Synthetic module\n", encoding="utf-8")
    selected = project / f"{broken}.py"
    selected.write_text("raise OSError('synthetic native extension failure')\n", encoding="utf-8")
    result = _check(project, mode, "--check-imports", cwd=tmp_path)
    assert result.returncode == 1
    assert f"Cannot import {broken}" in result.stderr
    selected.write_text("# Repaired module\n", encoding="utf-8")
    result = _check(project, mode, "--check-imports", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    requirements.write_text("Pillow>=14\n", encoding="utf-8")
    result = _check(project, mode, "--check-imports", cwd=tmp_path)
    assert result.returncode == 1
    assert "does not satisfy" in result.stderr


@pytest.mark.parametrize("failure", [
    PermissionError("synthetic launch failure"),
    subprocess.TimeoutExpired("synthetic probe", 30),
])
def test_import_probe_failure_rejects_the_candidate(tmp_path, monkeypatch, capsys, failure):
    attempts = []

    def unavailable(*args, **kwargs):
        assert kwargs["timeout"] == 30
        attempts.append(args)
        raise failure

    requirements = tmp_path / "requirements.txt"
    requirements.write_text("# Synthetic metadata\n", encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", unavailable)
    assert check_python_requirements.main(["runtime", str(requirements), "--check-imports"]) == 1
    assert len(attempts) == 1
    assert type(failure).__name__ in capsys.readouterr().err


@pytest.mark.parametrize("mode,version", [("runtime", (3, 13)), ("quality", (3, 15))])
def test_requirements_checker_reports_version_even_without_packaging(mode, version, tmp_path):
    script = ROOT / "scripts/check_python_requirements.py"
    code = (
        "import runpy, sys\n"
        "sys.argv.pop(0)\n"
        f"sys.version_info = {version!r}\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", code, str(script), mode, "unused.txt"],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert "Python 3.14" in result.stderr
    assert "ModuleNotFoundError" not in result.stderr


@pytest.mark.parametrize("module", ["tests.test_main", "test_main"])
@pytest.mark.parametrize("version", [(3, 13), (3, 14), (3, 15), (4, 0)])
def test_direct_unittest_collection_requires_python_314(tmp_path, module, version):
    # Even a lower-priority installed package wins against a namespace package.
    foreign = tmp_path / "tests"
    foreign.mkdir()
    (foreign / "__init__.py").write_text("raise AssertionError('foreign tests package')\n")
    code = (
        "import sys, unittest\n"
        "sys.path[:0] = sys.argv[1:]\n"
        f"sys.version_info = {version!r}\n"
        "loader = unittest.defaultTestLoader\n"
        f"suite = loader.loadTestsFromName('{module}.MainEntrypointTests')\n"
        "assert not loader.errors and suite.countTestCases() > 0, loader.errors\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", code, str(ROOT / "tests"), str(ROOT), str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert "foreign tests package" not in result.stderr
    if version == (3, 14):
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "requires Python 3.14" in result.stderr


@pytest.mark.parametrize("relative", [
    "scripts/official_export_archive.py", "scripts/archive_wechat_rollbacks.py",
    "scripts/compact_wechat_sqlite.py", "scripts/publish_wechat_compaction.py",
    "scripts/preserve_wechat_workstations.py", "scripts/verify_wechat_onedrive.py",
    "scripts/build_web_fonts.py", "scripts/tmp_probe_chrome_tab.py",
    "scripts/compact_wechat_group_storage.py", "scripts/import_wechat_archive.py",
    "scripts/index_wechat_resources.py", "scripts/benchmark_wechat_browser.py",
    "app/core/iphone/wda_setup.py", "app/core/tunnel_check_runner.py",
])
def test_standalone_maintenance_rejects_old_python_before_any_work(relative):
    # Copy only the leading version check into an inert stub. Never import the
    # command, parse its arguments, or execute any of its operational code.
    source = ROOT / relative
    tree = ast.parse(source.read_text(encoding="utf-8"))
    if source.name == "tunnel_check_runner.py":
        main = tree.body[-1]
        assert isinstance(main, ast.If) and "__main__" in ast.unparse(main.test)
    else:
        main = next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == "main")
    guard = main.body[0]
    _exercise_runtime_guard(source, guard)


def _exercise_runtime_guard(source, guard):
    assert isinstance(guard, ast.If)
    stub = compile(ast.Module(body=[guard], type_ignores=[]), str(source), "exec")
    for version in ((3, 13), (3, 14), (3, 15), (4, 0)):
        scope = {
            "__builtins__": {}, "__name__": "__main__", "SystemExit": SystemExit,
            "sys": SimpleNamespace(version_info=version),
        }
        if version < (3, 14):
            with pytest.raises(SystemExit, match=r"Python 3\.14 or newer"):
                exec(stub, scope)
        else:
            exec(stub, scope)


@pytest.mark.parametrize("name", [
    "benchmark_compute", "benchmark_media_sqlite", "migrate_llm_sqlite", "migrate_media_sqlite",
])
def test_benchmark_and_migration_version_errors_precede_missing_dependencies(tmp_path, name):
    source = ROOT / "scripts" / f"{name}.py"
    code = (
        "import runpy, sys\n"
        "sys.argv.pop(0)\n"
        "sys.modules.update(dict.fromkeys(('app', 'PIL', 'pyarrow')))\n"
        "sys.version_info = (3, 13)\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", code, str(source), "--help"],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 1
    assert result.stderr.strip() == "agenticContext requires Python 3.14 or newer."


def test_readback_guard_precedes_external_imports():
    # Stop at the first external import without loading any project dependencies.
    source = ROOT / "scripts/verify_wechat_ipad_readback.py"
    tree = ast.parse(source.read_bytes())
    for item in tree.body:
        if isinstance(item, (ast.Import, ast.ImportFrom)):
            module = item.module if isinstance(item, ast.ImportFrom) else item.names[0].name
            if module.split(".")[0] not in sys.stdlib_module_names:
                break
        if isinstance(item, ast.If) and "sys.version_info" in ast.unparse(item.test):
            _exercise_runtime_guard(source, item)
            return
    pytest.fail("External dependency imported before the runtime check")


@pytest.mark.parametrize("name,previous", [
    ("archive_wechat_rollbacks", "v1.1.0-codex.0"),
    ("compact_wechat_sqlite", "v1.2.4-codex.0"),
    ("preserve_wechat_workstations", "v1.0.1-codex.0"),
    ("publish_wechat_compaction", None),
    ("verify_wechat_onedrive", None),
    ("official_export_archive", None),
    ("migrate_llm_sqlite", None),
    ("migrate_media_sqlite", None),
    ("verify_wechat_ipad_readback", None),
])
def test_maintenance_output_version_and_prior_receipts(name, previous):
    # Parse only source literals. Never load a maintenance module or a receipt.
    text = (ROOT / "scripts" / f"{name}.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    constants = {
        target.id: node.value
        for node in tree.body if isinstance(node, ast.Assign)
        for target in node.targets if isinstance(target, ast.Name)
    }
    version = ast.literal_eval(constants["VERSION"])
    assert version == re.search(r"Code version: (\S+)", text)[1]
    if previous:
        supported = constants.get("SUPPORTED_RECEIPT_VERSIONS") or constants["_SUPPORTED_VERSIONS"]
        assert isinstance(supported, ast.Set)
        accepted = {
            ast.literal_eval(constants[item.id] if isinstance(item, ast.Name) else item)
            for item in supported.elts
        }
        current = ast.literal_eval(constants.get("RECEIPT_VERSION", constants["VERSION"]))
        assert {current, previous, "v1.0.0-codex.0"} <= accepted


@pytest.mark.parametrize("name", ["archive_wechat_rollbacks", "verify_wechat_onedrive"])
def test_maintenance_version_flag_matches_code_marker(name, capsys):
    # Feed only the version option's literal metadata to a synthetic CLI.
    text = (ROOT / "scripts" / f"{name}.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    option = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and node.args
        and isinstance(node.args[0], ast.Constant) and node.args[0].value == "--version"
    )
    values = {kw.arg: kw.value for kw in option.keywords}
    version = next(
        node.value for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == values["version"].id for target in node.targets)
    )
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action=ast.literal_eval(values["action"]), version=ast.literal_eval(version))
    with pytest.raises(SystemExit) as result:
        parser.parse_args(["--version"])
    assert result.value.code == 0
    assert capsys.readouterr().out.strip() == re.search(r"Code version: (\S+)", text)[1]
