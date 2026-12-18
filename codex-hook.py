#!/usr/bin/env python3
"""把 Codex 审批和提问 hook 转换为后台通知事件。"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from notify import get_notify_script
from notify import start_background_notification
from notify import truncate_text


HOOK_PATH = Path(__file__).resolve()
QUESTION_TOOLS = ("request_user_input", "request_user_input_async", "AskUserQuestion")


def summarize_tool_input(tool_name: str, tool_input) -> tuple[str, str]:
    if not isinstance(tool_input, dict):
        return "", f"{tool_name or '工具'} 参数不可用"

    command = tool_input.get("command")
    if isinstance(command, str) and command.strip():
        return truncate_text(command.strip()), truncate_text(command.strip())

    keys = sorted(str(key) for key in tool_input.keys() if key != "description")
    if keys:
        return "", f"参数字段: {', '.join(keys[:8])}"
    return "", "(无参数摘要)"


def parse_permission_request(data: dict) -> dict | None:
    if not isinstance(data, dict) or data.get("hook_event_name") != "PermissionRequest":
        return None

    tool_name = str(data.get("tool_name") or "未知工具")
    tool_input = data.get("tool_input")
    command, input_summary = summarize_tool_input(tool_name, tool_input)
    description = ""
    if isinstance(tool_input, dict) and isinstance(tool_input.get("description"), str):
        description = truncate_text(tool_input["description"].strip(), 300)

    return {
        "source": "codex-hook",
        "type": "approval-required",
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "session_id": str(data.get("session_id") or "N/A"),
        "turn_id": str(data.get("turn_id") or "N/A"),
        "cwd": str(data.get("cwd") or "N/A"),
        "tool_name": tool_name,
        "command": command,
        "description": description or "(无)",
        "tool_input_summary": input_summary,
    }


def parse_question_request(data: dict) -> dict | None:
    if not isinstance(data, dict) or data.get("hook_event_name") != "PreToolUse":
        return None
    tool_name = data.get("tool_name")
    tool_input = data.get("tool_input")
    if tool_name not in QUESTION_TOOLS or not isinstance(tool_input, dict):
        return None

    questions = tool_input.get("questions")
    if not isinstance(questions, list) or not questions or not isinstance(questions[0], dict):
        return None
    first_question = questions[0]
    is_async = tool_name == "request_user_input_async"
    question_text = first_question.get("title" if is_async else "question")
    if not isinstance(question_text, str) or not question_text.strip():
        return None

    option_labels = []
    options = first_question.get("options")
    if isinstance(options, list):
        for option in options:
            label = option if is_async else (option.get("label") if isinstance(option, dict) else None)
            if isinstance(label, str) and label.strip():
                option_labels.append(truncate_text(label.strip(), 80))
                if len(option_labels) == 6:
                    break

    return {
        "source": "codex-hook",
        "type": "question-required",
        "thread_id": data.get("session_id") or "N/A",
        "turn_id": data.get("turn_id") or "N/A",
        "cwd": data.get("cwd") or "N/A",
        "tool_name": tool_name,
        "question_count": len(questions),
        "question_header": first_question.get("header") or "(无)",
        "question_id": first_question.get("id") or "N/A",
        "question_text": truncate_text(question_text.strip(), 500),
        "option_labels": option_labels,
    }


def main(stdin=None, notification_starter=start_background_notification) -> int:
    input_stream = sys.stdin if stdin is None else stdin
    try:
        raw = input_stream.read()
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, TypeError):
        print("codex-hook: invalid JSON input", file=sys.stderr)
        return 0

    event = parse_question_request(data)
    if event is not None:
        notify_script = get_notify_script()
    else:
        event = parse_permission_request(data)
        if event is None:
            return 0
        notify_script = HOOK_PATH.with_name("notify.py")

    ok, error = notification_starter(event, notify_script)
    if not ok:
        print(f"codex-hook: notify launch failed: {error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
