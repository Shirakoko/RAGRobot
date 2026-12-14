import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from deploy import start_robot as start


def state(active="inactive", substate="dead", load="loaded", directory=str(start.ROOT)):
    return {"LoadState": load, "ActiveState": active, "SubState": substate, "WorkingDirectory": directory}


class StartRobotTests(unittest.TestCase):
    def test_unit_runs_as_deploy_user_with_existing_venv(self):
        unit = start.unit_text("ubuntu")
        self.assertIn("User=ubuntu\n", unit)
        self.assertIn("WorkingDirectory=/opt/sptaskrobot\n", unit)
        self.assertIn("ExecStart=/opt/sptaskrobot/.venv/bin/python -u /opt/sptaskrobot/bot.py\n", unit)
        for invalid in ("root", "ubuntu\nUser=root"):
            with self.assertRaises(ValueError):
                start.unit_text(invalid)

    def test_existing_unit_file_is_not_replaced(self):
        with patch.object(start.os.path, "lexists", return_value=True), patch.object(start.subprocess, "run") as run:
            start.install_unit("ubuntu")
        run.assert_called_once_with(["sudo", "-n", start.SYSTEMCTL, "daemon-reload"], check=True)

    def test_missing_service_is_installed_and_started_once(self):
        states = [state(load="not-found"), state()] + [state("active", "running")] * 8
        with (
            patch.object(start, "service_state", side_effect=states),
            patch.object(start, "install_unit") as install,
            patch.object(start, "manual_bots", return_value=[]),
            patch.object(start.time, "sleep"),
            patch.object(start.subprocess, "run") as run,
        ):
            start.start_locked("ubuntu", False)
        install.assert_called_once_with("ubuntu")
        self.assertEqual(run.call_args.args[0], ["sudo", "-n", start.SYSTEMCTL, "start", start.SERVICE])

    def test_existing_unrelated_service_is_not_started(self):
        with patch.object(start, "service_state", return_value=state(directory="/unrelated")), patch.object(start.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "指向其他目录"):
                start.start_locked("ubuntu", True)
        run.assert_not_called()

    def test_manual_instance_is_preserved_without_consent_or_permission(self):
        for take_over in (False, True):
            with (
                self.subTest(take_over=take_over),
                patch.object(start, "service_state", return_value=state()),
                patch.object(start, "manual_bots", return_value=[Path("123")]),
                patch.object(start, "stop_manual") as stop,
                patch.object(start.subprocess, "run") as run,
            ):
                if take_over:
                    run.side_effect = subprocess.CalledProcessError(1, ["sudo"])
                    with self.assertRaises(subprocess.CalledProcessError):
                        start.start_locked("ubuntu", take_over)
                    run.assert_called_once_with(
                        ["sudo", "-n", "-l", start.SYSTEMCTL, "start", start.SERVICE],
                        stdout=subprocess.DEVNULL, check=True,
                    )
                else:
                    with self.assertRaisesRegex(start.TakeoverRequired, "停止旧实例并接管"):
                        start.start_locked("ubuntu", take_over)
                    run.assert_not_called()
                stop.assert_not_called()

    def test_refuses_second_instance_if_manual_robot_is_respawned(self):
        manual = [Path("123")]
        with (
            patch.object(start, "service_state", return_value=state()),
            patch.object(start, "manual_bots", return_value=manual),
            patch.object(start, "stop_manual") as stop,
            patch.object(start.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "仍有手动机器人"):
                start.start_locked("ubuntu", True)
        stop.assert_called_once_with(manual[0])
        self.assertEqual(run.call_count, 2)  # sudo permission and index checks, no start

    def test_manual_instance_detection_returns_distinct_exit_code(self):
        with (
            patch.object(start, "use_service", side_effect=start.TakeoverRequired("manual bot found")),
            patch.object(start, "service_state", return_value=state()),
            patch("builtins.print"),
        ):
            self.assertEqual(start.main(), start.TAKEOVER_REQUIRED)

    def test_recognizes_bot_script_but_not_argument_to_another_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            bot = proc / "bot.py"
            cmdline = proc / "cmdline"
            with patch.object(start, "BOT", bot):
                cmdline.write_bytes(b"/usr/bin/python3\0-uB\0-X\0utf8\0" + os.fsencode(bot) + b"\0")
                self.assertTrue(start.matches_bot(proc))
                cmdline.write_bytes(b"/usr/bin/python3\0-m\0pytest\0" + os.fsencode(bot) + b"\0")
                self.assertFalse(start.matches_bot(proc))


if __name__ == "__main__":
    unittest.main()
