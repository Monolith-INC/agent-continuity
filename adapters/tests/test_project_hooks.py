#!/usr/bin/env python3
"""Regression tests for owner-managed project hook registration."""

import json
import argparse
import importlib.util
import os
from unittest.mock import patch
import subprocess
import sys
import tempfile
import unittest
import re
try:
    import tomllib
except ImportError:
    tomllib = None
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2]
SCRIPT = SOURCE / "scripts/project-hooks.py"
sys.path.insert(0, str(SOURCE / "adapters"))


class ProjectHooksTests(unittest.TestCase):
    def invoke(self, project, host, action, *extra):
        return subprocess.run([sys.executable, str(SCRIPT), action, "--project", str(project), "--host", host, *extra], text=True, capture_output=True)

    def test_lifecycle_preserves_unrelated_hooks(self):
        for host in ("codex", "claude"):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as temporary:
                project = Path(temporary)
                config = project / (".codex/hooks.json" if host == "codex" else ".claude/settings.local.json")
                config.parent.mkdir()
                unrelated = {"hooks": [{"type": "command", "command": "echo hello"}]}
                original = {"other": {"value": 1}, "hooks": {"Stop": [unrelated]}}
                config.write_text(json.dumps(original))
                result = self.invoke(project, host, "install", "--root", "tracker/sessions")
                self.assertEqual(result.returncode, 0, result.stderr)
                installed = json.loads(config.read_text())
                self.assertEqual(installed["hooks"]["Stop"][0], unrelated)
                self.assertEqual(len(installed["hooks"]["SessionStart"]), 1)
                self.assertEqual(self.invoke(project, host, "upgrade").returncode, 0)
                repeat = self.invoke(project, host, "install", "--root", "tracker/sessions")
                self.assertEqual(repeat.returncode, 0, repeat.stderr)
                self.assertEqual(json.loads(repeat.stdout)["status"], "already-installed")
                broken = json.loads(config.read_text())
                broken["hooks"]["Stop"].pop()
                config.write_text(json.dumps(broken))
                self.assertEqual(self.invoke(project, host, "repair").returncode, 0)
                self.assertEqual(self.invoke(project, host, "remove").returncode, 0)
                self.assertEqual(json.loads(config.read_text()), original)

    def test_conflicts_and_invalid_settings_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            config = project / ".codex/hooks.json"
            config.parent.mkdir()
            for content in ('not json', json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python3 /tmp/codex-continuity.py"}]}]}})):
                config.write_text(content)
                result = self.invoke(project, "codex", "install", "--root", "sessions")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(config.read_text(), content)

    def test_changed_managed_hook_is_not_removed(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            self.assertEqual(self.invoke(project, "claude", "install", "--root", "sessions").returncode, 0)
            config = project / ".claude/settings.local.json"
            value = json.loads(config.read_text())
            value["hooks"]["Stop"][0]["hooks"][0]["command"] += " --changed"
            config.write_text(json.dumps(value))
            before = config.read_text()
            self.assertNotEqual(self.invoke(project, "claude", "remove").returncode, 0)
            self.assertEqual(config.read_text(), before)

    def test_rejects_symlink_journal_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / "real").mkdir()
            (project / "link").symlink_to(project / "real", target_is_directory=True)
            for root in ("link", "link/sessions", "../outside", "/absolute"):
                result = self.invoke(project, "codex", "install", "--root", root)
                self.assertNotEqual(result.returncode, 0, root)
                self.assertFalse((project / ".codex/hooks.json").exists())

    def test_upgrade_preserves_managed_and_unrelated_group_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            self.assertEqual(self.invoke(project, "codex", "install", "--root", "sessions").returncode, 0)
            config = project / ".codex/hooks.json"
            settings = json.loads(config.read_text())
            other = {"hooks": [{"type": "command", "command": "echo later"}]}
            settings["hooks"]["Stop"].append(other)
            config.write_text(json.dumps(settings))
            self.assertEqual(self.invoke(project, "codex", "upgrade").returncode, 0)
            self.assertEqual(json.loads(config.read_text())["hooks"]["Stop"], settings["hooks"]["Stop"])

    def test_receipt_write_failure_rolls_back_settings_and_permissions(self):
        spec = importlib.util.spec_from_file_location("project_hooks_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            config = project / ".codex/hooks.json"
            config.parent.mkdir()
            original = {"unrelated": True}
            config.write_text(json.dumps(original))
            config.chmod(0o640)
            write = module.atomic_write
            def fail_receipt(path, value):
                if path.name == "project-hooks-codex.json":
                    raise OSError("receipt write failed")
                return write(path, value)
            args = argparse.Namespace(project=str(project), host="codex", action="install", root="sessions")
            with patch.object(module, "atomic_write", side_effect=fail_receipt):
                with self.assertRaises(OSError):
                    module.execute(args)
            self.assertEqual(json.loads(config.read_text()), original)
            self.assertEqual(os.stat(config).st_mode & 0o777, 0o640)
            self.assertFalse((project / ".agent-continuity/project-hooks-codex.json").exists())

    @unittest.skipIf(tomllib is None, "TOML hooks require Python 3.11+")
    def test_inline_review_first_install_repair_upgrade_remove_preserves_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            config = project / ".codex/config.toml"
            config.parent.mkdir()
            original = 'model = "example"\n# preserve\n[[hooks.PreToolUse]]\nmatcher = "Bash"\n[[hooks.PreToolUse.hooks]]\ntype = "command"\ncommand = "review-owner"\ntimeout = 47\n'
            config.write_text(original)
            self.assertEqual(self.invoke(project, "codex", "install", "--root", "sessions").returncode, 0)
            installed = config.read_text()
            self.assertTrue(installed.startswith(original))
            self.assertFalse((project / ".codex/hooks.json").exists())
            self.assertEqual(tomllib.loads(installed)["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"], 47)
            result = self.invoke(project, "codex", "inspect")
            self.assertEqual(json.loads(result.stdout)["entries"], {"SessionStart": 1, "Stop": 1})
            self.assertEqual(self.invoke(project, "codex", "install", "--root", "sessions").returncode, 0)
            self.assertEqual(config.read_text(), installed)
            config.write_text(re.sub(r"\n# BEGIN Agent Continuity managed Stop\n.*?# END Agent Continuity managed Stop\n", "", installed, flags=re.S))
            self.assertEqual(self.invoke(project, "codex", "repair").returncode, 0)
            self.assertEqual(config.read_text(), installed)
            self.assertEqual(self.invoke(project, "codex", "upgrade", "--root", "new-sessions").returncode, 0)
            self.assertEqual(self.invoke(project, "codex", "remove").returncode, 0)
            self.assertEqual(config.read_text(), original)
            self.assertFalse((project / ".codex/hooks.json").exists())

    @unittest.skipIf(tomllib is None, "TOML hooks require Python 3.11+")
    def test_inline_conflicting_registry_and_edited_managed_block_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            config = project / ".codex/config.toml"
            config.parent.mkdir()
            config.write_text('[[hooks.PreToolUse]]\n[[hooks.PreToolUse.hooks]]\ntype = "command"\ncommand = "review"\n')
            self.assertEqual(self.invoke(project, "codex", "install", "--root", "sessions").returncode, 0)
            original = config.read_text()
            config.write_text(original.replace('--root sessions', '--root edited'))
            before = config.read_text()
            for action in ("repair", "upgrade", "remove", "inspect"):
                self.assertNotEqual(self.invoke(project, "codex", action).returncode, 0)
                self.assertEqual(config.read_text(), before)
            config.write_text(original)
            (project / ".codex/hooks.json").write_text("{}")
            self.assertNotEqual(self.invoke(project, "codex", "repair").returncode, 0)
            self.assertEqual(config.read_text(), original)

    def test_packaged_installer_is_present(self):
        from _build_lib import repo_root, run_build, fold
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "marketplace"
            result = run_build(host="codex", host_plugin_dir=".codex-plugin", adapter_root=repo_root() / "adapters/codex", output=output, zip_path=None)
            fold(result, self.fail, lambda value: value)
            plugin = output / "plugins/agent-continuity"
            self.assertTrue((plugin / "scripts/project-hooks.py").is_file())
            self.assertTrue((plugin / "skills/session-continue/scripts/lifecycle.py").is_file())
            project = Path(temporary) / "project"
            project.mkdir()
            command = [sys.executable, str(plugin / "scripts/project-hooks.py"), "install", "--project", str(project), "--host", "codex", "--root", "sessions"]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            settings = json.loads((project / ".codex/hooks.json").read_text())
            self.assertIn(str(plugin / "skills/session-continue/scripts/lifecycle.py"), settings["hooks"]["Stop"][0]["hooks"][0]["command"])


if __name__ == "__main__":
    unittest.main()
