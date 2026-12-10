from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

try:
    import tkinter
except ImportError as exc:
    raise unittest.SkipTest("Tkinter is required for the Windows manager") from exc

from deploy import robot_manager as manager


class CommandTests(unittest.TestCase):
    def test_validates_and_normalizes_target(self):
        self.assertEqual(manager.normalize_target(" 192.0.2.1 "), "ubuntu@192.0.2.1")
        self.assertEqual(manager.normalize_target("ops@machine.example"), "ops@machine.example")
        for target in ("", "-example", "host:22", "host;command", "ops @host", "https://host"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                manager.normalize_target(target)

    def test_remote_commands_route_to_deploy_scripts(self):
        receipt = Path("work dir") / "receipt"
        for action in ("start", "stop", "status", "takeover", "code", "publish"):
            with self.subTest(action=action):
                cmd = manager.job_command(action, "test@192.0.2.1", receipt)
                self.assertIn("-NonInteractive", cmd)
                self.assertEqual(cmd[-3:], ["-Server", "test@192.0.2.1", "-BatchMode"])
                args = cmd[cmd.index("-File") + 1:]
                if action in manager.CONTROL:
                    self.assertEqual(Path(args[0]).name, "control_robot.ps1")
                    remote_action = "start" if action == "takeover" else action
                    self.assertEqual(args[1:5], ["-Action", remote_action, "-StateFile", str(receipt)])
                    self.assertEqual("-TakeOver" in args, action == "takeover")
                elif action == "code":
                    self.assertEqual(Path(args[0]).name, "upload_python.ps1")
                else:
                    self.assertEqual(Path(args[0]).name, "upload_knowledge.ps1")
                    self.assertIn("-NoSaveServer", cmd)

    def test_terminal_can_prompt_and_build_stays_local(self):
        terminal = manager.job_command("status", "192.0.2.1", "receipt", use_terminal=True)
        self.assertNotIn("-BatchMode", terminal)
        self.assertNotIn("-NonInteractive", terminal)
        build = manager.job_command("build", "", None)
        self.assertEqual(build[0], str(manager.LOCAL_PYTHON))
        self.assertEqual(Path(build[-1]).name, "build_knowledge.py")
        self.assertNotIn("-Server", build)

    def test_service_receipt_requires_loaded_unit(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt = Path(temp) / "receipt"
            self.assertIsNone(manager.read_service_state(receipt))
            for content, expected in (
                ("ActiveState=active", None),
                ("LoadState=loaded\nActiveState=active", "active"),
                ("LoadState=loaded\nActiveState=failed", "failed"),
                ("LoadState=not-found\nActiveState=inactive", "not-found"),
            ):
                with self.subTest(content=content):
                    receipt.write_text(content, encoding="utf-8")
                    self.assertEqual(manager.read_service_state(receipt), expected)

    @unittest.skipUnless(hasattr(subprocess, "CREATE_NO_WINDOW"), "Windows subprocess options")
    def test_captured_job_streams_logs_and_returns_receipt(self):
        log = []

        def fake_popen(command, **kwargs):
            receipt = Path(command[command.index("-StateFile") + 1])
            receipt.write_text("LoadState=loaded\nActiveState=inactive", encoding="utf-8")
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
            child = context.return_value.__enter__.return_value
            child.stdout = iter(["First line\n", "中文\n"])
            child.wait.return_value = 0
            return context.return_value

        with patch.object(manager.subprocess, "Popen") as context:
            context.side_effect = fake_popen
            result = manager.run_job("status", "192.0.2.1", False, log.append)
        self.assertEqual(result, manager.JobResult(0, "inactive"))
        self.assertEqual(log, ["First line\n", "中文\n"])


class PanelFlowTests(unittest.TestCase):
    def make_panel(self):
        panel = Mock(busy=False, last_build=None, takeover_available=False)
        panel.server.get.return_value = "192.0.2.1"
        panel.password_mode.get.return_value = False
        return panel

    def test_main_buttons_dispatch_directly(self):
        for action in ("status", "start", "stop", "code", "build", "publish"):
            with self.subTest(action=action):
                panel = self.make_panel()
                with (
                    patch.object(manager, "LOCAL_PYTHON") as python,
                    patch.object(manager.threading, "Thread") as thread,
                ):
                    python.is_file.return_value = True
                    manager.RobotManager.start_job(panel, action)
                target = "" if action == "build" else "ubuntu@192.0.2.1"
                thread.assert_called_once_with(target=panel.work, args=(action, target, False), daemon=True)
                thread.return_value.start.assert_called_once()

    def test_invalid_target_and_missing_python_are_reported_inline(self):
        panel = self.make_panel()
        panel.server.get.return_value = ""
        with patch.object(manager.threading, "Thread") as thread:
            manager.RobotManager.start_job(panel, "start")
            panel.server_entry.focus_set.assert_called_once()
            self.assertIn("SSH 目标无效", panel.show_notice.call_args.args[0])
            with patch.object(manager, "LOCAL_PYTHON") as python:
                python.is_file.return_value = False
                manager.RobotManager.start_job(panel, "build")
            self.assertIn("本机环境未初始化", panel.show_notice.call_args.args[0])
        thread.assert_not_called()

    def test_only_detected_manual_start_shows_inline_takeover_button(self):
        for code in (0, 1, manager.TAKEOVER_REQUIRED):
            with self.subTest(code=code):
                panel = Mock()
                manager.RobotManager.finish_job(panel, "start", manager.JobResult(code), False)
                if code == manager.TAKEOVER_REQUIRED:
                    panel.show_takeover.assert_called_once_with(True)
                else:
                    panel.show_takeover.assert_not_called()
                panel.start_job.assert_not_called()

    def test_target_change_clears_takeover_offer(self):
        panel = self.make_panel()
        manager.RobotManager.on_target_changed(panel)
        panel.show_takeover.assert_called_once_with(False)
        panel.status.set.assert_called_once_with("未查询")


if __name__ == "__main__":
    unittest.main()
