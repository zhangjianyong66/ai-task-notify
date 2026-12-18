import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import desktop_install


class DesktopInstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "通知 repo"
        self.repo.mkdir()
        self.script = self.repo / "desktop.py"
        self.script.write_text("# test fixture\n", encoding="utf-8")
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
        }
        self.options = {"repo": self.repo, "env": self.env}
        filename = f"{desktop_install.APP_ID}.desktop"
        self.launcher = self.root / "data/applications" / filename
        self.autostart = self.root / "config/autostart" / filename
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.popen = stack.enter_context(mock.patch.object(desktop_install.subprocess, "Popen"))
        self.run = stack.enter_context(mock.patch.object(desktop_install.subprocess, "run"))
        self.run.return_value.returncode = 0

    def install(self):
        desktop_install.install(**self.options)

    def test_install_creates_xdg_entries_and_starts_once_detached(self):
        self.install()
        launcher = self.launcher.read_text(encoding="utf-8")
        autostart = self.autostart.read_text(encoding="utf-8")
        self.assertIn(f'Exec=/usr/bin/python3 "{self.script}"\n', launcher)
        self.assertIn(f'Exec=/usr/bin/python3 "{self.script}" --background\n', autostart)
        self.assertIn("Icon=preferences-system-notifications-symbolic\n", launcher)
        self.assertIn("Type=Application\n", launcher)
        self.assertIn("Terminal=false\n", launcher)
        self.assertEqual(self.launcher.stat().st_mode & 0o777, 0o644)
        self.popen.assert_called_once_with(
            ["/usr/bin/python3", str(self.script), "--background"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
            env=self.env,
        )
        self.run.assert_not_called()
        self.assertTrue(desktop_install.autostart_enabled(**self.options))

    def test_reinstall_is_idempotent_and_launches_once_per_invocation(self):
        self.install()
        before = self.launcher.stat().st_ino
        self.install()
        self.assertEqual(self.launcher.stat().st_ino, before)
        self.assertEqual(self.popen.call_count, 2)

    def test_xdg_defaults_and_empty_values_use_fixture_home(self):
        for env in ({"HOME": str(self.home)}, {
            "HOME": str(self.home), "XDG_CONFIG_HOME": "", "XDG_DATA_HOME": "",
        }):
            with self.subTest(env=env):
                desktop_install.install(repo=self.repo, env=env)
                self.assertTrue((self.home / ".local/share/applications" / self.launcher.name).is_file())
                self.assertTrue((self.home / ".config/autostart" / self.autostart.name).is_file())

    def test_relative_xdg_values_use_fixture_home(self):
        env = dict(self.env, XDG_CONFIG_HOME="relative-config", XDG_DATA_HOME="relative-data")
        desktop_install.install(repo=self.repo, env=env)
        self.assertTrue((self.home / ".local/share/applications" / self.launcher.name).is_file())
        self.assertTrue((self.home / ".config/autostart" / self.autostart.name).is_file())

    def test_missing_desktop_script_fails_before_writes(self):
        self.script.unlink()
        with self.assertRaises(desktop_install.InstallError):
            self.install()
        self.assertFalse(self.launcher.exists())
        self.assertFalse(self.autostart.exists())
        self.popen.assert_not_called()

    def test_conflicting_autostart_prevents_all_install_writes(self):
        self.autostart.parent.mkdir(parents=True)
        self.autostart.write_bytes(b"user-owned\xff")
        with self.assertRaises(desktop_install.InstallError):
            self.install()
        self.assertEqual(self.autostart.read_bytes(), b"user-owned\xff")
        self.assertFalse(self.launcher.exists())
        self.popen.assert_not_called()

    def test_existing_directory_is_preserved(self):
        self.launcher.mkdir(parents=True)
        with self.assertRaises(desktop_install.InstallError):
            self.install()
        self.assertTrue(self.launcher.is_dir())
        self.assertFalse(self.autostart.exists())

    def test_symlinks_including_dangling_are_preserved(self):
        self.launcher.parent.mkdir(parents=True)
        target = self.root / "link-target"
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    target.write_text("original", encoding="utf-8")
                self.launcher.symlink_to(target)
                with self.assertRaises(desktop_install.InstallError):
                    self.install()
                self.assertTrue(self.launcher.is_symlink())
                self.launcher.unlink()
        self.assertEqual(target.read_text(encoding="utf-8"), "original")
        self.popen.assert_not_called()

    def test_second_write_failure_rolls_back_new_launcher(self):
        write = desktop_install._write_new

        def fail_autostart(path, content):
            if path == self.autostart:
                raise OSError("simulated write failure")
            write(path, content)

        with mock.patch.object(desktop_install, "_write_new", side_effect=fail_autostart):
            with self.assertRaises(OSError):
                self.install()
        self.assertFalse(self.launcher.exists())
        self.assertFalse(self.autostart.exists())
        self.assertEqual(list(self.launcher.parent.iterdir()), [])
        self.popen.assert_not_called()

    def test_second_write_failure_preserves_existing_launcher(self):
        self.install()
        self.autostart.unlink()
        original = self.launcher.read_bytes()
        with mock.patch.object(desktop_install, "_write_new", side_effect=OSError("write failure")):
            with self.assertRaises(OSError):
                self.install()
        self.assertEqual(self.launcher.read_bytes(), original)

    def test_file_created_during_write_is_preserved(self):
        self.launcher.parent.mkdir(parents=True)
        link = os.link

        def concurrent_create(source, destination):
            Path(destination).write_text("concurrent change", encoding="utf-8")
            return link(source, destination)

        with mock.patch.object(desktop_install.os, "link", side_effect=concurrent_create):
            with self.assertRaises(FileExistsError):
                self.install()
        self.assertEqual(self.launcher.read_text(encoding="utf-8"), "concurrent change")
        self.assertEqual(list(self.launcher.parent.iterdir()), [self.launcher])
        self.popen.assert_not_called()

    def test_launch_failure_reports_installed_entries_and_allows_retry(self):
        self.popen.side_effect = OSError("launch failed")
        with self.assertRaisesRegex(desktop_install.InstallError, "桌面入口已安装"):
            self.install()
        self.assertTrue(self.launcher.exists())
        self.assertTrue(self.autostart.exists())
        self.popen.side_effect = None
        self.install()

    def test_autostart_toggle_does_not_launch_or_modify_launcher(self):
        self.assertFalse(desktop_install.autostart_enabled(**self.options))
        desktop_install.set_autostart(False, **self.options)
        desktop_install.set_autostart(True, **self.options)
        self.assertTrue(desktop_install.autostart_enabled(**self.options))
        desktop_install.set_autostart(True, **self.options)
        desktop_install.set_autostart(False, **self.options)
        self.assertFalse(desktop_install.autostart_enabled(**self.options))
        self.assertFalse(self.launcher.exists())
        self.popen.assert_not_called()
        self.run.assert_not_called()

    def test_autostart_conflict_is_preserved_for_both_toggle_values(self):
        self.autostart.parent.mkdir(parents=True)
        self.autostart.write_text("Hidden=true\n", encoding="utf-8")
        self.assertFalse(desktop_install.autostart_enabled(**self.options))
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                with self.assertRaises(desktop_install.InstallError):
                    desktop_install.set_autostart(enabled, **self.options)
                self.assertEqual(self.autostart.read_text(encoding="utf-8"), "Hidden=true\n")

    def test_autostart_requires_existing_script_only_when_enabling(self):
        self.script.unlink()
        desktop_install.set_autostart(False, **self.options)
        with self.assertRaises(desktop_install.InstallError):
            desktop_install.set_autostart(True, **self.options)
        self.assertFalse(self.autostart.exists())

    def test_uninstall_requests_quit_and_removes_only_entries(self):
        self.install()
        unrelated = self.autostart.parent / "other.desktop"
        unrelated.write_text("unrelated", encoding="utf-8")
        desktop_install.uninstall(**self.options)
        self.run.assert_called_once_with(
            ["/usr/bin/python3", str(self.script), "--quit"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10, check=False, env=self.env,
        )
        self.assertFalse(self.launcher.exists())
        self.assertFalse(self.autostart.exists())
        self.assertTrue(self.script.exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "unrelated")
        desktop_install.uninstall(**self.options)
        self.assertEqual(self.run.call_count, 1)

    def test_uninstall_after_disabling_autostart(self):
        self.install()
        desktop_install.set_autostart(False, **self.options)
        desktop_install.uninstall(**self.options)
        self.run.assert_called_once()
        self.assertFalse(self.launcher.exists())

    def test_uninstall_conflict_preserves_both_files_and_does_not_stop(self):
        self.install()
        self.autostart.write_text("user edit", encoding="utf-8")
        with self.assertRaises(desktop_install.InstallError):
            desktop_install.uninstall(**self.options)
        self.assertTrue(self.launcher.exists())
        self.assertEqual(self.autostart.read_text(encoding="utf-8"), "user edit")
        self.run.assert_not_called()

    def test_quit_failure_or_timeout_preserves_entries(self):
        self.install()
        self.run.return_value.returncode = 1
        with self.assertRaises(desktop_install.InstallError):
            desktop_install.uninstall(**self.options)
        self.assertTrue(self.launcher.exists())
        self.assertTrue(self.autostart.exists())
        self.run.side_effect = subprocess.TimeoutExpired("desktop.py --quit", 10)
        with self.assertRaises(subprocess.TimeoutExpired):
            desktop_install.uninstall(**self.options)
        self.assertTrue(self.launcher.exists())
        self.assertTrue(self.autostart.exists())

    def test_another_repo_cannot_overwrite_or_uninstall_entries(self):
        self.install()
        another_repo = self.root / "another-repo"
        another_repo.mkdir()
        (another_repo / "desktop.py").touch()
        for operation in (desktop_install.install, desktop_install.uninstall):
            with self.subTest(operation=operation.__name__):
                with self.assertRaises(desktop_install.InstallError):
                    operation(repo=another_repo, env=self.env)
        self.assertTrue(self.launcher.exists())
        self.assertTrue(self.autostart.exists())
        self.run.assert_not_called()

    def test_exec_escapes_desktop_reserved_characters(self):
        special = self.root / 'repo %f "$`\\'
        special.mkdir()
        (special / "desktop.py").touch()
        desktop_install.install(repo=special, env=self.env)
        command = next(line[5:] for line in self.launcher.read_text(encoding="utf-8").splitlines() if line.startswith("Exec="))
        # 模拟 desktop 字符串反转义和 Exec 带引号参数解析。
        general = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}
        unescaped = ""
        index = 0
        while index < len(command):
            if command[index] == "\\":
                index += 1
                unescaped += general[command[index]]
            else:
                unescaped += command[index]
            index += 1
        import shlex
        arguments = shlex.split(unescaped)
        # shlex 在双引号内保留 \$ 和 \`，desktop Exec 会将其反转义。
        decoded = arguments[1].replace("\\$", "$").replace("\\`", "`").replace("%%", "%")
        self.assertEqual(arguments[0], "/usr/bin/python3")
        self.assertEqual(decoded, str(special / "desktop.py"))

    def test_cli_commands_use_module_location_and_report_errors(self):
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(
            desktop_install, "__file__", str(self.repo / "desktop_install.py")
        ), contextlib.redirect_stdout(output):
            self.assertEqual(desktop_install.main(["install"]), 0)
            self.assertTrue(desktop_install.autostart_enabled())
            desktop_install.set_autostart(False)
            self.assertFalse(desktop_install.autostart_enabled())
            self.assertEqual(desktop_install.main(["uninstall"]), 0)
            self.script.unlink()
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                self.assertEqual(desktop_install.main(["install"]), 1)
            self.assertIn("找不到桌面程序", error.getvalue())
        self.assertIn("已安装", output.getvalue())
        self.assertIn("已卸载", output.getvalue())

    def test_cli_rejects_unknown_command(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            desktop_install.main(["unknown"])
        self.assertEqual(error.exception.code, 2)
        self.popen.assert_not_called()
        self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
