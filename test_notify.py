import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import notify


# Codex TUI 0.179.0 新会话自动命名的实际输入格式。
TITLE_PROMPT = (
    "Generate a concise, single-line task title of at most 36 characters and under five "
    "words where possible. Start with an imperative verb. Capitalize only the first word "
    "unless the user's language, proper nouns, acronyms, or code terms require otherwise. "
    "Preserve ticket references exactly. Write in the user's language. Do not use quotes, "
    "markdown, or trailing punctuation. Do not answer the request.\n\nUser prompt:\n"
    "Test a notification"
)


class NotifyChannelConfigTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_feishu_and_email_channels_are_enabled_together(self):
        env = {"NOTIFY_CHANNELS": "feishu,email"}

        self.assertEqual(notify.get_enabled_channels(env), ["feishu", "email"])

    def test_channel_list_accepts_surrounding_whitespace(self):
        env = {"NOTIFY_CHANNELS": "feishu, email"}

        self.assertEqual(notify.get_enabled_channels(env), ["feishu", "email"])

    def test_all_event_rules_override_inherit_and_disable(self):
        for event, field in notify.EVENT_RULES.items():
            with self.subTest(event=event):
                env = {"NOTIFY_CHANNELS": "sound", field: " Feishu, feishu, email "}
                self.assertEqual(notify.get_enabled_channels(env, event), ["feishu", "email"])
                env[field] = "  "
                self.assertEqual(notify.get_enabled_channels(env, event), ["sound"])
                env[field] = " OFF "
                self.assertEqual(notify.get_enabled_channels(env, event), [])

    def test_process_environment_overrides_event_rule(self):
        env = {"NOTIFY_CHANNELS": "sound", "NOTIFY_CHANNELS_QUESTION": "feishu"}
        with patch.dict(os.environ, {"NOTIFY_CHANNELS_QUESTION": "email"}):
            self.assertEqual(notify.get_enabled_channels(env, "question-required"), ["email"])
        with patch.dict(os.environ, {"NOTIFY_CHANNELS_QUESTION": ""}):
            self.assertEqual(notify.get_enabled_channels(env, "question-required"), ["sound"])


class NotifyDispatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log = Path(temp.name) / "ai-task-notify/delivery.jsonl"
        env = patch.dict(os.environ, {"XDG_STATE_HOME": temp.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.original_handlers = notify.CHANNEL_HANDLERS.copy()

    def tearDown(self):
        notify.CHANNEL_HANDLERS.clear()
        notify.CHANNEL_HANDLERS.update(self.original_handlers)

    def test_codex_automatic_title_skips_dispatch(self):
        for field, prompt in (
            ("input-messages", TITLE_PROMPT),
            ("input_messages", TITLE_PROMPT.replace("36", "50").replace("Test a notification", "测试通知")),
        ):
            data = {"type": "agent-turn-complete", field: [prompt],
                    "last-assistant-message": '{"title":"Test title"}'}
            with self.subTest(field=field), patch("sys.argv", ["notify.py", json.dumps(data)]), \
                 patch.object(notify, "load_env", return_value={"NOTIFY_CHANNELS": "sound,feishu"}), \
                 patch.object(notify, "format_message", return_value=("", "")) as format_message, \
                 patch.object(notify, "send_notification") as send:
                self.assertEqual(notify.main(), 0)
                format_message.assert_not_called()
                send.assert_not_called()
                self.assertFalse(self.log.exists())

    def test_codex_keeps_other_completions(self):
        for messages in (
            ["请给文章起个标题"], ["给当前会话命名"], ["请解释这个模板\n" + TITLE_PROMPT],
            [TITLE_PROMPT.replace("User prompt:", "Recent conversation messages:")],
            [TITLE_PROMPT.replace("Start with", "Begin with")], [TITLE_PROMPT, "继续"],
            [], None, TITLE_PROMPT, [None], [{}],
        ):
            data = {"type": "agent-turn-complete", "input-messages": messages,
                    "last-assistant-message": '{"title":"Test title"}'}
            with self.subTest(messages=messages), patch("sys.argv", ["notify.py", json.dumps(data)]):
                self.assertEqual(notify.parse_input(), ("codex", "agent-turn-complete", data))

    def test_notification_id_groups_channels_and_changes_for_next_event(self):
        with patch.dict(notify.CHANNEL_HANDLERS, {"feishu": Mock(return_value=True),
                                                "email": Mock(return_value=False)}):
            for _ in range(2):
                notify.send_notification({"NOTIFY_CHANNELS": "feishu,email"}, "", "",
                                         "question-required")
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0]["notification_id"], records[1]["notification_id"])
        self.assertEqual(records[2]["notification_id"], records[3]["notification_id"])
        self.assertNotEqual(records[0]["notification_id"], records[2]["notification_id"])
        self.assertEqual({row["event"] for row in records}, {"question-required"})
        self.assertTrue(all(len(row["notification_id"]) == 32 for row in records))

    def test_single_channel_test_ignores_all_channel_selection_overrides(self):
        handlers = {name: Mock(return_value=True) for name in self.original_handlers}
        env = {"NOTIFY_CHANNELS": "email", "NOTIFY_CHANNELS_COMPLETE": "off",
               "FEISHU_WEBHOOK_URL": "https://example.invalid/test"}
        with patch.dict(notify.CHANNEL_HANDLERS, handlers, clear=True), \
             patch.dict(os.environ, {"NOTIFY_CHANNELS": "sound,wecom,dingtalk",
                                     "NOTIFY_CHANNELS_COMPLETE": "email"}):
            self.assertIs(notify.test_channel(env, "feishu"), True)
        handlers["feishu"].assert_called_once()
        sent_env = handlers["feishu"].call_args.args[0]
        self.assertEqual(sent_env["_event_type"], "test")
        self.assertEqual(sent_env["FEISHU_WEBHOOK_URL"], env["FEISHU_WEBHOOK_URL"])
        for name, handler in handlers.items():
            if name != "feishu":
                handler.assert_not_called()
        record = json.loads(self.log.read_text())
        self.assertEqual((record["event"], record["channel"]), ("test", "feishu"))
        self.assertEqual(env["NOTIFY_CHANNELS"], "email")

    def test_single_channel_test_failure_and_unknown_channel(self):
        handler = Mock(return_value=False)
        with patch.dict(notify.CHANNEL_HANDLERS, {"email": handler}, clear=True):
            self.assertIs(notify.test_channel({}, "email"), False)
            self.assertIs(notify.test_channel({}, "unknown"), False)
        handler.assert_called_once()
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_each_explicit_channel_dispatches_alone_with_environment_override(self):
        for channel in self.original_handlers:
            handlers = {name: Mock(return_value=True) for name in self.original_handlers}
            with self.subTest(channel=channel), \
                 patch.dict(notify.CHANNEL_HANDLERS, handlers, clear=True), \
                 patch.dict(os.environ, {"NOTIFY_CHANNELS": "sound,feishu,email,wecom,dingtalk"}):
                self.assertTrue(notify.test_channel({"NOTIFY_CHANNELS": ""}, channel))
                for name, handler in handlers.items():
                    self.assertEqual(handler.call_count, int(name == channel))

    def test_main_routes_rules_and_logs_canonical_events(self):
        cases = [
            ("codex", "agent-turn-complete", {}, "NOTIFY_CHANNELS_COMPLETE", "agent-turn-complete"),
            ("claude-code", "stop", {}, "NOTIFY_CHANNELS_COMPLETE", "agent-turn-complete"),
            ("kimi", "Stop", {}, "NOTIFY_CHANNELS_COMPLETE", "agent-turn-complete"),
            ("codex-hook", "question-required", {}, "NOTIFY_CHANNELS_QUESTION", "question-required"),
            ("codex-hook", "approval-required", {}, "NOTIFY_CHANNELS_APPROVAL", "approval-required"),
            ("codex-wrapper", "upstream-response-failed", {}, "NOTIFY_CHANNELS_FAILURE", "upstream-response-failed"),
            ("kimi", "Notification", {"notification_type": "permission_prompt"},
             "NOTIFY_CHANNELS_APPROVAL", "approval-required"),
            ("kimi", "Notification", {"notification_type": "info"}, "NOTIFY_CHANNELS_KIMI", "Notification"),
        ]
        for source, event, extra, rule, logged_event in cases:
            with self.subTest(source=source, event=event, extra=extra):
                handler = Mock(return_value=True)
                env = {rule: "feishu", "NOTIFY_CHANNELS_KIMI": "off"}
                env[rule] = "feishu"
                data = {"cwd": "/test", **extra}
                if source == "kimi":
                    argv = ["notify.py"]
                    stdin = StringIO(json.dumps(dict(data, hook_event_name=event)))
                elif source == "claude-code":
                    argv = ["notify.py"]
                    stdin = StringIO(json.dumps(data))
                else:
                    argv = ["notify.py", json.dumps(dict(data, source=source, type=event))]
                    stdin = StringIO()
                with patch.object(notify, "load_env", return_value=env), \
                     patch("sys.argv", argv), patch("sys.stdin", stdin), \
                     patch.dict(notify.CHANNEL_HANDLERS, {"feishu": handler}, clear=True), \
                     redirect_stdout(StringIO()):
                    self.assertEqual(notify.main(), 0)
                handler.assert_called_once()
                record = json.loads(self.log.read_text().splitlines()[-1])
                self.assertEqual(record["event"], logged_event)
                self.assertEqual(handler.call_args.args[0]["_event_type"], logged_event)

    def test_main_off_and_kimi_stop_loop_skip_dispatch(self):
        for event, data, env in [
            ("Stop", {"stop_hook_active": True}, {"NOTIFY_CHANNELS": "feishu"}),
            ("Stop", {"cwd": "/test"}, {"NOTIFY_CHANNELS": "feishu", "NOTIFY_CHANNELS_COMPLETE": "off"}),
            ("Notification", {"notification_type": "permission_prompt"},
             {"NOTIFY_CHANNELS": "feishu", "NOTIFY_CHANNELS_KIMI": "feishu", "NOTIFY_CHANNELS_APPROVAL": "off"}),
        ]:
            with self.subTest(event=event, data=data), \
                 patch.object(notify, "load_env", return_value=env), \
                 patch.object(notify, "parse_input", return_value=("kimi", event, data)), \
                 patch.object(notify, "send_notification") as send, \
                 redirect_stderr(StringIO()):
                self.assertEqual(notify.main(), 0)
                send.assert_not_called()
        self.assertFalse(self.log.exists())

    def test_legacy_stop_dispatch_uses_completion_rule(self):
        for event in ("Stop", "stop"):
            with self.subTest(event=event), \
                 patch.dict(notify.CHANNEL_HANDLERS, {"feishu": Mock(return_value=True)}, clear=True):
                self.assertEqual(notify.send_notification(
                    {"NOTIFY_CHANNELS": "email", "NOTIFY_CHANNELS_COMPLETE": "feishu"},
                    "", "", event), {"feishu": True})

    def test_unknown_event_logs_other_and_uses_global_channels(self):
        with patch.dict(notify.CHANNEL_HANDLERS, {"email": Mock(return_value=True)}, clear=True):
            notify.send_notification({"NOTIFY_CHANNELS": "email"}, "", "", "sensitive-event")
        self.assertEqual(json.loads(self.log.read_text())["event"], "other")

    def test_send_notification_attempts_feishu_and_email(self):
        calls = []

        def handler(channel):
            def send(env, title, content):
                calls.append((channel, title, content))
                return True

            return send

        notify.CHANNEL_HANDLERS.clear()
        notify.CHANNEL_HANDLERS.update({
            "feishu": handler("feishu"),
            "email": handler("email"),
        })

        results = notify.send_notification(
            {"NOTIFY_CHANNELS": "feishu,email"},
            "测试标题",
            "测试内容",
        )

        self.assertCountEqual([call[0] for call in calls], ["feishu", "email"])
        self.assertEqual(results, {"feishu": True, "email": True})

    def test_channel_exception_does_not_stop_later_channel(self):
        calls = []

        def failing_handler(env, title, content):
            calls.append("feishu")
            raise RuntimeError("boom")

        def succeeding_handler(env, title, content):
            calls.append("email")
            return True

        notify.CHANNEL_HANDLERS.clear()
        notify.CHANNEL_HANDLERS.update({
            "feishu": failing_handler,
            "email": succeeding_handler,
        })

        with redirect_stderr(StringIO()):
            results = notify.send_notification(
                {"NOTIFY_CHANNELS": "feishu,email"},
                "测试标题",
                "测试内容",
            )

        self.assertCountEqual(calls, ["feishu", "email"])
        self.assertEqual(results, {"feishu": False, "email": True})

    def test_failed_channel_result_preserves_successful_channel(self):
        notify.CHANNEL_HANDLERS.clear()
        notify.CHANNEL_HANDLERS.update({
            "feishu": lambda env, title, content: True,
            "email": lambda env, title, content: False,
        })

        results = notify.send_notification(
            {"NOTIFY_CHANNELS": "feishu,email"},
            "测试标题",
            "测试内容",
        )

        self.assertEqual(results, {"feishu": True, "email": False})


    def test_parallel_sound_and_webhook_and_private_log(self):
        played = threading.Event()
        def sound(*args):
            played.set()
            raise RuntimeError("do-not-log")
        notify.CHANNEL_HANDLERS.update(sound=sound, feishu=lambda *args: played.wait(1))
        result = notify.send_notification({"NOTIFY_CHANNELS": "feishu,sound,sound"},
                                          "private", "private", "question-required")
        self.assertEqual(result, {"feishu": True, "sound": False})
        lines = self.log.read_text()
        self.assertNotIn("do-not-log", lines)
        self.assertNotIn("private", lines)
        self.assertEqual(len(lines.splitlines()), 2)
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)

    def test_webhook_retry_and_permanent_failure(self):
        env = {"NOTIFY_CHANNELS": "feishu", "FEISHU_WEBHOOK_URL": "https://example.invalid"}
        with patch.object(notify, "http_post", side_effect=[
                (429, ""), (503, ""), (200, '{"code":0}'), (403, "sensitive")
        ]) as post, patch.object(notify.time, "sleep") as sleep:
            self.assertTrue(notify.send_notification(env, "test", "test")["feishu"])
            self.assertFalse(notify.send_notification(env, "test", "test")["feishu"])
            self.assertEqual(post.call_count, 4)
            self.assertEqual(sleep.call_count, 2)
        self.assertNotIn("sensitive", self.log.read_text())
        self.assertEqual(json.loads(self.log.read_text().splitlines()[1])["reason"], "http_403")

    def test_sound_fallback_and_log_limit(self):
        with patch.object(notify, "sound_path", return_value=Path("test.oga")), \
             patch.object(notify.shutil, "which", side_effect=lambda x: x), \
             patch.object(notify.subprocess, "run") as run, patch.object(notify, "LOG_LIMIT", 240):
            run.side_effect = [notify.subprocess.CompletedProcess([], code) for code in [1,0,0]]
            for _ in range(2):
                self.assertTrue(notify.send_notification({"NOTIFY_CHANNELS": "sound"}, "", "")["sound"])
            self.assertEqual([c.args[0][0] for c in run.call_args_list], ["pw-play", "paplay", "pw-play"])
            self.assertLessEqual(self.log.stat().st_size, 240)


