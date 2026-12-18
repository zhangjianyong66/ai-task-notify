#!/usr/bin/env python3
"""
Wrap the real Codex CLI, manage its running sessions, and notify on final
upstream response failures.
"""

from collections import OrderedDict
import hashlib
import sqlite3
import json
import os
import re
import subprocess
import sys
import threading
import time
import signal
import tempfile
import uuid
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None

WRAPPER_PATH = Path(__file__).resolve()
if str(WRAPPER_PATH.parent) not in sys.path:
    sys.path.insert(0, str(WRAPPER_PATH.parent))

from notify import get_notify_script
from notify import sanitize_error_summary
from notify import start_background_notification


REAL_CODEX_ENV = "CODEX_WRAPPER_REAL_CODEX"
LOG_PATH_ENV = "CODEX_WRAPPER_LOG_PATH"
POLL_INTERVAL_SECONDS = 0.2
LOG_MISSING_WARNING_SECONDS = 30.0
LOG_ERROR_THROTTLE_SECONDS = 30.0
SESSION_CLOSE_TIMEOUT_SECONDS = 3.0
SESSION_STATE_ENV = "XDG_STATE_HOME"
SESSION_STATE_NAME = "ai-task-notify/sessions.json"
MAX_DEDUPE_ITEMS = 256
LOG_FIELD_PATTERNS = {}
HTTP_STATUS_PATTERN = re.compile(
    r"(?i)(?:http(?:\s+status)?|status(?:\s+code)?)\D{0,12}([1-5]\d{2})"
)
COMMON_HTTP_STATUS_PATTERN = re.compile(r"\b(401|403|408|409|429|5\d{2})\b")


