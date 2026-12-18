"""桌面管理器的数据层。无图形依赖，配置以磁盘文件为准。"""

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import setup_config as config

CHANNELS = dict(zip(config.KNOWN_CHANNELS, ("本机提示音", "企业微信", "飞书", "钉钉", "邮件")))
RULES = dict(zip(config.RULE_FIELDS, ("任务完成", "等待提问", "等待审批", "上游最终失败", "Kimi 其他通知")))
EVENTS = dict(zip(("agent-turn-complete", "question-required", "approval-required",
                   "upstream-response-failed", "Notification"), RULES.values()))
EVENTS.update(test="渠道测试", other="其他事件")


def validate(values, channel=None):
    effective = dict(values)
    effective.update({k: os.environ[k] for k in config.ALL_KNOWN_FIELDS if k in os.environ})
    if channel:
        effective["NOTIFY_CHANNELS"] = channel
        for key in RULES:
            effective.pop(key, None)
    missing = config.missing_notification_fields(effective)
    if missing:
        raise ValueError("请检查配置项 " + "、".join(k.split("(")[0] for k in missing))
    port = effective.get("SMTP_PORT", "")
    if channel in (None, "email") and port and not (port.isascii() and port.isdigit()
                                                   and len(port) <= 5 and 0 < int(port) <= 65535):
        raise ValueError("邮件端口应在 1 到 65535 之间")


class Settings:
    def __init__(self, path):
        self.path = path
        self.reload()

    def reload(self):
        if self.path.is_symlink():
            raise ValueError("配置文件为符号链接，请检查仓库中的 .env")
        digest = config.file_hash(self.path)
        if self.path.exists() and (digest is None or not self.path.is_file()):
            raise OSError("无法读取 .env")
        values = config.load_dotenv(self.path)
        self.values = {k: v for k, v in values.items() if k in config.ALL_KNOWN_FIELDS}
        self.digest = digest

    def save(self, values):
        validate(values)
        changes = {k: v for k, v in values.items()
                   if k in config.ALL_KNOWN_FIELDS and v != self.values.get(k, "")}
        for key, value in changes.items():
            if (value and value.splitlines() != [value]) or value != value.strip().strip("\"'") or "\0" in value:
                raise ValueError(f"请检查 {key} 的换行、首尾空格或引号")
        if self.path.is_symlink() or config.file_hash(self.path) != self.digest:
            raise ValueError("配置已在外部更改，请重新加载后再保存")
        content = config._env_content(self.path, changes)
        if config.file_hash(self.path) != self.digest:
            raise ValueError("配置已在外部更改，请重新加载后再保存")
        config.write_atomic(self.path, content, 0o600)
        self.reload()


@dataclass
class Notice:
    key: str
    time: datetime
    event: str
    deliveries: list = field(default_factory=list)

    @property
    def successes(self):
        return sum(d["success"] for d in self.deliveries)

    @property
    def status(self):
        if self.successes == len(self.deliveries):
            return "全部成功"
        return "部分失败" if self.successes else "全部失败"

    def matches(self, event, channel, status):
        if event and self.event != event:
            return False
        return any((not channel or channel == d["channel"]) and
                   (status is None or d["success"] == status) for d in self.deliveries)


def read_history(path: Path):
    """允许末行尚未写完。旧记录没有关联键，不能据时间合并。"""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    groups = {}
    for index, line in enumerate(data.splitlines()):
        try:
            d = json.loads(line)
            date = datetime.fromisoformat(d["time"]).astimezone()
            if d["channel"] not in CHANNELS or type(d["success"]) is not bool:
                continue
            if type(d["attempts"]) is not int or not 1 <= d["attempts"] <= 3:
                continue
            event = d["event"]
            if event in ("Stop", "stop"):
                event = "agent-turn-complete"
            if event not in EVENTS:
                event = "other"
            key = d.get("notification_id")
            if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
                key = f"legacy-{index}"
            reason = d.get("reason")
            if not isinstance(reason, str) or not re.fullmatch(r"[A-Za-z0-9_-]{0,50}", reason):
                d["reason"] = ""
        except (ValueError, TypeError, KeyError, OverflowError, OSError, RecursionError):
            continue
        group = groups.setdefault(key, Notice(key, date, event))
        group.time = min(group.time, date)
        group.deliveries.append(d)
    return sorted(groups.values(), key=lambda n: n.time, reverse=True)


def menu(values, history):
    channels = " · ".join(CHANNELS[c] for c in config.enabled_channels(values) if c in CHANNELS)
    items = [("AI 任务通知", "overview"), ("默认渠道    " + (channels or "未启用"), None),
             ("", None), ("最近通知", None)]
    for n in history[:5]:
        items.append((f"{n.time:%H:%M}    {EVENTS[n.event]}    {n.successes}/{len(n.deliveries)} 成功",
                      "logs/" + n.key))
    if not history:
        items.append(("暂无投递记录", None))
    return items + [("查看全部日志", "logs"), ("", None), ("通知渠道", "channels"),
                    ("事件规则", "rules"), ("程序设置", "settings"), ("", None), ("退出", "quit")]