class NotifyFormattingTest(unittest.TestCase):
    def test_codex_hook_question_is_accepted_and_formatted(self):
        event = {
            "source": "codex-hook",
            "type": "question-required",
            "thread_id": "thread-1",
            "question_text": "选择范围",
            "option_labels": ["最小", "完整"],
        }
        with patch("sys.argv", ["notify.py", json.dumps(event)]):
            source, event_type, data = notify.parse_input()

        title, content = notify.format_message(source, event_type, data)
        self.assertIn("Codex 发起了提问", title)
        self.assertIn("thread-1", content)
        self.assertIn("选择范围", content)
        self.assertIn("1. 最小\n2. 完整", content)

    def test_codex_completion_uses_structured_fields(self):
        title, content = notify.format_message(
            "codex",
            "agent-turn-complete",
            {
                "thread-id": "thread-1",
                "turn-id": "turn-1",
                "cwd": "/workspace",
                "input-messages": ["请修复测试"],
                "last-assistant-message": "测试已修复",
            },
        )

        self.assertIn("Codex 任务完成", title)
        self.assertIn("thread-1", content)
        self.assertIn("turn-1", content)
        self.assertIn("请修复测试", content)
        self.assertIn("测试已修复", content)
        self.assertNotIn("原始数据", content)

    def test_codex_hook_approval_handles_missing_description(self):
        title, content = notify.format_message(
            "codex-hook",
            "approval-required",
            {
                "session_id": "session-1",
                "turn_id": "turn-1",
                "cwd": "/workspace",
                "tool_name": "mcp__server__write",
                "command": "",
                "tool_input_summary": "参数字段: path",
            },
        )

        self.assertIn("需要提权审批", title)
        self.assertIn("mcp__server__write", content)
        self.assertIn("参数字段: path", content)
        self.assertNotIn("原始数据", content)

    def test_upstream_failure_formats_safe_summary(self):
        _, content = notify.format_message(
            "codex-wrapper",
            "upstream-response-failed",
            {
                "error_category": "rate-limit",
                "http_status": 429,
                "retry_exhausted": True,
                "summary": "rate limit exceeded",
            },
        )

        self.assertIn("限流或额度不足", content)
        self.assertIn("429", content)
        self.assertIn("重试耗尽**: 是", content)


