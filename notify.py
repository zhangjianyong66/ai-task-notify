#!/usr/bin/env python3
"""
AI Task Notify - Claude Code / Codex 任务完成通知脚本

支持的通知渠道:
- Linux 本机提示音 (sound)
- 企业微信 (WeCom)
- 飞书 (Feishu)
- 钉钉 (DingTalk)
- 邮件 (Email)

使用方式:
1. Claude Code (Stop hook): 通过 stdin 接收 JSON
2. Codex CLI (notify): 通过命令行参数接收 JSON
"""

import shutil
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import os
import re
import hmac
import hashlib
import base64
import time
import uuid
import subprocess
import urllib.request
import urllib.error
import urllib.parse
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from pathlib import Path
from datetime import datetime
from typing import Optional


MAX_COMMAND_PREVIEW = 300
MAX_ERROR_SUMMARY = 300
MAX_MESSAGE_PREVIEW = 500
NOTIFY_SCRIPT_ENV = "CODEX_WRAPPER_NOTIFY_SCRIPT"

SENSITIVE_QUOTED_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)([\"']?(?:authorization|api[_-]?key|token|secret|password)[\"']?"
    r"\s*[:=]\s*)([\"']).*?\2"
)
SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)([\"']?(?:authorization|api[_-]?key|token|secret|password)[\"']?"
    r"\s*[:=]\s*)(?:Bearer\s+)?[^\s,;}\"']+"
)
BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[^\s,;}]+")
URL_WITH_QUERY_PATTERN = re.compile(r"(https?://[^\s?#]+)\?[^\s]+", re.IGNORECASE)
LONG_SECRET_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"(?=[A-Za-z0-9_-]{24,}(?![A-Za-z0-9_-]))"
    r"(?=[A-Za-z0-9_-]*[A-Za-z])"
    r"(?=[A-Za-z0-9_-]*\d)"
    r"[A-Za-z0-9_-]+"
)


def load_env(env_path: Optional[str] = None) -> dict:
    """加载 .env 文件"""
    env = {}

    if env_path is None:
        env_path = Path(__file__).parent / ".env"
    else:
        env_path = Path(env_path)

    if not env_path.exists():
        return env

    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip().strip("\"'")

    return env


def get_config(env: dict, key: str, default: str = "") -> str:
    """获取配置，优先使用环境变量"""
    return os.environ.get(key, env.get(key, default))


EVENT_RULES = {
    "agent-turn-complete": "NOTIFY_CHANNELS_COMPLETE",
    "question-required": "NOTIFY_CHANNELS_QUESTION",
    "approval-required": "NOTIFY_CHANNELS_APPROVAL",
    "upstream-response-failed": "NOTIFY_CHANNELS_FAILURE",
    "Notification": "NOTIFY_CHANNELS_KIMI",
}


def get_enabled_channels(env: dict, event_type: str = "test") -> list:
    """空事件规则继承全局配置，off 关闭该事件。"""
    channels_str = get_config(env, "NOTIFY_CHANNELS", "")
    rule = EVENT_RULES.get(event_type)
    if rule:
        channels_str = get_config(env, rule, "").strip() or channels_str
    if channels_str.strip().lower() == "off":
        return []
    if not channels_str:
        return []
    return list(dict.fromkeys(c.strip().lower() for c in channels_str.split(",") if c.strip()))


def http_post(url: str, data: dict, headers: Optional[dict] = None) -> tuple:
    """发送 HTTP POST 请求"""
    if headers is None:
        headers = {}
    headers["Content-Type"] = "application/json"

    json_data = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=json_data, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")
    except (urllib.error.URLError, OSError):
        return 0, ""


# ============ 企业微信 ============

def send_wecom(env: dict, title: str, content: str) -> bool:
    """发送企业微信通知"""
    webhook_url = get_config(env, "WECOM_WEBHOOK_URL")
    if not webhook_url:
        return False

    data = {
        "msgtype": "markdown",
        "markdown": {
            "content": f"### {title}\n{content}"
        }
    }

    status, resp = http_post(webhook_url, data)
    return webhook_result("wecom", status, resp)


