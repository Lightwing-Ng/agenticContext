"""Verify one alternate native search-index representation with the installed ICU data.

Code version: v1.0.0-codex.0
"""

from functools import lru_cache
import hashlib
from pathlib import Path
import re
import subprocess
import unicodedata


def _identity(path):
    state = path.stat()
    return state.st_ino, state.st_size, state.st_mtime_ns


@lru_cache(maxsize=1)
def _icu_installation():
    for base in (Path("/opt/homebrew/opt/icu4c"), Path("/usr/local/opt/icu4c")):
        try:
            binary = (base / "bin/uconv").resolve(strict=True)
            version = subprocess.run([str(binary), "-V"], capture_output=True, check=True, timeout=5,
                                     env={"LC_ALL": "C"}).stdout.decode("ascii").strip()
            match = re.fullmatch(r"uconv v[0-9.]+\s+ICU ([0-9.]+)", version)
            if match is None:
                continue
            major = match[1].split(".")[0]
            libraries = [binary.parent.parent / "lib" / f"lib{name}.{major}.dylib"
                         for name in ("icui18n", "icuuc", "icudata")]
            files = [binary, *(p.resolve(strict=True) for p in libraries)]
            states = {p: _identity(p) for p in files}
            hashes = {}
            for file in files:
                with file.open("rb") as stream:
                    hashes[file.name] = hashlib.file_digest(stream, "sha256").hexdigest()
            return binary, version, states, hashes
        except (OSError, UnicodeError, subprocess.SubprocessError):
            continue
    return None


def simplified_index_reply(native, indexed):
    """Corroborate exact indexed output, keeping the native source string and both file identities."""
    if not isinstance(native, str) or not isinstance(indexed, str) or not native or not indexed:
        return None
    if len(native.encode()) > 64 * 1024 or len(indexed.encode()) > 64 * 1024:
        return None
    installation = _icu_installation()
    if not installation:
        return None
    binary, version, states, hashes = installation
    normalized = unicodedata.normalize("NFKC", native)
    if normalized == indexed:
        return None
    try:
        output = subprocess.run(
            [str(binary), "-f", "UTF-8", "-t", "UTF-8", "-x", "Traditional-Simplified"],
            input=normalized.encode(), capture_output=True, check=True, timeout=3, env={"LC_ALL": "C"},
        ).stdout
        if any(_identity(path) != state for path, state in states.items()):
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    if output != indexed.encode():
        return None
    return {"representation": "unicode_nfkc_then_icu_traditional_simplified", "matched_role": "reply_text",
            "native_text": native, "native_text_sha256": hashlib.sha256(native.encode()).hexdigest(),
            "indexed_text": indexed, "indexed_text_sha256": hashlib.sha256(output).hexdigest(),
            "normalized_native_sha256": hashlib.sha256(normalized.encode()).hexdigest(),
            "unicode_version": unicodedata.unidata_version, "icu_version": version, "icu_sha256": hashes,
            "icu_rule": "Traditional-Simplified"}
