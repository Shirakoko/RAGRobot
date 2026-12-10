import io
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from deploy import apply_python


class CodeUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / "code.tar.gz"

    def pack(self, entries):
        with tarfile.open(self.bundle, "w:gz") as archive:
            for name, data in entries:
                entry = tarfile.TarInfo(name)
                if data is None:
                    entry.type = tarfile.SYMTYPE
                    entry.linkname = "bot.py"
                    archive.addfile(entry)
                else:
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))

    def test_accepts_app_source_and_checks_python(self):
        self.pack([("bot.py", b"x = 1\n"), ("config.py", b""),
                   ("document_actions/check_whitelist/workflow.py", b"def f(): pass\n")])
        self.assertEqual(len(apply_python.read_bundle(self.bundle)), 3)
        self.pack([("bot.py", b"def :\n"), ("config.py", b"")])
        with self.assertRaisesRegex(ValueError, "Invalid Python source: bot.py"):
            apply_python.read_bundle(self.bundle)

    def test_rejects_other_paths_links_and_duplicates(self):
        for extra in [("../config.py", b""), (".env", b""), ("rag/linked.py", None),
                      ("bot.py", b"")]:
            with self.subTest(extra=extra):
                self.pack([("bot.py", b""), ("config.py", b""), extra])
                with self.assertRaisesRegex(ValueError, "Unexpected or duplicate"):
                    apply_python.read_bundle(self.bundle)

    def test_only_replaces_changed_source_and_backs_it_up(self):
        (self.root / "bot.py").write_bytes(b"old\n")
        (self.root / "config.py").write_bytes(b"same\n")
        (self.root / ".env").write_bytes(b"untouched\n")
        files = {"bot.py": b"new\n", "config.py": b"same\n", "rag/new.py": b""}
        count, backup = apply_python.apply_files(self.root, files)
        self.assertEqual(count, 2)
        self.assertEqual((backup / "bot.py").read_bytes(), b"old\n")
        self.assertFalse((backup / "config.py").exists())
        self.assertEqual((self.root / "bot.py").read_bytes(), b"new\n")
        self.assertEqual((self.root / ".env").read_bytes(), b"untouched\n")
        self.assertTrue((self.root / "rag/new.py").is_file())
        self.assertEqual(apply_python.apply_files(self.root, files), (0, None))

    def test_rolls_back_partially_applied_update(self):
        (self.root / "bot.py").write_bytes(b"old\n")
        (self.root / "config.py").write_bytes(b"old_config\n")
        files = {"bot.py": b"new\n", "rag/new.py": b"", "config.py": b"new_config\n"}
        replace = apply_python.os.replace

        def fail_at_config(src, dst):
            if dst.name == "config.py":
                raise OSError("simulated replace failure")
            return replace(src, dst)

        with patch.object(apply_python.os, "replace", side_effect=fail_at_config):
            with self.assertRaisesRegex(RuntimeError, "rolled back"):
                apply_python.apply_files(self.root, files)
        self.assertEqual((self.root / "bot.py").read_bytes(), b"old\n")
        self.assertEqual((self.root / "config.py").read_bytes(), b"old_config\n")
        self.assertFalse((self.root / "rag/new.py").exists())

    def test_refuses_active_service(self):
        with patch.object(apply_python.subprocess, "run") as systemctl:
            systemctl.return_value.stdout = "active\n"
            with self.assertRaisesRegex(RuntimeError, "Stop the bot"):
                apply_python.ensure_bot_stopped(self.root)

    def test_refuses_manually_started_bot_without_service(self):
        proc = self.root / "proc"
        process = proc / "123"
        process.mkdir(parents=True)
        cmdline = process / "cmdline"
        cmdline.write_bytes(b"python\0-u\0" + os.fsencode(self.root / "bot.py") + b"\0")
        with patch.object(apply_python.subprocess, "run") as systemctl:
            systemctl.return_value.stdout = "inactive\n"
            with self.assertRaisesRegex(RuntimeError, "Cloud bot is running"):
                apply_python.ensure_bot_stopped(self.root, proc)


if __name__ == "__main__":
    unittest.main()
