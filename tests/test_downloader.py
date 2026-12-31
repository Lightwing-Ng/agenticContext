"""Tests for yt-dlp output classification and retry boundaries.

Code version: v1.4.6-codex.0
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.cache_catalog import LocalTweetCacheIndex
from app.core.config import CrawlConfig
from app.core.downloader import (
    MEDIA_MARKER_PREFIX,
    METADATA_MARKER_PREFIX,
    YtDlpInterrupted,
    build_cookies_from_browser_arg,
    count_downloaded_media_types,
    discard_oversized_downloads,
    ensure_yt_dlp_available,
    resolve_yt_dlp_command,
    is_existing_file_conflict,
    is_missing_media_skip_output,
    is_max_file_size_skip_output,
    is_not_found_skip_output,
    is_successful_skip_output,
    is_suspended_skip_output,
    is_transient_retryable_output,
    is_unsupported_external_url_skip_output,
    parse_downloaded_paths,
    parse_download_metadata,
    metadata_for_downloaded_path,
    download_tweet_media,
    run_yt_dlp_with_retries,
)
from app.core.state import TaskState


@pytest.mark.parametrize("resolve", [resolve_yt_dlp_command, ensure_yt_dlp_available])
@pytest.mark.parametrize("windows,executable,invocation", [
    (True, r"C:\Project's Env\Scripts\python.exe", "& $env:AGENTIC_CONTEXT_PYTHON"),
    (False, "/Project Env/bin/python", '"$AGENTIC_CONTEXT_PYTHON"'),
])
def test_missing_downloader_recommends_the_probed_python(resolve, windows, executable, invocation):
    with (
        patch("app.core.downloader.sys.executable", executable),
        patch("app.core.downloader.subprocess.run") as probe,
        patch("app.core.downloader.shutil.which", return_value=None),
        patch("app.core.downloader.is_windows_host", return_value=windows),
        pytest.raises(RuntimeError) as error,
    ):
        probe.return_value.returncode = 1
        resolve()
    assert probe.call_args.args[0] == [executable, "-m", "yt_dlp", "--version"]
    message = str(error.value)
    assert "Project" not in message
    assert "project root" in message and "same Python" in message
    assert f"{invocation} -m pip install -r requirements.txt" in message


@pytest.mark.parametrize("failure,expected", [
    (subprocess.TimeoutExpired("private-path", 2.5), "timed out after 2.5 seconds"),
    (PermissionError("private-path"), "could not start"),
])
def test_downloader_probe_reports_safe_diagnostics(failure, expected):
    with (
        patch("app.core.downloader.YT_DLP_VERSION_TIMEOUT_SECONDS", 2.5),
        patch("app.core.downloader.subprocess.run", side_effect=failure) as probe,
        patch("app.core.downloader.shutil.which", return_value=None),
        pytest.raises(RuntimeError, match=expected) as error,
    ):
        ensure_yt_dlp_available()
    assert probe.call_args.kwargs["timeout"] == 2.5
    assert "private-path" not in str(error.value)


def test_missing_downloader_module_can_use_standalone_binary():
    with (
        patch("app.core.downloader.subprocess.run") as probe,
        patch("app.core.downloader.shutil.which", return_value="/synthetic/yt-dlp"),
    ):
        probe.return_value.returncode = 1
        assert ensure_yt_dlp_available() == ["/synthetic/yt-dlp"]


def test_output_parsing_counts_media_and_classifies_skips(tmp_path) -> None:
    expected = [tmp_path / name for name in ("photo.JPG", "video.mp4", "unknown.txt")]
    output = "\n".join(
        [
            "ordinary output",
            *(f"{MEDIA_MARKER_PREFIX}{path}" for path in expected),
        ]
    )

    paths = parse_downloaded_paths(output)

    assert paths == expected
    assert count_downloaded_media_types(paths) == (1, 1)
    assert is_successful_skip_output("[download] file already exists")
    assert is_missing_media_skip_output("No video could be found in this tweet")
    assert is_not_found_skip_output("HTTP Error 404")
    assert is_suspended_skip_output("account: suspended")
    assert is_existing_file_conflict("unable to rename because the file exists")
    assert is_max_file_size_skip_output("File is larger than max-filesize")


def test_output_parsing_matches_metadata_without_json_sidecars(tmp_path) -> None:
    media_path = tmp_path / "demo" / "123" / "123.jpg"
    metadata = {
        "filepath": str(media_path),
        "display_id": "123",
        "title": "Cached post",
        "webpage_url": "https://x.com/demo/status/123",
    }
    output = f"{METADATA_MARKER_PREFIX}{json.dumps(metadata)}"

    rows = parse_download_metadata(output)

    assert rows == [metadata]
    assert metadata_for_downloaded_path(media_path, rows) == metadata


def test_discard_oversized_downloads_removes_only_files_above_limit(tmp_path) -> None:
    small_path = tmp_path / "small.jpg"
    large_path = tmp_path / "large.mp4"
    small_path.write_bytes(b"small")
    large_path.write_bytes(b"large-file")

    accepted, oversized = discard_oversized_downloads([small_path, large_path], max_file_size_bytes=5)

    assert accepted == [small_path]
    assert oversized == [large_path]
    assert small_path.exists()
    assert not large_path.exists()


def test_download_tweet_media_passes_the_universal_size_limit_to_yt_dlp(tmp_path) -> None:
    config = CrawlConfig(max_media_file_size_mib=1, x_browser="safari")
    state = TaskState("test")
    oversized_result = subprocess.CompletedProcess(
        ["yt-dlp"],
        1,
        stdout="",
        stderr="File is larger than max-filesize (2097152 bytes > 1048576 bytes).",
    )

    with patch("app.core.downloader.ensure_yt_dlp_available", return_value=["yt-dlp"]), patch(
        "app.core.downloader.build_cookies_from_browser_arg", return_value="safari"
    ), patch("app.core.downloader.run_yt_dlp_with_retries", return_value=oversized_result) as run_yt_dlp:
        result = download_tweet_media(
            "https://x.com/demo/status/1",
            tmp_path / "x",
            config,
            state,
        )

    command = run_yt_dlp.call_args.args[0]
    limit_index = command.index("--max-filesize")
    assert command[limit_index + 1] == str(1 * 1024 * 1024)
    assert "--write-info-json" not in command
    assert f"after_move:{METADATA_MARKER_PREFIX}%()j" in command
    assert result.skipped
    assert result.skipped_oversized_media_count == 1


def test_external_url_classifier_does_not_skip_native_x_urls() -> None:
    assert is_unsupported_external_url_skip_output("Unsupported URL: https://example.com/video")
    assert not is_unsupported_external_url_skip_output("Unsupported URL: https://x.com/user/status/1")


def test_browser_cookie_arguments_follow_selected_browser() -> None:
    chrome_argument = build_cookies_from_browser_arg(CrawlConfig(x_browser="chrome"))
    assert chrome_argument.startswith("chrome:")
    assert build_cookies_from_browser_arg(CrawlConfig(x_browser="safari")) == "safari"
    with pytest.raises(RuntimeError, match="Unsupported X browser"):
        build_cookies_from_browser_arg(CrawlConfig(x_browser="firefox"))


def test_safari_cookie_source_is_independent_of_host_browser_registry(monkeypatch) -> None:
    """Keep yt-dlp's Safari cookie source portable across CI host platforms."""
    monkeypatch.setattr("app.core.downloader.browser_descriptors", lambda _config: {})

    assert build_cookies_from_browser_arg(CrawlConfig(x_browser="safari")) == "safari"


