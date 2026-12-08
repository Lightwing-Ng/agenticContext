"""Tie reusable WeChat account comparisons to this process's code generation.

Code version: v1.0.1-codex.0
"""

from functools import lru_cache
from hashlib import sha256
from importlib.machinery import SourceFileLoader
from importlib.util import cache_from_source, find_spec
import os
from pathlib import Path
import stat
import sys


MAX_CODE_BYTES = 32 * 1024**2
_PRESENTATION_AND_REPORTING = frozenset({
    "wechat_account_exclusions.py",
    "wechat_browser_read.py",
    "wechat_exchange_presentation.py",
    "wechat_forwarded_original_authors.py",
    "wechat_history_browser.py",
    "wechat_mac_refresh_status.py",
    "wechat_notice_history.py",
    "wechat_refresh_receipts.py",
    "wechat_session_export.py",
})
_SEPARATE_WRITERS = {"wechat_macos_bank_merge.py", "wechat_macos_baseline_copy.py"}
_SHARED_INPUTS = (
    "__init__.py", "compute_resources.py", "owner_only_files.py", "platform_lock.py",
    "windows_file_metadata.py",
)
_BACKEND_MODULES = ("compression.zstd", "_zstd")


def wechat_code_paths(directory):
    return sorted(path for path in directory.glob("wechat*.py") if path.stem.isidentifier())


def code_file_state(path):
    state = path.stat()
    if not stat.S_ISREG(state.st_mode):
        raise ValueError("WeChat code must be a regular file.")
    change_time = state.st_ctime_ns
    if os.name == "nt":
        from .windows_file_metadata import file_change_time

        change_time = file_change_time(path)
    return (state.st_dev, state.st_ino, state.st_mode, state.st_size, state.st_mtime_ns, change_time)


def code_bytes_fingerprint(paths, limit=MAX_CODE_BYTES):
    digest = sha256()
    remaining = limit
    for path in paths:
        with path.open("rb") as stream:
            data = stream.read(remaining + 1)
        if len(data) > remaining:
            raise ValueError("WeChat code exceeds its fingerprint budget.")
        remaining -= len(data)
        digest.update(path.name.encode("utf-8") + b"\0" + data + b"\0")
    return digest.hexdigest()


def _account_code_paths():
    directory = Path(__file__).resolve().parent
    excluded = _PRESENTATION_AND_REPORTING | _SEPARATE_WRITERS
    paths = [path for path in wechat_code_paths(directory) if path.name not in excluded]
    paths.extend(directory / name for name in _SHARED_INPUTS)
    return tuple(sorted(paths))


def _states(paths):
    return tuple((path, code_file_state(path)) for path in paths)


class _ReadOnlyCodeLoader(SourceFileLoader):
    def set_data(self, path, data, *, _mode=0o666):
        """Resolve bytecode as the interpreter would without writing a cache file."""


@lru_cache(maxsize=512)
def _require_matching_bytecode(source, source_state, cache, cache_state):
    loader = _ReadOnlyCodeLoader(source.stem, str(source))
    try:
        loadable = loader.get_code(source.stem)
        compiled = loader.source_to_code(source.read_bytes(), str(source))
    except (EOFError, ImportError, SyntaxError) as error:
        raise ValueError("WeChat comparison bytecode could not be verified.") from error
    if (code_file_state(source) != source_state or code_file_state(cache) != cache_state
            or loadable != compiled):
        raise ValueError("WeChat comparison bytecode does not match its source.")


def _validate_bytecode(states):
    if sys.implementation.cache_tag is None:
        return
    for source, source_state in states:
        if source.suffix != ".py":
            continue
        cache = Path(cache_from_source(str(source)))
        try:
            cache_state = code_file_state(cache)
        except FileNotFoundError:
            continue
        _require_matching_bytecode(source, source_state, cache, cache_state)


def _backend_code_paths():
    try:
        specs = [find_spec(name) for name in _BACKEND_MODULES]
    except ModuleNotFoundError:
        return ()
    if not all(spec is not None and spec.has_location for spec in specs):
        return ()
    return tuple(Path(spec.origin).resolve() for spec in specs)


def _capture_startup_generation():
    try:
        app_paths = _account_code_paths()
        backend_paths = _backend_code_paths()
        app_states, backend_states = _states(app_paths), _states(backend_paths)
        app_digest = code_bytes_fingerprint(app_paths)
        backend_digest = code_bytes_fingerprint(backend_paths)
        _validate_bytecode(app_states + backend_states)
        if _states(_account_code_paths()) == app_states and _states(backend_paths) == backend_states:
            return app_states, app_digest, backend_states, backend_digest
    except (ImportError, OSError, TypeError, ValueError):
        pass
    return None


_STARTUP_GENERATION = _capture_startup_generation()


def _backend_identity(expected, digest):
    from .wechat_wcdb import WCDBBackendUnavailableError, _zstd_backend

    try:
        backend = _zstd_backend()
    except WCDBBackendUnavailableError:
        return ("zstd-unavailable",)
    native = sys.modules.get("_zstd")
    version = getattr(backend, "zstd_version", None)
    origins = tuple(getattr(module, "__file__", None) for module in (backend, native))
    if not isinstance(version, str) or not all(isinstance(origin, str) for origin in origins):
        raise ValueError("The WCDB compression backend cannot be pinned.")
    paths = tuple(Path(origin).resolve() for origin in origins)
    if _states(paths) != expected:
        raise ValueError("The WCDB compression backend changed after process startup.")
    return ("zstd", version, digest)


def account_code_identity():
    """Return a stable code receipt pin or leave the comparison cache unavailable."""
    if _STARTUP_GENERATION is None:
        raise ValueError("The account comparison code could not be pinned at process startup.")
    app_states, app_digest, backend_states, backend_digest = _STARTUP_GENERATION
    backend = _backend_identity(backend_states, backend_digest)
    if _states(_account_code_paths()) != app_states:
        raise ValueError("The account comparison code changed after process startup.")
    _validate_bytecode(app_states + backend_states)
    return (app_digest, backend)
