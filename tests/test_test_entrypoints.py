"""Behavioral checks for the POSIX test and quality entrypoints.

Code version: v1.4.9-codex.0
"""

from importlib.metadata import version
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Exercises POSIX executable scripts.")
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_powershell_quality_gate_passes_discovered_javascript_modules_to_node():
    """The Windows gate feeds dynamically discovered files to Node as arguments."""
    source = (PROJECT_ROOT / "scripts" / "check.ps1").read_text(encoding="utf-8")
    discovery = re.search(r"(?ms)^\s*\$jsTestFiles = @\(\s*(.*?)^\s*\)", source)
    assert discovery is not None
    assert 'Get-ChildItem -Path "tests" -Filter "test_*.mjs" -File' in discovery[1]
    assert "ForEach-Object { $_.FullName }" in discovery[1]
    assert re.search(r"(?m)^\s*& node --test @jsTestFiles\s*$", source)


def _environment():
    environment = os.environ.copy()
    for key in (
        "AGENTIC_CONTEXT_PYTHON", "CACHELIKES_PYTHON", "PYTEST_ADDOPTS",
        "AGENTIC_CONTEXT_TEST_MARK_EXPRESSION", "CACHELIKES_TEST_MARK_EXPRESSION",
    ):
        environment.pop(key, None)
    environment["AGENTIC_CONTEXT_PYTHON"] = sys.executable
    return environment


def _write_python_probe(path, source):
    """Use the test interpreter even when its path contains spaces."""
    # Restore script-style argv after Python consumes the -c argument.
    program = "import sys\nsys.argv.pop(0)\n" + source
    command = shlex.join([sys.executable, "-c", program])
    path.write_text(f'#!/bin/sh\nexec {command} "$0" "$@"\n', encoding="utf-8")
    path.chmod(0o755)


def _write_version_probe(interpreter, version):
    """Execute the resolver's version check and simulate installed dependencies."""
    _write_python_probe(
        interpreter,
        f"sys.version_info = {version!r}\n"
        "if sys.argv[2].startswith('import sys;'):\n"
        "    exec(sys.argv[2])\n",
    )


def _resolve_mode(environment, mode):
    return subprocess.run(
        ["bash", "-c", 'source "$1"; resolve_python_bin "$2"', "resolver",
         str(PROJECT_ROOT / "scripts/resolve_python.sh"), mode],
        env=environment, capture_output=True, text=True, timeout=10,
    )


@pytest.mark.parametrize("mode", ["version", "runtime", "iphone_mcp", "test", "quality"])
@pytest.mark.parametrize("version", [(3, 12), (3, 13), (3, 14), (3, 15), (4, 0)])
def test_resolver_enforces_python_version_by_mode(tmp_path, mode, version):
    """Run the real version probe and simulate a fully prepared environment."""
    accepted = version == (3, 14) if mode in {"test", "quality"} else version >= (3, 14)
    interpreter = tmp_path / "python probe"
    _write_version_probe(interpreter, version)
    environment = _environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(interpreter)
    result = _resolve_mode(environment, mode)
    assert (result.returncode == 0) == accepted, result.stderr
    assert result.stdout.strip() == (str(interpreter) if accepted else "")


@pytest.mark.parametrize("mode", ["version", "runtime", "iphone_mcp", "test", "quality"])
def test_resolver_can_find_python314_after_unsupported_path_defaults(tmp_path, mode):
    for name in ("python3", "python", "python3.14"):
        probe = tmp_path / name
        version = (3, 14) if name == "python3.14" else (3, 13)
        _write_version_probe(probe, version)
    environment = _environment()
    environment.pop("AGENTIC_CONTEXT_PYTHON")
    environment["PATH"] = str(tmp_path) + os.pathsep + environment["PATH"]
    result = _resolve_mode(environment, mode)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path / "python3.14")


