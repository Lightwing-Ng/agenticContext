"""Expose metadata-only setup guidance for local Mac WeChat keys.

Code version: v1.1.0-codex.0
"""

from __future__ import annotations

import re
import sqlite3
import stat

from flask import current_app, jsonify, request

from app.core.agent import is_loopback_address
from app.core.storage import archived_account_refresh_available
from app.core.wechat_mac_refresh_source import (
    _checked_path,
    matches_native_account_directory,
)
from app.web.wechat_refresh_routes import WECHAT_REFRESH_EXTENSION


_ACCOUNT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,151}")
_READ_ERRORS = (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error)


def _valid_account(value):
    return isinstance(value, str) and _ACCOUNT.fullmatch(value) is not None


def key_guide_context(service, account_ids=(), account_id=""):
    """Inspect configured metadata for archive-validated account identifiers.

    Callers own archive scope validation. This function never opens a source
    database, returns a key reference, or starts key acquisition or a refresh.
    """
    if getattr(service, "platform", None) != "darwin":
        return None
    if account_id != "" and not _valid_account(account_id):
        return {"status": "unavailable", "account_id": ""}
    accounts = (account_id,) if account_id else tuple(dict.fromkeys(
        value for value in account_ids if _valid_account(value)
    ))
    unavailable = False
    for account in accounts:
        try:
            if service.registry.references(account):
                return {"status": "configured", "account_id": account_id}
        except _READ_ERRORS:
            unavailable = True
    return {
        "status": "unavailable" if unavailable else "missing",
        "account_id": account_id,
    }


def _directory_stamp(path, *, optional=False):
    """Fingerprint resident directory metadata without opening its contents."""
    try:
        info = _checked_path(path).lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Expected a native source directory.")
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _native_source_status(registry, account_id):
    """Find a unique cached message directory for the verified archive account."""
    try:
        root = registry.native_root
        root_stamp = _directory_stamp(root, optional=True)
        if root_stamp is None:
            return {"account_id": account_id, "status": "source-missing"}

        directories = {root: root_stamp}
        candidates = []
        for candidate in root.iterdir():
            name = candidate.name
            if not matches_native_account_directory(account_id, name):
                continue
            storage_directory = candidate / "db_storage"
            message_directory = storage_directory / "message"
            directories[candidate] = _directory_stamp(candidate)
            directories[storage_directory] = _directory_stamp(storage_directory, optional=True)
            directories[message_directory] = _directory_stamp(message_directory, optional=True)
            if registry.message_databases(name):
                candidates.append(name)

        if any(_directory_stamp(path, optional=True) != before
               for path, before in directories.items()):
            return {"account_id": account_id, "status": "unavailable"}
    except _READ_ERRORS:
        return {"account_id": account_id, "status": "unavailable"}

    if len(candidates) == 1:
        return {"account_id": account_id, "status": "source-ready", "directory": candidates[0]}
    return {
        "account_id": account_id,
        "status": "source-ambiguous" if candidates else "source-missing",
    }


def _response(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    response.cache_control.no_store = True
    return response


def register_wechat_key_guide_routes(blueprint):
    """Recheck key configuration or local source metadata for one archive account."""

    @blueprint.get("/api/browser/wechat/key-setup")
    def browser_wechat_key_setup():
        if not is_loopback_address(request.remote_addr):
            return _response({"error": "Check WeChat key setup on this computer."}, 403)
        origin = request.headers.get("Origin")
        if (
            request.headers.get("Sec-Fetch-Site") not in {None, "none", "same-origin"}
            or origin is not None and origin != f"{request.scheme}://{request.host}"
        ):
            return _response({"error": "Check WeChat key setup from this page."}, 403)
        accounts = request.args.getlist("account_id")
        checks = request.args.getlist("check")
        if (
            set(request.args) - {"account_id", "check"}
            or len(accounts) > 1
            or checks not in ([], ["source"])
        ):
            return _response({"error": "Choose one WeChat account."}, 400)
        account_id = accounts[0] if accounts else ""
        if account_id and not _valid_account(account_id):
            return _response({"error": "Choose one WeChat account."}, 400)
        service = current_app.extensions[WECHAT_REFRESH_EXTENSION]
        if getattr(service, "platform", None) != "darwin":
            return _response({"status": "unavailable", "account_id": ""}, 409)
        if not account_id:
            return _response({"status": "select-account", "account_id": ""})
        try:
            known_account = archived_account_refresh_available(service.root, account_id)
        except _READ_ERRORS:
            return _response({"error": "WeChat key setup is temporarily unavailable."}, 503)
        if not known_account:
            return _response({"error": "This WeChat account is unavailable."}, 404)
        if checks:
            return _response(_native_source_status(service.registry, account_id))
        return _response(key_guide_context(service, account_id=account_id))
