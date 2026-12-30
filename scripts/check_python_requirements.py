"""Validate installed distributions against the project's declared constraints.

Code version: v1.1.4-codex.0
"""

from __future__ import annotations

import argparse
from importlib import metadata
from pathlib import Path
import subprocess
import sys


# Keep canonical distribution names here so version checks need only the standard library.
RUNTIME_DISTRIBUTIONS = frozenset(
    (
        "flask",
        "playwright",
        "yt-dlp",
        "pyarrow",
        "pillow",
        "markdown-it-py",
        "packaging",
        "tiktoken",
        "tzdata",
    )
)
MODE_DISTRIBUTIONS = {
    "runtime": RUNTIME_DISTRIBUTIONS,
    "test": RUNTIME_DISTRIBUTIONS | {"pytest", "beautifulsoup4"},
    "quality": RUNTIME_DISTRIBUTIONS
    | {"pip-audit", "pytest", "pytest-cov", "ruff", "beautifulsoup4"},
}

# Match the POSIX launcher's import probes, including names that differ from
# their distribution names. The setup wrapper only checks the Python version.
RUNTIME_IMPORTS = ("flask", "playwright", "yt_dlp", "pyarrow", "PIL", "markdown_it", "tiktoken")
MODE_IMPORTS = {
    "runtime": RUNTIME_IMPORTS,
    "test": (*RUNTIME_IMPORTS, "pytest", "bs4"),
    "quality": (*RUNTIME_IMPORTS, "ruff", "pytest", "pytest_cov", "bs4", "pip_audit"),
}


def validate_module_imports(project_root: Path, mode: str) -> list[str]:
    """Exercise each import in a fresh process using the launch directory."""
    diagnostics = []
    for module in MODE_IMPORTS[mode]:
        try:
            result = subprocess.run(
                [sys.executable, "-B", "-c", f"import {module}"],
                cwd=project_root, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            diagnostics.append(f"Cannot probe {module} for {mode}: {type(error).__name__}")
            break
        if result.returncode:
            diagnostics.append(f"Cannot import {module} for {mode}")
    return diagnostics


def validate_installed_requirements(
    requirements_path: Path,
    mode: str,
) -> list[str]:
    """Return deterministic diagnostics for missing or incompatible distributions."""
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name

    selected_distributions = MODE_DISTRIBUTIONS[mode]
    diagnostics: list[str] = []
    try:
        requirement_lines = requirements_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return [f"Unable to read {requirements_path}: {exc}"]

    for line_number, raw_line in enumerate(requirement_lines, start=1):
        requirement_text = raw_line.partition("#")[0].strip()
        if not requirement_text:
            continue
        try:
            requirement = Requirement(requirement_text)
        except InvalidRequirement as exc:
            diagnostics.append(
                f"Invalid requirement on line {line_number}: {exc}"
            )
            continue
        if canonicalize_name(requirement.name) not in selected_distributions:
            continue
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        try:
            installed_version = metadata.version(requirement.name)
        except metadata.PackageNotFoundError:
            diagnostics.append(f"{requirement.name} is not installed")
            continue
        if requirement.specifier and not requirement.specifier.contains(
            installed_version,
            prereleases=True,
        ):
            diagnostics.append(
                f"{requirement.name} {installed_version} does not satisfy "
                f"{requirement.specifier}"
            )
    return diagnostics


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the resolver-facing mode and requirements path."""
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=tuple(MODE_DISTRIBUTIONS))
    parser.add_argument("requirements", type=Path)
    parser.add_argument(
        "--check-imports", action="store_true",
        help="Also probe the mode's required imports from the requirements file's directory.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Print actionable version diagnostics and fail closed on any mismatch."""
    arguments = parse_args(sys.argv[1:] if argv is None else argv)
    if arguments.mode == "runtime":
        if sys.version_info[:2] < (3, 14):
            raise SystemExit("agenticContext requires Python 3.14 or newer.")
    elif sys.version_info[:2] != (3, 14):
        raise SystemExit("Tests and quality checks require Python 3.14.")
    project_root = arguments.requirements.absolute().parent
    # File execution prepends scripts/ instead of the launch directory. Replace
    # only Python's implicit entry, preserving PYTHONPATH and safe-path mode.
    if __name__ == "__main__" and not sys.flags.safe_path:
        sys.path[0] = str(project_root)
    diagnostics = validate_installed_requirements(
        arguments.requirements,
        arguments.mode,
    )
    if not diagnostics and arguments.check_imports:
        diagnostics = validate_module_imports(project_root, arguments.mode)
    if not diagnostics:
        return 0
    for diagnostic in diagnostics:
        print(diagnostic, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
