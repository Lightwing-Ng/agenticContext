"""Check summary boundary hints against the full visible timeline.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import sqlite3

import pytest

from app.core import wechat_secondary_completions as completions
from app.core.wechat_archive import WechatArchiveRepository, _file_identity
from tests import test_wechat_secondary_completions as fixtures


mac_archive = fixtures.mac_archive
bank_archive = fixtures.bank_archive
source_binding = fixtures.source_binding
witness = fixtures.witness
completion_fixture = fixtures.completion_fixture


def legacy_boundary(connection, *, newest):
    direction = " DESC" if newest else ""
    order = ",".join(column + direction for column in ("time_sort", "ordinal", "id"))
    fields = "time_sort,timestamp_value" + (",text" if newest else "")
    return connection.execute(
        "SELECT " + fields + " FROM " + completions.MESSAGE_TABLE
        + " WHERE conversation_id=? ORDER BY (time_sort>0) DESC," + order + " LIMIT 1",
        ("room",),
    ).fetchone()


@pytest.mark.parametrize("newest", [False, True])
@pytest.mark.parametrize("previous_clock", [None, -20, 0, 2, 9, 10, 11, 99])
@pytest.mark.parametrize(
    "observations",
    [
        [(0, 4, "b"), (-1, 1, "u")],
        [(10, 4, "b"), (10, 4, "a"), (10, 6, "a"), (10, 2, "c")],
        [(0, 4, "b"), (2, 1, "u"), (99, 1, "y")],
        [(9, 2, "a"), (9, 2, "a"), (11, 1, "z"), (11, 1, "z")],
        [],
    ],
)
def test_old_missing_and_stale_hints_preserve_exact_visible_boundary(
    newest, previous_clock, observations
):
    with closing(sqlite3.connect(":memory:")) as connection:
        for name in ("primary_rows", "supplemental_rows"):
            connection.execute(
                f"CREATE TABLE {name}(conversation_id, time_sort NOT NULL, ordinal, id, "
                "timestamp_value, text)"
            )
            connection.execute(f"CREATE INDEX i_{name} ON {name}(conversation_id,time_sort,ordinal,id)")
        for index, (clock, ordinal, identifier) in enumerate(observations):
            table = ("primary_rows", "supplemental_rows")[index % 2]
            connection.execute(
                f"INSERT INTO {table} VALUES(?,?,?,?,?,?)",
                ("room", clock, ordinal, identifier, str(index), "message " + str(index)),
            )
        connection.execute(
            "CREATE TEMP VIEW " + completions.MESSAGE_TABLE
            + " AS SELECT * FROM primary_rows UNION ALL SELECT * FROM supplemental_rows"
        )
        assert completions._summary_boundary(
            connection, "room", previous_clock, newest=newest,
        ) == legacy_boundary(connection, newest=newest)


def test_summary_count_keeps_duplicate_observations_in_the_visible_multiset(completion_fixture):
    fixture = completion_fixture
    fixtures._publish(fixture, fixtures._stage(fixture))
    repository = WechatArchiveRepository(fixture["root"])
    identifier = fixture["conversation"]["id"]
    with closing(completions._readonly(fixture["history"])) as connection:
        conversations, upstream, _status = repository._timeline_tables(
            connection, _file_identity(fixture["history"]), include_secondary=False, strict=True,
        )
        connection.execute("CREATE TEMP TABLE retained_rows AS SELECT * FROM " + upstream)
        connection.execute(
            "CREATE TEMP TABLE copies AS SELECT * FROM retained_rows WHERE conversation_id=? LIMIT 1",
            (identifier,),
        )
        connection.execute("UPDATE copies SET id='additional-retained-observation'")
        for _ in range(3):
            connection.execute("INSERT INTO retained_rows SELECT * FROM copies")
        summaries, messages, status = completions.attach_secondary_message_completions(
            connection, fixture["history"], conversations, "retained_rows",
        )
        assert status == "ready"
        count = connection.execute(
            "SELECT message_count FROM " + summaries + " WHERE id=?", (identifier,),
        ).fetchone()[0]
        visible = connection.execute(
            "SELECT count(*) FROM " + messages + " WHERE conversation_id=?", (identifier,),
        ).fetchone()[0]
        assert visible == count == 5
