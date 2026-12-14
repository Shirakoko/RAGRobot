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
        for action in ("start", "stop", "status", "takeover", "code", "publish", "publish_diagnostics"):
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
                elif action == "publish_diagnostics":
                    self.assertEqual(Path(args[0]).name, "upload_diagnostics.ps1")
                    self.assertEqual(args[1:], ["-Server", "test@192.0.2.1", "-BatchMode"])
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

    @patch("builtins.print")
    @patch("builtins.input")
    @patch.object(manager.subprocess, "call", return_value=0)
    def test_diagnostics_publish_supports_ssh_password_terminal(self, run, _input, _print):
        self.assertEqual(manager.terminal_main("publish_diagnostics", "192.0.2.1", "receipt"), 0)
        command = run.call_args.args[0]
        self.assertEqual(Path(command[command.index("-File") + 1]).name, "upload_diagnostics.ps1")
        self.assertEqual(command[-2:], ["-Server", "ubuntu@192.0.2.1"])
        self.assertNotIn("-BatchMode", command)
        self.assertNotIn("-NonInteractive", command)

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
        panel = Mock()
        manager.RobotManager.on_target_changed(panel)
        panel.show_takeover.assert_called_once_with(False)
        panel.status.set.assert_called_once_with("未查询")

    def test_diagnostics_publish_starts_even_if_knowledge_build_failed(self):
        panel = Mock(busy=False, last_build="failed")
        panel.server.get.return_value = "192.0.2.1"
        panel.password_mode.get.return_value = False
        with patch.object(manager.LOCAL_PYTHON.__class__, "is_file", return_value=True), \
                patch.object(manager.threading, "Thread") as thread:
            manager.RobotManager.start_job(panel, "publish_diagnostics")
        panel.set_busy.assert_called_once_with(True)
        panel.status.set.assert_called_once_with("待确认")
        self.assertEqual(thread.call_args.kwargs["args"], ("publish_diagnostics", "ubuntu@192.0.2.1", False))
        thread.return_value.start.assert_called_once_with()

    def test_diagnostics_publish_does_not_report_robot_started_or_knowledge_published(self):
        panel = Mock()
        manager.RobotManager.finish_job(panel, "publish_diagnostics", manager.JobResult(0), False)
        panel.status.set.assert_called_once_with("未确认 · 请刷新状态")
        panel.build_status.set.assert_not_called()
        panel.show_notice.assert_called_once_with("发布任务工具链源码：完成")


if __name__ == "__main__":
    unittest.main()