def get_session_state_path(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    root = env.get(SESSION_STATE_ENV)
    if root:
        return Path(root).expanduser() / SESSION_STATE_NAME
    home = Path(env.get("HOME", str(Path.home()))).expanduser()
    return home / ".local" / "state" / SESSION_STATE_NAME


def _ensure_session_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass


@contextmanager
def _session_file_lock(path: Path):
    """Serialize state-file replacements across wrapper processes."""
    _ensure_session_dir(path)
    lock_path = path.with_name(f".{path.name}.lock")
    handle = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            lock_path.chmod(0o600)
        except OSError:
            pass
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def load_sessions(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot read session state: {exc}") from exc
    return data if isinstance(data, list) else []


def save_sessions(path: Path, sessions: list[dict]) -> None:
    with _session_file_lock(path):
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(sessions, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fchmod(handle.fileno(), 0o600)
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    except OSError:
        return False
    return True


def prune_sessions(path: Path, sessions: list[dict]) -> list[dict]:
    live = []
    for item in sessions:
        try:
            if isinstance(item, dict) and process_alive(int(item.get("pid", -1))):
                live.append(item)
        except (TypeError, ValueError):
            continue
    if live != sessions:
        save_sessions(path, live)
    return live


def register_session(path: Path, pid: int, args: list[str]) -> dict:
    sessions = prune_sessions(path, load_sessions(path))
    session = {
        "id": uuid.uuid4().hex[:8],
        "pid": pid,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "cwd": os.getcwd(),
        "command": " ".join(args)[:300],
    }
    save_sessions(path, [*sessions, session])
    return session


def unregister_session(path: Path, session_id: str) -> None:
    try:
        sessions = load_sessions(path)
        save_sessions(
            path,
            [item for item in sessions if isinstance(item, dict) and item.get("id") != session_id],
        )
    except (OSError, RuntimeError):
        pass


def list_sessions(path: Path, output=None) -> int:
    output = sys.stdout if output is None else output
    sessions = prune_sessions(path, load_sessions(path))
    if not sessions:
        print("没有正在运行的 Codex 会话。", file=output)
        return 0
    print("ID       PID      启动时间                    工作目录", file=output)
    for item in sessions:
        print(f"{item['id']:<8} {item['pid']:<8} {item.get('started_at', '-'):<27} {item.get('cwd', '-')}", file=output)
    return 0


def terminate_session(item: dict, timeout: float = SESSION_CLOSE_TIMEOUT_SECONDS) -> tuple[bool, str]:
    pid = int(item["pid"])
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True, "已结束"
    except OSError as exc:
        return False, str(exc)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and process_alive(pid):
        time.sleep(0.05)
    if process_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return True, "已关闭"
        except OSError as exc:
            return False, str(exc)
    return True, "已关闭"


def close_sessions(path: Path, ids: list[str], confirm: bool = True, input_stream=None, output=None) -> int:
    input_stream = sys.stdin if input_stream is None else input_stream
    output = sys.stdout if output is None else output
    sessions = prune_sessions(path, load_sessions(path))
    selected = [item for item in sessions if item.get("id") in ids]
    if not selected:
        print("未找到指定的运行会话。", file=output)
        return 0 if not ids else 1
    if confirm:
        answer = input(f"确认关闭 {len(selected)} 个会话？[y/N] ",) if input_stream is sys.stdin else input_stream.readline()
        if answer.strip().lower() not in {"y", "yes"}:
            print("已取消。", file=output)
            return 0
    remaining = [item for item in sessions if item.get("id") not in ids]
    status = 0
    for item in selected:
        ok, message = terminate_session(item)
        print(f"{item['id']}: {message}", file=output)
        if not ok:
            remaining.append(item)
            status = 1
    save_sessions(path, remaining)
    return status


def session_command(args: list[str], env: dict | None = None, input_stream=None, output=None) -> int:
    env = os.environ if env is None else env
    output = sys.stdout if output is None else output
    path = get_session_state_path(env)
    if not args or args == ["list"]:
        return list_sessions(path, output)
    if args[0] != "close":
        print("用法: codex session [list|close]", file=sys.stderr)
        return 2
    yes = "--yes" in args
    targets = [arg for arg in args[1:] if arg != "--yes"]
    sessions = prune_sessions(path, load_sessions(path))
    if "--all" in targets:
        ids = [item["id"] for item in sessions]
    elif targets:
        ids = targets
    else:
        print("选择要关闭的会话（编号，逗号分隔）：", file=output)
        for index, item in enumerate(sessions, 1):
            print(f"{index}. {item['id']} PID={item['pid']} cwd={item.get('cwd', '-')}", file=output)
        raw = (input_stream or sys.stdin).readline()
        ids = [sessions[int(value.strip()) - 1]["id"] for value in raw.split(",") if value.strip().isdigit() and 0 < int(value.strip()) <= len(sessions)]
    return close_sessions(path, ids, confirm=not yes, input_stream=input_stream, output=output)


def get_log_path(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    configured = env.get(LOG_PATH_ENV)
    if configured:
        return Path(configured).expanduser()

    home = Path(env.get("HOME", str(Path.home()))).expanduser()
    codex_home = env.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser() / "log" / "codex-tui.log"
    return home / ".codex" / "log" / "codex-tui.log"


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def find_real_codex(
    env: dict | None = None,
    path_env: str | None = None,
    wrapper_path: Path | None = None,
) -> Path | None:
    env = os.environ if env is None else env
    configured = env.get(REAL_CODEX_ENV)
    if configured:
        return Path(configured).expanduser()

    wrapper_path = WRAPPER_PATH if wrapper_path is None else Path(wrapper_path)
    wrapper_resolved = wrapper_path.resolve()
    path_env = env.get("PATH", "") if path_env is None else path_env

    for directory in path_env.split(os.pathsep):
        if not directory:
            continue

        candidate = Path(directory).expanduser() / "codex"
        if not _is_executable(candidate):
            continue

        try:
            if candidate.resolve() == wrapper_resolved:
                continue
        except OSError:
            continue

        return candidate.resolve()

    return None


def extract_log_field(line: str, field: str, default: str = "N/A") -> str:
    pattern = LOG_FIELD_PATTERNS.get(field)
    if pattern is None:
        pattern = re.compile(rf"\b{re.escape(field)}=(?:\"([^\"]*)\"|([^\s}},]+))")
        LOG_FIELD_PATTERNS[field] = pattern
    match = pattern.search(line)
    if not match:
        return default
    return (match.group(1) or match.group(2) or default).rstrip(",")


def extract_http_status(text: str) -> int | None:
    match = HTTP_STATUS_PATTERN.search(text) or COMMON_HTTP_STATUS_PATTERN.search(text)
    return int(match.group(1)) if match else None


def classify_upstream_error(text: str) -> str:
    lowered = text.lower()
    if extract_http_status(text) in (401, 403) or any(keyword in lowered for keyword in (
        "unauthorized",
        "authentication",
        "invalid api key",
        "invalid_api_key",
    )):
        return "authentication"
    if extract_http_status(text) == 429 or any(keyword in lowered for keyword in (
        "rate limit",
        "rate_limit",
        "insufficient_quota",
        "quota exceeded",
    )):
        return "rate-limit"
    if any(keyword in lowered for keyword in (
        "response stream connection",
        "failed to connect response stream",
        "error connecting to stream",
    )):
        return "stream-connect"
    if any(keyword in lowered for keyword in (
        "stream disconnected before completion",
        "stream closed before response.completed",
        "response stream disconnected",
    )):
        return "stream-disconnected"
    if any(keyword in lowered for keyword in (
        "retries exhausted",
        "retry limit",
        "max retries",
        "maximum retries",
    )):
        return "retry-exhausted"
    if extract_http_status(text) is not None or any(keyword in lowered for keyword in (
        "connection refused",
        "connection reset",
        "dns error",
        "timed out",
        "timeout",
        "error sending request",
        "http error",
    )):
        return "http-connection"
    return "upstream-error"


def parse_upstream_failure(line: str):
    marker = "Turn error:"
    marker_index = line.find(marker)
    if marker_index < 0 or "ToolCall:" in line[:marker_index]:
        return None

    raw_summary = line[marker_index + len(marker):].strip()
    # Multiline diagnostics can contain response bodies and request headers.
    public_summary = re.split(r"(?i)[\r\n{]|\b(?:body|headers|response body)\s*[:=]", raw_summary, maxsplit=1)[0]
    summary = sanitize_error_summary(public_summary or ("上游请求失败" if raw_summary else ""))
    if not summary:
        return None

    lowered = raw_summary.lower()
    context = line[:marker_index]
    return {
        "thread_id": extract_log_field(context, "thread_id", extract_log_field(context, "thread.id")),
        "turn_id": extract_log_field(context, "turn_id", extract_log_field(
            context, "turn.id", extract_log_field(context, "sub_id"))),
        "cwd": extract_log_field(context, "cwd"),
        "error_category": classify_upstream_error(raw_summary),
        "http_status": extract_http_status(raw_summary),
        "retry_exhausted": any(keyword in lowered for keyword in (
            "retries exhausted",
            "retry limit",
            "max retries",
            "maximum retries",
        )),
        "summary": summary,
    }


class BoundedSeen:
    def __init__(self, max_items: int = MAX_DEDUPE_ITEMS):
        self.max_items = max_items
        self.items = OrderedDict()

    def add(self, key: tuple) -> bool:
        if key in self.items:
            self.items.move_to_end(key)
            return False
        self.items[key] = None
        if len(self.items) > self.max_items:
            self.items.popitem(last=False)
        return True


def emit_once(seen: set, key: str, message: str) -> bool:
    if key in seen:
        return False
    seen.add(key)
    print(message, file=sys.stderr)
    return True


def emit_throttled(
    last_emitted: dict,
    key: str,
    message: str,
    interval: float = LOG_ERROR_THROTTLE_SECONDS,
    now: float | None = None,
) -> bool:
    current = time.monotonic() if now is None else now
    previous = last_emitted.get(key)
    if previous is not None and current - previous < interval:
        return False
    last_emitted[key] = current
    print(message, file=sys.stderr)
    return True


def send_notification(event_type: str, event: dict, notify_script: Path) -> bool:
    body = {
        "source": "codex-wrapper",
        "type": event_type,
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }
    body.update(event)

    ok, error = start_background_notification(body, notify_script)
    if not ok:
        print(f"codex-wrapper: notify launch failed: {error}", file=sys.stderr)
    return ok


class FailureLogs:
    """Snapshot before launching Codex, then consume only appended records."""

    def __init__(self, path):
        self.path = path
        self.database = path.with_name("logs_2.sqlite")
        self.text_inode = self.db_inode = None
        self.position = self.last_id = 0
        self.pending = b""
        self.started = time.time()
        self.missing_since = self.started
        self.diagnostics = {}
        self.warned = set()
        self.read(initial=True)

    def read_text(self, initial, final):
        with self.path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            inode = (stat.st_dev, stat.st_ino)
            if inode != self.text_inode or stat.st_size < self.position:
                self.text_inode = inode
                self.position = 0
                self.pending = b""
            if initial:
                self.position = stat.st_size
                return []
            handle.seek(self.position)
            chunk = self.pending + handle.read()
            self.position = handle.tell()
        lines = chunk.split(b"\n")
        self.pending = b"" if final else lines.pop()
        return [(line.decode("utf-8", "replace"), None) for line in lines if b"Turn error:" in line]

    def read_sqlite(self, initial, final):
        stat = self.database.stat()
        inode = (stat.st_dev, stat.st_ino)
        uri = self.database.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
            high = db.execute("SELECT coalesce(max(id),0) FROM logs").fetchone()[0]
            if inode != self.db_inode or high < self.last_id:
                self.last_id = 0
                self.db_inode = inode
            if initial or high == self.last_id:
                self.last_id = high
                return []
            rows = db.execute("""
                SELECT feedback_log_body, thread_id FROM logs
                WHERE id > ? AND id <= ? AND ts >= ?
                  AND target = 'codex_core::session::turn'
                  AND instr(feedback_log_body, 'Turn error:') > 0
                ORDER BY id
            """, (self.last_id, high, int(self.started))).fetchall()
            self.last_id = high
            return rows

    def read(self, initial=False, final=False):
        events = []
        available = False
        for reader in (self.read_sqlite, self.read_text):
            try:
                rows = reader(initial, final)
                available = True
            except FileNotFoundError:
                continue
            except (OSError, sqlite3.Error) as exc:
                emit_throttled(self.diagnostics, reader.__name__,
                               f"codex-wrapper: {reader.__name__} failed: {exc}")
                continue
            for line, thread_id in rows:
                event = parse_upstream_failure(line)
                if event:
                    if thread_id:
                        event["thread_id"] = thread_id
                    events.append(event)
                elif "ToolCall:" not in line:
                    emit_once(self.warned, "failure-parse", "codex-wrapper: unrecognized Turn error format")
        if available:
            self.missing_since = None
        elif self.missing_since is None:
            self.missing_since = time.time()
        elif time.time() - self.missing_since >= LOG_MISSING_WARNING_SECONDS:
            emit_once(self.warned, "missing-log",
                      f"codex-wrapper: log file not found in {self.path.parent}; check log_dir")
        return events


def notify_failure_once(event, notify_script, seen):
    # Two log sources and multiple wrappers can observe the same turn.
    key = (event["thread_id"], event["turn_id"])
    if "N/A" in key:
        key += (event["error_category"], event["summary"], int(time.time() // 10))
    if not seen.add(key):
        return
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    path = get_session_state_path().with_name("failures.json")
    launched = False
    try:
        with _session_file_lock(path):
            try:
                entries = json.loads(path.read_text())
            except (FileNotFoundError, ValueError):
                entries = []
            if not isinstance(entries, list):
                entries = []
            if digest in entries:
                return
            launched = send_notification("upstream-response-failed", event, notify_script)
            if launched:
                entries.append(digest)
                with os.fdopen(os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w") as out:
                    json.dump(entries[-MAX_DEDUPE_ITEMS:], out)
    except OSError:
        if not launched:
            launched = send_notification("upstream-response-failed", event, notify_script)
    if not launched:
        seen.items.pop(key, None)


def monitor_log(stop_event: threading.Event, logs: FailureLogs, notify_script: Path):
    seen = BoundedSeen()
    while True:
        final = stop_event.is_set()
        for event in logs.read(final=final):
            notify_failure_once(event, notify_script, seen)
        if final:
            return
        stop_event.wait(POLL_INTERVAL_SECONDS)


def main() -> int:
    env = os.environ.copy()
    if sys.argv[1:2] == ["session"]:
        return session_command(sys.argv[2:], env)
    real_codex_bin = find_real_codex(env)
    if real_codex_bin is None:
        print(
            f"codex-wrapper: real codex not found in PATH; set {REAL_CODEX_ENV}",
            file=sys.stderr,
        )
        return 127

    log_path = get_log_path(env)
    notify_script = get_notify_script(env)

    logs = FailureLogs(log_path)
    stop_event = threading.Event()
    process = subprocess.Popen([str(real_codex_bin), *sys.argv[1:]], env=env)
    monitor = threading.Thread(
        target=monitor_log,
        args=(stop_event, logs, notify_script),
        daemon=True,
    )
    monitor.start()
    state_path = get_session_state_path(env)
    session = None
    try:
        session = register_session(state_path, process.pid, sys.argv[1:])
    except (OSError, RuntimeError) as exc:
        print(f"codex-wrapper: session registration failed: {exc}", file=sys.stderr)
    try:
        return_code = process.wait()
    finally:
        if session is not None:
            unregister_session(state_path, session["id"])
        stop_event.set()
        monitor.join(timeout=1)
    return return_code


if __name__ == "__main__":
    sys.exit(main())
