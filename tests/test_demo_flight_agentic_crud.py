"""Controller integration coverage against a copied synthetic Global Flight Atlas workspace.

Code version: v1.3.0-codex.0
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent

import pytest

from app.core.computer_use_agent import ComputerUseSettings
from app.core.workspace.controller import WorkspaceController


DEMO_FLIGHT_FILES = (
    "README.md",
    "app.js",
    "geometry-worker.js",
    "favicon.svg",
    "index.html",
    "serve.py",
    "styles.css",
    "test_verify.py",
    "verify.py",
    "assets/blender/Season2026.blend",
    "assets/blender/Season2026.manifest.json",
)


def _demo_flight_hashes(root: Path) -> dict[str, str]:
    """Return deterministic digests for every immutable demo source copied into a test."""
    return {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in DEMO_FLIGHT_FILES
    }


@pytest.fixture
def demo_flight_root(tmp_path: Path) -> Path:
    """Create an immutable source project separate from the controller's working copy."""
    root = tmp_path / "source"
    assets = root / "assets" / "blender"
    assets.mkdir(parents=True)
    model = b"synthetic flight model\x00\x01\xff"
    (assets / "Season2026.blend").write_bytes(model)
    files = {
        "assets/blender/Season2026.manifest.json": json.dumps({
            "name": "Season2026.blend", "sha256": hashlib.sha256(model).hexdigest(),
        }),
        "README.md": "# Global Flight Atlas\nA production-oriented route viewer.\n",
        "index.html": """
            <!doctype html>
            <html lang="en">
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>Global Flight Atlas</title>
            <link rel="icon" href="favicon.svg">
            <link rel="stylesheet" href="styles.css">
            <script defer src="geometry-worker.js"></script>
            <script defer src="app.js"></script>
            <main><h1>Global Flight Atlas</h1><output></output></main>
            </html>
        """,
        "styles.css": ":root { --blue: #0055cc; } main { color: var(--blue); }",
        "favicon.svg": (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8">'
            '<circle cx="4" cy="4" r="3" fill="#0055cc"/></svg>'
        ),
        "geometry-worker.js": "function route(cities) { return cities.join(' to '); }",
        "app.js": """
            const output = document.querySelector('main output');
            output.textContent = route(['Harbor', 'Summit']);
            output.dataset.ready = 'true';
        """,
        "serve.py": "from http.server import SimpleHTTPRequestHandler as Handler\n",
        "verify.py": """
            from hashlib import sha256
            import json
            from pathlib import Path

            def check_model():
                assets = Path("assets/blender")
                manifest = json.loads((assets / "Season2026.manifest.json").read_text())
                model = (assets / manifest["name"]).read_bytes()
                return sha256(model).hexdigest() == manifest["sha256"]
        """,
        "test_verify.py": """
            from pathlib import Path
            import unittest
            from verify import check_model

            class FlightAtlasTests(unittest.TestCase):
                def test_project(self):
                    self.assertTrue(check_model())
                    self.assertIn("agent-verified", Path("README.md").read_text())
                    self.assertIn("--blue: #0055cc;", Path("styles.css").read_text())
                    self.assertFalse(Path("agentic-evidence.txt").exists())
        """,
    }
    for name, content in files.items():
        (root / name).write_text(dedent(content).lstrip(), encoding="utf-8", newline="\n")
    assert {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} == set(
        DEMO_FLIGHT_FILES
    )
    return root


