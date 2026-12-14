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

    def test_rolls_back_source_snapshot_on_replace_or_delete_failure(self):
        replace = apply_python.os.replace
        unlink = Path.unlink
        original = {
            "bot.py": b"old\n", "config.py": b"old_config\n",
            "rag/nested/first.py": b"first\n", "rag/nested/second.py": b"second\n",
        }
        files = {"bot.py": b"new\n", "utils/new.py": b"", "config.py": b"new_config\n"}

        for operation in ("replace", "delete"):
            with self.subTest(operation=operation):
                root = self.root / operation
                for name, data in original.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)

                def replace_file(src, dest):
                    if operation == "replace" and dest == root / "config.py":
                        raise OSError("simulated replace failure")
                    return replace(src, dest)

                def delete_file(path, *args, **kwargs):
                    if operation == "delete" and path == root / "rag/nested/second.py":
                        self.assertFalse((root / "rag/nested/first.py").exists())
                        raise OSError("simulated delete failure")
                    return unlink(path, *args, **kwargs)

                with patch.object(apply_python.os, "replace", replace_file), patch.object(Path, "unlink", delete_file):
                    with self.assertRaisesRegex(RuntimeError, f"rolled back.*simulated {operation} failure"):
                        apply_python.apply_files(root, files)
                for name, data in original.items():
                    self.assertEqual((root / name).read_bytes(), data, name)
                self.assertFalse((root / "utils/new.py").exists())

    def test_refuses_upload_while_service_or_manual_bot_is_running(self):
        proc = self.root / "proc"
        proc.mkdir()
        for state, message in (("active", "Stop the bot"), ("inactive", "Cloud bot is running")):
            with self.subTest(service_state=state), patch.object(apply_python.subprocess, "run") as systemctl:
                if state == "inactive":
                    process = proc / "123"
                    process.mkdir()
                    (process / "cmdline").write_bytes(b"python\0-u\0" + os.fsencode(self.root / "bot.py") + b"\0")
                systemctl.return_value.stdout = state + "\n"
                with self.assertRaisesRegex(RuntimeError, message):
                    apply_python.ensure_bot_stopped(self.root, proc)


if __name__ == "__main__":
    unittest.main()
