"""Native Windows launcher and fail-closed gate tests. Code version: v1.4.5-codex.0."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Exercises the native Windows py launcher and PowerShell."
)
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _powershell() -> str:
    """Resolve PowerShell 7 first, then the Windows 5.1 host."""
    for name in ("pwsh", "powershell"):
        executable = shutil.which(name)
        if executable:
            return executable
    pytest.skip("Neither pwsh nor powershell is available on PATH.")


def _windows_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for name in (
        "AGENTIC_CONTEXT_PYTHON", "CACHELIKES_PYTHON",
        "AGENTIC_CONTEXT_RESOLVED_PYTHON", "AGENTIC_CONTEXT_RESOLVED_PYTHON_ARGS",
        "AGENTIC_CONTEXT_TEST_MARK_EXPRESSION", "CACHELIKES_TEST_MARK_EXPRESSION",
    ):
        environment.pop(name, None)
    return environment


@pytest.mark.parametrize("passes", [True, False])
def test_windows_test_entrypoint_executes_pytest_and_preserves_exit_code(tmp_path, passes):
    """A launcher returning zero without running the requested module must not pass."""
    probe = tmp_path / "test_probe.py"
    probe.write_text(f"def test_probe():\n    assert {passes}\n", encoding="utf-8")
    result = subprocess.run(
        [
            _powershell(),
            "-NoProfile",
            "-File",
            str(PROJECT_ROOT / "scripts/test.ps1"),
            str(probe),
        ],
        env=_windows_environment(),
        capture_output=True,
        text=True,
        timeout=60,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == (0 if passes else 1), result.stdout + result.stderr
    assert ("1 passed" if passes else "1 failed") in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("stale_report", [False, True])
def test_windows_gate_rejects_success_without_fresh_coverage(tmp_path, stale_report):
    """Reject both absent coverage and a report left over from a previous run."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("check.ps1", "resolve_python.ps1"):
        shutil.copyfile(PROJECT_ROOT / "scripts" / name, scripts / name)
    static = tmp_path / "app/web/static"
    static.mkdir(parents=True)
    (static / "probe.js").write_text("void 0;\n", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    for module in (PROJECT_ROOT / "tests").glob("test_*.mjs"):
        (tests / module.name).write_text(
            "import test from 'node:test';\ntest('probe', () => {});\n",
            encoding="utf-8",
        )
    fake_python = tmp_path / "fake-python.cmd"
    fake_python.write_text('@echo off\nif "%~1"=="-c" echo 3.14\nexit /b 0\n', encoding="utf-8")
    if stale_report:
        report = tmp_path / "test-results/coverage.json"
        report.parent.mkdir()
        report.write_text("{}", encoding="utf-8")
        os.utime(report, (1, 1))
    environment = _windows_environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(fake_python)
    result = subprocess.run(
        [_powershell(), "-NoProfile", "-File", str(scripts / "check.ps1")],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "Pytest did not produce a fresh coverage report." in result.stdout + result.stderr
    assert "Quality gate passed." not in result.stdout


@pytest.mark.parametrize("mode", ["empty", "passes", "fails"])
def test_windows_gate_discovers_javascript_tests_and_rejects_empty_suites(tmp_path, mode):
    """Discover future Node test files and propagate their native execution failures."""
    if shutil.which("node") is None:
        pytest.skip("Node.js is required to exercise JavaScript test discovery.")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("check.ps1", "resolve_python.ps1"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    static = tmp_path / "app/web/static"
    static.mkdir(parents=True)
    (static / "probe.js").write_text("void 0;\n", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "ignored.mjs").write_text("throw new Error('Must not run.');\n", encoding="utf-8")
    if mode != "empty":
        for name in ("test_new_behavior.mjs", "test_another_behavior.mjs"):
            (tests / name).write_text(
                "import test from 'node:test';\n"
                f"test('{name}', () => {{ "
                + ("throw new Error('Deliberate failure.');" if mode == "fails" else "")
                + " });\n",
                encoding="utf-8",
            )
    interpreter = tmp_path / "fake-python.cmd"
    interpreter.write_text('@echo off\nif "%~1"=="-c" echo 3.14\nexit /b 0\n', encoding="utf-8")
    environment = _windows_environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(interpreter)
    result = subprocess.run(
        [_powershell(), "-NoProfile", "-File", str(scripts / "check.ps1")],
        env=environment, capture_output=True, text=True, timeout=60,
        encoding="utf-8", errors="replace",
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "Quality gate passed." not in output
    if mode == "empty":
        assert "No JavaScript unit test files were found." in output
    else:
        assert "test_new_behavior.mjs" in output
        assert "test_another_behavior.mjs" in output
        assert ("[6/6] Python tests with branch coverage" in output) == (mode == "passes")


@pytest.mark.parametrize("marker,expected", [(None, "offline"), ("live", "live")])
def test_windows_test_selection_and_stale_launcher_arguments(tmp_path, marker, expected):
    """Direct interpreters must discard launcher arguments and honor safe marker selection."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("test.ps1", "resolve_python.ps1", "check_python_requirements.py"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    shutil.copy2(PROJECT_ROOT / "requirements.txt", tmp_path / "requirements.txt")
    shutil.copy2(PROJECT_ROOT / "pytest.ini", tmp_path / "pytest.ini")
    (tmp_path / "test_probe.py").write_text(
        "import pytest\nfrom pathlib import Path\n"
        "def test_offline():\n    Path('selected').write_text('offline')\n"
        "@pytest.mark.live\ndef test_live():\n    Path('selected').write_text('live')\n",
        encoding="utf-8",
    )
    environment = _windows_environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = sys.executable
    environment["AGENTIC_CONTEXT_RESOLVED_PYTHON_ARGS"] = "-invalid-stale-argument"
    if marker:
        environment["AGENTIC_CONTEXT_TEST_MARK_EXPRESSION"] = marker
    result = subprocess.run(
        [
            _powershell(),
            "-NoProfile",
            "-File",
            str(scripts / "test.ps1"),
            "test_probe.py",
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 deselected" in result.stdout
    assert (tmp_path / "selected").read_text() == expected


@pytest.mark.parametrize("stage", ["upgrade", "requirements", "playwright"])
def test_windows_setup_stops_at_the_first_failed_install(tmp_path, stage):
    """Never report a ready environment after any native dependency command fails."""
    interpreter = tmp_path / "install-probe.cmd"
    condition = {
        "upgrade": 'if "%~4"=="--upgrade" exit /b 23',
        "requirements": 'if "%~4"=="-r" exit /b 23',
        "playwright": 'if "%~2"=="playwright" exit /b 23',
    }[stage]
    interpreter.write_text(
        '@echo off\nif "%~1"=="-c" (\n echo 3.14\n exit /b 0\n)\n'
        + condition + "\nexit /b 0\n", encoding="utf-8",
    )
    environment = _windows_environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(interpreter)
    environment["AGENTIC_CONTEXT_SKIP_PLAYWRIGHT_INSTALL"] = "0"
    result = subprocess.run(
        [
            _powershell(),
            "-NoProfile",
            "-File",
            str(PROJECT_ROOT / "scripts/setup_python.ps1"),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 23, result.stdout + result.stderr
    assert "Environment is ready." not in result.stdout


@pytest.mark.parametrize("selector", ["AGENTIC_CONTEXT_PYTHON", "CACHELIKES_PYTHON", "command"])
def test_windows_launches_the_checked_relative_interpreter(tmp_path, selector):
    """The checkout's same-named command must never replace the caller's interpreter."""
    project = tmp_path / "checkout"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    for name in ("run_app.ps1", "resolve_python.ps1"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    relative = Path("venv bin/probe.cmd")
    launcher = tmp_path / relative
    shadow = project / relative
    launcher.parent.mkdir()
    shadow.parent.mkdir()
    launcher.write_text(
        '@echo off\nif "%~1"=="-c" echo 3.14\n'
        'if "%~nx1"=="main.py" exit /b 23\nexit /b 0\n',
        encoding="ascii",
    )
    shadow.write_text("@echo off\nexit /b 99\n", encoding="ascii")
    environment = _windows_environment()
    environment["PATH"] = str(relative.parent)
    environment["PATHEXT"] = ".CMD"
    if selector == "command":
        environment["AGENTIC_CONTEXT_PYTHON"] = relative.name
    else:
        environment[selector] = f".\\{relative}"
    result = subprocess.run(
        [_powershell(), "-NoProfile", "-File", str(scripts / "run_app.ps1")],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
        encoding="utf-8", errors="replace",
    )
    assert result.returncode == 23, result.stdout + result.stderr


@pytest.mark.parametrize("wrapper,argument,checks,command", [
    ("setup_python", "-3", [], "-m pip"),
    ("run_app", "-3", ["runtime"], "main.py"),
    ("test", "-3.14", ["test"], "-m pytest"),
    ("check", "-3.14", ["quality", "quality"], "-m pip"),
])
@pytest.mark.parametrize("fallback", [False, True])
def test_windows_automatic_launcher_arguments_and_fallback(
    tmp_path, wrapper, argument, checks, command, fallback,
):
    """Trace version, dependency, and final calls using only synthetic PATH commands."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("resolve_python.ps1", f"{wrapper}.ps1"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    # The quality wrapper repeats the resolver's dependency check before pip check.
    # Stop at the first non-probe call, before any installation or application work.
    for name in ("py", "python"):
        prefix = 'set "caller=py %~1"\nshift /1\n' if name == "py" else 'set "caller=python"\n'
        version = "3.13" if name == "py" and fallback else "3.14"
        (tmp_path / f"{name}.cmd").write_text(
            "@echo off\nsetlocal\n" + prefix
            + 'if "%~1"=="-c" goto version\n'
            'if "%~1"=="-m" goto module\n'
            'if "%~nx1"=="main.py" goto app\n'
            'if "%~4"=="--check-imports" goto imports\n'
            '>>"%~dp0calls.txt" echo %caller% dependencies %~2\n'
            'exit /b 0\n'
            ':imports\n>>"%~dp0calls.txt" echo %caller% dependencies %~2 --check-imports\nexit /b 0\n'
            ':version\n>>"%~dp0calls.txt" echo %caller% -c\n'
            f'echo {version}\nexit /b 0\n'
            ':module\n>>"%~dp0calls.txt" echo %caller% -m %~2\nexit /b 23\n'
            ':app\n>>"%~dp0calls.txt" echo %caller% main.py\nexit /b 23\n',
            encoding="ascii",
        )
    environment = _windows_environment()
    environment["PATH"] = str(tmp_path)
    environment["PATHEXT"] = ".CMD"
    environment.pop("AGENTIC_CONTEXT_TEST_SHARD", None)
    environment.pop("AGENTIC_CONTEXT_TEST_SHARD_COUNT", None)
    environment.pop("AGENTIC_CONTEXT_COVERAGE_MINIMUM", None)
    environment.pop("CACHELIKES_COVERAGE_MINIMUM", None)
    result = subprocess.run(
        [_powershell(), "-NoProfile", "-File", str(scripts / f"{wrapper}.ps1")],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
        encoding="utf-8", errors="replace",
    )
    assert result.returncode == 23, result.stdout + result.stderr
    selected = "python" if fallback else f"py {argument}"
    expected = [f"py {argument} -c"]
    if fallback:
        expected.append("python -c")
    if checks:
        expected.append(f"{selected} dependencies {checks[0]} --check-imports")
        expected.extend(f"{selected} dependencies {mode}" for mode in checks[1:])
    expected.append(f"{selected} {command}")
    assert (tmp_path / "calls.txt").read_text(encoding="ascii").splitlines() == expected


@pytest.mark.parametrize("mode", ["version", "runtime", "test", "quality"])
@pytest.mark.parametrize("version", [
    "3.12", "3.13", "3.14", "3.15", "4.0", "invalid", "3.014", "3.14.0", "4.0.0",
])
def test_windows_resolver_enforces_python_version_by_mode(tmp_path, mode, version):
    accepted = version == "3.14" or (
        mode in {"version", "runtime"} and version in {"3.15", "4.0"}
    )
    interpreter = tmp_path / "version-probe.cmd"
    interpreter.write_text(f"@echo off\necho {version}\nexit /b 0\n", encoding="utf-8")
    environment = _windows_environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(interpreter)
    result = subprocess.run(
        [
            _powershell(),
            "-NoProfile",
            "-File",
            str(PROJECT_ROOT / "scripts/resolve_python.ps1"),
            "-Mode",
            mode,
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        encoding="utf-8",
        errors="replace",
    )
    assert (result.returncode == 0) == accepted, result.stdout + result.stderr


@pytest.mark.parametrize("caller,project,accepted", [
    ("13.0.1", "12.0.1", False),
    ("12.0.1", "13.0.1", True),
])
def test_windows_resolver_checks_project_metadata_and_restores_location(tmp_path, caller, project, accepted):
    """A relative PYTHONPATH must resolve from the launch directory before Python starts."""
    checkout = tmp_path / "project with spaces"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    for name in ("resolve_python.ps1", "check_python_requirements.py"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    (checkout / "requirements.txt").write_text("Pillow>=13,<14\n", encoding="utf-8")
    for root, version in ((tmp_path, caller), (checkout, project)):
        info = root / "deps" / f"Pillow-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: Pillow\nVersion: {version}\n", encoding="utf-8",
        )
        (root / "deps/PIL.py").write_text(f"__version__ = '{version}'\n", encoding="utf-8")
    for module in ("flask", "playwright", "yt_dlp", "pyarrow", "markdown_it", "tiktoken"):
        (checkout / "deps" / f"{module}.py").touch()
    environment = _windows_environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = sys.executable
    environment["PYTHONPATH"] = "deps"
    result = subprocess.run(
        [_powershell(), "-NoProfile", "-Command",
         "$before = (Get-Location).Path; "
         "try { . './project with spaces/scripts/resolve_python.ps1' -Mode runtime } "
         "finally { if ((Get-Location).Path -ne $before) { exit 93 } }"],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
        encoding="utf-8", errors="replace",
    )
    output = result.stdout + result.stderr
    assert result.returncode == (0 if accepted else 1), output
    if not accepted:
        assert "Pillow 12.0.1 does not satisfy" in output


def test_windows_resolver_rejects_broken_project_import(tmp_path):
    """A working module in the caller's directory must not hide a broken one at launch."""
    project = tmp_path / "checkout"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    for name in ("resolve_python.ps1", "check_python_requirements.py"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    (project / "requirements.txt").write_text("# Synthetic metadata\n", encoding="utf-8")
    (tmp_path / "PIL.py").write_text("# Caller module\n", encoding="utf-8")
    for module in ("flask", "playwright", "yt_dlp", "pyarrow", "markdown_it", "tiktoken"):
        (project / f"{module}.py").write_text("# Synthetic module\n", encoding="utf-8")
    (project / "PIL.py").write_text("raise OSError('synthetic import failure')\n", encoding="utf-8")
    environment = _windows_environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = sys.executable
    environment.pop("PYTHONSAFEPATH", None)
    result = subprocess.run(
        [_powershell(), "-NoProfile", "-File", str(scripts / "resolve_python.ps1"), "-Mode", "runtime"],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
        encoding="utf-8", errors="replace",
    )
    assert result.returncode != 0
    assert "Cannot import PIL" in result.stdout + result.stderr


def test_windows_resolver_reports_incompatible_runtime_dependencies(tmp_path):
    """Preserve dependency diagnostics emitted on native stderr under fail-fast mode."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(PROJECT_ROOT / "scripts" / "resolve_python.ps1", scripts)
    (scripts / "check_python_requirements.py").write_text(
        "import sys\nprint('Pillow is incompatible', file=sys.stderr)\nraise SystemExit(1)\n",
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("Pillow>=12.3.0\n", encoding="utf-8")
    environment = _windows_environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = sys.executable
    result = subprocess.run(
        [
            _powershell(),
            "-NoProfile",
            "-File",
            str(scripts / "resolve_python.ps1"),
            "-Mode",
            "runtime",
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        encoding="utf-8",
        errors="replace",
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "Pillow is incompatible" in output
    assert "compatible runtime dependencies" in output
