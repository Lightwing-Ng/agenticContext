"""Exercise the ownership and cancellation boundaries of completion workers.

Code version: v1.0.1-codex.0
"""

from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from contextlib import closing
import sqlite3
from threading import Event, Lock

import pytest

from app.core import wechat_secondary_completions as completion
from app.core.compute_resources import ComputeResourceSnapshot


@pytest.fixture
def pool(monkeypatch):
    class PinnedInputs:
        current = True

        def require_current(self):
            if not self.current:
                raise ValueError("Synthetic completion source changed.")

    class Executor:
        ranges = []
        failure = None
        terminated = False
        closed = False

        def submit(self, function, inputs, lower, upper):
            assert function is completion._validate_completion_range
            assert inputs is pin
            self.ranges.append((lower, upper))
            future = Future()
            if self.failure is not None:
                future.set_exception(self.failure("Synthetic worker failure."))
            return future

        def terminate_workers(self):
            self.terminated = True

        def shutdown(self):
            self.closed = True

    pin, executor = PinnedInputs(), Executor()
    resources = ComputeResourceSnapshot(4, 4, 16 * 1024**3, 3, 128 * 1024**2)
    monkeypatch.setattr(completion, "discover_compute_resources", lambda: resources)
    monkeypatch.setattr(completion, "ProcessPoolExecutor", lambda **_kwargs: executor)
    # The fake executor represents a runtime with explicit worker termination.
    completion.ProcessPoolExecutor.terminate_workers = Executor.terminate_workers
    monkeypatch.setattr(completion, "_MIN_COMPLETION_ROWS_PER_WORKER", 1)
    monkeypatch.setattr(completion, "_FULL_VALIDATION_POOL", Lock())
    monkeypatch.setattr(completion, "_VALIDATION_SHUTDOWN", Event())
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE entries (id TEXT PRIMARY KEY,operation TEXT,conversation_id TEXT,plan TEXT)"
        )
        connection.executemany(
            "INSERT INTO entries(rowid,id,operation) VALUES(?,?,'replace')", ((1, "a"), (3, "b")),
        )
        connection.execute("CREATE TABLE messages AS SELECT id FROM entries")
        completion.register_json_codec(connection)
        yield connection, pin, executor


@pytest.mark.parametrize("cause", ("shutdown", "drift"))
def test_completion_validation_terminates_inflight_processes_on_shutdown_or_drift(pool, monkeypatch, cause):
    connection, pin, executor = pool

    def change_state(_pending, *, timeout, return_when):
        assert timeout == 0.25 and return_when == completion.FIRST_COMPLETED
        if cause == "shutdown":
            completion.cancel_completion_validation_jobs()
        else:
            pin.current = False
        return set(), set()

    monkeypatch.setattr(completion, "wait", change_state)
    with pytest.raises(ValueError, match="runtime shutdown|source changed"):
        completion._validate_parallel_completion_entries(connection, pin)
    assert executor.ranges == [(1, 2), (3, 3)]
    assert executor.terminated and not executor.closed
    assert not completion._FULL_VALIDATION_POOL.locked()


@pytest.mark.parametrize("failure", (BrokenProcessPool, ValueError))
def test_full_completion_validation_retries_only_transport_failures(pool, monkeypatch, tmp_path, failure):
    connection, pin, executor = pool
    executor.failure = failure
    monkeypatch.setattr(completion, "_CompletionValidationInputs", lambda *_args: pin)
    monkeypatch.setattr(completion, "_CACHE", {})
    monkeypatch.setattr(completion, "_VALIDATING", {})
    serial = []
    monkeypatch.setattr(completion, "_validate_entries", lambda *_args, **_kwargs: serial.append(True))

    def validate():
        completion._validate_completion_catalog(
            connection, None, None, target=tmp_path / completion.FILENAME,
            history_path=tmp_path / "history.sqlite3", target_identity={}, pins={}, relocation=None,
        )

    if failure is BrokenProcessPool:
        validate()
        assert serial == [True]
        assert list(completion._CACHE.values()) == [True]
    else:
        with pytest.raises(ValueError, match="Synthetic worker failure"):
            validate()
        assert not serial and not completion._CACHE
    assert executor.terminated and not executor.closed
    assert not completion._VALIDATING
