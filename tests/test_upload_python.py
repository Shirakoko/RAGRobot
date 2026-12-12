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

    def test_mirrors_source_snapshot_and_preserves_out_of_scope_files(self):
        (self.root / "bot.py").write_bytes(b"old\n")
        (self.root / "config.py").write_bytes(b"same\n")
        (self.root / "check_knowledge.py").write_bytes(b"obsolete\n")
        (self.root / "rag/nested").mkdir(parents=True)
        (self.root / "rag/nested/old.py").write_bytes(b"renamed\n")
        untouched = [".env", "requirements.txt", ".venv/lib/library.py", "local_state/keep.py",
                     "chroma_db/keep.py", "deploy/keep.py", "rag/nested/notes.txt", "rag/not-a-package/keep.py"]
        for name in untouched:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"untouched\n")

        files = {"bot.py": b"new\n", "config.py": b"same\n", "rag/nested/new.py": b"renamed\n"}
        added, updated, removed, backup = apply_python.apply_files(self.root, files)

        self.assertEqual((added, updated), (1, 1))
        self.assertEqual(removed, ["check_knowledge.py", "rag/nested/old.py"])
        self.assertEqual((backup / "bot.py").read_bytes(), b"old\n")
        self.assertEqual((backup / "check_knowledge.py").read_bytes(), b"obsolete\n")
        self.assertEqual((backup / "rag/nested/old.py").read_bytes(), b"renamed\n")
        self.assertFalse((backup / "config.py").exists())
        self.assertEqual((self.root / "bot.py").read_bytes(), b"new\n")
        self.assertEqual((self.root / "rag/nested/new.py").read_bytes(), b"renamed\n")
        for name in removed:
            self.assertFalse((self.root / name).exists())
        for name in untouched:
            self.assertEqual((self.root / name).read_bytes(), b"untouched\n", name)
        self.assertEqual(apply_python.apply_files(self.root, files), (0, 0, [], None))

    def test_applies_deletion_only_snapshot(self):
        files = {"bot.py": b"", "config.py": b""}
        for name, data in files.items():
            (self.root / name).write_bytes(data)
        (self.root / "build_knowledge.py").write_bytes(b"obsolete\n")

        added, updated, removed, backup = apply_python.apply_files(self.root, files)

        self.assertEqual((added, updated, removed), (0, 0, ["build_knowledge.py"]))
        self.assertFalse((self.root / "build_knowledge.py").exists())
        self.assertEqual((backup / "build_knowledge.py").read_bytes(), b"obsolete\n")

    def test_does_not_follow_remote_symlinks(self):
        (self.root / "rag").mkdir()
        outside = self.root / "local_state"
        outside.mkdir()
        target = outside / "keep.py"
        target.write_bytes(b"untouched\n")
        file_link = self.root / "rag/linked.py"
        dir_link = self.root / "rag/linked_package"
        try:
            file_link.symlink_to(target)
            dir_link.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Cannot create symlinks: {exc}")

        files = {"bot.py": b"", "config.py": b""}
        self.assertEqual(apply_python.apply_files(self.root, files)[:3], (2, 0, []))
        self.assertTrue(file_link.is_symlink())
        self.assertTrue(dir_link.is_symlink())
        self.assertEqual(target.read_bytes(), b"untouched\n")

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

    def test_rolls_back_writes_and_deletions_when_a_deletion_fails(self):
        (self.root / "bot.py").write_bytes(b"old\n")
        (self.root / "config.py").write_bytes(b"same\n")
        (self.root / "rag/nested").mkdir(parents=True)
        first = self.root / "rag/nested/first.py"
        second = self.root / "rag/nested/second.py"
        first.write_bytes(b"first\n")
        second.write_bytes(b"second\n")
        files = {"bot.py": b"new\n", "config.py": b"same\n", "utils/new.py": b""}
        unlink = Path.unlink

        def fail_at_second(path, *args, **kwargs):
            if path == second:
                self.assertFalse(first.exists())
                raise OSError("simulated deletion failure")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_at_second):
            with self.assertRaisesRegex(RuntimeError, "rolled back"):
                apply_python.apply_files(self.root, files)

        self.assertEqual(first.read_bytes(), b"first\n")
        self.assertEqual(second.read_bytes(), b"second\n")
        self.assertEqual((self.root / "bot.py").read_bytes(), b"old\n")
        self.assertFalse((self.root / "utils/new.py").exists())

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