class NotifySecurityTest(unittest.TestCase):
    def test_sanitize_error_summary_redacts_credentials_and_url_query(self):
        summary = notify.sanitize_error_summary(
            "Authorization: Bearer top-secret-token api_key=sk-123456789012345678901234 "
            'password="two words secret" '
            "url=https://api.example.com/v1/responses?token=secret&trace=1"
        )

        self.assertNotIn("top-secret-token", summary)
        self.assertNotIn("sk-123456789012345678901234", summary)
        self.assertNotIn("two words secret", summary)
        self.assertNotIn("token=secret", summary)
        self.assertIn("[REDACTED]", summary)
        self.assertIn("https://api.example.com/v1/responses?[REDACTED]", summary)

    def test_sanitize_error_summary_redacts_suspicious_long_token(self):
        summary = notify.sanitize_error_summary(
            "provider returned abcdefghijklmnopqrstuvwxyz0123456789"
        )

        self.assertEqual(summary, "provider returned [REDACTED]")


class BackgroundNotificationTest(unittest.TestCase):
    def test_start_background_notification_detaches_process(self):
        with patch.object(notify.subprocess, "Popen") as popen:
            ok, error = notify.start_background_notification(
                {"source": "codex-wrapper", "type": "question-required"},
                Path("/tmp/notify.py"),
            )

        self.assertTrue(ok)
        self.assertEqual(error, "")
        command = popen.call_args.args[0]
        self.assertEqual(command[:2], [notify.sys.executable, "/tmp/notify.py"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertIs(popen.call_args.kwargs["stdin"], notify.subprocess.DEVNULL)

    def test_start_background_notification_reports_launch_failure(self):
        with patch.object(notify.subprocess, "Popen", side_effect=OSError("boom")):
            ok, error = notify.start_background_notification({"type": "test"})

        self.assertFalse(ok)
        self.assertIn("boom", error)


if __name__ == "__main__":
    unittest.main()
