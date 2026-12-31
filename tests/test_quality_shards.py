"""Prove complete test partitions and fail-closed branch-coverage aggregation.

Code version: v1.4.2-codex.0
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from coverage import CoverageData
import pytest

from scripts import quality_shards as shards


ROOT = Path(__file__).resolve().parents[1]
CONTEXT = {"GITHUB_SHA": "synthetic-commit", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_OS": "Linux"}
ARGUMENTS = ["-q", "-p", "no:cacheprovider", "-m", "not live", "--cov=app", "--cov-branch", "--cov-report=term-missing", "--cov-report=json:test-results/coverage.json", "--cov-fail-under=0"]
MODULE_ARCS = {(-1, 1), (1, -1)}
TRUE_ARCS = MODULE_ARCS | {(-1, 2), (2, 3), (3, -1)}
FALSE_ARCS = MODULE_ARCS | {(-1, 2), (2, 4), (4, -1)}


@pytest.fixture
def workflow_jobs():
    workflow = (ROOT / ".github/workflows/quality.yml").read_text(encoding="utf-8")
    return dict(re.findall(
        r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow,
    ))


def test_quality_jobs_use_only_python_314(workflow_jobs):
    """Keep shard execution, native checks, and aggregation on the same minor version."""
    jobs = {
        name: body for name, body in workflow_jobs.items()
        if "uses: actions/setup-python@" in body
    }
    assert {"check-shards", "check-windows-shards", "check-python314",
            "check-macos", "check", "check-windows"} <= jobs.keys()
    for name, body in jobs.items():
        versions = re.findall(r"(?m)^ +python-version: +['\"]?([^'\"\s]+)", body)
        assert versions == ["3.14"], name


@pytest.mark.parametrize("job,launcher", [
    ("check-shards", "scripts/check.sh"),
    ("check-windows-shards", "scripts/check.ps1"),
])
def test_shards_use_the_local_gate_for_one_installed_environment_audit(workflow_jobs, job, launcher):
    shard = workflow_jobs[job].replace("\\", "/")
    assert shard.index("pip install -r requirements.txt") < shard.index(launcher)
    gate = (ROOT / launcher).read_text(encoding="utf-8")
    audits = re.findall(r"-m (scripts\.audit_dependencies|pip_audit) (\S+)", shard + gate)
    assert audits == [("scripts.audit_dependencies", "local")]
    assert "test-results/pip-audit-*.json" in shard


@pytest.mark.parametrize("job,consumer_steps", [
    ("check-shards", ["Run the quality gate"]),
    ("check-windows-shards", [
        "Verify the first Windows browser boundary", "Run the quality gate",
    ]),
])
def test_ci_browser_install_and_consumers_share_a_home_independent_cache(workflow_jobs, job, consumer_steps):
    """The isolated test HOME must not redirect an installed browser into a missing cache."""
    steps = dict(re.findall(
        r"(?ms)^      - name: ([^\n]+)\n(.*?)(?=^      - name: |\Z)", workflow_jobs[job],
    ))
    for name in ["Install Playwright Chromium", *consumer_steps]:
        environment = re.search(r"(?m)^        env:\n((?:          [^\n]*\n)+)", steps[name])
        assert environment is not None, f"{job}/{name} does not pin the browser cache"
        values = dict(re.findall(r"(?m)^          ([A-Z_]+): ([^\n]+)$", environment[1]))
        assert values.get("PLAYWRIGHT_BROWSERS_PATH") == "${{ runner.temp }}/ms-playwright", name


@pytest.fixture
def project(tmp_path):
    tests, app = tmp_path / "tests", tmp_path / "app"
    tests.mkdir()
    app.mkdir()
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "probe.py").write_text("def choose(flag):\n    if flag:\n        return 1\n    return 0\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\npython_files = test_*.py\n", encoding="utf-8")
    (tests / "conftest.py").write_text('collect_ignore_glob = ["* 2.py"]\n', encoding="utf-8")
    for category in ("e2e", "unit"):
        for index in range(shards.SHARD_COUNT):
            (tests / f"test_{category}_{index}.py").write_text(
                "from app.probe import choose\ndef test_probe():\n    assert choose(True) == 1\n",
                encoding="utf-8",
            )
    return tmp_path


def _write_manifest(bundle, manifest):
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _policy(project, *, path="app/probe.py", lines=70, branches=50):
    policy = project / "synthetic-coverage-policy.json"
    policy.write_text(json.dumps({
        "groups": [{
            "name": "Synthetic critical path",
            "paths": [path],
            "minimum_line_percent": lines,
            "minimum_branch_percent": branches,
        }],
    }), encoding="utf-8")
    return policy


def _bundles(project, arcs=None):
    inventory = shards.test_inventory(project)
    partition = shards.partition(inventory)
    artifacts = project / "downloaded"
    artifacts.mkdir()
    for index in range(1, shards.SHARD_COUNT + 1):
        bundle = artifacts / f"artifact-{index}"
        bundle.mkdir()
        data = CoverageData(basename=str(bundle / "coverage.data"))
        data.add_arcs({"app/probe.py": arcs if arcs is not None else TRUE_ARCS if index == 1 else FALSE_ARCS})
        data.write()
        (bundle / "coverage.json").write_text(json.dumps({"meta": {"branch_coverage": True}}), encoding="utf-8")
        manifest = {
            "version": 1, "status": "passed", "context": CONTEXT,
            "shard_index": index, "shard_count": 8, "marker": "not live",
            "inventory_sha256": hashlib.sha256(shards._encoded(inventory)).hexdigest(),
            "selected_files": partition[index - 1],
            "coverage_sha256": shards._digest(bundle / "coverage.data"),
            "report_sha256": shards._digest(bundle / "coverage.json"),
            "started_at_ns": 1, "finished_at_ns": 2,
        }
        _write_manifest(bundle, manifest)
    return artifacts


def test_partition_covers_real_and_synthetic_inventory_exactly_once(project):
    assert shards.SHARD_COUNT == 8
    for root in (project, ROOT):
        inventory = shards.test_inventory(root)
        partition = shards.partition(inventory)
        assert partition == shards.partition(list(reversed(inventory)))
        flattened = [path for files in partition for path in files]
        assert len(flattened) == len(set(flattened)) == len(inventory)
        assert set(flattened) == {item["path"] for item in inventory}
    assert all(any("_e2e" in path for path in group) for group in shards.partition(shards.test_inventory(project)))
    assert all(any("_unit" in path for path in group) for group in shards.partition(shards.test_inventory(project)))


def test_browser_setup_allowance_balances_one_large_module_and_many_small_modules():
    """Repeated small browser modules must not disappear behind one large source file."""
    inventory = [
        {"path": "tests/test_large_e2e.py", "bytes": 512 * 1024},
        *({"path": f"tests/test_small_{index:02d}_e2e.py", "bytes": 4096} for index in range(64)),
    ]
    partition = shards.partition(inventory)
    sizes = {item["path"]: item["bytes"] for item in inventory}
    costs = [sum(sizes[path] + shards.BROWSER_SETUP_BYTES for path in group) for group in partition]
    assert min(map(len, partition)) >= 2
    assert max(map(len, partition)) <= 9
    assert max(costs) - min(costs) <= shards.BROWSER_SETUP_BYTES + 4096
    assert set(path for group in partition for path in group) == set(sizes)


def test_browser_fixtures_in_mixed_modules_share_the_setup_budget(project):
    """Equally sized unit files must not hide a cluster of browser sessions."""
    mixed = set()
    for index in range(shards.SHARD_COUNT**2):
        path = project / "tests" / f"test_mixed_{index:02d}.py"
        if index % shards.SHARD_COUNT == 0:
            mixed.add(path.relative_to(project).as_posix())
            argument = "disposable_browser"
        else:
            argument = "tmp_path"
        body = f"def test_probe({argument}): pass".encode().ljust(128)
        path.write_bytes(body + b"\n")

    inventory = shards.test_inventory(project)
    groups = shards.partition(inventory)
    assert groups == shards.partition(list(reversed(inventory)))
    assert all(len(mixed.intersection(group)) == 1 for group in groups)
    assert all(sum("_e2e" in path for path in group) == 1 for group in groups)


def test_line_endings_preserve_assignment_but_invalidate_old_receipts(project):
    files = sorted((project / "tests").glob("test_e2e_*.py"))
    for path in files:
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    groups = shards.partition(shards.test_inventory(project))
    artifacts = _bundles(project)
    files[-1].write_bytes(files[-1].read_bytes().replace(b"\n", b"\r\n"))
    assert shards.partition(shards.test_inventory(project)) == groups
    with pytest.raises(ValueError, match="stale"):
        shards.verified_coverage_files(project, artifacts, CONTEXT)


def test_an_incomplete_inventory_cannot_create_empty_quality_shards():
    inventory = [{"path": f"tests/test_unit_{index}.py", "bytes": 1} for index in range(7)]
    with pytest.raises(ValueError, match="eight quality shards"):
        shards.partition(inventory)


def test_discovery_preserves_collision_exclusion_and_rejects_configuration_drift(project):
    (project / "tests/test_probe 2.py").write_text("raise AssertionError('Ignored collision copy')\n", encoding="utf-8")
    assert len(shards.test_inventory(project)) == 16
    (project / "pytest.ini").write_text("[pytest]\ntestpaths = elsewhere\npython_files = *.py\n", encoding="utf-8")
    with pytest.raises(ValueError, match="discovery contract"):
        shards.test_inventory(project)


@pytest.mark.parametrize("environment", [
    {shards.SHARD_ENV: "1"}, {shards.COUNT_ENV: "8"},
    {shards.SHARD_ENV: "", shards.COUNT_ENV: "8"},
    {shards.SHARD_ENV: "0", shards.COUNT_ENV: "8"},
    {shards.SHARD_ENV: "9", shards.COUNT_ENV: "8"},
    {shards.SHARD_ENV: "1", shards.COUNT_ENV: "4"},
])
def test_partial_or_invalid_shard_settings_fail(environment):
    with pytest.raises(ValueError):
        shards.shard_from_environment(environment)


@pytest.mark.parametrize("index,expected", [(None, "55"), ("1", "0"), ("8", "0")])
def test_only_explicit_complete_shard_settings_lower_the_default_minimum(index, expected):
    environment = {key: value for key, value in os.environ.items() if key not in (shards.SHARD_ENV, shards.COUNT_ENV)}
    if index is not None:
        environment.update({shards.SHARD_ENV: index, shards.COUNT_ENV: "8"})
    result = subprocess.run([sys.executable, str(ROOT / "scripts/quality_shards.py"), "minimum", "55"], env=environment, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("extra", [["-k", "subset"], ["tests/test_probe.py"], ["--deselect=tests/test_probe.py::test_probe"], ["--collect-only"]])
def test_shards_reject_additional_collection_filters(extra, monkeypatch):
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    with pytest.raises(ValueError, match="ordinary quality-gate"):
        shards._validate_pytest_arguments([*ARGUMENTS, *extra])


@pytest.mark.parametrize("field,value", [
    ("status", "failed"), ("shard_index", 2), ("shard_count", 3),
    ("marker", "integration"), ("selected_files", []),
    ("inventory_sha256", "old-inventory"), ("finished_at_ns", 0),
])
def test_incomplete_or_duplicate_receipts_cannot_pass(project, field, value):
    artifacts = _bundles(project)
    bundle = artifacts / "artifact-1"
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest[field] = value
    _write_manifest(bundle, manifest)
    with pytest.raises(ValueError):
        shards.verified_coverage_files(project, artifacts, CONTEXT)


@pytest.mark.parametrize("key", shards.CONTEXT_KEYS)
def test_artifacts_from_another_commit_run_attempt_or_platform_fail(project, key):
    artifacts = _bundles(project)
    expected = {**CONTEXT, key: "another-context"}
    with pytest.raises(ValueError, match="stale"):
        shards.verified_coverage_files(project, artifacts, expected)


def test_seven_successful_artifacts_cannot_satisfy_the_eight_shard_gate(project):
    artifacts = _bundles(project)
    bundle = artifacts / "artifact-8"
    for path in bundle.iterdir():
        path.unlink()
    bundle.rmdir()
    assert len(list(artifacts.iterdir())) == 7
    with pytest.raises(ValueError, match="Exactly eight successful"):
        shards.verified_coverage_files(project, artifacts, CONTEXT)


@pytest.mark.parametrize("damage", ["extra", "missing_receipt", "changed_data", "changed_report", "line_only", "changed_test"])
def test_artifact_completeness_and_integrity_are_required(project, damage):
    artifacts = _bundles(project)
    bundle = artifacts / "artifact-1"
    if damage == "extra":
        (artifacts / "artifact-9").mkdir()
    elif damage == "missing_receipt":
        (bundle / "manifest.json").unlink()
    elif damage == "changed_data":
        with (bundle / "coverage.data").open("ab") as stream:
            stream.write(b"changed")
    elif damage == "changed_report":
        (bundle / "coverage.json").write_text("{}", encoding="utf-8")
    elif damage == "line_only":
        (bundle / "coverage.data").unlink()
        data = CoverageData(basename=str(bundle / "coverage.data"))
        data.add_lines({"app/probe.py": [1]})
        data.write()
        manifest = json.loads((bundle / "manifest.json").read_text())
        manifest["coverage_sha256"] = shards._digest(bundle / "coverage.data")
        _write_manifest(bundle, manifest)
    else:
        (project / "tests/test_unit_0.py").write_text("def test_new(): pass\n", encoding="utf-8")
    with pytest.raises((OSError, ValueError)):
        shards.verified_coverage_files(project, artifacts, CONTEXT)


@pytest.mark.parametrize("covered,expected", [(True, 0), (False, 2)])
def test_global_threshold_uses_combined_branch_arcs_not_partial_percentages(project, monkeypatch, covered, expected):
    artifacts = _bundles(project, None if covered else MODULE_ARCS)
    monkeypatch.chdir(project)
    for key, value in CONTEXT.items():
        monkeypatch.setenv(key, value)
    assert shards.aggregate(project, artifacts, 55, "success", policy_path=_policy(project)) == expected
    data = CoverageData(basename=str(project / "test-results/.coverage"))
    data.read()
    measured = data.measured_files()
    assert {name.replace("\\", "/") for name in measured} == {"app/probe.py"}
    assert len(measured) == 1
    assert set(data.arcs(next(iter(measured)))) == (
        TRUE_ARCS | FALSE_ARCS if covered else MODULE_ARCS
    )
    report = json.loads((project / "test-results/coverage.json").read_text())
    assert report["meta"]["branch_coverage"] is True
    assert (report["totals"]["percent_covered"] >= 55) == covered
    with pytest.raises(ValueError, match="Every quality-shard job"):
        shards.aggregate(project, artifacts, 55, "failure")


@pytest.mark.parametrize("condition", ["under_floor", "missing_path", "missing_policy"])
def test_global_pass_cannot_bypass_the_critical_coverage_policy(project, monkeypatch, condition):
    """A complete successful shard set still needs the required critical-path evidence."""
    artifacts = _bundles(project, TRUE_ARCS)
    monkeypatch.chdir(project)
    for key, value in CONTEXT.items():
        monkeypatch.setenv(key, value)
    policy = None
    if condition == "under_floor":
        policy = _policy(project, lines=70, branches=75)
    elif condition == "missing_path":
        policy = _policy(project, path="app/missing.py")
    assert shards.aggregate(project, artifacts, 55, "success", policy_path=policy) == 1
    report = json.loads((project / "test-results/coverage.json").read_text())
    assert report["totals"]["percent_covered"] >= 55


def test_real_shard_produces_a_success_receipt_only_after_fresh_branch_data(project, monkeypatch):
    for key, value in {**CONTEXT, shards.SHARD_ENV: "1", shards.COUNT_ENV: "8"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    required_file = shards.partition(shards.test_inventory(project))[0][0]
    monkeypatch.setattr(shards, "PROGRESS_BOUNDARY_CASES", {required_file: ("test_probe",)})
    assert shards.run_shard(project, ARGUMENTS) == 0
    bundle = project / "test-results/quality-shard-1"
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["status"] == "passed"
    assert manifest["selected_files"] == shards.partition(shards.test_inventory(project))[0]
    assert manifest["coverage_sha256"] == shards._digest(bundle / "coverage.data")
    assert json.loads((bundle / "coverage.json").read_text())["meta"]["branch_coverage"]
    assert (bundle / "task-progress.xml").is_file()
    with pytest.raises(ValueError, match="fresh checkout"):
        shards.run_shard(project, ARGUMENTS)


@pytest.mark.parametrize("outcome", ["skipped", "missing"])
def test_shard_rejects_required_progress_tests_that_did_not_pass(project, monkeypatch, outcome):
    for key, value in {**CONTEXT, shards.SHARD_ENV: "1", shards.COUNT_ENV: "8"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    required_file = shards.partition(shards.test_inventory(project))[0][0]
    if outcome == "skipped":
        (project / required_file).write_text(
            "import pytest\n@pytest.mark.skip\ndef test_boundary():\n    pass\n", encoding="utf-8",
        )
    assignment = shards.partition(shards.test_inventory(project))
    shard_index = next(index for index, paths in enumerate(assignment, 1) if required_file in paths)
    monkeypatch.setenv(shards.SHARD_ENV, str(shard_index))
    monkeypatch.setattr(shards, "PROGRESS_BOUNDARY_CASES", {required_file: ("test_boundary",)})
    with pytest.raises(ValueError, match="task progress test"):
        shards.run_shard(project, ARGUMENTS)
    assert not (project / f"test-results/quality-shard-{shard_index}/manifest.json").exists()


@pytest.mark.parametrize("exit_code", [0, 7])
def test_failed_or_noop_pytest_cannot_publish_a_success_manifest(project, monkeypatch, exit_code):
    for key, value in {**CONTEXT, shards.SHARD_ENV: "1", shards.COUNT_ENV: "8"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(shards, "PROGRESS_BOUNDARY_CASES", {})
    monkeypatch.setattr(shards.subprocess, "run", lambda *_args, **_kwargs: subprocess.CompletedProcess([], exit_code))
    if exit_code:
        assert shards.run_shard(project, ARGUMENTS) == exit_code
    else:
        with pytest.raises(ValueError, match="fresh coverage"):
            shards.run_shard(project, ARGUMENTS)
    assert not (project / "test-results/quality-shard-1/manifest.json").exists()
