"""Keep first-use WeChat key guidance local, scoped, and free of credentials.

Code version: v1.1.0-codex.0
"""

from types import SimpleNamespace
from unittest.mock import Mock
import sqlite3

from flask import Blueprint, Flask
import pytest

from app.core.wechat_mac_refresh_source import KeyRegistry
from app.web import wechat_key_guide as guide
from app.web.wechat_refresh_routes import WECHAT_REFRESH_EXTENSION


ACCOUNT = "wxid_setup_account"
SECOND_ACCOUNT = "wxid_second_account"
ENDPOINT = "/api/browser/wechat/key-setup"
PRIVATE_VALUE = "/private/key-must-never-appear"


@pytest.fixture
def service():
    return SimpleNamespace(
        platform="darwin",
        root=PRIVATE_VALUE,
        registry=SimpleNamespace(references=Mock(return_value=[])),
    )


@pytest.mark.parametrize("configured", [False, True])
def test_selected_account_reads_metadata_only_and_returns_no_references(service, configured):
    service.registry.references.return_value = [PRIVATE_VALUE] if configured else []
    assert guide.key_guide_context(service, account_id=ACCOUNT) == {
        "status": "configured" if configured else "missing", "account_id": ACCOUNT,
    }
    service.registry.references.assert_called_once_with(ACCOUNT)


@pytest.mark.parametrize("error", [OSError, ValueError, TypeError, RuntimeError, sqlite3.Error])
def test_unreadable_registry_is_unavailable_instead_of_missing(service, error):
    service.registry.references.side_effect = error(PRIVATE_VALUE)
    assert guide.key_guide_context(service, account_id=ACCOUNT) == {
        "status": "unavailable", "account_id": ACCOUNT,
    }


def test_overview_accepts_any_configured_account_without_selecting_it(service):
    service.registry.references.side_effect = [ValueError(PRIVATE_VALUE), [PRIVATE_VALUE]]
    assert guide.key_guide_context(service, [ACCOUNT, ACCOUNT, SECOND_ACCOUNT]) == {
        "status": "configured", "account_id": "",
    }
    assert [call.args for call in service.registry.references.call_args_list] == [
        (ACCOUNT,), (SECOND_ACCOUNT,),
    ]


def test_empty_overview_guides_first_setup_without_reading_keys(service):
    assert guide.key_guide_context(service) == {"status": "missing", "account_id": ""}
    service.registry.references.assert_not_called()


@pytest.mark.parametrize("account_id", ["../private", None, 0])
def test_invalid_context_account_never_reaches_registry(service, account_id):
    assert guide.key_guide_context(service, account_id=account_id) == {
        "status": "unavailable", "account_id": "",
    }
    service.registry.references.assert_not_called()


def test_overview_with_one_unreadable_account_does_not_claim_first_setup(service):
    service.registry.references.side_effect = [[], ValueError(PRIVATE_VALUE)]
    assert guide.key_guide_context(service, [ACCOUNT, SECOND_ACCOUNT]) == {
        "status": "unavailable", "account_id": "",
    }


def test_selected_account_does_not_use_other_accounts_configuration(service):
    assert guide.key_guide_context(service, [SECOND_ACCOUNT], ACCOUNT) == {
        "status": "missing", "account_id": ACCOUNT,
    }
    service.registry.references.assert_called_once_with(ACCOUNT)


def test_nonmac_context_has_no_guide_or_registry_read(service):
    service.platform = "win32"
    assert guide.key_guide_context(service, [ACCOUNT], ACCOUNT) is None
    service.registry.references.assert_not_called()


@pytest.fixture
def key_client(service, monkeypatch):
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.extensions[WECHAT_REFRESH_EXTENSION] = service
    blueprint = Blueprint("local_resources", __name__)
    guide.register_wechat_key_guide_routes(blueprint)
    app.register_blueprint(blueprint)
    archive_check = Mock(return_value=True)
    monkeypatch.setattr(guide, "archived_account_refresh_available", archive_check)
    return app.test_client(), service, archive_check


