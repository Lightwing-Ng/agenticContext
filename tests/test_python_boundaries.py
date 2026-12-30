"""Exercise direct interpreter boundaries with synthetic versions and no live inputs.

Code version: v1.0.4-codex.0
"""

import argparse
import ast
from pathlib import Path
import re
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


def _install_synthetic_pillow(directory, version):
    (directory / "PIL.py").write_text(f"__version__ = {version!r}\n", encoding="utf-8")
    info = directory / f"Pillow-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: Pillow\nVersion: {version}\n", encoding="utf-8",
    )


def _run_project_python(root, *args):
    return subprocess.run(
        [sys.executable, "-B", "-S", *args], cwd=root, capture_output=True, text=True,
        timeout=60, check=False,
    )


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
def test_resolver_imports_must_work_even_with_compatible_metadata(tmp_path, monkeypatch, capsys, mode, broken):
    """An installed distribution may still have an unloadable native extension."""
    project = tmp_path / "project"
    project.mkdir()
    requirements = project / "requirements.txt"
    requirements.write_text("Pillow>=13,<14\npip-audit==2.10.1\n", encoding="utf-8")
    versions = {"Pillow": "13.0.1", "pip-audit": "2.10.1"}
    monkeypatch.setattr(check_python_requirements.metadata, "version", versions.__getitem__)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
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
    args = [mode, str(requirements), "--check-imports"]
    assert check_python_requirements.main(args) == 1
    assert broken in capsys.readouterr().err
    selected.write_text("# Repaired module\n", encoding="utf-8")
    assert check_python_requirements.main(args) == 0
    requirements.write_text("Pillow>=14\n", encoding="utf-8")
    assert check_python_requirements.main(args) == 1
    assert "does not satisfy" in capsys.readouterr().err


@pytest.mark.parametrize("failure", [
    PermissionError("synthetic launch failure"),
    subprocess.TimeoutExpired("synthetic probe", 30),
])
def test_import_probe_failure_rejects_the_candidate(tmp_path, monkeypatch, capsys, failure):
    attempts = []

    def unavailable(*args, **kwargs):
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
