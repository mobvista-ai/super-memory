import errno
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree

import install
from scripts import schedule
from super_memory import cli, harnesses


class PlatformInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Super Memory ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_windows_task_has_immediate_run_and_periodic_and_logon_triggers(self):
        name = "SuperMemoryDigest-S-1-5-21-3"
        repo = self.root / "项目 & memory"
        args = schedule.command(repo / ".venv" / "Scripts" / "python.exe", repo, "--run-scheduled")
        created = []

        def capture(command, **kwargs):
            if "/Create" in command:
                task = Path(command[command.index("/XML") + 1]).read_text(encoding="utf-16")
                created.append(ElementTree.fromstring(task))
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.object(schedule.subprocess, "run", side_effect=capture) as run:
            schedule.windows_register(args, repo, name)
        task, = created
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(task.findtext(".//t:TimeTrigger/t:Repetition/t:Interval", namespaces=ns), "PT5M")
        self.assertTrue(task.findtext(".//t:TimeTrigger/t:StartBoundary", namespaces=ns))
        self.assertEqual(task.findtext(".//t:LogonTrigger/t:UserId", namespaces=ns), "S-1-5-21-3")
        self.assertEqual(task.findtext(".//t:Principal/t:LogonType", namespaces=ns), "InteractiveToken")
        self.assertEqual(task.findtext(".//t:Exec/t:Command", namespaces=ns), args[0])
        self.assertEqual(task.findtext(".//t:Exec/t:Arguments", namespaces=ns), subprocess.list2cmdline(args[1:]))
        self.assertEqual(run.call_args.args[0], ["schtasks.exe", "/Run", "/TN", name])

    def test_windows_templates_use_powershell_and_utf8_checkpoint(self):
        with mock.patch.object(install, "WINDOWS", True), mock.patch.object(install, "CLI", self.root / "it's" / "supermemory.exe"):
            for worker in install.WORKERS:
                with self.subTest(worker=worker):
                    text = install.skill_text(worker)
                    self.assertIn("it''s", text)
                    self.assertIn("& $SM pending --json --limit 5 --output $pending", text)
                    self.assertIn("& $SM apply --ops $ops --checkpoint $pending", text)
                    self.assertNotIn("/tmp/sm-", text)
            filename = "AGENTS.md"
            skill = self.root / "skills" / "super-memory" / "SKILL.md"
            self.assertIn(f"`{skill}`", install.snippet("codex", skill, filename))
            self.assertIn("`& '", install.snippet("codex", skill, filename))

    def test_systemd_registers_recurring_task_and_starts_first_check(self):
        args = schedule.command(self.root / "a%$" / "python", self.root, "--run-scheduled")
        with mock.patch.object(schedule, "unit_dir", return_value=self.root), mock.patch.object(schedule.subprocess, "run") as run:
            schedule.systemd_register(args)
        timer = (self.root / "supermemory-digest.timer").read_text(encoding="utf-8")
        service = (self.root / "supermemory-digest.service").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*:0/5\nPersistent=true", timer)
        self.assertIn("a%%$$", service)
        self.assertIn('"--run-scheduled"', service)
        run.assert_any_call(["systemctl", "--user", "enable", "--now", "supermemory-digest.timer"], check=True)
        run.assert_any_call(["systemctl", "--user", "start", "--no-block", "supermemory-digest.service"], check=True)

    def test_windows_npm_shims_resolve_binary_or_javascript_entry(self):
        paths = {
            "codex": "@openai/codex/bin/codex.js",
            "opencode": "opencode-ai/bin/opencode.exe",
            "claude": "@anthropic-ai/claude-code/bin/claude.exe",
        }
        node = self.root / "node.exe"
        node.touch()
        with mock.patch.object(harnesses, "os", SimpleNamespace(name="nt")):
            for name, path in paths.items():
                with self.subTest(name=name):
                    entry = self.root / "node_modules" / path
                    entry.parent.mkdir(parents=True)
                    entry.touch()
                    expected = [str(node), str(entry)] if name == "codex" else [str(entry)]
                    self.assertEqual(harnesses.worker_command(name, self.root / f"{name}.cmd"), expected)

    def test_cron_reinstall_and_remove_preserve_other_entries(self):
        original = "MAILTO=user@example.test\n0 2 * * * /backup\n"
        current = original

        def crontab(args, **kwargs):
            nonlocal current
            if args[-1] == "-l":
                return subprocess.CompletedProcess(args, 0, current, "")
            current = kwargs["input"]
            return subprocess.CompletedProcess(args, 0)

        with mock.patch.object(schedule.subprocess, "run", side_effect=crontab):
            schedule.cron_update(["/env/python", "/old dir/install.py", "--run-scheduled"])
            schedule.cron_update(["/env/python", "/with%percent/install.py", "--run-scheduled"])
            self.assertEqual(current.count(schedule.CRON_START), 1)
            self.assertEqual(current.count(schedule.CRON_END), 1)
            self.assertNotIn("/old dir", current)
            self.assertIn(r"/with\%percent/install.py", current)
            self.assertIn("@reboot", current)
            schedule.cron_update()
        self.assertEqual(current, original)

    def test_runtime_resume_uses_persistent_settings_and_does_not_duplicate_loop(self):
        repo = self.root / "agent"
        python = repo / ".venv/bin/python"
        with mock.patch.object(schedule, "memory_dir", return_value=self.root), mock.patch.object(schedule, "detach") as detach:
            schedule.resume(repo, python)
            detach.assert_not_called()
            schedule.settings_path().write_text(json.dumps({"kind": "runtime", "repo": str(repo)}), encoding="utf-8")
            with schedule.file_lock(self.root / "runtime.lock", blocking=False) as acquired:
                self.assertTrue(acquired)
                schedule.resume(repo, python)
                detach.assert_not_called()
            schedule.resume(repo, python)
            detach.assert_called_once_with(schedule.command(python, repo, "--runtime-loop"), repo)

    def test_runtime_uses_workspace_recall_when_global_instructions_are_read_only(self):
        home = self.root / "codex"
        workspace = self.root / "workspace"
        config = home / "config.toml"
        home.mkdir()
        config.write_text('model = "runtime-model"\n', encoding="utf-8")
        global_agents = home / "AGENTS.md"
        write = install.write_text

        def simulate_mount(path, text):
            if path == global_agents:
                raise OSError(errno.EROFS, "read-only ConfigMap", path)
            write(path, text)

        with mock.patch.dict(os.environ, {"CODEX_CWD": str(workspace)}), mock.patch.object(
            install, "write_text", side_effect=simulate_mount,
        ):
            install.install_harness("codex", home, runtime=True)
            agents = workspace / "AGENTS.md"
            previous = agents.read_bytes()
            install.install_harness("codex", home, runtime=True)
            self.assertEqual(previous, agents.read_bytes())
        self.assertIn(install.BLOCK_START, agents.read_text(encoding="utf-8"))
        self.assertEqual(config.read_text(encoding="utf-8"), 'model = "runtime-model"\n')

    def test_pending_output_writes_utf8_under_a_unicode_path(self):
        path = self.root / "会话 检查点.json"
        result = cli.main(["--state-dir", str(self.root), "--wiki-dir", str(self.root / "wiki"),
                           "pending", "--source", "codex", "--sessions-dir", str(self.root / "sessions"),
                           "--json", "--output", str(path)])
        self.assertEqual(result, 0)
        self.assertIn("sessions", json.loads(path.read_text(encoding="utf-8")))
