"""Exercise direct interpreter boundaries with synthetic versions and no live inputs.

Code version: v1.0.0-codex.0
"""

import ast
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import (
    audit_dependencies,
    check_coverage,
    check_docs,
    check_python_requirements,
    quality_shards,
)


ROOT = Path(__file__).resolve().parents[1]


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


@pytest.mark.parametrize("version", [(3, 13), (3, 14), (3, 15), (4, 0)])
def test_direct_unittest_collection_requires_python_314(version):
    # Isolate the import from pytest's already populated module cache.
    code = (
        "import sys, unittest\n"
        "sys.path.insert(0, sys.argv[1])\n"
        f"sys.version_info = {version!r}\n"
        "loader = unittest.defaultTestLoader\n"
        "suite = loader.loadTestsFromName('tests.test_main.MainEntrypointTests')\n"
        "assert not loader.errors and suite.countTestCases() > 0, loader.errors\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", code, str(ROOT)],
        capture_output=True, text=True, timeout=10,
    )
    if version == (3, 14):
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "requires Python 3.14" in result.stderr


@pytest.mark.parametrize("name", [
    "official_export_archive", "archive_wechat_rollbacks", "compact_wechat_sqlite",
    "publish_wechat_compaction", "preserve_wechat_workstations", "verify_wechat_onedrive",
    "build_web_fonts", "tmp_probe_chrome_tab",
])
def test_standalone_maintenance_rejects_old_python_before_any_work(name):
    # Copy only the leading version check into an inert stub. Never import the
    # command, parse its arguments, or execute any of its operational code.
    source = ROOT / "scripts" / f"{name}.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    main = next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == "main")
    guard = main.body[0]
    assert isinstance(guard, ast.If)
    stub = compile(ast.Module(body=[guard], type_ignores=[]), str(source), "exec")
    for version in ((3, 13), (3, 14), (3, 15), (4, 0)):
        scope = {"__builtins__": {}, "SystemExit": SystemExit, "sys": SimpleNamespace(version_info=version)}
        if version < (3, 14):
            with pytest.raises(SystemExit, match=r"Python 3\.14 or newer"):
                exec(stub, scope)
        else:
            exec(stub, scope)
