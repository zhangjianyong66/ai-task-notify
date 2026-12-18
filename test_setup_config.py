import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

import setup_config


class Args:
    non_interactive = True
    migrate = False
    dry_run = False


class UninstallArgs:
    non_interactive = True
    dry_run = False


class SetupConfigTest(unittest.TestCase):
    def test_rule_fields_public_order_and_known_fields(self):
        self.assertEqual(setup_config.RULE_FIELDS, (
            "NOTIFY_CHANNELS_COMPLETE", "NOTIFY_CHANNELS_QUESTION", "NOTIFY_CHANNELS_APPROVAL",
            "NOTIFY_CHANNELS_FAILURE", "NOTIFY_CHANNELS_KIMI",
        ))
        self.assertTrue(set(setup_config.RULE_FIELDS) <= setup_config.ALL_KNOWN_FIELDS)

    def test_every_rule_validates_channels_and_credentials(self):
        for field in setup_config.RULE_FIELDS:
            with self.subTest(field=field):
                values = {"NOTIFY_CHANNELS": "sound", field: " Feishu,feishu,unknown "}
                self.assertEqual(setup_config.missing_notification_fields(values),
                                 [f"{field}(unknown)", "FEISHU_WEBHOOK_URL"])
                values[field] = "OFF"
                self.assertEqual(setup_config.missing_notification_fields(values), [])
                values[field] = "off,sound"
                self.assertEqual(setup_config.missing_notification_fields(values), [f"{field}(off)"])
                values[field] = "  "
                self.assertEqual(setup_config.missing_notification_fields(values), [])
                values[field] = ", ,"
                self.assertEqual(setup_config.missing_notification_fields(values), [field])

    def test_validation_accumulates_all_rules_and_deduplicates_credentials(self):
        values = dict.fromkeys(setup_config.RULE_FIELDS, "feishu,email,unknown")
        values.update(NOTIFY_CHANNELS="invalid", SMTP_HOST="  ")
        missing = setup_config.missing_notification_fields(values)
        for field in setup_config.RULE_FIELDS:
            self.assertIn(f"{field}(unknown)", missing)
        self.assertIn("NOTIFY_CHANNELS(invalid)", missing)
        self.assertIn("SMTP_HOST", missing)
        self.assertEqual(missing.count("FEISHU_WEBHOOK_URL"), 1)
        self.assertEqual(missing.count("SMTP_PASSWORD"), 1)
        self.assertNotIn("FEISHU_SECRET", missing)

    def test_rule_only_configuration_and_disabled_rules(self):
        self.assertEqual(setup_config.missing_notification_fields(
            {"NOTIFY_CHANNELS_COMPLETE": "sound"}), [])
        self.assertEqual(setup_config.missing_notification_fields(
            dict.fromkeys(setup_config.RULE_FIELDS, "off")), [])
        self.assertEqual(setup_config.missing_notification_fields(
            {"NOTIFY_CHANNELS": "off"}), ["NOTIFY_CHANNELS(off)"])
        self.assertEqual(setup_config.missing_notification_fields({}), ["NOTIFY_CHANNELS"])

    def test_env_content_roundtrip_preserves_unknown_fields_and_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = "# keep comment\nUNKNOWN='unchanged value'\nNOTIFY_CHANNELS=sound\nNOTIFY_CHANNELS_COMPLETE=off\n"
            path.write_text(original, encoding="utf-8")
            values = dict.fromkeys(setup_config.RULE_FIELDS, "feishu")
            values.update(NOTIFY_CHANNELS="sound,email", UNKNOWN="do not overwrite")
            content = setup_config._env_content(path, values)
            self.assertIn("# keep comment\nUNKNOWN='unchanged value'\n", content)
            self.assertEqual(content.count("NOTIFY_CHANNELS_COMPLETE="), 1)
            path.write_text(content, encoding="utf-8")
            self.assertEqual(setup_config._env_content(path, values), content)
            loaded = setup_config.load_dotenv(path)
            for field in setup_config.RULE_FIELDS:
                self.assertEqual(loaded[field], "feishu")
            self.assertEqual(loaded["UNKNOWN"], "unchanged value")

    def test_env_content_new_file_orders_rules_and_does_not_write(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            values = dict.fromkeys(("NOTIFY_CHANNELS", *setup_config.RULE_FIELDS), "sound")
            content = setup_config._env_content(path, values)
            self.assertEqual([line.split("=", 1)[0] for line in content.splitlines()],
                             ["NOTIFY_CHANNELS", *setup_config.RULE_FIELDS])
            self.assertFalse(path.exists())

    def test_effective_env_overrides_all_rule_fields_without_persisting(self):
        temp, repo, env = self.make_fixture()
        self.addCleanup(temp.cleanup)
        paths = setup_config.resolve_paths(repo, env)
        original = paths.env_file.read_bytes()
        env.update(dict.fromkeys(setup_config.RULE_FIELDS, "sound"))
        values = setup_config.effective_env(paths, env)
        for field in setup_config.RULE_FIELDS:
            self.assertEqual(values[field], "sound")
        self.assertEqual(paths.env_file.read_bytes(), original)

    def make_fixture(self, version="0.172.0"):
        temp = tempfile.TemporaryDirectory()
        root = Path(temp.name)
        repo = root / "repo"
        home = root / "home"
        bin_dir = home / "bin"
        repo.mkdir()
        bin_dir.mkdir(parents=True)
        for name in ("setup.sh", "notify.py", "codex-hook.py", "codex-wrapper.py"):
            (repo / name).write_text("#!/bin/sh\n", encoding="utf-8")
        codex = bin_dir / "codex"
        codex.write_text(f"#!/bin/sh\nprintf 'codex {version}\\n'\n", encoding="utf-8")
        codex.chmod(0o755)
        (repo / ".env").write_text("# keep\nNOTIFY_CHANNELS=wecom\nWECOM_WEBHOOK_URL=https://example.invalid/hook\nUNKNOWN=value\n", encoding="utf-8")
        env = {"HOME": str(home), "PATH": str(bin_dir), "CODEX_HOME": str(home / "codex"), "XDG_STATE_HOME": str(home / "state")}
        return temp, repo, env

    def test_paths_honor_home_codex_home_and_state(self):
        temp, repo, env = self.make_fixture()
        self.addCleanup(temp.cleanup)
        paths = setup_config.resolve_paths(repo, env)
        self.assertEqual(paths.codex_home, Path(env["CODEX_HOME"]).resolve())
        self.assertEqual(paths.state_dir, Path(env["XDG_STATE_HOME"]).resolve() / "ai-task-notify")

    def test_missing_fields_only_reports_names(self):
        missing = setup_config.missing_notification_fields({"NOTIFY_CHANNELS": "email", "SMTP_HOST": "smtp"})
        self.assertIn("SMTP_USER", missing)
        self.assertNotIn("smtp", missing)

    def test_process_environment_values_are_not_copied_to_dotenv(self):
        temp, repo, env = self.make_fixture()
        self.addCleanup(temp.cleanup)
        env["WECOM_WEBHOOK_URL"] = "https://process-only.invalid/secret"
        paths = setup_config.resolve_paths(repo, env)
        self.assertEqual(setup_config.install(paths, Args(), env), 0)
        self.assertNotIn("process-only.invalid", paths.env_file.read_text(encoding="utf-8"))

    def test_toml_and_hooks_edits_preserve_unrelated_content_and_are_idempotent(self):
        original = "# comment\nmodel = \"gpt\"\nnotify = [\"old\"]\n"
        edited = setup_config.edit_config_toml(original, Path("/repo/notify.py"), Path("/home/.codex/log"))
        self.assertIn('model = "gpt"', edited)
        self.assertEqual(edited, setup_config.edit_config_toml(edited, Path("/repo/notify.py"), Path("/home/.codex/log")))
        unrelated = {"matcher": "Bash", "hooks": [{"type": "command", "command": "check-shell"}]}
        original_hooks = json.dumps({"hooks": {"PreToolUse": [unrelated], "UserPromptSubmit": [{"hooks": []}]}})
        hooks = setup_config.merge_hooks(original_hooks, Path("/repo/codex-hook.py"))
        data = json.loads(hooks)
        self.assertIn("UserPromptSubmit", data["hooks"])
        self.assertEqual(data["hooks"]["PreToolUse"][0], unrelated)
        question_group = data["hooks"]["PreToolUse"][1]
        self.assertEqual(question_group["matcher"], "^(request_user_input|request_user_input_async|AskUserQuestion)$")
        self.assertEqual(question_group["hooks"][0]["command"], "python3 /repo/codex-hook.py")
        self.assertNotIn("async", question_group["hooks"][0])
        self.assertEqual(hooks, setup_config.merge_hooks(hooks, Path("/repo/codex-hook.py")))

    def test_older_codex_is_rejected_before_install_writes(self):
        temp, repo, env = self.make_fixture("0.171.0")
        self.addCleanup(temp.cleanup)
        paths = setup_config.resolve_paths(repo, env)
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(setup_config.install(paths, Args(), env), 1)

        self.assertIn("低于 0.172.0", stderr.getvalue())
        self.assertFalse(paths.hooks.exists())
        self.assertFalse(paths.state_file.exists())

    def test_hook_merge_adds_question_to_old_approval_only_install(self):
        approval = {"hooks": [{"type": "command", "command": "python3 /repo/codex-hook.py", "timeout": 5}]}
        original = json.dumps({"hooks": {"PermissionRequest": [approval]}})
        merged = setup_config.merge_hooks(original, Path("/repo/codex-hook.py"))
        self.assertEqual(json.loads(merged)["hooks"]["PermissionRequest"], [approval])
        self.assertEqual(len(json.loads(merged)["hooks"]["PreToolUse"]), 1)

        migrated = setup_config.merge_hooks(merged, Path("/new repo/codex-hook.py"), Path("/repo/codex-hook.py"))
        for event in ("PermissionRequest", "PreToolUse"):
            groups = json.loads(migrated)["hooks"][event]
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["hooks"][0]["command"], "python3 '/new repo/codex-hook.py'")

    def test_upgrade_old_matcher_preserves_other_handlers(self):
        script = Path("/repo/codex-hook.py")
        other = {"type": "command", "command": "unrelated"}
        old = {"matcher": setup_config.OLD_QUESTION_MATCHER,
               "hooks": [other, {"type": "command", "command": f"python3 {script}"}]}
        merged = setup_config.merge_hooks(json.dumps({"hooks": {"PreToolUse": [old]}}), script)
        groups = json.loads(merged)["hooks"]["PreToolUse"]
        self.assertEqual(groups[0]["hooks"], [other])
        self.assertEqual(groups[1]["matcher"], setup_config.QUESTION_HOOK_MATCHER)
        self.assertEqual(merged, setup_config.merge_hooks(merged, script))

    def test_managed_path_moves_after_nvm_once(self):
        block, _ = setup_config.managed_path_block("", Path("/shim"))
        source = block + 'export PATH="/nvm:$PATH"\n'
        moved, _ = setup_config.managed_path_block(source, Path("/shim"))
        self.assertTrue(moved.startswith("export PATH="))
        self.assertEqual(setup_config.managed_path_block(moved, Path("/shim"))[0], moved)
        self.assertEqual(setup_config.missing_notification_fields({"NOTIFY_CHANNELS": "sound"}), [])
        self.assertTrue(setup_config.missing_notification_fields({}))

    def test_new_toml_keys_are_inserted_before_first_table(self):
        edited = setup_config.edit_config_toml(
            '[projects."/repo"]\ntrust_level = "trusted"\n',
            Path("/repo/notify.py"),
            Path("/home/.codex/log"),
        )
        self.assertLess(edited.index("notify ="), edited.index("[projects."))
        self.assertLess(edited.index("log_dir ="), edited.index("[projects."))

    def test_install_check_uninstall_lifecycle_and_env_preservation(self):
        temp, repo, env = self.make_fixture()
        self.addCleanup(temp.cleanup)
        paths = setup_config.resolve_paths(repo, env)
        self.assertEqual(setup_config.install(paths, Args(), env), 0)
        self.assertEqual(stat.S_IMODE(paths.env_file.stat().st_mode), 0o600)
        self.assertEqual(setup_config.install(paths, Args(), env), 0)
        self.assertEqual(setup_config.check(paths, env), 1)
        env["PATH"] = str(paths.shim_dir) + os.pathsep + env["PATH"]
        log = paths.codex_home / "log/codex-tui.log"
        log.parent.mkdir()
        log.touch()
        self.assertEqual(setup_config.check(paths, env), 0)
        self.assertEqual(setup_config.uninstall(paths, UninstallArgs()), 0)
        self.assertTrue(paths.env_file.exists())
        self.assertFalse(paths.state_file.exists())

    def test_dry_run_does_not_create_state_or_targets(self):
        temp, repo, env = self.make_fixture()
        self.addCleanup(temp.cleanup)
        paths = setup_config.resolve_paths(repo, env)
        dry = Args()
        dry.dry_run = True
        self.assertEqual(setup_config.install(paths, dry, env), 0)
        self.assertFalse(paths.state_file.exists())
        self.assertFalse(paths.config.exists())
        self.assertFalse(paths.hooks.exists())

    def test_uninstall_preserves_user_modified_managed_file_and_returns_failure(self):
        temp, repo, env = self.make_fixture()
        self.addCleanup(temp.cleanup)
        paths = setup_config.resolve_paths(repo, env)
        self.assertEqual(setup_config.install(paths, Args(), env), 0)
        paths.bashrc.write_text(paths.bashrc.read_text(encoding="utf-8") + "# user change\n", encoding="utf-8")
        self.assertEqual(setup_config.install(paths, Args(), env), 0)
        self.assertEqual(setup_config.uninstall(paths, UninstallArgs()), 1)
        self.assertTrue(paths.bashrc.exists())

    def test_uninstall_restores_first_preexisting_files(self):
        temp, repo, env = self.make_fixture()
        self.addCleanup(temp.cleanup)
        paths = setup_config.resolve_paths(repo, env)
        paths.codex_home.mkdir(parents=True)
        original_config = 'model = "gpt"\n'
        original_hooks = '{"hooks":{"Stop":[]}}\n'
        original_bashrc = "# user bashrc\n"
        paths.config.write_text(original_config, encoding="utf-8")
        paths.hooks.write_text(original_hooks, encoding="utf-8")
        paths.bashrc.write_text(original_bashrc, encoding="utf-8")
        self.assertEqual(setup_config.install(paths, Args(), env), 0)
        self.assertEqual(setup_config.uninstall(paths, UninstallArgs()), 0)
        self.assertEqual(paths.config.read_text(encoding="utf-8"), original_config)
        self.assertEqual(paths.hooks.read_text(encoding="utf-8"), original_hooks)
        self.assertEqual(paths.bashrc.read_text(encoding="utf-8"), original_bashrc)


if __name__ == "__main__":
    unittest.main()
