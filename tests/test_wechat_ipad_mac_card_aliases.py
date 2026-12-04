"""Retain the native rich card and the original deep link after another device refreshes.

Code version: v1.0.1-codex.0
"""

from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader, select_autoescape

import pytest

from app.core import wechat_archive as archive
from app.core import wechat_ipad_supplement as ipad
from app.core.wechat_contact_analysis import message_source_location
from app.core.wechat_history_browser import query_wechat_history
from app.web.presentation import format_wechat_source_clock
from tests import test_wechat_ipad_supplement as tablet
from tests import test_wechat_macos_recovery_bank as bank


mac_archive = bank.mac_archive
bank_archive = bank.bank_archive


@pytest.fixture
def paired_cards(bank_archive):
    device = bank_archive
    device.history.with_name("contacts.sqlite3").touch()
    loose = bank._message(63, 49, resource="file", sender=bank.OWNER)
    loose.update(local_type=49, text="[App message]")
    loose["resource"] = {
        "kind": "app",
        "label": "[App message]",
        "native_time": loose["create_time"],
    }
    device.group["messages"].append(loose)
    bank._publish(device)
    with closing(sqlite3.connect(device.bank_path)) as data:
        data.row_factory = sqlite3.Row
        rows = {
            server: dict(
                data.execute(
                    "SELECT m.* FROM event_keys k JOIN messages m ON m.id=k.message_id WHERE k.server_id=?",
                    (server,),
                ).fetchone()
            )
            for server in ("553", "563")
        }
    with closing(sqlite3.connect(device.history)) as base:
        base.row_factory = sqlite3.Row
        scope = dict(
            base.execute(
                "SELECT * FROM conversations WHERE id=?", (device.group_session,)
            ).fetchone()
        )
        pin = archive.wechat_history_partition_fingerprint(base)
    counterparts = {}
    with closing(sqlite3.connect(device.history.with_name(ipad.FILENAME))) as source:
        source.executescript(ipad.SCHEMA)
        source.executemany(
            "INSERT INTO archive_info VALUES(?,?)",
            (
                ("format", "1"),
                ("history_partitions_sha256", pin),
                ("baseline_sha256", "0" * 64),
            ),
        )
        tablet.insert(source, "conversations", scope)
        for server, native in rows.items():
            before = json.loads(native["provenance"])
            receipt = {
                "account_id": bank.OWNER,
                "peer_id": bank.ROOM,
                "snapshot_id": "tablet",
                "source_file": "Tablet snapshot",
            }
            proof = {
                "message_type": 49,
                "unix_timestamp": before["unix_timestamp"],
                "server_id": server,
                "ipad_supplement": receipt,
            }
            if server == "553":
                text = "[App message]"
                proof.update(
                    text_extraction_kind="resource_placeholder",
                    resource_reference={
                        "kind": "app",
                        "account_id": bank.OWNER,
                        "peer_id": bank.ROOM,
                    },
                )
            else:
                text = "Recovered quote text"
                proof.update(
                    text_extraction_kind="quoted_reply",
                    quoted_reference={"text": "Preserved quote context"},
                )
            row = {
                **native,
                "id": archive._identifier("ipad-" + server),
                "text": text,
                "search_text": text.casefold(),
                "provenance": json.dumps(proof),
            }
            tablet.insert(source, "messages", row)
            counterparts[server] = row
        source.commit()
    return device, rows, counterparts