# ============ 飞书 ============

def gen_feishu_sign(secret: str, timestamp: str) -> str:
    """生成飞书签名"""
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256
    ).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def send_feishu(env: dict, title: str, content: str) -> bool:
    """发送飞书通知"""
    webhook_url = get_config(env, "FEISHU_WEBHOOK_URL")
    if not webhook_url:
        return False

    secret = get_config(env, "FEISHU_SECRET")

    data = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": title
                },
                "template": "blue"
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": content
                }
            ]
        }
    }

    if secret:
        timestamp = str(int(time.time()))
        sign = gen_feishu_sign(secret, timestamp)
        data["timestamp"] = timestamp
        data["sign"] = sign

    status, resp = http_post(webhook_url, data)
    return webhook_result("feishu", status, resp)


# ============ 钉钉 ============

def gen_dingtalk_sign(secret: str, timestamp: str) -> str:
    """生成钉钉签名"""
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256
    ).digest()
    return urllib.parse.quote_plus(base64.b64encode(hmac_code).decode("utf-8"))


def send_dingtalk(env: dict, title: str, content: str) -> bool:
    """发送钉钉通知"""
    webhook_url = get_config(env, "DINGTALK_WEBHOOK_URL")
    if not webhook_url:
        return False

    secret = get_config(env, "DINGTALK_SECRET")

    if secret:
        timestamp = str(int(time.time() * 1000))
        sign = gen_dingtalk_sign(secret, timestamp)
        separator = "&" if "?" in webhook_url else "?"
        webhook_url = f"{webhook_url}{separator}timestamp={timestamp}&sign={sign}"

    data = {
        "msgtype": "markdown",
        "markdown": {
            "title": title,
            "text": f"### {title}\n{content}"
        }
    }

    status, resp = http_post(webhook_url, data)
    return webhook_result("dingtalk", status, resp)


# ============ 邮件 ============