@pytest.mark.parametrize("failure_output", [
    "timed out",
    "ERROR: The downloaded file is empty",
    "ERROR: [SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol",
])
def test_retryable_yt_dlp_failure_retries_then_returns_success(
    tmp_path: Path,
    monkeypatch,
    failure_output: str,
) -> None:
    attempts_path = tmp_path / "attempts.txt"
    script_path = tmp_path / "fake_yt_dlp.py"
    script_path.write_text(
        "import pathlib, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "count = int(path.read_text()) + 1 if path.exists() else 1\n"
        "path.write_text(str(count))\n"
        "if count == 1:\n"
        f"    print({failure_output!r}, file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print('done')\n"
    )
    monkeypatch.setattr("app.core.downloader.DOWNLOAD_RETRY_DELAY_SECONDS", 0.01)

    result = run_yt_dlp_with_retries(
        [sys.executable, str(script_path), str(attempts_path)],
        "https://x.com/demo/status/1",
        timeout_seconds=10,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "done"
    assert attempts_path.read_text() == "2"


@pytest.mark.parametrize("failure_output", ["HTTP Error 404", "ERROR: The metadata file is empty"])
def test_non_retryable_yt_dlp_failure_does_not_retry(tmp_path: Path, failure_output: str) -> None:
    attempts_path = tmp_path / "attempts.txt"
    script_path = tmp_path / "fake_yt_dlp.py"
    script_path.write_text(
        "import pathlib, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "count = int(path.read_text()) + 1 if path.exists() else 1\n"
        "path.write_text(str(count))\n"
        f"print({failure_output!r}, file=sys.stderr)\n"
        "sys.exit(1)\n"
    )

    result = run_yt_dlp_with_retries(
        [sys.executable, str(script_path), str(attempts_path)],
        "https://x.com/demo/status/1",
        timeout_seconds=10,
    )

    assert result.returncode == 1
    assert attempts_path.read_text() == "1"
    assert not is_transient_retryable_output(result.stderr)


def test_streamed_yt_dlp_stdout_is_consumed_before_exit_without_losing_retry_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = tmp_path / "received"
    script = "\n".join((
        "import pathlib, sys, time",
        "received = pathlib.Path(sys.argv[1])",
        "if not received.exists():",
        "    print('progress:512', flush=True)",
        "    while not received.exists(): time.sleep(0.01)",
        "    print('first attempt diagnostic')",
        "    print('timed out', file=sys.stderr)",
        "    sys.exit(1)",
        "print('progress:128', flush=True)",
        "print('second attempt diagnostic')",
    ))
    events = []

    def consume_stdout(line: str) -> bool:
        if not line.startswith("progress:"):
            return False
        events.append(line)
        received.touch()
        return True

    monkeypatch.setattr("app.core.downloader.DOWNLOAD_RETRY_DELAY_SECONDS", 0.01)
    result = run_yt_dlp_with_retries(
        [sys.executable, "-c", script, str(received)], "https://example.test/video",
        timeout_seconds=5, consume_stdout=consume_stdout, on_retry=lambda: events.append("retry"),
    )

    assert result.returncode == 0
    assert events == ["progress:512", "retry", "progress:128"]
    assert result.stdout.split() == "first attempt diagnostic second attempt diagnostic".split()
    assert not result.stderr


@pytest.mark.parametrize("reason", ["stopped", "timed_out"])
def test_streamed_yt_dlp_stdout_keeps_stop_and_deadline_boundaries(reason: str) -> None:
    events = []

    def consume_stdout(line: str) -> bool:
        events.append(line)
        return True

    with pytest.raises(YtDlpInterrupted) as error:
        run_yt_dlp_with_retries(
            [sys.executable, "-c", "import time; print('progress:512', flush=True); time.sleep(30)"],
            "https://example.test/video", timeout_seconds=1,
            should_stop=lambda: reason == "stopped" and bool(events), consume_stdout=consume_stdout,
        )

    assert error.value.reason == reason
    assert events == ["progress:512"]


@pytest.mark.parametrize("failure_output", [
    "ERROR: The downloaded file is empty",
    "ERROR: [SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol",
])
def test_persistent_retry_only_failure_exhausts_retries_without_registering_cache(
    tmp_path: Path,
    monkeypatch,
    failure_output: str,
) -> None:
    attempts_path = tmp_path / "attempts.txt"
    script_path = tmp_path / "fake_yt_dlp.py"
    script_path.write_text(
        "import pathlib, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "count = int(path.read_text()) + 1 if path.exists() else 1\n"
        "path.write_text(str(count))\n"
        f"print({failure_output!r}, file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    monkeypatch.setattr("app.core.downloader.DOWNLOAD_RETRY_DELAY_SECONDS", 0.01)
    output_dir = tmp_path / "x"
    cache = LocalTweetCacheIndex.build(output_dir)
    tweet_url = "https://x.com/demo/status/1"
    with patch(
        "app.core.downloader.ensure_yt_dlp_available",
        return_value=[sys.executable, str(script_path), str(attempts_path)],
    ), patch.object(LocalTweetCacheIndex, "register") as register, pytest.raises(RuntimeError) as error:
        download_tweet_media(
            tweet_url,
            output_dir,
            CrawlConfig(x_browser="safari"),
            TaskState("test"),
            cache_index=cache,
            timeout_seconds=10,
        )

    assert attempts_path.read_text() == "3"
    assert failure_output in str(error.value)
    assert not is_transient_retryable_output(failure_output)
    register.assert_not_called()
    assert not cache.contains_complete_cache(tweet_url)
    assert cache.claim(tweet_url)
    cache.release_claim(tweet_url)


@pytest.mark.parametrize("reason", ["stopped", "timed_out"])
def test_interrupted_yt_dlp_keeps_completed_media_and_existing_files(
    tmp_path: Path,
    reason: str,
) -> None:
    output_dir = tmp_path / "x"
    prior_path = output_dir / "prior" / "999" / "999.jpg"
    prior_path.parent.mkdir(parents=True)
    prior_path.write_bytes(b"existing cached image")
    ready_path = tmp_path / "ready.pid"
    script_path = tmp_path / "fake_yt_dlp.py"
    script_path.write_text(
        "import os, pathlib, sys, time\n"
        "root = pathlib.Path(sys.argv[1])\n"
        "ready = pathlib.Path(sys.argv[2])\n"
        "media = root / 'poster' / '123' / '123.jpg'\n"
        "media.parent.mkdir(parents=True, exist_ok=True)\n"
        "media.write_bytes(b'completed image')\n"
        "(media.parent / 'next.part').write_bytes(b'partial')\n"
        "print('__CACHELIKES_MEDIA__:' + str(media), flush=True)\n"
        "ready.write_text(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    state = TaskState("test")
    config = CrawlConfig(x_browser="safari", max_media_file_size_mib=1)
    with patch(
        "app.core.downloader.ensure_yt_dlp_available",
        return_value=[sys.executable, str(script_path), str(output_dir), str(ready_path)],
    ):
        started = time.monotonic()
        result = download_tweet_media(
            "https://x.com/poster/status/123",
            output_dir,
            config,
            state,
            should_stop=(lambda: ready_path.exists()) if reason == "stopped" else None,
            timeout_seconds=10 if reason == "stopped" else 0.5,
        )
        elapsed = time.monotonic() - started

    assert elapsed < 5
    assert result.stopped is (reason == "stopped")
    assert result.timed_out is (reason == "timed_out")
    assert result.downloaded_media_count == 1
    assert result.downloaded_image_count == 1
    assert prior_path.read_bytes() == b"existing cached image"
    assert (output_dir / "poster" / "123" / "123.jpg").read_bytes() == b"completed image"
    assert (output_dir / "poster" / "123" / "next.part").read_bytes() == b"partial"
    assert LocalTweetCacheIndex.build(output_dir).contains_complete_cache(
        "https://x.com/poster/status/123"
    )
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(int(ready_path.read_text()), 0)