def _timeline_reader(path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def test_whole_and_scoped_reads_keep_one_exact_rich_observation_and_both_links(
    paired_cards,
):
    device, mac, tablet_rows = paired_cards
    repository = archive.WechatArchiveRepository(device.root)
    for selected in (None, device.group_session):
        with _timeline_reader(device.history) as connection:
            conversations, timeline, status = repository._timeline_tables(
                connection,
                archive._file_identity(device.history),
                strict=True,
                conversation_id=selected,
            )
            assert status in {"ready", "absent"} and timeline == ipad.MESSAGE_TABLE
            count = connection.execute(
                "SELECT count(*) FROM " + timeline + " WHERE conversation_id=?",
                (device.group_session,),
            ).fetchone()[0]
            assert (
                count
                == connection.execute(
                    "SELECT message_count FROM " + conversations + " WHERE id=?",
                    (device.group_session,),
                ).fetchone()[0]
            )
            for server, expected in (
                ("553", mac["553"]["text"]),
                ("563", tablet_rows["563"]["text"]),
            ):
                winner, other = tablet_rows[server], mac[server]
                rows = connection.execute(
                    "SELECT * FROM " + timeline + " WHERE id IN (?,?)",
                    (winner["id"], other["id"]),
                ).fetchall()
                assert len(rows) == 1
                record = dict(rows[0])
                assert (record["id"], record["ordinal"], record["time_sort"]) == (
                    winner["id"],
                    winner["ordinal"],
                    winner["time_sort"],
                )
                assert record["text"] == expected
                ipad.mark_source_context(connection, [record])
                assert record["ipad_card_source_alias"] == other["id"]
                assert record["ipad_mac_card_union"][
                    "mac_row_sha256"
                ] == ipad.row_sha256(other)
                assert (
                    ipad.displayed_message_id(connection, other["id"]) == winner["id"]
                )
    for server in ("553", "563"):
        winner, other = tablet_rows[server], mac[server]
        preferred = message_source_location(device.root, winner["id"])
        assert preferred and preferred["anchor_id"] == "wechat_message_" + winner["id"]
        assert message_source_location(device.root, other["id"]) == preferred


@pytest.mark.parametrize(
    "field",
    [
        "sender_id",
        "direction",
        "clock",
        "peer_id",
        "account_id",
        "server_id",
        "subtype",
    ],
)
def test_partial_identity_or_conflicting_subtype_keeps_observations_separate(
    paired_cards, field
):
    device, mac, tablet_rows = paired_cards
    tablet_row = tablet_rows["553"]
    with closing(sqlite3.connect(device.history.with_name(ipad.FILENAME))) as source:
        if field in ("sender_id", "direction"):
            source.execute(
                "UPDATE messages SET " + field + "=? WHERE id=?",
                ("different", tablet_row["id"]),
            )
        else:
            proof = json.loads(tablet_row["provenance"])
            if field == "clock":
                proof["unix_timestamp"] += 1
            elif field == "subtype":
                proof["resource_reference"]["app_subtype"] = "5"
            elif field in ("peer_id", "account_id"):
                proof["ipad_supplement"][field] = "unrelated"
            else:
                proof[field] = "0"
            source.execute(
                "UPDATE messages SET provenance=? WHERE id=?",
                (json.dumps(proof), tablet_row["id"]),
            )
        source.commit()
    repository = archive.WechatArchiveRepository(device.root)
    with _timeline_reader(device.history) as connection:
        _, timeline, _ = repository._timeline_tables(
            connection,
            archive._file_identity(device.history),
            conversation_id=device.group_session,
            strict=True,
        )
        assert (
            connection.execute(
                "SELECT count(*) FROM " + timeline + " WHERE id IN (?,?)",
                (mac["553"]["id"], tablet_row["id"]),
            ).fetchone()[0]
            == 2
        )


def test_both_dom_ids_locate_the_same_rich_article(paired_cards):
    device, mac, tablet_rows = paired_cards
    page = query_wechat_history(
        device.root, session=device.group_session, persist_event_cache=False
    )
    by_id = {item.stable_id: item for item in page.items}
    environment = Environment(
        loader=FileSystemLoader("app/web/templates"),
        autoescape=select_autoescape(["html"]),
    )
    environment.filters["wechat_source_clock"] = format_wechat_source_clock
    module = environment.get_template("_wechat_browser.html").make_module(
        {"text_page": SimpleNamespace(messaging={}, session_detail=False, sessions=[])}
    )
    for server in ("553", "563"):
        winner, alias = tablet_rows[server], mac[server]
        article = BeautifulSoup(
            str(module.message_row(by_id[winner["id"]])), "html.parser"
        ).find("article")
        assert alias["id"] not in by_id
        assert article["id"] == "wechat_message_" + winner["id"]
        assert article.find(id="wechat_message_" + alias["id"]).has_attr("hidden")
        assert by_id[winner["id"]].messaging["sender_id"] == winner["sender_id"]
    assert "Recovered quote text" in by_id[tablet_rows["563"]["id"]].content_text


def test_two_ipad_identities_on_same_server_cannot_pick_an_arbitrary_winner(
    paired_cards,
):
    device, mac, tablet_rows = paired_cards
    original = tablet_rows["553"]
    duplicate = {**original, "id": archive._identifier("conflicting-second-ipad-id")}
    with closing(sqlite3.connect(device.history.with_name(ipad.FILENAME))) as source:
        tablet.insert(source, "messages", duplicate)
        source.commit()
    with _timeline_reader(device.history) as connection:
        _, timeline, _ = archive.WechatArchiveRepository(device.root)._timeline_tables(
            connection,
            archive._file_identity(device.history),
            conversation_id=device.group_session,
            strict=True,
        )
        ids = mac["553"]["id"], original["id"], duplicate["id"]
        assert (
            connection.execute(
                "SELECT count(*) FROM " + timeline + " WHERE id IN (?,?,?)", ids
            ).fetchone()[0]
            == 3
        )


def normalized_pair(paired_cards):
    device, mac, tablet_rows = paired_cards
    left, right = dict(tablet_rows["563"]), dict(mac["563"])
    original = json.loads(right["provenance"])
    left_proof = json.loads(left["provenance"])
    left_proof.pop("quoted_reference", None)
    current = {
        key: original[key]
        for key in ("macos_recovery", "message_type", "server_id", "unix_timestamp")
    }
    scope = {
        "kind": "app",
        "account_id": bank.OWNER,
        "peer_id": bank.ROOM,
        "app_subtype": "5",
    }
    return left, right, left_proof, current, scope


def test_complementary_share_title_publisher_and_sender_have_separate_source_pins(
    paired_cards,
):
    from app.core.wechat_ipad_card_union import merge_native_cards

    left, right, left_proof, current, scope = normalized_pair(paired_cards)
    for row, proof, metadata in (
        (left, left_proof, {"safe_title": "Retained tablet headline"}),
        (right, current, {"publisher_name": "Verified Mac publisher"}),
    ):
        proof.update(
            text_extraction_kind="resource_placeholder",
            resource_reference={**scope, **metadata},
        )
        row.update(text="[App message]", provenance=json.dumps(proof))
    left.update(sender_id="", sender_label="Unknown sender", ordinal=230)
    right["sender_label"] = "Verified author"
    merged = merge_native_cards(left, right, bank.OWNER, bank.ROOM, "563")
    effective = json.loads(merged["provenance"])
    assert (merged["id"], merged["ordinal"]) == (left["id"], left["ordinal"])
    assert (merged["sender_id"], merged["sender_label"]) == (
        right["sender_id"],
        right["sender_label"],
    )
    assert effective["resource_reference"] == {
        **scope,
        "safe_title": "Retained tablet headline",
        "publisher_name": "Verified Mac publisher",
    }
    assert effective["ipad_mac_card_union"]["ipad_row_sha256"] == ipad.row_sha256(left)
    assert effective["ipad_mac_card_union"]["mac_row_sha256"] == ipad.row_sha256(right)
    current["resource_reference"]["safe_title"] = "Conflicting headline"
    right["provenance"] = json.dumps(current)
    assert merge_native_cards(left, right, bank.OWNER, bank.ROOM, "563") is None


def test_complementary_native_quote_roles_preserve_both_bodies(paired_cards):
    from app.core.wechat_ipad_card_union import merge_native_cards
    from app.core.wechat_text import extract_wechat_text

    left, right, left_proof, current, _scope = normalized_pair(paired_cards)
    tree = extract_wechat_text(
        49,
        "<msg><appmsg><type>57</type><title>Literal reply</title>"
        "<refermsg><type>1</type><svrid>83</svrid><fromusr>original-author</fromusr>"
        "<content>Literal earlier quote</content></refermsg></appmsg></msg>",
    )
    for row, proof, component in (
        (left, left_proof, tree["text_components"][0]),
        (right, current, tree["text_components"][1]),
    ):
        proof.update(
            text_extraction_kind="quoted_reply",
            appmsg_subtype=57,
            text_components=[component],
            quoted_reference=tree["quoted_reference"],
        )
        row.update(text=component["text"], provenance=json.dumps(proof))
    merged = merge_native_cards(left, right, bank.OWNER, bank.ROOM, "563")
    assert merged["text"] == tree["text"]
    effective = json.loads(merged["provenance"])
    assert effective["text_components"] == tree["text_components"]
    assert effective["quoted_reference"] == tree["quoted_reference"]
    current["text_components"][0] = {
        **current["text_components"][0],
        "kind": "reply_text",
    }
    right["provenance"] = json.dumps(current)
    assert merge_native_cards(left, right, bank.OWNER, bank.ROOM, "563") is None


@pytest.mark.parametrize("has_reply", [False, True])
def test_mac_native_reply_never_inherits_an_independent_ipad_search_string(
    paired_cards,
    has_reply,
):
    from app.core.wechat_ipad_card_union import merge_native_cards
    from app.core.wechat_text import extract_wechat_text, native_components_text

    left, right, old, native, _scope = normalized_pair(paired_cards)
    tree = extract_wechat_text(
        49,
        "<msg><appmsg><type>57</type><title>Actual Mac reply</title>"
        "<refermsg><type>1</type><svrid>83</svrid><fromusr>original-author</fromusr>"
        "<content>Verified quoted body</content></refermsg></appmsg></msg>",
    )
    old.update(
        text_extraction_kind="quoted_reply",
        appmsg_subtype=57,
        native_card_witness={
            "index_only_reply": True,
            "indexed_display_text": "Independent search hit",
        },
        text_components=[{"kind": "reply_text", "text": "Independent search hit"}],
        quoted_reference={"content_unavailable": True},
    )
    components = tree["text_components"] if has_reply else tree["text_components"][1:]
    body = native_components_text(components)
    native.update(
        text_extraction_kind="quoted_reply",
        appmsg_subtype=57,
        quoted_reference=tree["quoted_reference"],
        text_components=components,
    )
    left.update(
        text="Independent search hit",
        search_text="independent search hit",
        provenance=json.dumps(old),
    )
    right.update(text=body, provenance=json.dumps(native))
    merged = merge_native_cards(left, right, bank.OWNER, bank.ROOM, "563")
    assert merged["text"] == body
    source = json.loads(merged["provenance"])
    assert source["text_components"] == components
    assert source["native_card_witness"] == {
        "index_only_reply": not has_reply,
        "indexed_display_text": "Independent search hit",
    }
    assert "search hit" in merged["search_text"]
