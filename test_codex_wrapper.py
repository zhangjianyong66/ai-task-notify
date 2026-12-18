import importlib.util
import os
import sqlite3
import time
import stat
import tempfile
import unittest
from io import StringIO
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import patch


MODULE_PATH = Path(__file__).with_name("codex-wrapper.py")
SPEC = importlib.util.spec_from_file_location("codex_wrapper", MODULE_PATH)
codex_wrapper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(codex_wrapper)


class CodexWrapperConfigTest(unittest.TestCase):
    def test_default_paths_are_relative_to_user_and_project(self):
        env = {"HOME": "/home/example"}

        self.assertEqual(
            codex_wrapper.get_log_path(env),
            Path("/home/example/.codex/log/codex-tui.log"),
        )
        self.assertEqual(
            codex_wrapper.get_notify_script(env),
            MODULE_PATH.with_name("notify.py").resolve(),
        )

    def test_log_path_precedence_is_override_then_codex_home_then_home(self):
        self.assertEqual(
            codex_wrapper.get_log_path({
                "HOME": "/home/example",
                "CODEX_HOME": "/var/lib/codex",
                "CODEX_WRAPPER_LOG_PATH": "/tmp/custom.log",
            }),
            Path("/tmp/custom.log"),
        )
        self.assertEqual(
            codex_wrapper.get_log_path({
                "HOME": "/home/example",
                "CODEX_HOME": "/var/lib/codex",
            }),
            Path("/var/lib/codex/log/codex-tui.log"),
        )

    def test_find_real_codex_skips_wrapper_candidate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            wrapper = root / "bin1" / "codex"
            real = root / "bin2" / "codex"
            wrapper.parent.mkdir()
            real.parent.mkdir()
            wrapper.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            real.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
            real.chmod(real.stat().st_mode | stat.S_IXUSR)

            found = codex_wrapper.find_real_codex(
                {},
                path_env=os.pathsep.join([str(wrapper.parent), str(real.parent)]),
                wrapper_path=wrapper,
            )

        self.assertEqual(found, real.resolve())

    def test_real_codex_env_override_wins(self):
        env = {"CODEX_WRAPPER_REAL_CODEX": "/opt/codex/bin/codex"}

        self.assertEqual(
            codex_wrapper.find_real_codex(env, path_env="", wrapper_path=MODULE_PATH),
            Path("/opt/codex/bin/codex"),
        )


class CodexLogMonitorTest(unittest.TestCase):
    def test_missing_log_warning_waits_for_grace_period_and_emits_once(self):
        with tempfile.TemporaryDirectory() as tmpdir, redirect_stderr(StringIO()) as stderr:
            with patch.object(codex_wrapper.time, "time", return_value=10):
                logs = codex_wrapper.FailureLogs(Path(tmpdir) / "codex-tui.log")
            with patch.object(codex_wrapper.time, "time", return_value=39):
                logs.read()
                self.assertFalse(stderr.getvalue())
            logs.read()
            logs.read()
            self.assertEqual(stderr.getvalue().count("log file not found"), 1)

    def test_log_created_before_grace_period_prevents_missing_warning(self):
        with tempfile.TemporaryDirectory() as tmpdir, redirect_stderr(StringIO()) as stderr:
            logs = codex_wrapper.FailureLogs(Path(tmpdir) / "codex-tui.log")
            logs.path.touch()
            logs.started -= 31
            logs.read()
            self.assertFalse(stderr.getvalue())

    def test_old_errors_skipped_rotation_and_final_partial_line_flushed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "codex-tui.log"
            path.write_text("Turn error: HTTP 401\n")
            logs = codex_wrapper.FailureLogs(path)
            self.assertEqual(logs.read(), [])
            path.rename(path.with_suffix(".old"))
            path.write_text("Turn error: HTTP 503\nTurn error: HTTP 429")
            self.assertEqual([e["http_status"] for e in logs.read()], [503])
            self.assertEqual([e["http_status"] for e in logs.read(final=True)], [429])

    def test_sqlite_and_text_multiple_monitors_only_notify_once_per_turn(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"XDG_STATE_HOME": tmpdir}):
            path = Path(tmpdir) / "codex-tui.log"
            db = sqlite3.connect(path.with_name("logs_2.sqlite"))
            self.addCleanup(db.close)
            db.execute("CREATE TABLE logs(id INTEGER PRIMARY KEY,ts,thread_id,target,feedback_log_body)")
            def insert(turn, target="codex_core::session::turn"):
                body = f'turn{{thread.id=abc turn.id="{turn}"}}: Turn error: unexpected status 403 Forbidden'
                db.execute("INSERT INTO logs VALUES(NULL,?,?,?,?)", (int(time.time()), "abc", target, body))
                db.commit()
            insert("old")
            monitors = [codex_wrapper.FailureLogs(path) for _ in range(2)]
            insert("one")
            insert("two")
            insert("tool", "codex_core::tools::parallel")
            path.write_text("thread_id=abc turn_id=one Turn error: HTTP 403\n"
                            "ToolCall: shell Turn error: HTTP 500\n"
                            "stream disconnected - retrying...\n")
            stop = Mock()
            stop.is_set.return_value = True
            with patch.object(codex_wrapper, "start_background_notification", return_value=(True, "")) as start:
                for logs in monitors:
                    codex_wrapper.monitor_log(stop, logs, Path("/tmp/notify.py"))
                self.assertEqual([c.args[0]["turn_id"] for c in start.call_args_list], ["one", "two"])
                self.assertEqual(start.call_args.args[0]["http_status"], 403)


