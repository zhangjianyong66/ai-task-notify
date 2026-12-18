import importlib.util
import json
import unittest
from contextlib import redirect_stderr
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import patch


MODULE_PATH = Path(__file__).with_name("codex-hook.py")
SPEC = importlib.util.spec_from_file_location("codex_hook", MODULE_PATH)
codex_hook = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(codex_hook)


def question_hook_payload(tool_name="request_user_input"):
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "session_id": "thread-1",
        "turn_id": "turn-1",
        "cwd": "/workspace",
        "tool_input": {
            "questions": [
                {
                    "header": "范围",
                    "id": "scope",
                    "question": "选择范围",
                    "options": [
                        {"label": " 最小 ", "description": "仅修复问题"},
                        {"label": 42},
                        {"label": "完整"},
                    ],
                },
                {"question": "第二个问题"},
            ],
        },
    }


class CodexHookParserTest(unittest.TestCase):
    def test_permission_request_maps_safe_fields(self):
        event = codex_hook.parse_permission_request({
            "hook_event_name": "PermissionRequest",
            "session_id": "session-1",
            "turn_id": "turn-1",
            "cwd": "/workspace",
            "tool_name": "Bash",
            "tool_input": {
                "command": "git status --short",
                "description": "查看工作区状态",
            },
        })

        self.assertEqual(event["source"], "codex-hook")
        self.assertEqual(event["type"], "approval-required")
        self.assertEqual(event["command"], "git status --short")
        self.assertEqual(event["description"], "查看工作区状态")
        self.assertNotIn("decision", event)

    def test_mcp_input_only_exposes_argument_names(self):
        event = codex_hook.parse_permission_request({
            "hook_event_name": "PermissionRequest",
            "tool_name": "mcp__server__write",
            "tool_input": {
                "path": "/tmp/output",
                "api_key": "must-not-leak",
            },
        })

        self.assertIn("api_key", event["tool_input_summary"])
        self.assertIn("path", event["tool_input_summary"])
        self.assertNotIn("must-not-leak", event["tool_input_summary"])
        self.assertEqual(event["description"], "(无)")

    def test_non_permission_event_is_ignored(self):
        self.assertIsNone(codex_hook.parse_permission_request({
            "hook_event_name": "Stop",
        }))

    def test_question_hook_maps_both_tool_names_to_a_summary(self):
        for tool_name in ("request_user_input", "AskUserQuestion"):
            with self.subTest(tool_name=tool_name):
                event = codex_hook.parse_question_request(question_hook_payload(tool_name))
                self.assertEqual(event, {
                    "source": "codex-hook",
                    "type": "question-required",
                    "thread_id": "thread-1",
                    "turn_id": "turn-1",
                    "cwd": "/workspace",
                    "tool_name": tool_name,
                    "question_count": 2,
                    "question_header": "范围",
                    "question_id": "scope",
                    "question_text": "选择范围",
                    "option_labels": ["最小", "完整"],
                })

    def test_async_question_title_and_string_options(self):
        payload = question_hook_payload("request_user_input_async")
        payload["tool_input"]["questions"] = [{"title": "选择范围", "options": ["最小", "完整"]},
                                              {"title": "说明原因"}]
        event = codex_hook.parse_question_request(payload)
        self.assertEqual(event["question_text"], "选择范围")
        self.assertEqual(event["question_count"], 2)
        self.assertEqual(event["option_labels"], ["最小", "完整"])
        payload["tool_input"]["questions"].pop(0)
        self.assertEqual(codex_hook.parse_question_request(payload)["option_labels"], [])

    def test_question_hook_ignores_other_tools_and_invalid_questions(self):
        self.assertIsNone(codex_hook.parse_question_request(question_hook_payload("request_user_input_async")))
        for questions in (None, [], [None], [{}], [{"question": " "}]):
            with self.subTest(questions=questions):
                payload = question_hook_payload()
                payload["tool_input"]["questions"] = questions
                self.assertIsNone(codex_hook.parse_question_request(payload))


class CodexHookMainTest(unittest.TestCase):
    def test_repeated_question_calls_use_override_and_quietly_report_launch_failure(self):
        starter = Mock(side_effect=[(True, ""), (False, "test failure")])
        raw = json.dumps(question_hook_payload())
        stdout = StringIO()
        stderr = StringIO()
        with (
            patch.dict("os.environ", {"CODEX_WRAPPER_NOTIFY_SCRIPT": "/tmp/test-notify.py"}),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(codex_hook.main(StringIO(raw), starter), 0)
            self.assertEqual(codex_hook.main(StringIO(raw), starter), 0)

        self.assertEqual(starter.call_count, 2)
        self.assertEqual(starter.call_args_list[0], starter.call_args_list[1])
        self.assertEqual(starter.call_args.args[1], Path("/tmp/test-notify.py"))
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("notify launch failed: test failure", stderr.getvalue())

    def test_main_starts_one_notification_without_stdout(self):
        calls = []

        def starter(event, script):
            calls.append((event, script))
            return True, ""

        stdin = StringIO(json.dumps({
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
            "tool_input": {"command": "echo ok"},
        }))
        stdout = StringIO()
        with redirect_stdout(stdout):
            result = codex_hook.main(stdin, starter)

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["command"], "echo ok")

    def test_invalid_json_exits_zero_without_stdout(self):
        stdout = StringIO()
        stderr = StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = codex_hook.main(StringIO("not-json"), lambda *_: (True, ""))

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("invalid JSON", stderr.getvalue())
