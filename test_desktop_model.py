import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop_model import Settings, menu, read_history, validate


class DesktopTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / ".env"
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_settings_save(self):
        self.path.write_text("# keep\nNOTIFY_CHANNELS=sound\nUNKNOWN=extra\nFEISHU_SECRET=keep\n")
        settings = Settings(self.path)
        settings.save(dict(settings.values, NOTIFY_CHANNELS_COMPLETE="off"))
        self.assertIn("# keep\n", self.path.read_text())
        self.assertIn("UNKNOWN=extra", self.path.read_text())
        self.assertEqual(settings.values["FEISHU_SECRET"], "keep")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.path.write_text("NOTIFY_CHANNELS=wecom")
        with self.assertRaises(ValueError):
            settings.save(settings.values)
        self.assertEqual(self.path.read_text(), "NOTIFY_CHANNELS=wecom")

    def test_invalid_input(self):
        settings = Settings(self.path)
        for value in ["x\nNOTIFY_CHANNELS=wecom", "bad\r", " odd ", "x'"]:
            with self.assertRaises(ValueError):
                settings.save({"NOTIFY_CHANNELS": "sound", "SMTP_PASSWORD": value})
        with self.assertRaises(ValueError):
            validate({"NOTIFY_CHANNELS": "sound", "NOTIFY_CHANNELS_FAILURE": "email"})
        validate({"NOTIFY_CHANNELS": "wecom"}, "sound")
        self.assertFalse(self.path.exists())

    def test_logs(self):
        record = dict(time="2026-01-01T12:00:00+00:00", channel="sound", success=True,
                      event="question-required", attempts=1, reason="")
        grouped = dict(record, notification_id="a" * 32, time="2026-01-01T12:00:01+00:00")
        lines = [record, record, grouped, dict(grouped, channel="email", success=False, reason="smtp_400"),
                 None, {}, dict(record, channel="unknown")]
        self.path.write_text("\n".join(map(json.dumps, lines)) + "\n{")
        history = read_history(self.path)
        self.assertEqual(len(history), 3)
        n = history[0]
        self.assertEqual(n.status, "部分失败")
        self.assertTrue(n.matches("question-required", "email", False))
        self.assertFalse(n.matches(None, "sound", False))
        self.assertIn("logs/" + n.key, dict((a, b) for b, a in menu({}, history)))
