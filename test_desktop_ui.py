"""使用 dbus-run-session 在独立会话中测试窗口，不投递任何通知。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(os.getenv("AI_NOTIFY_TEST_GUI") == "1", "需要独立桌面测试会话")
class DesktopUITest(unittest.TestCase):
    def test_window(self):
        from desktop import Manager, PAGES, GLib, config, notify
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "XDG_STATE_HOME": tmp, "XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp
        }):
            app = Manager()
            app.paths = config.resolve_paths(Path(tmp))
            app.paths.env_file.write_text("NOTIFY_CHANNELS=sound\n")
            app.log = app.paths.state_dir / "delivery.jsonl"
            notify.record_delivery("question-required", "sound", True, 1, "")
            errors = []

            def check():
                try:
                    sidebar = app.window.sidebar
                    self.assertGreater(sidebar.get_height(), 0)
                    self.assertEqual(sidebar.get_height(), sidebar.get_parent().get_height()
                                     - sidebar.get_allocation().y)
                    for page in PAGES:
                        app.action(page)
                        self.assertEqual(app.window.stack.get_visible_child_name(), page)
                    w = app.window
                    mode, checks = w.rules["NOTIFY_CHANNELS_COMPLETE"]
                    mode.set_selected(1)
                    checks["sound"].set_active(True)
                    w.save()
                    self.assertEqual(w.settings.values["NOTIFY_CHANNELS_COMPLETE"], "sound")
                    w.reload()
                    self.assertEqual(mode.get_selected(), 1)
                    w.events.set_selected(1)
                    app.action("logs/" + app.history[0].key)
                    self.assertEqual(w.expanded, {app.history[0].key})
                    w.keep.set_active(False)
                    self.assertTrue(w.pref.is_file())
                    w.keep.set_active(True)
                    self.assertFalse(w.pref.exists())
                    w.close()
                    self.assertFalse(w.get_visible())
                except Exception as exc:
                    errors.append(exc)
                finally:
                    app.quit()
                return False

            def show_rules():
                app.action("rules")
                GLib.timeout_add(500, check)
                return False

            GLib.idle_add(show_rules)
            self.assertEqual(app.run(["desktop.py", "--background"]), 0)
            if errors:
                raise errors[0]