@pytest.mark.parametrize("configured", [False, True])
def test_recheck_is_scoped_noncacheable_and_allowlisted(key_client, configured):
    client, service, archive_check = key_client
    service.registry.references.return_value = [PRIVATE_VALUE] if configured else []
    response = client.get(ENDPOINT, query_string={"account_id": ACCOUNT})
    assert response.status_code == 200
    assert response.json == {
        "status": "configured" if configured else "missing", "account_id": ACCOUNT,
    }
    assert response.cache_control.no_store
    assert PRIVATE_VALUE.encode() not in response.data
    archive_check.assert_called_once_with(service.root, ACCOUNT)
    service.registry.references.assert_called_once_with(ACCOUNT)


@pytest.mark.parametrize("query", [None, {"account_id": ""}, {"check": "source"}])
def test_manual_recheck_needs_a_selected_account(key_client, query):
    client, service, archive_check = key_client
    response = client.get(ENDPOINT, query_string=query)
    assert response.status_code == 200 and response.cache_control.no_store
    assert response.json == {"status": "select-account", "account_id": ""}
    archive_check.assert_not_called()
    service.registry.references.assert_not_called()


@pytest.mark.parametrize("headers", [
    {"Origin": "https://untrusted.invalid"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
])
def test_cross_origin_recheck_never_inspects_host_configuration(key_client, headers):
    client, service, archive_check = key_client
    response = client.get(ENDPOINT, query_string={"account_id": ACCOUNT}, headers=headers)
    assert response.status_code == 403 and response.cache_control.no_store
    archive_check.assert_not_called()
    service.registry.references.assert_not_called()


def test_remote_recheck_never_inspects_host_configuration(key_client):
    client, service, archive_check = key_client
    response = client.get(ENDPOINT, query_string={"account_id": ACCOUNT},
                          environ_overrides={"REMOTE_ADDR": "192.168.1.8"})
    assert response.status_code == 403 and response.cache_control.no_store
    archive_check.assert_not_called()
    service.registry.references.assert_not_called()


@pytest.mark.parametrize("query", [
    {"account_id": "../private"},
    {"account_id": "account:wxid_setup_account"},
    {"account_id": "x" * 153},
    {"account_id": ACCOUNT, "key": "not-accepted"},
    {"account_id": ACCOUNT, "check": ""},
    {"account_id": ACCOUNT, "check": "other"},
    [("account_id", ACCOUNT), ("check", "source"), ("check", "source")],
    [("account_id", ACCOUNT), ("account_id", SECOND_ACCOUNT)],
])
def test_malformed_recheck_never_reads_archive_or_keys(key_client, query):
    client, service, archive_check = key_client
    response = client.get(ENDPOINT, query_string=query)
    assert response.status_code == 400 and response.cache_control.no_store
    archive_check.assert_not_called()
    service.registry.references.assert_not_called()


def test_unknown_account_is_rejected_before_reading_keys(key_client):
    client, service, archive_check = key_client
    archive_check.return_value = False
    response = client.get(ENDPOINT, query_string={"account_id": ACCOUNT})
    assert response.status_code == 404 and response.cache_control.no_store
    service.registry.references.assert_not_called()


def test_archive_failure_returns_only_generic_error(key_client):
    client, service, archive_check = key_client
    archive_check.side_effect = sqlite3.Error(PRIVATE_VALUE)
    response = client.get(ENDPOINT, query_string={"account_id": ACCOUNT})
    assert response.status_code == 503 and response.cache_control.no_store
    assert response.json == {"error": "WeChat key setup is temporarily unavailable."}
    service.registry.references.assert_not_called()


def test_registry_failure_returns_only_unavailable_state(key_client):
    client, service, _ = key_client
    service.registry.references.side_effect = ValueError(PRIVATE_VALUE)
    response = client.get(ENDPOINT, query_string={"account_id": ACCOUNT})
    assert response.status_code == 200 and response.cache_control.no_store
    assert response.json == {"status": "unavailable", "account_id": ACCOUNT}


def test_nonmac_recheck_does_not_read_archive_or_keys(key_client):
    client, service, archive_check = key_client
    service.platform = "linux"
    response = client.get(ENDPOINT, query_string={"account_id": ACCOUNT})
    assert response.status_code == 409 and response.cache_control.no_store
    assert response.json == {"status": "unavailable", "account_id": ""}
    archive_check.assert_not_called()
    service.registry.references.assert_not_called()


@pytest.fixture
def native_source_client(key_client, tmp_path, monkeypatch):
    client, service, archive_check = key_client
    root = tmp_path.resolve()
    registry = KeyRegistry(key_root=root / "keys", native_root=root / "native")
    monkeypatch.setattr(registry, "references", Mock(side_effect=AssertionError("Key registry read")))
    service.registry = registry
    return client, registry, archive_check


def _make_shard(registry, directory):
    shard = registry.native_root / directory / "db_storage/message/message_0.db"
    shard.parent.mkdir(parents=True)
    shard.write_bytes(b"Synthetic unreadable database")
    return shard


def _check_native_source(client, account=ACCOUNT, **request_args):
    return client.get(
        ENDPOINT,
        query_string={"account_id": account, "check": "source"},
        **request_args,
    )


def test_native_source_check_returns_only_the_matching_basename(native_source_client):
    client, registry, archive_check = native_source_client
    directory = f"{ACCOUNT}_1a2B"
    _make_shard(registry, directory)
    _make_shard(registry, f"{ACCOUNT}_1a2bc")
    _make_shard(registry, SECOND_ACCOUNT)
    (registry.native_root / ACCOUNT).mkdir()

    response = _check_native_source(client)

    assert response.status_code == 200 and response.cache_control.no_store
    assert response.json == {
        "status": "source-ready", "account_id": ACCOUNT, "directory": directory,
    }
    archive_check.assert_called_once_with(PRIVATE_VALUE, ACCOUNT)
    registry.references.assert_not_called()


@pytest.mark.parametrize("other_account_exists", [False, True])
def test_native_source_check_treats_only_selected_message_shards_as_sources(
    native_source_client, other_account_exists,
):
    client, registry, _ = native_source_client
    if other_account_exists:
        _make_shard(registry, SECOND_ACCOUNT)
        other_database = registry.native_root / ACCOUNT / "db_storage/contact/contact.db"
        other_database.parent.mkdir(parents=True)
        other_database.touch()

    response = _check_native_source(client)

    assert response.json == {"status": "source-missing", "account_id": ACCOUNT}
    registry.references.assert_not_called()


def test_native_source_check_detects_multiple_shard_directories(native_source_client):
    client, registry, _ = native_source_client
    _make_shard(registry, ACCOUNT)
    _make_shard(registry, f"{ACCOUNT}_1234")

    response = _check_native_source(client)

    assert response.json == {"status": "source-ambiguous", "account_id": ACCOUNT}


@pytest.mark.parametrize("location", ["root", "account", "storage", "message", "shard"])
def test_native_source_check_rejects_symlinks(native_source_client, location):
    client, registry, _ = native_source_client
    shard = _make_shard(registry, ACCOUNT)
    symlink = {
        "root": registry.native_root,
        "account": shard.parents[2],
        "storage": shard.parents[1],
        "message": shard.parent,
        "shard": shard,
    }[location]
    target = symlink.rename(symlink.with_name("source-moved"))
    symlink.symlink_to(target, target_is_directory=target.is_dir())

    response = _check_native_source(client)

    assert response.json == {"status": "unavailable", "account_id": ACCOUNT}


def test_native_source_check_rejects_inventory_changes(native_source_client, monkeypatch):
    client, registry, _ = native_source_client
    shard = _make_shard(registry, ACCOUNT)
    original_inventory = registry.message_databases

    def changing_inventory(name):
        databases = original_inventory(name)
        shard.unlink()
        return databases

    monkeypatch.setattr(registry, "message_databases", changing_inventory)

    response = _check_native_source(client)

    assert response.json == {"status": "unavailable", "account_id": ACCOUNT}


def test_native_source_check_validates_archive_before_inspecting_storage(
    native_source_client, monkeypatch,
):
    client, registry, archive_check = native_source_client
    archive_check.return_value = False
    inventory = Mock()
    monkeypatch.setattr(registry, "message_databases", inventory)
    _make_shard(registry, ACCOUNT)

    response = _check_native_source(client)

    assert response.status_code == 404
    inventory.assert_not_called()
    registry.references.assert_not_called()


@pytest.mark.parametrize("request_args", [
    {"headers": {"Origin": "https://untrusted.invalid"}},
    {"environ_overrides": {"REMOTE_ADDR": "192.168.1.8"}},
])
def test_native_source_check_keeps_existing_request_boundary(native_source_client, request_args):
    client, _, archive_check = native_source_client

    response = _check_native_source(client, **request_args)

    assert response.status_code == 403 and response.cache_control.no_store
    archive_check.assert_not_called()