def send_email(env: dict, title: str, content: str) -> bool:
    """发送邮件通知"""
    smtp_host = get_config(env, "SMTP_HOST")
    smtp_user = get_config(env, "SMTP_USER")
    smtp_password = get_config(env, "SMTP_PASSWORD")
    email_from = get_config(env, "EMAIL_FROM")
    email_to = get_config(env, "EMAIL_TO")

    if not all([smtp_host, smtp_user, smtp_password, email_from, email_to]):
        return False

    smtp_port = int(get_config(env, "SMTP_PORT") or "465")
    use_ssl = get_config(env, "SMTP_USE_SSL", "true").lower() == "true"

    recipients = [e.strip() for e in email_to.split(",") if e.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = title
    msg["From"] = email_from
    msg["To"] = ", ".join(recipients)

    html_content = f"""
    <html>
    <body>
        <h2>{title}</h2>
        <pre style="background-color: #f5f5f5; padding: 15px; border-radius: 5px;">
{content}
        </pre>
    </body>
    </html>
    """

    msg.attach(MIMEText(content, "plain", "utf-8"))
    msg.attach(MIMEText(html_content, "html", "utf-8"))

    client = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    server = client(smtp_host, smtp_port, timeout=10)
    try:
        if not use_ssl:
            server.starttls()
        server.login(smtp_user, smtp_password)
        return not server.sendmail(email_from, recipients, msg.as_string())
    finally:
        server.close()


class DeliveryError(Exception):
    """仅接受固定错误类别或数字状态码，不携带服务端响应。"""

    def __init__(self, reason, transient=False):
        super().__init__(reason)
        self.transient = transient


def webhook_result(channel, status, response):
    if status != 200:
        raise DeliveryError(f"http_{status}" if status else "network_error",
                            status in (0, 408, 429) or 500 <= status < 600)
    result = json.loads(response)
    code = (result.get("code", result.get("StatusCode")) if channel == "feishu"
            else result.get("errcode"))
    if code == 0:
        return True
    if not isinstance(code, int):
        raise DeliveryError("invalid_response")
    raise DeliveryError(f"api_{code}", (channel, code) in {
        ("feishu", 9499), ("feishu", 99991400), ("wecom", 45009),
    })


SOUND_FILES = {
    "agent-turn-complete": "complete",
    "question-required": "message",
    "approval-required": "bell",
    "upstream-response-failed": "dialog-error",
}


def sound_path(event_type):
    name = SOUND_FILES.get(event_type, "complete")
    for theme in ("freedesktop", "Yaru"):
        path = Path("/usr/share/sounds") / theme / "stereo" / (name + ".oga")
        if path.is_file():
            return path
    return None


def send_sound(env, title, content):
    path = sound_path(env.get("_event_type", "test"))
    if not path:
        raise DeliveryError("missing_sound")
    for player in ("pw-play", "paplay"):
        executable = shutil.which(player)
        if not executable:
            continue
        try:
            result = subprocess.run([executable, str(path)], timeout=5, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    raise DeliveryError("playback_failed")


# ============ 通知调度 ============

CHANNEL_HANDLERS = {
    "sound": send_sound,
    "wecom": send_wecom,
    "feishu": send_feishu,
    "dingtalk": send_dingtalk,
    "email": send_email,
}


LOG_LIMIT = 1024 * 1024


def record_delivery(event_type, channel, success, attempts, reason, notification_id=None):
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    directory = root / "ai-task-notify"
    path = directory / "delivery.jsonl"
    record = {"time": datetime.now().astimezone().isoformat(), "event": event_type,
              "channel": channel, "success": success, "attempts": attempts, "reason": reason,
              "notification_id": notification_id or uuid.uuid4().hex}
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as log:
            if os.name == "posix":
                import fcntl
                fcntl.flock(log, fcntl.LOCK_EX)
                os.fchmod(log.fileno(), 0o600)
            line = (json.dumps(record) + "\n").encode()
            if os.fstat(log.fileno()).st_size + len(line) > LOG_LIMIT:
                log.truncate(0)
            log.write(line)
    except OSError:
        print("Cannot write delivery log", file=sys.stderr)


def deliver(channel, env, title, content, event_type, retries, notification_id=None):
    handler = CHANNEL_HANDLERS[channel]
    for attempt in range(1, retries + 2):
        transient = False
        try:
            ok = handler(env, title, content)
            reason = "" if ok else "missing_config_or_rejected"
        except Exception as exc:
            ok = False
            reason = type(exc).__name__
            if isinstance(exc, DeliveryError):
                reason, transient = str(exc), exc.transient
            elif isinstance(exc, smtplib.SMTPResponseException):
                reason = f"smtp_{exc.smtp_code}"
                transient = 400 <= exc.smtp_code < 500
            elif isinstance(exc, smtplib.SMTPServerDisconnected):
                transient = True
            elif isinstance(exc, OSError) and not isinstance(exc, smtplib.SMTPException):
                transient = True
        if not transient or attempt > retries:
            break
        time.sleep(2 ** (attempt - 1))
    record_delivery(event_type, channel, ok, attempt, reason, notification_id)
    return ok


def send_notification(env: dict, title: str, content: str, event_type="test", retries=2) -> dict:
    """各渠道独立投递，结果按配置顺序返回。"""
    if event_type in {"Stop", "stop"}:
        event_type = "agent-turn-complete"
    channels = get_enabled_channels(env, event_type)
    return _dispatch_channels(env, channels, title, content, event_type, retries)


def _dispatch_channels(env, channels, title, content, event_type, retries):
    channels = [c for c in channels if c in CHANNEL_HANDLERS]
    if not channels:
        return {}
    safe_event = event_type if event_type in (*SOUND_FILES, "test", "Notification") else "other"
    notification_id = uuid.uuid4().hex
    with ThreadPoolExecutor(max_workers=len(channels)) as pool:
        jobs = {c: pool.submit(deliver, c, dict(env, _event_type=safe_event),
                               title, content, safe_event, retries, notification_id) for c in channels}
        return {c: job.result() for c, job in jobs.items()}


def test_channel(env: dict, channel: str) -> bool:
    """显式测试单个渠道，忽略全局及事件渠道选择，仍读取渠道凭据。"""
    results = _dispatch_channels(env, [channel], "AI Task Notify 配置测试",
                                 "通知渠道测试。", "test", 2)
    return results.get(channel, False)


def format_json_block(data: dict, limit: int = 1000) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)[:limit]


def truncate_text(text: str, limit: int = MAX_COMMAND_PREVIEW) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def sanitize_error_summary(text: str, limit: int = MAX_ERROR_SUMMARY) -> str:
    """生成适合通知的脱敏错误摘要。"""
    summary = " ".join(str(text or "").split())
    summary = URL_WITH_QUERY_PATTERN.sub(r"\1?[REDACTED]", summary)
    summary = SENSITIVE_QUOTED_ASSIGNMENT_PATTERN.sub(r"\1[REDACTED]", summary)
    summary = SENSITIVE_ASSIGNMENT_PATTERN.sub(r"\1[REDACTED]", summary)
    summary = BEARER_PATTERN.sub("Bearer [REDACTED]", summary)
    summary = LONG_SECRET_PATTERN.sub("[REDACTED]", summary)
    return truncate_text(summary, limit)


def get_notify_script(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    configured = env.get(NOTIFY_SCRIPT_ENV)
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve()


def start_background_notification(
    data: dict,
    notify_script: Path | str | None = None,
) -> tuple[bool, str]:
    """后台启动通知脚本，返回 (是否启动成功, 错误信息)。"""
    script = Path(notify_script or __file__).resolve()
    try:
        subprocess.Popen(
            [sys.executable, str(script), json.dumps(data, ensure_ascii=False)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except (OSError, ValueError) as exc:
        return False, str(exc)
    return True, ""


def format_input_messages(messages) -> str:
    if not isinstance(messages, list):
        return truncate_text(str(messages or "(无)"), MAX_MESSAGE_PREVIEW)

    parts = []
    for item in messages:
        if isinstance(item, str):
            text = item
        elif isinstance(item, dict):
            text = item.get("text") or item.get("content") or item.get("message") or ""
        else:
            text = str(item)
        if text:
            parts.append(str(text))
    return truncate_text("\n".join(parts) or "(无)", MAX_MESSAGE_PREVIEW)


def format_option_labels(option_labels: list[str], limit: int = 6) -> str:
    if not option_labels:
        return "(无)"

    labels = [f"{index}. {truncate_text(label, 80)}" for index, label in enumerate(option_labels[:limit], start=1)]
    if len(option_labels) > limit:
        labels.append(f"... 还有 {len(option_labels) - limit} 个选项")
    return "\n".join(labels)


def format_message(source: str, event_type: str, data: dict) -> tuple:
    """格式化通知消息，返回 (title, content)"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if source == "claude-code":
        # Claude Code 直接传入 last_assistant_message 字段
        last_message = data.get("last_assistant_message", "")[:500]

        title = "🤖 Claude Code 任务完成"
        content = f"""**时间**: {now}
**工作目录**: {data.get('cwd', 'N/A')}
**会话ID**: {data.get('session_id', 'N/A')[:8]}...

**最后消息**:
{last_message or '(无内容)'}"""

    elif source == "kimi":
        hook_event = data.get("hook_event_name", event_type)

        if hook_event == "Stop":
            title = "🤖 Kimi 任务完成"
            content = f"""**时间**: {now}
**工作目录**: {data.get('cwd', 'N/A')}
**会话ID**: {data.get('session_id', 'N/A')[:8]}...
**事件**: Agent 轮次结束"""
        elif hook_event == "Notification":
            notif_type = data.get("notification_type", "")
            notif_title = data.get("title", "")
            notif_body = data.get("body", "")[:800]
            severity = data.get("severity", "info")

            if notif_type == "permission_prompt":
                title = "🔔 Kimi 需要执行审批"
            else:
                title = f"🔔 Kimi 通知: {notif_title or notif_type}"

            content = f"""**时间**: {now}
**通知类型**: {notif_type}
**严重程度**: {severity}
**工作目录**: {data.get('cwd', 'N/A')}

**内容**:
{notif_body or '(无内容)'}"""
        else:
            title = f"🤖 Kimi 事件: {hook_event}"
            content = f"""**时间**: {now}
**工作目录**: {data.get('cwd', 'N/A')}
**会话ID**: {data.get('session_id', 'N/A')[:8]}...

**原始数据**:
```json
{json.dumps(data, ensure_ascii=False, indent=2)[:1000]}
```"""

    elif source in {"codex", "codex-hook", "codex-wrapper"}:
        if event_type == "agent-turn-complete":
            title = "🤖 Codex 任务完成"
            content = f"""**时间**: {now}
**工作目录**: {data.get('cwd', 'N/A')}
**线程**: {data.get('thread-id', data.get('thread_id', 'N/A'))}
**轮次**: {data.get('turn-id', data.get('turn_id', 'N/A'))}

**用户输入**:
{format_input_messages(data.get('input-messages', data.get('input_messages')))}

**最后回复**:
{truncate_text(data.get('last-assistant-message', data.get('last_assistant_message', '(无)')), 800)}"""
        elif event_type == "approval-required":
            title = "🔐 Codex 需要提权审批"
            content = f"""**时间**: {now}
**工作目录**: {data.get('cwd', data.get('workdir', 'N/A'))}
**会话**: {data.get('session_id', data.get('thread_id', 'N/A'))}
**轮次**: {data.get('turn_id', 'N/A')}
**工具**: {data.get('tool_name', 'N/A')}
**审批原因**: {truncate_text(data.get('description', data.get('justification', '(无)')), 300)}
**调用摘要**: `{truncate_text(data.get('command') or data.get('tool_input_summary') or data.get('cmd') or '(无)')}`"""
        elif event_type == "question-required":
            title = "❓ Codex 发起了提问"
            content = f"""**时间**: {now}
**工作目录**: {data.get('cwd', 'N/A')}
**线程**: {data.get('thread_id', 'N/A')}
**轮次**: {data.get('turn_id', 'N/A')}
**问题ID**: {data.get('question_id', 'N/A')}
**问题标题**: {data.get('question_header', '(无)')}
**提问工具**: {data.get('tool_name', 'N/A')}
**问题数量**: {data.get('question_count', 1)}

**问题**:
{truncate_text(data.get('question_text', '(无)'), 500)}

**选项**:
{format_option_labels(data.get('option_labels') or [])}"""
        elif event_type == "upstream-response-failed":
            category_labels = {
                "authentication": "认证或授权失败",
                "rate-limit": "限流或额度不足",
                "stream-connect": "响应流连接失败",
                "stream-disconnected": "响应流中断",
                "retry-exhausted": "重试耗尽",
                "http-connection": "HTTP 或连接失败",
                "upstream-error": "其他上游错误",
            }
            category = data.get("error_category", "upstream-error")
            status = data.get("http_status") or "N/A"
            title = "🚨 Codex 上游响应失败"
            content = f"""**时间**: {now}
**工作目录**: {data.get('cwd', 'N/A')}
**线程**: {data.get('thread_id', 'N/A')}
**轮次**: {data.get('turn_id', 'N/A')}
**错误类别**: {category_labels.get(category, category)}
**HTTP 状态**: {status}
**重试耗尽**: {'是' if data.get('retry_exhausted') else '否'}

**错误摘要**:
{sanitize_error_summary(data.get('summary', '(无)'))}"""
        else:
            title = f"🤖 Codex 事件: {event_type}"
            content = f"""**时间**: {now}
**事件类型**: {event_type}

**原始数据**:
```json
{format_json_block(data)}
```"""

    else:
        title = "🤖 AI 任务完成"
        content = f"""**时间**: {now}
**来源**: {source}

**数据**:
```json
{format_json_block(data)}
```"""

    return title, content


# Codex TUI 0.179.0 的 thread_title_prompt。仅允许字符数上限变化。
CODEX_TITLE_PREFIX = re.compile(
    r"Generate a concise, single-line task title of at most [0-9]+ characters and under five "
    r"words where possible\. Start with an imperative verb\. Capitalize only the first word "
    r"unless the user's language, proper nouns, acronyms, or code terms require otherwise\. "
    r"Preserve ticket references exactly\. Write in the user's language\. Do not use quotes, "
    r"markdown, or trailing punctuation\. Do not answer the request\.\n\nUser prompt:\n"
)


def is_codex_title_generation(data: dict) -> bool:
    messages = data.get("input-messages", data.get("input_messages"))
    return (
        isinstance(messages, list)
        and len(messages) == 1
        and isinstance(messages[0], str)
        and CODEX_TITLE_PREFIX.match(messages[0]) is not None
    )


def parse_input() -> tuple:
    """
    解析输入，返回 (source, event_type, data)

    Claude Code: 通过 stdin 传入 JSON
    Codex: 通过命令行参数传入 JSON
    """
    data = {}
    source = "unknown"
    event_type = ""

    # 尝试从命令行参数读取 (Codex 方式)
    if len(sys.argv) > 1:
        try:
            data = json.loads(sys.argv[1])
            source = data.get("source", "codex")
            event_type = data.get("type", "")

            # Codex 只处理已知事件
            if source == "codex" and (
                event_type != "agent-turn-complete" or is_codex_title_generation(data)
            ):
                return source, event_type, None
            if source == "codex-hook" and event_type not in {"approval-required", "question-required"}:
                return source, event_type, None
            if source == "codex-wrapper" and event_type not in {
                "question-required",
                "upstream-response-failed",
            }:
                return source, event_type, None

        except json.JSONDecodeError:
            pass

    # 尝试从 stdin 读取 (Claude Code / Kimi CLI 方式)
    if not data and not sys.stdin.isatty():
        try:
            stdin_data = sys.stdin.read()
            if stdin_data.strip():
                data = json.loads(stdin_data)
                if "hook_event_name" in data:
                    source = "kimi"
                    event_type = data.get("hook_event_name", "")
                else:
                    source = "claude-code"
                    event_type = "stop"
        except json.JSONDecodeError:
            pass

    return source, event_type, data


def main() -> int:
    # 加载配置
    env = load_env()

    # 解析输入
    source, event_type, data = parse_input()

    # Kimi Stop hook 防循环：如果 stop_hook_active 为 true，跳过通知
    if source == "kimi" and event_type == "Stop" and data and data.get("stop_hook_active"):
        return 0

    if data is None:
        # 事件类型不需要处理
        return 0

    if not data:
        print("No valid input data", file=sys.stderr)
        return 1

    # 格式化消息
    title, content = format_message(source, event_type, data)

    if event_type in {"Stop", "stop"}:
        event_type = "agent-turn-complete"
    elif (source == "kimi" and event_type == "Notification"
          and data.get("notification_type") == "permission_prompt"):
        event_type = "approval-required"

    if not get_enabled_channels(env, event_type):
        print("No notification channels enabled", file=sys.stderr)
        return 0

    # 发送通知
    results = send_notification(env, title, content, event_type)

    # 输出结果
    success_count = sum(1 for v in results.values() if v)
    print(f"Notifications sent: {success_count}/{len(results)}")
    for channel, success in results.items():
        status = "✓" if success else "✗"
        print(f"  {status} {channel}")

    return 0 if success_count > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
