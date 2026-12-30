"""Validate installed distributions against the project's declared constraints.

Code version: v1.2.1-codex.0
"""

import os
import sys

# Only use built-in or frozen modules until the caller's relative search
# paths are out of the way. Even argparse can otherwise load caller code
# before we learn the requirements directory and restart there.
if __name__ == "__main__":
    _launch_paths = sys.path.copy()
    if not sys.flags.safe_path:
        sys.path.pop(0)
    if not sys.flags.ignore_environment and os.environ.get("PYTHONPATH"):
        _relative_paths = {
            os.path.normcase(os.path.abspath(entry))
            for entry in os.environ["PYTHONPATH"].split(os.pathsep)
            if not os.path.isabs(entry)
        }
        sys.path[:] = [
            path for path in sys.path
            if os.path.normcase(os.path.abspath(path)) not in _relative_paths
        ]

import argparse
import base64
import csv
import hashlib
from importlib import metadata
from importlib.machinery import all_suffixes
from importlib.util import find_spec
import io
from pathlib import Path
import subprocess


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
IMPORT_ALIASES = {"pillow": "PIL", "beautifulsoup4": "bs4", "markdown-it-py": "markdown_it"}

_IMPORT_PROBE = """
import importlib
import os
import sys

name, *expected = sys.argv[1:]
sys.argv = sys.argv[:1]
module = importlib.import_module(name)
if expected:
    origin = getattr(module, "__file__", None)
    paths = [origin] if origin else list(module.__path__)
    if not paths or not all(os.path.samefile(path, expected[0]) for path in paths):
        raise SystemExit(1)
"""


def _python_command() -> list[str]:
    """Retain interpreter options that affect module discovery in child processes."""
    flags = sys.flags
    options = (
        ("-I", flags.isolated), ("-E", flags.ignore_environment), ("-s", flags.no_user_site),
        ("-S", flags.no_site), ("-P", flags.safe_path),
    )
    return [sys.executable, "-B", *(arg for arg, enabled in options if enabled)]


def _installed_record(distribution: metadata.Distribution) -> str | None:
    """Only a genuinely absent manifest permits the conventional layout fallback."""
    # PathDistribution.read_text suppresses access errors and broken links.
    # Its public locate_file resolves installation files, not metadata files.
    if not isinstance(distribution, metadata.PathDistribution) or not hasattr(distribution, "_path"):
        raise ValueError("Cannot inspect the installed metadata directory")
    info = Path(distribution._path)
    if info.suffix == ".egg-info" and info.is_file():
        return None
    manifest = info / "RECORD"
    try:
        manifest.lstat()
    except FileNotFoundError:
        return None
    if not manifest.is_file():
        raise ValueError("RECORD must resolve to a regular file")
    return manifest.read_text(encoding="utf-8")


def _record_owns(record: str, root: Path, origin: Path) -> bool:
    """Require one matching installed file and honor any recorded size and digest."""
    found = False
    basename = Path(origin.name)
    for filename, checksum, size in csv.reader(io.StringIO(record), strict=True):
        candidate = root / filename
        if Path(candidate.name) != basename or not candidate.is_file():
            continue
        if not candidate.samefile(origin):
            continue
        if found or (size and int(size) != origin.stat().st_size):
            return False
        if checksum:
            algorithm, expected = checksum.split("=", 1)
            with origin.open("rb") as stream:
                digest = hashlib.file_digest(stream, algorithm).digest()
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii") != expected:
                return False
        found = True
    return found


