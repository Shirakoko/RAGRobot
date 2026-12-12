"""Validate and mirror allowlisted Python source files without starting the bot."""

import argparse
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path("/opt/sptaskrobot")
SOURCE_FILES = ("bot.py", "config.py", "build_knowledge.py", "check_knowledge.py")
SOURCE_DIRS = ("rag", "utils", "document_actions")
IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9]*"
ALLOWED = re.compile(
    rf"(?:{'|'.join(map(re.escape, SOURCE_FILES))}|"
    rf"(?:{'|'.join(SOURCE_DIRS)})/(?:{IDENTIFIER}/)*{IDENTIFIER}\.py)"
)
UPLOAD_NAME = re.compile(r"\.python-upload-[0-9a-f]{32}\.tar\.gz")


def read_bundle(bundle):
    files = {}
    with tarfile.open(bundle, "r:gz") as archive:
        for entry in archive:
            name = entry.name
            if not ALLOWED.fullmatch(name) or not entry.isfile() or name in files:
                raise ValueError(f"Unexpected or duplicate archive entry: {name!r}")
            with archive.extractfile(entry) as source:
                payload = source.read()
            try:
                compile(payload, name, "exec")
            except (SyntaxError, ValueError) as exc:
                raise ValueError(f"Invalid Python source: {name}: {exc}") from exc
            files[name] = payload
    if not {"bot.py", "config.py"} <= files.keys():
        raise ValueError("Archive is missing bot.py or config.py.")
    return files


def ensure_bot_stopped(root, proc_dir=Path("/proc")):
    state = subprocess.run(
        ["systemctl", "show", "sptaskrobot.service", "-p", "ActiveState", "--value"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if state not in {"inactive", "failed"}:
        raise RuntimeError(f"sptaskrobot.service is {state!r}. Stop the bot before uploading.")

    bot = (root / "bot.py").resolve()
    for proc in proc_dir.iterdir():
        if not proc.name.isdigit():
            continue
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")
            if not Path(os.fsdecode(args[0])).name.startswith("python"):
                continue
            for value in args[1:]:
                script = Path(os.fsdecode(value))
                if script.name != "bot.py":
                    continue
                if not script.is_absolute():
                    script = (proc / "cwd").readlink() / script
                if script.resolve() == bot:
                    raise RuntimeError(f"Cloud bot is running (PID {proc.name}). Stop it before uploading.")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError as exc:
            # If the command line was readable but the cwd was not, a relative
            # bot.py could be this deployment, so do not replace the live code.
            if exc.filename and Path(exc.filename).name == "cwd":
                raise RuntimeError(f"Could not verify bot.py process {proc.name} is unrelated.") from exc


def destinations(root, files):
    changed = {}
    for name, payload in files.items():
        dest = root / name
        for parent in dest.parents:
            if parent == root:
                break
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise ValueError(f"Unsafe destination directory: {parent}")
        if dest.is_symlink() or (dest.exists() and not dest.is_file()):
            raise ValueError(f"Unsafe destination file: {dest}")
        if not dest.exists() or dest.read_bytes() != payload:
            changed[name] = payload
    return changed


def deployed_sources(root):
    """List ordinary files in the upload scope without following symlinks."""
    sources = set()
    for name in SOURCE_FILES:
        path = root / name
        if not path.is_symlink() and path.is_file():
            sources.add(name)

    pending = []
    for name in SOURCE_DIRS:
        path = root / name
        if not path.is_symlink() and path.is_dir():
            pending.append(path)
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                if re.fullmatch(IDENTIFIER, entry.name) and entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif entry.is_file(follow_symlinks=False):
                    name = path.relative_to(root).as_posix()
                    if ALLOWED.fullmatch(name):
                        sources.add(name)
    return sources


def apply_files(root, files):
    changed = destinations(root, files)
    removed = sorted(deployed_sources(root) - files.keys())
    if not changed and not removed:
        return 0, 0, [], None

    backups = root / ".python-code-backups"
    if backups.is_symlink():
        raise ValueError(f"Unsafe backup directory: {backups}")
    backups.mkdir(mode=0o700, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="code-", dir=backups))
    applied = []
    updated = 0
    changes = {**changed, **dict.fromkeys(removed)}  # None marks a deletion.
    with tempfile.TemporaryDirectory(prefix=".python-stage-", dir=root) as tmp:
        stage = Path(tmp)
        for name, payload in changes.items():
            dest, saved, staged = root / name, backup / name, stage / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            if payload is not None:
                staged.write_bytes(payload)
            if payload is None or dest.exists():
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, saved)
                if payload is not None:
                    staged.chmod(stat.S_IMODE(saved.stat().st_mode))
                    updated += 1
        try:
            for name, payload in changes.items():
                dest = root / name
                if payload is None:
                    dest.unlink()
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(stage / name, dest)
                applied.append(name)
        except OSError as exc:
            failed = []
            for name in reversed(applied):
                dest, saved = root / name, backup / name
                try:
                    if saved.is_file():
                        recovery = stage / name
                        shutil.copy2(saved, recovery)
                        os.replace(recovery, dest)
                    else:
                        dest.unlink()
                except OSError:
                    failed.append(name)
            if failed:
                raise RuntimeError(f"Rollback needs attention: {', '.join(failed)}. Backup: {backup}") from exc
            raise RuntimeError(f"Update failed; changes rolled back. Backup: {backup}. {exc}") from exc
    return len(changed) - updated, updated, removed, backup


def apply_archive(bundle):
    import fcntl

    if (bundle.parent != ROOT or not UPLOAD_NAME.fullmatch(bundle.name)
            or bundle.is_symlink() or not bundle.is_file()):
        raise ValueError("Expected a staged Python archive in the deployment directory.")
    try:
        files = read_bundle(bundle)
        # Also used by the existing knowledge upload workflow.
        lock = ROOT / ".knowledge-sync.lock"
        with lock.open("ab") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("A code or knowledge upload is already in progress.") from exc
            ensure_bot_stopped(ROOT)
            added, updated, removed, backup = apply_files(ROOT, files)
        if backup is not None:
            print(f"Python files: {added} added, {updated} updated, {len(removed)} removed. Backup: {backup}")
            for name in removed:
                print(f"Removed: {name}")
        else:
            print("Cloud Python files already match the local package.")
    finally:
        bundle.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", type=Path)
    mode.add_argument("--apply", type=Path)
    args = parser.parse_args()
    try:
        if args.check is not None:
            print(f"Checked {len(read_bundle(args.check))} Python files.")
        else:
            apply_archive(args.apply)
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"Code update refused or failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