@pytest.mark.integration
def test_copied_demo_flight_supports_safe_agentic_crud_and_cold_verification(
    demo_flight_root: Path, tmp_path: Path,
) -> None:
    """Exercise the controller end-to-end on a private copy of the synthetic project."""
    source_hashes = _demo_flight_hashes(demo_flight_root)

    with TemporaryDirectory(prefix="demo-flight-agentic-") as raw_workspace:
        workspace = Path(raw_workspace) / "demo_flight"
        workspace.mkdir()
        for name in DEMO_FLIGHT_FILES:
            target = workspace / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(demo_flight_root / name, target)
        assert _demo_flight_hashes(workspace) == source_hashes

        controller = WorkspaceController(
            workspace,
            ComputerUseSettings(
                workspace_path=str(workspace),
                command_timeout_seconds=30,
            ),
            lambda: False,
            compute_job_runtime_root=tmp_path / "runtime",
        )

        listed = controller.execute({"action": "list", "path": ".", "depth": 3})
        assert listed["ok"]
        assert set(DEMO_FLIGHT_FILES).issubset(set(listed["entries"]))

        readme = controller.execute({"action": "read", "path": "README.md"})
        assert readme["ok"]
        assert readme["sha256"] == source_hashes["README.md"]
        assert "Global Flight Atlas" in readme["content"]

        replaced = controller.execute(
            {
                "action": "replace",
                "path": "README.md",
                "old": "production-oriented",
                "new": "agent-verified",
            }
        )
        assert re.fullmatch(
            r"\.README\.md\.agent-backup-[0-9a-f]{16}\.tmp", replaced["recovery_path"]
        )
        backup = workspace / replaced["recovery_path"]
        assert hashlib.sha256(backup.read_bytes()).hexdigest() == source_hashes["README.md"]
        assert replaced == {
            "ok": True,
            "action": "replace",
            "path": "README.md",
            "changed_characters": -5,
            "recovery_path": backup.name,
        }

        styles = controller.execute({"action": "read", "path": "styles.css"})
        assert styles["ok"]
        assert "--blue: #0055cc;" in styles["content"]
        changed_styles = controller.execute(
            {
                "action": "replace",
                "path": "styles.css",
                "old": "--blue: #0055cc;",
                "new": "--blue: #0055cd;",
            }
        )
        assert changed_styles["ok"]
        restored_styles = controller.execute(
            {
                "action": "replace",
                "path": "styles.css",
                "old": "--blue: #0055cd;",
                "new": "--blue: #0055cc;",
            }
        )
        assert restored_styles["ok"]
        assert _demo_flight_hashes(workspace)["styles.css"] == source_hashes["styles.css"]

        written = controller.execute(
            {
                "action": "write",
                "path": "agentic-evidence.txt",
                "content": "Temporary controller evidence only.\n",
            }
        )
        assert written["ok"]
        evidence = controller.execute({"action": "read", "path": "agentic-evidence.txt"})
        assert evidence["ok"]
        assert re.fullmatch(r"[0-9a-f]{64}", str(evidence["sha256"]))

        rejected_delete = controller.execute(
            {
                "action": "delete",
                "path": "agentic-evidence.txt",
                "expected_sha256": "0" * 64,
            }
        )
        assert not rejected_delete["ok"]
        assert "SHA-256" in rejected_delete["error"]

        deleted = controller.execute(
            {
                "action": "delete",
                "path": "agentic-evidence.txt",
                "expected_sha256": evidence["sha256"],
            }
        )
        assert deleted == {
            "ok": True,
            "action": "delete",
            "path": "agentic-evidence.txt",
            "deleted_bytes": len("Temporary controller evidence only.\n".encode()),
        }
        assert not (workspace / "agentic-evidence.txt").exists()

        verification_command = (
            "py -3 -m unittest -v test_verify.py"
            if sys.platform == "win32"
            else "python3 -m unittest -v test_verify.py"
        )
        verification = controller.execute(
            {
                "action": "run",
                "command": verification_command,
            }
        )
        assert verification["ok"], verification["output"]
        assert verification["exit_code"] == 0
        assert not verification["mutated_workspace"]
        assert "OK" in verification["output"]

        browser_acceptance = controller.execute(
            {
                "action": "browser_acceptance",
                "root": ".",
                "target": "/",
                "expected_text": ["Global Flight Atlas", "Harbor to Summit"],
                "expected_selectors": ['main output[data-ready="true"]'],
            }
        )
        assert browser_acceptance["ok"], browser_acceptance.get("error")
        assert browser_acceptance["preview"]["port"] != 8666
        assert [
            entry["viewport"]["name"]
            for entry in browser_acceptance["viewports"]
        ] == ["desktop", "narrow"]
        assert all(entry["ok"] for entry in browser_acceptance["viewports"])

        bodycheck = controller.execute({"action": "bodycheck"})
        assert bodycheck["ok"]
        assert bodycheck["verification_current"]
        assert bodycheck["bodycheck_current"]

    assert _demo_flight_hashes(demo_flight_root) == source_hashes