def _owned_origin(distribution: metadata.Distribution, module: str) -> Path | None:
    """Bind the visible top-level module to the selected distribution, without importing it."""
    spec = find_spec(module)
    if spec is None:
        return None
    root = Path(distribution.locate_file("")).resolve(strict=True)
    record = _installed_record(distribution)
    roots = {root}
    if spec.origin is None:
        # Repeated search paths can expose the same namespace directory more than once.
        locations = [Path(path) for path in spec.submodule_search_locations or ()]
        if not locations or record is None or not all(path.samefile(locations[0]) for path in locations):
            return None
        roots.update(path.parent.resolve(strict=True) for path in locations)
        origin = locations[0] / "__main__.py"
    elif spec.has_location:
        origin = Path(spec.origin)
    else:
        return None
    if not origin.is_file():
        return None
    # Resolve the file before walking up. Either the package directory or
    # the file itself can link into another distribution's installation.
    physical = origin.resolve(strict=True)
    if spec.submodule_search_locations is None:
        roots.update((origin.parent.resolve(strict=True), physical.parent))
    else:
        roots.update((origin.parent.parent.resolve(strict=True), physical.parent.parent))
        if origin.is_symlink() or origin.parent.is_symlink():
            roots.add(physical.parent)
    owners = metadata.distributions(name=distribution.name, path=sorted(map(str, roots)))
    if len(list(owners)) != 1:
        return None
    if record is not None:
        if not _record_owns(record, root, origin):
            return None
        return origin.parent if spec.origin is None else origin
    # A nested PYTHONPATH directory is not the distribution's installation root.
    for suffix in all_suffixes():
        if physical in (root / (module + suffix), root / module / ("__init__" + suffix)):
            return physical
    return None


def validate_module_imports(project_root: Path, mode: str, origins: dict[str, Path]) -> list[str]:
    """Exercise each import in a fresh process using the launch directory."""
    diagnostics = []
    for module in MODE_IMPORTS[mode]:
        command = [*_python_command(), "-c", _IMPORT_PROBE, module]
        if module in origins:
            command.append(str(origins[module]))
        try:
            result = subprocess.run(
                command,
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
    origins: dict[str, Path],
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
        name = canonicalize_name(requirement.name)
        if name not in selected_distributions:
            continue
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        try:
            distribution = metadata.distribution(requirement.name)
            installed_version = distribution.version
        except metadata.PackageNotFoundError:
            diagnostics.append(f"{requirement.name} is not installed")
            continue
        except (KeyError, OSError, ValueError):
            diagnostics.append(f"Cannot read installed metadata for {requirement.name}")
            continue
        if requirement.specifier and not requirement.specifier.contains(
            installed_version,
            prereleases=True,
        ):
            diagnostics.append(
                f"{requirement.name} {installed_version} does not satisfy "
                f"{requirement.specifier}"
            )
            continue
        module = IMPORT_ALIASES.get(name, name.replace("-", "_"))
        try:
            matches = canonicalize_name(distribution.name) == name
            origin = _owned_origin(distribution, module) if matches else None
        except (ImportError, KeyError, OSError, TypeError, ValueError, csv.Error):
            origin = None
        if origin is None:
            diagnostics.append(f"Cannot verify that {requirement.name} {installed_version} provides {module}")
        else:
            origins[module] = origin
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
    requirements = arguments.requirements.absolute()
    project_root = requirements.parent
    # Python expands relative PYTHONPATH entries before running this file. Start
    # in the launch directory as both resolvers do, leaving the caller untouched.
    if __name__ == "__main__" and project_root.is_dir() and not project_root.samefile(Path.cwd()):
        command = [
            *_python_command(), str(Path(__file__).absolute()), arguments.mode, str(requirements),
        ]
        if arguments.check_imports:
            command.append("--check-imports")
        return subprocess.run(command, cwd=project_root, check=False).returncode
    # File execution prepends scripts/ instead of the launch directory. Replace
    # only Python's implicit entry, preserving PYTHONPATH and safe-path mode.
    if __name__ == "__main__":
        sys.path[:] = _launch_paths
        if not sys.flags.safe_path:
            sys.path[0] = str(project_root)
    origins: dict[str, Path] = {}
    diagnostics = validate_installed_requirements(requirements, arguments.mode, origins)
    if not diagnostics and arguments.check_imports:
        diagnostics = validate_module_imports(project_root, arguments.mode, origins)
    if not diagnostics:
        return 0
    for diagnostic in diagnostics:
        print(diagnostic, file=sys.stderr)
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        sys.path[:] = _launch_paths
