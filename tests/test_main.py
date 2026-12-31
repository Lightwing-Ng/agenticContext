"""Focused regression tests for the application entrypoint.

Code version: v1.6.2-codex.0
"""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import types
from tests.unittest_runtime import unittest
from unittest.mock import Mock, patch

import main


class MainEntrypointTests(unittest.TestCase):
    """Validate the runtime requirement and the normal Flask configuration."""

    def test_runtime_shutdown_cancels_contact_work_before_browser_cleanup(self) -> None:
        """A reloader must release executor work before Python joins its threads."""
        events = []
        contact_analysis = types.SimpleNamespace(
            cancel_contact_analysis_jobs=lambda: events.append("contact"),
        )
        app = types.SimpleNamespace(
            extensions={"runtime_shutdown": lambda: events.append("browser")},
        )

        with patch.dict(
            sys.modules, {"app.core.wechat_contact_analysis": contact_analysis},
        ):
            main._stop_runtime_services(app)

        self.assertEqual(events, ["contact", "browser"])

    def test_contact_cancellation_failure_still_cleans_browser_owners(self) -> None:
        """A derived-cache failure cannot skip authenticated browser cleanup."""
        cancel = Mock(side_effect=RuntimeError("Derived worker unavailable"))
        runtime_shutdown = Mock()
        app = types.SimpleNamespace(extensions={"runtime_shutdown": runtime_shutdown})
        contact_analysis = types.SimpleNamespace(cancel_contact_analysis_jobs=cancel)

        with patch.dict(
            sys.modules, {"app.core.wechat_contact_analysis": contact_analysis},
        ), self.assertLogs(main.LOGGER, level="ERROR"):
            main._stop_runtime_services(app)

        cancel.assert_called_once_with()
        runtime_shutdown.assert_called_once_with()

    def test_entrypoint_cancels_completion_workers_before_browser_cleanup(self) -> None:
        events = []
        app = types.SimpleNamespace(
            extensions={"runtime_shutdown": lambda: events.append("browser")},
        )
        with patch.object(main, "__name__", "__main__"), patch.dict(sys.modules, {
            "app.core.wechat_contact_analysis": types.SimpleNamespace(),
            "app.core.wechat_secondary_completions": types.SimpleNamespace(
                cancel_completion_validation_jobs=lambda: events.append("completion"),
            ),
        }):
            main._stop_runtime_services(app)
        self.assertEqual(events, ["completion", "browser"])

    def test_serving_child_keeps_reload_without_exposing_a_debugger(self) -> None:
        """The reloader's serving child builds the app once and enables hot reload."""
        for host in ("0.0.0.0", "127.0.0.1"):
            with self.subTest(host=host):
                configure_logging = Mock()
                create_app = Mock()
                app = Mock()
                runtime_start = Mock()
                app.extensions = {"runtime_start": runtime_start}
                app.run.side_effect = lambda **_options: runtime_start.assert_called_once_with()
                create_app.return_value = app
                runtime_modules = {
                    "app.core.config": types.SimpleNamespace(DEFAULT_HOST=host, DEFAULT_PORT=8666),
                    "app.core.logging_setup": types.SimpleNamespace(configure_logging=configure_logging),
                    "app.core.version": types.SimpleNamespace(APP_VERSION="v1.4.0"),
                    "app.web.app": types.SimpleNamespace(create_app=create_app),
                }

                with patch.dict(sys.modules, runtime_modules), patch.dict(
                    os.environ, {"WERKZEUG_RUN_MAIN": "true"},
                ), patch.object(
                    main, "_install_shutdown_signal_handlers",
                ) as install_shutdown_handlers, patch.object(
                    main, "_stop_runtime_services",
                ) as stop_runtime_services:
                    main._start_web_console()

                configure_logging.assert_called_once_with("v1.4.0")
                create_app.assert_called_once_with()
                install_shutdown_handlers.assert_called_once_with(app)
                app.run.assert_called_once()
                options = app.run.call_args.kwargs
                self.assertEqual(
                    (options["host"], options["port"], options["debug"], options["threaded"]),
                    (host, 8666, False, True),
                )
                self.assertIs(options["use_debugger"], False)
                self.assertIs(options["use_reloader"], True)
                self.assertIs(app.jinja_env.auto_reload, True)
                project_root = Path(main.__file__).resolve().parent
                for directory in ("tests", "local_store"):
                    self.assertIn(str(project_root / directory / "*"), options["exclude_patterns"])
                # A reload leaves through Werkzeug, so cleanup cannot depend on signals alone.
                stop_runtime_services.assert_called_once_with(app)

    def test_reload_supervisor_never_builds_services(self) -> None:
        """Only the serving child may create the app and start the Tunnel."""
        create_app = Mock()
        runtime_modules = {
            "app.core.config": types.SimpleNamespace(DEFAULT_HOST="127.0.0.1", DEFAULT_PORT=8666),
            "app.web.app": types.SimpleNamespace(create_app=create_app),
        }
        environment = {key: value for key, value in os.environ.items() if key != "WERKZEUG_RUN_MAIN"}

        with patch.dict(sys.modules, runtime_modules), patch.dict(
            os.environ, environment, clear=True,
        ), patch.object(
            main, "_supervise_reloading_server", return_value=0,
        ) as supervise, patch.object(main, "_enable_chatgpt_tunnel") as enable_tunnel:
            with self.assertRaises(SystemExit) as raised:
                main._start_web_console()

        self.assertEqual(raised.exception.code, 0)
        supervise.assert_called_once_with("127.0.0.1", 8666)
        create_app.assert_not_called()
        enable_tunnel.assert_not_called()

    def test_archive_work_can_disable_reload_without_changing_debug_mode(self) -> None:
        app = Mock()
        runtime_modules = {
            "app.core.config": types.SimpleNamespace(DEFAULT_HOST="127.0.0.1", DEFAULT_PORT=8666),
            "app.core.logging_setup": types.SimpleNamespace(configure_logging=Mock()),
            "app.core.version": types.SimpleNamespace(APP_VERSION="v1.4.0"),
            "app.web.app": types.SimpleNamespace(create_app=Mock(return_value=app)),
        }
        with patch.dict(sys.modules, runtime_modules), patch.dict(
            os.environ, {"AGENTIC_CONTEXT_DISABLE_RELOAD": "1"}, clear=True,
        ), patch.object(
            main, "_supervise_reloading_server",
        ) as supervise, patch.object(
            main, "_install_shutdown_signal_handlers",
        ), patch.object(
            main, "_enable_chatgpt_tunnel",
        ), patch.object(
            main, "_stop_runtime_services",
        ):
            main._start_web_console()

        supervise.assert_not_called()
        app.run.assert_called_once()
        self.assertIs(app.run.call_args.kwargs["debug"], False)
        self.assertIs(app.run.call_args.kwargs["use_debugger"], False)
        self.assertIs(app.run.call_args.kwargs["use_reloader"], False)
        self.assertIs(app.jinja_env.auto_reload, True)

    @unittest.skipUnless(os.name == "posix", "POSIX signal delivery is required.")
    def test_reload_supervisor_restarts_the_child_and_waits_for_its_cleanup(self) -> None:
        """A reload respawns the child; stopping never cuts its browser cleanup short."""
        script_source = """
import os
import signal
import sys
import time
from pathlib import Path
import main

marker = Path(sys.argv[1])


def record(event):
    with marker.open("a", encoding="utf-8") as handle:
        handle.write(event + "\\n")


if os.environ.get("WERKZEUG_RUN_MAIN") != "true":
    raise SystemExit(main._supervise_reloading_server("127.0.0.1", 0))
first_launch = not marker.exists()
record("launched")
if first_launch:
    raise SystemExit(main.RELOAD_EXIT_STATUS)


def stop(signum, _frame):
    time.sleep(0.6)
    record("cleaned")
    raise SystemExit(128 + signum)


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
record("ready")
while True:
    signal.pause()
"""
        project_root = Path(__file__).resolve().parents[1]
        # A terminal interrupt reaches the whole group; termination targets the supervisor.
        for signum, whole_group in ((signal.SIGTERM, False), (signal.SIGINT, True)):
            with self.subTest(signal=signum.name), TemporaryDirectory() as temporary_directory:
                marker = Path(temporary_directory) / "events.txt"
                script = Path(temporary_directory) / "reloading_service.py"
                script.write_text(script_source, encoding="utf-8")
                process = subprocess.Popen(
                    [sys.executable, str(script), str(marker)],
                    env={**os.environ, "PYTHONPATH": str(project_root)},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        if marker.exists() and "ready" in marker.read_text(encoding="utf-8"):
                            break
                        time.sleep(0.01)
                    else:
                        self.fail("Reloaded child did not become ready.")
                    if whole_group:
                        os.killpg(process.pid, signum)
                    else:
                        os.kill(process.pid, signum)
                    stdout, stderr = process.communicate(timeout=10)
                    self.assertEqual(
                        process.returncode,
                        128 + signum,
                        f"stdout={stdout!r} stderr={stderr!r}",
                    )
                    self.assertEqual(
                        marker.read_text(encoding="utf-8").splitlines(),
                        ["launched", "launched", "ready", "cleaned"],
                    )
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)

    def test_sigterm_stops_browser_services_before_process_exit(self) -> None:
        """Normal service termination cleans Safari owners before exiting."""
        events = []
        jury_service = Mock()
        jury_service.stop_at_exit.side_effect = lambda: events.append("jury")
        agent_session_pool = Mock()
        agent_session_pool.stop_at_exit.side_effect = lambda: events.append("agent")
        app = types.SimpleNamespace(
            extensions={
                "jury_service": jury_service,
                "agent_session_pool": agent_session_pool,
            }
        )
        handlers = {}

        with patch.object(
            main.signal,
            "signal",
            side_effect=lambda signum, handler: handlers.__setitem__(signum, handler),
        ):
            main._install_shutdown_signal_handlers(app)

        with self.assertRaises(SystemExit) as raised:
            handlers[main.signal.SIGTERM](main.signal.SIGTERM, None)

        self.assertEqual(raised.exception.code, 128 + main.signal.SIGTERM)
        self.assertEqual(events, ["jury", "agent"])

    def test_sigterm_prefers_the_shared_once_only_runtime_shutdown(self) -> None:
        """Signal cleanup uses the same callback later invoked by atexit."""
        runtime_shutdown = Mock()
        jury_service = Mock()
        agent_session_pool = Mock()
        app = types.SimpleNamespace(
            extensions={
                "runtime_shutdown": runtime_shutdown,
                "jury_service": jury_service,
                "agent_session_pool": agent_session_pool,
            }
        )
        handlers = {}

        with patch.object(
            main.signal,
            "signal",
            side_effect=lambda signum, handler: handlers.__setitem__(signum, handler),
        ):
            main._install_shutdown_signal_handlers(app)

        with self.assertRaises(SystemExit):
            handlers[main.signal.SIGTERM](main.signal.SIGTERM, None)

        runtime_shutdown.assert_called_once_with()
        jury_service.stop_at_exit.assert_not_called()
        agent_session_pool.stop_at_exit.assert_not_called()

    def test_sigint_stops_browser_services_and_exits_with_interrupt_status(self) -> None:
        """Keyboard interruption cannot bypass the shared browser cleanup."""
        runtime_shutdown = Mock()
        app = types.SimpleNamespace(extensions={"runtime_shutdown": runtime_shutdown})
        handlers = {}

        with patch.object(
            main.signal,
            "signal",
            side_effect=lambda signum, handler: handlers.__setitem__(signum, handler),
        ):
            main._install_shutdown_signal_handlers(app)

        with self.assertRaises(SystemExit) as raised:
            handlers[main.signal.SIGINT](main.signal.SIGINT, None)

        self.assertEqual(raised.exception.code, 128 + main.signal.SIGINT)
        runtime_shutdown.assert_called_once_with()

    @unittest.skipUnless(os.name == "posix", "POSIX signal delivery is required.")
    def test_real_sigterm_runs_browser_cleanup_before_subprocess_exit(self) -> None:
        """The runtime entrypoint handles an actual service termination signal."""
        with TemporaryDirectory() as temporary_directory:
            marker = Path(temporary_directory) / "shutdown-events.txt"
            script = f"""
import signal
import types
from pathlib import Path
import main

marker = Path({str(marker)!r})

class Service:
    def __init__(self, label):
        self.label = label

    def stop_at_exit(self):
        with marker.open("a", encoding="utf-8") as handle:
            handle.write(self.label + "\\n")

app = types.SimpleNamespace(
    extensions={{
        "jury_service": Service("jury"),
        "agent_session_pool": Service("agent"),
    }}
)
main._install_shutdown_signal_handlers(app)
marker.write_text("ready\\n", encoding="utf-8")
while True:
    signal.pause()
"""
            process = subprocess.Popen(
                [sys.executable, "-c", script],
                cwd=Path(__file__).resolve().parents[1],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "Signal test subprocess did not become ready.")
                os.kill(process.pid, signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(
                    process.returncode,
                    128 + signal.SIGTERM,
                    f"stdout={stdout!r} stderr={stderr!r}",
                )
                self.assertEqual(
                    marker.read_text(encoding="utf-8").splitlines(),
                    ["ready", "jury", "agent"],
                )
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    @unittest.skipUnless(os.name == "posix", "POSIX signal delivery is required.")
    def test_real_sigint_runs_browser_cleanup_and_exits_with_status_130(self) -> None:
        """An actual keyboard interrupt cannot be swallowed by the Web server."""
        with TemporaryDirectory() as temporary_directory:
            marker = Path(temporary_directory) / "shutdown-events.txt"
            script = f"""
import signal
import types
from pathlib import Path
import main

marker = Path({str(marker)!r})

class Service:
    def stop_at_exit(self):
        with marker.open("a", encoding="utf-8") as handle:
            handle.write("cleaned\\n")

app = types.SimpleNamespace(extensions={{"jury_service": Service()}})
main._install_shutdown_signal_handlers(app)
marker.write_text("ready\\n", encoding="utf-8")
while True:
    signal.pause()
"""
            process = subprocess.Popen(
                [sys.executable, "-c", script],
                cwd=Path(__file__).resolve().parents[1],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "Signal test subprocess did not become ready.")
                os.kill(process.pid, signal.SIGINT)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(
                    process.returncode,
                    128 + signal.SIGINT,
                    f"stdout={stdout!r} stderr={stderr!r}",
                )
                self.assertEqual(
                    marker.read_text(encoding="utf-8").splitlines(),
                    ["ready", "cleaned"],
                )
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_main_rejects_unsupported_python_before_startup(self) -> None:
        with (
            patch.object(main.sys, "version_info", (3, 13)),
            patch.object(main, "_configure_bytecode_cache") as configure_cache,
            patch.object(main, "_start_web_console") as start_web_console,
            self.assertRaisesRegex(SystemExit, r"Python 3\.14 or newer"),
        ):
            main.main()

        configure_cache.assert_not_called()
        start_web_console.assert_not_called()

    def test_direct_module_import_rejects_unsupported_python(self) -> None:
        result = subprocess.run(
            # With no site packages, the version diagnostic must precede Pillow.
            [sys.executable, "-I", "-B", "-S", "-c",
             "import sys; sys.path.insert(0, '.'); sys.version_info = (3, 13); import app"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("agenticContext requires Python 3.14 or newer.", result.stderr)

    def test_main_accepts_supported_python_versions(self) -> None:
        for version in ((3, 14), (3, 15), (4, 0)):
            with (
                self.subTest(version=version),
                patch.object(main.sys, "version_info", version),
                patch.object(main, "_configure_bytecode_cache"),
                patch.object(main, "_start_web_console") as start_web_console,
            ):
                main.main()
                start_web_console.assert_called_once_with()

    def test_main_configures_local_bytecode_before_importing_the_application(self) -> None:
        """A cloud-backed checkout must not be the first bytecode read location."""
        with TemporaryDirectory() as temporary_directory:
            local_home = Path(temporary_directory)
            observed = []
            with (
                patch.object(main.sys, "platform", "darwin"),
                patch.object(main.sys, "pycache_prefix", None),
                patch.object(main.Path, "home", return_value=local_home),
                patch.object(
                    main, "_start_web_console",
                    side_effect=lambda: observed.append(main.sys.pycache_prefix),
                ),
            ):
                main.main()

            self.assertEqual(observed, [str(local_home / "Library/Caches/agenticContext/pycache")])

    def test_main_preserves_an_explicit_bytecode_cache_location(self) -> None:
        """Honor an existing PYTHONPYCACHEPREFIX instead of replacing user policy."""
        observed = []
        with (
            patch.object(main.sys, "pycache_prefix", "/chosen/cache"),
            patch.object(
                main, "_start_web_console",
                side_effect=lambda: observed.append(main.sys.pycache_prefix),
            ),
        ):
            main.main()

        self.assertEqual(observed, ["/chosen/cache"])


if __name__ == "__main__":
    unittest.main()