class CodexFailureParserTest(unittest.TestCase):
    def test_intermediate_retry_is_not_a_final_failure(self):
        self.assertIsNone(
            codex_wrapper.parse_upstream_failure(
                "WARN stream disconnected - retrying sampling request (1/5 in 200ms)..."
            )
        )

    def test_final_failure_extracts_status_fields_and_redacts_secret(self):
        line = (
            "thread_id=thread-1 turn_id=turn-1 cwd=/workspace "
            "Turn error: HTTP status 429 quota exceeded "
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456"
        )

        event = codex_wrapper.parse_upstream_failure(line)

        self.assertEqual(event["error_category"], "rate-limit")
        self.assertEqual(event["http_status"], 429)
        self.assertEqual(event["thread_id"], "thread-1")
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz123456", event["summary"])

    def test_response_body_and_headers_are_excluded(self):
        for tail in (' {"error":"private"}', " body: private", "\nheaders: private"):
            event = codex_wrapper.parse_upstream_failure("Turn error: unexpected status 503" + tail)
            self.assertNotIn("private", event["summary"])
            self.assertEqual(event["http_status"], 503)

    def test_failure_categories_cover_supported_classes(self):
        cases = {
            "authentication failed: status 401": "authentication",
            "response stream connection failed": "stream-connect",
            "stream disconnected before completion": "stream-disconnected",
            "maximum retries exhausted": "retry-exhausted",
            "connection refused by upstream": "http-connection",
            "unexpected provider response": "upstream-error",
        }

        for message, expected in cases.items():
            with self.subTest(message=message):
                self.assertEqual(codex_wrapper.classify_upstream_error(message), expected)


class CodexWrapperRuntimeTest(unittest.TestCase):
    def test_session_state_path_uses_xdg_state_home(self):
        self.assertEqual(
            codex_wrapper.get_session_state_path({"XDG_STATE_HOME": "/tmp/state"}),
            Path("/tmp/state/ai-task-notify/sessions.json"),
        )

    def test_list_sessions_prunes_dead_processes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "sessions.json"
            codex_wrapper.save_sessions(path, [{"id": "dead", "pid": 99999999}])
            output = StringIO()
            self.assertEqual(codex_wrapper.list_sessions(path, output), 0)
            self.assertIn("没有正在运行", output.getvalue())

    def test_bounded_seen_evicts_oldest_key(self):
        seen = codex_wrapper.BoundedSeen(max_items=2)

        self.assertTrue(seen.add(("one",)))
        self.assertTrue(seen.add(("two",)))
        self.assertFalse(seen.add(("two",)))
        self.assertTrue(seen.add(("three",)))
        self.assertTrue(seen.add(("one",)))

    def test_emit_once_and_throttled_avoid_log_spam(self):
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertTrue(codex_wrapper.emit_once(set(), "key", "message"))
            warned = set()
            self.assertTrue(codex_wrapper.emit_once(warned, "key", "once"))
            self.assertFalse(codex_wrapper.emit_once(warned, "key", "twice"))
            emitted = {}
            self.assertTrue(codex_wrapper.emit_throttled(emitted, "read", "first", now=10))
            self.assertFalse(codex_wrapper.emit_throttled(emitted, "read", "second", now=20))
            self.assertTrue(codex_wrapper.emit_throttled(emitted, "read", "third", now=50))

        self.assertNotIn("twice", stderr.getvalue())
        self.assertNotIn("second", stderr.getvalue())

    def test_send_notification_uses_background_launcher(self):
        with patch.object(
            codex_wrapper,
            "start_background_notification",
            return_value=(True, ""),
        ) as starter:
            result = codex_wrapper.send_notification(
                "upstream-response-failed",
                {"thread_id": "thread-1"},
                Path("/tmp/notify.py"),
            )

        self.assertTrue(result)
        payload = starter.call_args.args[0]
        self.assertEqual(payload["source"], "codex-wrapper")
        self.assertEqual(payload["type"], "upstream-response-failed")
        self.assertEqual(payload["thread_id"], "thread-1")

    def test_monitor_starts_after_codex_process_is_spawned(self):
        order = []
        process = Mock()
        process.pid = 123
        process.wait.return_value = 0
        monitor = Mock()
        monitor.start.side_effect = lambda: order.append("monitor")

        def spawn_process(*_args, **_kwargs):
            order.append("codex")
            return process

        with patch.object(codex_wrapper, "find_real_codex", return_value=Path("/usr/bin/codex")):
            with patch.object(codex_wrapper, "get_log_path", return_value=Path("/tmp/codex-tui.log")):
                with patch.object(codex_wrapper, "get_notify_script", return_value=Path("/tmp/notify.py")):
                    with patch.object(codex_wrapper.subprocess, "Popen", side_effect=spawn_process):
                        with patch.object(codex_wrapper.threading, "Thread", return_value=monitor):
                            with patch.object(codex_wrapper, "register_session", return_value=None):
                                with patch.object(codex_wrapper.sys, "argv", ["codex-wrapper.py"]):
                                    self.assertEqual(codex_wrapper.main(), 0)

        self.assertEqual(order, ["codex", "monitor"])

    def test_failed_codex_spawn_does_not_start_monitor(self):
        with patch.object(codex_wrapper, "find_real_codex", return_value=Path("/usr/bin/codex")), patch.object(codex_wrapper, "FailureLogs"):
            with patch.object(codex_wrapper.subprocess, "Popen", side_effect=OSError("spawn failed")):
                with patch.object(codex_wrapper.threading, "Thread") as thread:
                    with patch.object(codex_wrapper.sys, "argv", ["codex-wrapper.py"]):
                        with self.assertRaises(OSError):
                            codex_wrapper.main()

        thread.assert_not_called()

if __name__ == "__main__":
    unittest.main()
