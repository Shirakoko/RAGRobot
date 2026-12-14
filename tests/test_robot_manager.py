from pathlib import Path
import unittest
from unittest.mock import Mock, patch

try:
    import tkinter
except ImportError as exc:
    raise unittest.SkipTest("Tkinter is required for the Windows manager") from exc

from deploy import robot_manager as manager


class CommandTests(unittest.TestCase):
    def test_job_commands_route_to_local_build_or_remote_scripts(self):
        with self.subTest(action="build"):
            build = manager.job_command("build", "", None)
            self.assertEqual(build[0], str(manager.LOCAL_PYTHON))
            self.assertEqual(Path(build[-1]).name, "build_knowledge.py")
            self.assertNotIn("-Server", build)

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

        panel = Mock()
        manager.RobotManager.on_target_changed(panel)
        panel.show_takeover.assert_called_once_with(False)


if __name__ == "__main__":
    unittest.main()