def test_requirements_checker_rejects_an_installed_version_outside_the_constraint(
    tmp_path,
):
    """A present distribution must still satisfy the declared project constraint."""
    requirements = tmp_path / "requirements.txt"
    checker = PROJECT_ROOT / "scripts/check_python_requirements.py"
    requirements.write_text("pytest<1\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(checker), "quality", str(requirements)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert f"pytest {version('pytest')} does not satisfy <1" in result.stderr

    requirements.write_text("pytest>=9,<10\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(checker), "quality", str(requirements)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("distribution,mode", [
    ("tiktoken", "runtime"), ("beautifulsoup4", "test"), ("beautifulsoup4", "quality"),
])
def test_requirements_checker_validates_required_distributions(tmp_path, distribution, mode):
    """Reject incompatible startup and test-parser dependencies before collection."""
    requirements = tmp_path / "requirements.txt"
    checker = PROJECT_ROOT / "scripts/check_python_requirements.py"
    requirements.write_text(f"{distribution}<0\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(checker), mode, str(requirements)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert distribution in result.stderr


def test_quality_resolver_rejects_importable_but_incompatible_dependencies(tmp_path):
    """Import success must not hide a direct requirement-version mismatch."""
    interpreter = tmp_path / "python probe"
    _write_python_probe(
        interpreter,
        "if sys.argv[1] == '-c' and sys.argv[2].startswith('import sys;'):\n"
        "    exec(sys.argv[2])\n"
        "if sys.argv[1] == '-c' and 'runpy.run_path' in sys.argv[2]:\n"
        "    print('Pillow 11.0.0 does not satisfy <13.0.0,>=12.3.0', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
        "if sys.argv[1] == '-c' and sys.argv[2].startswith('import '):\n"
        "    raise SystemExit(0)\n"
        "exec(sys.argv[2])\n",
    )
    environment = _environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(interpreter)
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; resolve_python_bin quality',
            "resolver",
            str(PROJECT_ROOT / "scripts/resolve_python.sh"),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "incompatible quality dependencies" in result.stderr
    assert "Pillow 11.0.0 does not satisfy" in result.stderr


@pytest.mark.parametrize("marker,expected", [(None, "offline"), ("live", "live")])
def test_test_entrypoint_selects_safe_defaults_and_explicit_markers(tmp_path, marker, expected):
    """Selection must happen before a live test can execute."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("test.sh", "resolve_python.sh", "check_python_requirements.py"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    shutil.copy2(PROJECT_ROOT / "requirements.txt", tmp_path / "requirements.txt")
    shutil.copy2(PROJECT_ROOT / "pytest.ini", tmp_path / "pytest.ini")
    (tmp_path / "test_probe.py").write_text(
        "import pytest\nfrom pathlib import Path\n"
        "def test_offline():\n    Path('selected').write_text('offline')\n"
        "@pytest.mark.live\ndef test_live():\n    Path('selected').write_text('live')\n"
    )
    environment = _environment()
    if marker:
        environment["AGENTIC_CONTEXT_TEST_MARK_EXPRESSION"] = marker
    result = subprocess.run(
        [str(scripts / "test.sh"), "test_probe.py"], env=environment,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 deselected" in result.stdout
    assert (tmp_path / "selected").read_text() == expected


@pytest.mark.parametrize("stale_report", [False, True])
def test_quality_gate_rejects_noop_python(tmp_path, stale_report):
    """A zero exit code without current pytest coverage must never pass the gate."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("check.sh", "test.sh", "resolve_python.sh"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    static = tmp_path / "app/web/static"
    static.mkdir(parents=True)
    (static / "probe.js").write_text("void 0;\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_probe.mjs").write_text("void 0;\n")
    interpreter = tmp_path / "noop-python"
    interpreter.write_text("#!/bin/sh\nexit 0\n")
    interpreter.chmod(0o755)
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\nexit 0\n")
    node.chmod(0o755)
    if stale_report:
        report = tmp_path / "test-results/coverage.json"
        report.parent.mkdir()
        report.write_text("{}")
        os.utime(report, (1, 1))
    environment = _environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(interpreter)
    environment["PATH"] = str(tmp_path) + os.pathsep + environment["PATH"]
    result = subprocess.run(
        [str(scripts / "check.sh")], env=environment,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "Pytest did not produce a fresh coverage report." in result.stdout + result.stderr
    assert "Quality gate passed." not in result.stdout


@pytest.mark.parametrize("mode", ["empty", "passes", "fails"])
def test_quality_gate_discovers_javascript_tests_and_rejects_empty_suites(tmp_path, mode):
    """A newly named Node test must execute without editing either gate's file list."""
    if shutil.which("node") is None:
        pytest.skip("Node.js is required to exercise JavaScript test discovery.")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("check.sh", "test.sh", "resolve_python.sh"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    static = tmp_path / "app/web/static"
    static.mkdir(parents=True)
    (static / "probe.js").write_text("void 0;\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "ignored.mjs").write_text("throw new Error('Must not run.');\n")
    if mode != "empty":
        for name in ("test_new_behavior.mjs", "test_another_behavior.mjs"):
            (tests / name).write_text(
                "import test from 'node:test';\n"
                f"test('{name}', () => {{ "
                + ("throw new Error('Deliberate failure.');" if mode == "fails" else "")
                + " });\n",
                encoding="utf-8",
            )
    interpreter = tmp_path / "noop-python"
    interpreter.write_text("#!/bin/sh\nexit 0\n")
    interpreter.chmod(0o755)
    environment = _environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(interpreter)
    result = subprocess.run(
        [str(scripts / "check.sh")], env=environment,
        capture_output=True, text=True, timeout=30,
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


def test_resolver_prefers_usable_path_python3_over_homebrew_style_installation(tmp_path):
    """The first shell python3 must win over a later Homebrew-style python3 installation."""
    shell_bin = tmp_path / "shell-bin"
    homebrew_bin = tmp_path / "opt" / "homebrew" / "bin"
    shell_bin.mkdir()
    homebrew_bin.mkdir(parents=True)
    shell_python3 = shell_bin / "python3"
    homebrew_python3 = homebrew_bin / "python3"
    for path in (shell_python3, homebrew_python3):
        _write_python_probe(
            path,
            "if sys.argv[1] == '-c' and sys.argv[2].startswith('import '): raise SystemExit(0)\n"
            "exec(sys.argv[2])\n",
        )
    environment = _environment()
    environment.pop("AGENTIC_CONTEXT_PYTHON")
    environment["PATH"] = os.pathsep.join((str(shell_bin), str(homebrew_bin), environment["PATH"]))
    command = ["bash", "-c", 'source "$1"; resolve_python_bin quality', "resolver",
               str(PROJECT_ROOT / "scripts/resolve_python.sh")]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(shell_python3)
    assert str(homebrew_python3) not in result.stdout + result.stderr


@pytest.mark.parametrize("expected", [
    "flask playwright yt_dlp pyarrow PIL markdown_it tiktoken ruff pytest pytest_cov bs4 pip_audit",
    "pip_audit",
])
def test_quality_resolver_reports_missing_modules_before_fallback(tmp_path, expected):
    """An unprepared PATH python3 is diagnosed before a prepared PATH fallback is selected."""
    missing = tmp_path / "python3"
    ready = tmp_path / "python"
    errors = [f"Cannot import {name} for quality" for name in expected.split()]
    _write_python_probe(
        missing,
        "if sys.argv[1] == '-c' and sys.argv[2].startswith('import sys;'): exec(sys.argv[2])\n"
        "if 'runpy.run_path' in sys.argv[2] and sys.argv[-1] == '--check-imports':\n"
        f"    print(*{errors!r}, sep='\\n', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
        "raise SystemExit(91)\n",
    )
    _write_python_probe(
        ready,
        "if sys.argv[1] == '-c' and sys.argv[2].startswith('import '): raise SystemExit(0)\n"
        "exec(sys.argv[2])\n",
    )
    environment = _environment()
    environment.pop("AGENTIC_CONTEXT_PYTHON")
    environment["PATH"] = str(tmp_path) + os.pathsep + environment["PATH"]
    command = ["bash", "-c", 'source "$1"; resolve_python_bin quality', "resolver",
               str(PROJECT_ROOT / "scripts/resolve_python.sh")]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout.strip() == str(ready)
    diagnostic = f"missing quality dependencies: {missing} ({'; '.join(errors)})"
    assert diagnostic in result.stderr

    environment["AGENTIC_CONTEXT_PYTHON"] = str(missing)
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert result.stdout == ""
    assert diagnostic in result.stderr


def test_runtime_resolver_skips_unprepared_host_but_respects_override(tmp_path):
    """Dependency readiness must govern startup without overriding an explicit choice."""
    missing = tmp_path / "python3"
    ready = tmp_path / "python"
    for path, available in ((missing, False), (ready, True)):
        _write_python_probe(
            path,
            f"if 'runpy.run_path' in sys.argv[2]: raise SystemExit({0 if available else 1})\n"
            "exec(sys.argv[2])\n",
        )
    environment = _environment()
    environment.pop("AGENTIC_CONTEXT_PYTHON")
    environment["PATH"] = str(tmp_path) + os.pathsep + environment["PATH"]
    command = ["bash", "-c", 'source "$1"; resolve_python_bin runtime', "resolver",
               str(PROJECT_ROOT / "scripts/resolve_python.sh")]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout.strip() == str(ready)
    environment["AGENTIC_CONTEXT_PYTHON"] = str(missing)
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert result.stdout == ""


def test_runtime_resolver_uses_prepared_platform_fallback(tmp_path):
    """A prepared platform installation must remain usable behind an incomplete PATH Python."""
    shell_bin = tmp_path / "shell-bin"
    shell_bin.mkdir()
    missing = shell_bin / "python3"
    missing_python = shell_bin / "python"
    ready = tmp_path / "platform-python3"
    for path, available in (
        (missing, False), (missing_python, False), (shell_bin / "python3.14", False), (ready, True),
    ):
        _write_python_probe(
            path,
            "if sys.argv[1] == '-c' and sys.argv[2].startswith('import sys;'): exec(sys.argv[2])\n"
            f"if not {available}: print('Flask is not installed', file=sys.stderr)\n"
            f"raise SystemExit({0 if available else 1})\n",
        )
    environment = _environment()
    environment.pop("AGENTIC_CONTEXT_PYTHON")
    environment["PATH"] = str(shell_bin) + os.pathsep + environment["PATH"]
    environment["PLATFORM_PYTHON"] = str(ready)
    command = [
        "bash", "-c",
        "source \"$1\"; _python_platform_candidates() { printf '%s\\n' \"$PLATFORM_PYTHON\"; }; "
        "resolve_python_bin runtime",
        "resolver", str(PROJECT_ROOT / "scripts/resolve_python.sh"),
    ]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(ready)
    assert f"missing runtime dependencies: {missing}" in result.stderr


@pytest.mark.parametrize("explicit", [False, True])
def test_iphone_mcp_requires_pillow_before_launch(tmp_path, explicit):
    """A bare versioned interpreter must not displace a usable MCP environment."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("iphone_mcp.sh", "resolve_python.sh"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    with (scripts / "resolve_python.sh").open("a", encoding="utf-8") as resolver:
        resolver.write('\n_python_platform_candidates() { echo "$PLATFORM_PYTHON"; }\n')

    for name in ("python3", "python"):
        candidate = tmp_path / name
        candidate.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        candidate.chmod(0o755)
    bare = tmp_path / "python3.14"
    ready = tmp_path / "prepared python"
    for candidate in (bare, ready):
        candidate.write_text(
            "#!/bin/sh\n"
            'case "$1:$2" in\n'
            '    "-c:import sys;"*) exit 0 ;;\n'
            '    "-c:import PIL") test "$0" = "$PLATFORM_PYTHON" ;;\n'
            '    "-m:app.core.iphone.mcp_server") echo "$0" ;;\n'
            "    *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        candidate.chmod(0o755)
    environment = _environment()
    environment.pop("AGENTIC_CONTEXT_PYTHON")
    environment["PATH"] = str(tmp_path) + os.pathsep + environment["PATH"]
    environment["PLATFORM_PYTHON"] = str(ready)
    if explicit:
        environment["AGENTIC_CONTEXT_PYTHON"] = str(bare)
    result = subprocess.run(
        [str(scripts / "iphone_mcp.sh")], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=10,
    )
    assert "PIL" in result.stderr and str(bare) in result.stderr
    if explicit:
        assert result.returncode != 0
        assert result.stdout == ""
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(ready)


@pytest.mark.parametrize("pillow_in_checkout", [False, True])
def test_iphone_mcp_probes_pillow_from_the_launch_directory(tmp_path, pillow_in_checkout):
    """Exercise real -c and -m import paths with only a synthetic Pillow and server."""
    caller = tmp_path / "caller"
    checkout = tmp_path / "project with spaces"
    scripts = checkout / "scripts"
    caller.mkdir()
    scripts.mkdir(parents=True)
    for name in ("iphone_mcp.sh", "resolve_python.sh"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    (checkout if pillow_in_checkout else caller).joinpath("PIL.py").write_text(
        "SOURCE = 'synthetic pillow'\n", encoding="utf-8",
    )
    (checkout / "synthetic_mcp.py").write_text(
        "from pathlib import Path\nPath('launched').touch()\nimport PIL\nprint(PIL.SOURCE)\n",
        encoding="utf-8",
    )
    # Suppress site packages and PYTHONPATH while retaining the normal working directory.
    probe = caller / "probe"
    probe.write_text(
        "#!/bin/sh\n"
        'case "$1:$2" in\n'
        '  "-m:app.core.iphone.mcp_server") set -- -m synthetic_mcp ;;\n'
        '  -c:*) ;;\n'
        '  *) exit 97 ;;\n'
        "esac\n"
        f'exec {shlex.quote(sys.executable)} -B -E -S "$@"\n',
        encoding="utf-8",
    )
    probe.chmod(0o700)
    environment = _environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = "./probe"
    result = subprocess.run(
        [str(scripts / "iphone_mcp.sh")], cwd=caller, env=environment,
        capture_output=True, text=True, timeout=10,
    )
    if pillow_in_checkout:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "synthetic pillow"
    else:
        assert not (checkout / "launched").exists(), result.stderr
        assert result.returncode != 0 and not result.stdout
        assert "missing iphone_mcp dependencies" in result.stderr and "PIL" in result.stderr


@pytest.mark.parametrize("mode", ["runtime", "test", "quality"])
def test_resolver_probes_project_imports_and_restores_caller(tmp_path, mode):
    """Delegate all imports to the checker once, in the launch directory."""
    caller = tmp_path / "caller"
    project = tmp_path / "checkout"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    caller.mkdir()
    shutil.copy2(PROJECT_ROOT / "scripts/resolve_python.sh", scripts)
    probe = caller / "probe"
    probe.write_text(
        "#!/bin/sh\n"
        'test "$PWD" = "$CHECKOUT" || exit 91\n'
        'test "$1" = "-c" || exit 92\n'
        'case "$2" in\n'
        '  "import sys;"*) exit 0 ;;\n'
        '  "import runpy,"*) test "$3" = "$CHECKOUT/scripts/check_python_requirements.py" && '
        'test "$5" = "$CHECKOUT/requirements.txt" && test "$6" = "--check-imports" && '
        'echo "$4" >> checked ;;\n'
        '  *) exit 93 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    probe.chmod(0o700)
    environment = _environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = "./probe"
    environment["CHECKOUT"] = str(project.resolve())
    result = subprocess.run(
        ["bash", "-ec", 'source ../checkout/scripts/resolve_python.sh; resolve_python_bin "$1"; pwd -P',
         "resolver", mode],
        cwd=caller, env=environment, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    selected, after = result.stdout.splitlines()
    assert Path(selected) == probe.resolve() and Path(after) == caller.resolve()
    assert (project / "checked").read_text().splitlines() == [mode]


@pytest.mark.parametrize("wrapper,selector", [
    ("run_app", "AGENTIC_CONTEXT_PYTHON"),
    ("iphone_mcp", "CACHELIKES_PYTHON"),
    ("test", "PATH"),
    ("check", "command"),
])
def test_launchers_keep_the_probed_python_after_changing_directory(tmp_path, wrapper, selector):
    """The caller and checkout contain different executables with the same relative name."""
    caller = tmp_path.resolve()
    project = caller / "checkout"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    for name in (f"{wrapper}.sh", "resolve_python.sh"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    tools = caller / "tools"
    tools.mkdir()
    for name in ("bash", "dirname", "mkdir"):
        (tools / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))
    (tools / "node").write_text("#!/bin/sh\nexit 1\n", encoding="ascii")
    (tools / "node").chmod(0o755)

    relative = Path("venv bin/python3")
    if selector == "AGENTIC_CONTEXT_PYTHON":
        # Lexically collapsing '..' before following the directory link is incorrect.
        for root in (caller, project):
            inner = root / "other" / "inner"
            inner.mkdir(parents=True)
            (root / "link").symlink_to(inner)
        relative = Path("link/..") / relative
    launcher = caller / relative
    shadow = project / relative
    launcher.parent.mkdir()
    shadow.parent.mkdir()
    base = caller / "base"
    base.write_text(
        '#!/bin/sh\necho "$0" >> "$TRACE"\n[ "$1" = "-c" ] && exit 0\nexit 23\n',
        encoding="ascii",
    )
    base.chmod(0o755)
    launcher.symlink_to(base)
    shadow.write_text("#!/bin/sh\nexit 99\n", encoding="ascii")
    shadow.chmod(0o755)
    environment = _environment()
    environment.pop("AGENTIC_CONTEXT_PYTHON")
    environment.pop("AGENTIC_CONTEXT_COVERAGE_MINIMUM", None)
    environment.pop("CACHELIKES_COVERAGE_MINIMUM", None)
    environment["TRACE"] = str(caller / "calls")
    environment["PATH"] = os.pathsep.join((str(relative.parent), str(tools)))
    if selector == "command":
        environment["AGENTIC_CONTEXT_PYTHON"] = relative.name
    elif selector != "PATH":
        environment[selector] = str(relative)
    result = subprocess.run(
        [str(scripts / f"{wrapper}.sh")], cwd=caller, env=environment,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 23, result.stdout + result.stderr
    calls = (caller / "calls").read_text(encoding="utf-8").splitlines()
    assert len(calls) >= 2 and set(calls) == {str(launcher)}


def test_app_entrypoint_falls_back_to_prepared_checkout_venv(tmp_path):
    """Launch from a different working directory after rejecting the host Python."""
    project = tmp_path / "project with spaces"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    for name in ("run_app.sh", "resolve_python.sh"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    with (scripts / "resolve_python.sh").open("a", encoding="utf-8") as resolver:
        resolver.write("\n_python_platform_candidates() { :; }\n")

    host_bin = tmp_path / "host"
    host_bin.mkdir()
    venv_bin = project / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    for candidate, ready in ((host_bin / "python3", False), (venv_bin / "python", True)):
        _write_python_probe(
            candidate,
            "if sys.argv[1] == 'main.py': print(sys.argv[0]); raise SystemExit(0)\n"
            "if sys.argv[2].startswith('import sys;'):\n"
            "    exec(sys.argv[2])\n"
            f"if not {ready}: print('Flask is not installed', file=sys.stderr)\n"
            f"raise SystemExit({0 if ready else 1})\n",
        )
    shutil.copy2(host_bin / "python3", host_bin / "python")
    shutil.copy2(host_bin / "python3", host_bin / "python3.14")
    environment = _environment()
    environment.pop("AGENTIC_CONTEXT_PYTHON")
    environment["PATH"] = str(host_bin) + os.pathsep + environment["PATH"]

    result = subprocess.run(
        [str(scripts / "run_app.sh")], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(venv_bin / "python")
    assert f"missing runtime dependencies: {host_bin / 'python3'}" in result.stderr


def test_app_entrypoint_checks_runtime_dependencies_before_main(tmp_path):
    """An unprepared explicit interpreter must produce guidance instead of launching main."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("run_app.sh", "resolve_python.sh"):
        shutil.copy2(PROJECT_ROOT / "scripts" / name, scripts / name)
    interpreter = tmp_path / "python-probe"
    marker = tmp_path / "launched"
    _write_python_probe(
        interpreter,
        "from pathlib import Path\n"
        f"if sys.argv[1] != '-c': Path({str(marker)!r}).touch(); raise SystemExit(0)\n"
        "if 'runpy.run_path' in sys.argv[2]:\n"
        "    print('Flask is not installed', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
        "exec(sys.argv[2])\n",
    )
    environment = _environment()
    environment["AGENTIC_CONTEXT_PYTHON"] = str(interpreter)
    result = subprocess.run([str(scripts / "run_app.sh")], env=environment,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert "requirements.txt" in result.stderr
    assert not marker.exists()
