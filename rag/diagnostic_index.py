"""Build and read the private, Git-pinned TaskEditorDataTools diagnostic index."""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from dataclasses import dataclass, asdict
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tokenize
from urllib.parse import urlsplit


DEFAULT_PATH = Path(__file__).resolve().parents[1] / "local_state" / "diagnostics" / "active.json"
MAX_BYTES = 8 * 1024 * 1024
MAX_CHUNK = 1200
REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
BUILD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SOURCE_PATH = re.compile(
    r"(?:TaskEditorDataTools\.py|(?:Datastruct|Helper|Userinterface)/(?:[A-Za-z_][\w]*/)*[A-Za-z_][\w]*\.py)",
    re.IGNORECASE | re.ASCII,
)
_CONFIG = re.compile(r"(?:^|/)(?:_?(?:config|settings|credentials?|secrets?)[_\w]*)(?:/|\.py$)", re.I)
_SENSITIVE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-[\w-]{16,}|gh[opusr]_[A-Za-z0-9]{20,})"
    r"|\b[\w-]*(?:api[_-]?key|password|secret|access[_-]?token|credential)[\w-]*[\x22\x27]?\s*[:=]\s*[\x22\x27][^\x22\x27\r\n]{4,}[\x22\x27]"
    r"|\bhttps?://[^/\s@]+:[^/\s@]+@",
    re.I,
)
_CREDENTIAL_NAME = re.compile(r"api[_-]?key|password|secret|access[_-]?token|credential", re.I)
_WORDS = re.compile(r"[A-Za-z_][A-Za-z_0-9]+")


def allowed_source(path: str) -> bool:
    return bool(_SOURCE_PATH.fullmatch(path) and not _CONFIG.search(path))


def words(text: str) -> set[str]:
    return {m.group().casefold() for m in _WORDS.finditer(text)}


def redact_excerpt(text: str, limit: int = 180) -> str:
    """Return a short exception headline, not an arbitrary raw log line."""
    if _SENSITIVE.search(text) or _CREDENTIAL_NAME.search(text):
        return ""
    text = re.sub(r"https?://\S+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:[A-Za-z]:[/\\]|\\\\|/(?![ /]))[^\s'\x22,;]+",
                  "[已隐藏]", text)
    text = re.sub(r"[<>`\[\]@]", "", " ".join(text.split()))
    return text[:limit]


@dataclass(frozen=True)
class Chunk:
    path: str
    start: int
    end: int
    file_lines: int
    symbol: str
    text: str

    @property
    def location(self) -> str:
        return f"{self.path}:{self.start}–{self.end}"


@dataclass(frozen=True)
class Release:
    build: str
    revision: str
    url: str
    directories: tuple[str, ...]
    steps: tuple[str, ...]


class Index:
    def __init__(self, revision: str, chunks: tuple[Chunk, ...], releases: tuple[Release, ...]):
        self.revision = revision
        self.chunks = chunks
        self.releases = {item.build.casefold(): item for item in releases}
        self.by_file: dict[str, set[int]] = defaultdict(set)
        self.by_token: dict[str, set[int]] = defaultdict(set)
        for no, chunk in enumerate(chunks):
            self.by_file[chunk.path.rsplit("/", 1)[-1].casefold()].add(no)
            for key in words(chunk.symbol) | words(chunk.text):
                self.by_token[key].add(no)


def _release(raw: dict) -> Release:
    if not isinstance(raw, dict) or set(raw) != {"build", "revision", "url", "directories", "steps"}:
        raise ValueError("invalid release record fields")
    build, revision, url, directories, steps = (raw[k] for k in ("build", "revision", "url", "directories", "steps"))
    if not all(isinstance(s, str) for s in (build, revision, url)):
        raise ValueError("invalid release metadata types")
    link = urlsplit(url)
    if (not BUILD_ID.fullmatch(build) or not REVISION.fullmatch(revision)
            or len(url) > 512 or re.search(r'[\s<>()\[\]`]', url) or _SENSITIVE.search(url)
            or link.scheme != "https" or not link.hostname or link.username is not None):
        raise ValueError("invalid release metadata")
    for values in (directories, steps):
        if (not isinstance(values, list) or len(values) > 12
                or any(not isinstance(v, str) or not v.strip() or len(v) > 300
                       or any(ord(c) < 32 for c in v) or _SENSITIVE.search(v) for v in values)):
            raise ValueError("invalid release instructions")
    if any(re.search(r'[<>`\[\]]', d) or ".." in d.replace("\\", "/").split("/") for d in directories):
        raise ValueError("invalid release directory")
    return Release(build, revision, url, tuple(directories), tuple(steps))


def _releases(raw: object) -> tuple[Release, ...]:
    if not isinstance(raw, list) or len(raw) > 100:
        raise ValueError("expected a list of release records")
    records = tuple(_release(item) for item in raw)
    if len({item.build.casefold() for item in records}) != len(records):
        raise ValueError("duplicate build in release records")
    return records


def _chunk(raw: dict) -> Chunk:
    if not isinstance(raw, dict) or set(raw) != {"path", "start", "end", "file_lines", "symbol", "text"}:
        raise ValueError("invalid source chunk fields")
    chunk = Chunk(**raw)
    if (not isinstance(chunk.path, str) or not allowed_source(chunk.path)
            or any(type(n) is not int for n in (chunk.start, chunk.end, chunk.file_lines))
            or not 0 < chunk.start <= chunk.end <= chunk.file_lines <= MAX_BYTES
            or not isinstance(chunk.symbol, str) or not re.fullmatch(r"[\w.]{0,160}", chunk.symbol, re.ASCII)
            or not isinstance(chunk.text, str) or not 0 < len(chunk.text) <= MAX_CHUNK
            or len(chunk.text.split("\n")) != chunk.end - chunk.start + 1
            or _SENSITIVE.search(chunk.text)):
        raise ValueError("invalid source chunk")
    return chunk


def _read_json(path: Path) -> object:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("diagnostic input too large")
    return json.loads(raw)


def load_index(path: Path) -> Index:
    raw = _read_json(path)
    if (not isinstance(raw, dict) or set(raw) != {"schema", "revision", "chunks", "releases"}
            or type(raw["schema"]) is not int or raw["schema"] != 1
            or not isinstance(raw["revision"], str) or not REVISION.fullmatch(raw["revision"])
            or not isinstance(raw["chunks"], list) or not raw["chunks"]):
        raise ValueError("unsupported or empty diagnostic snapshot")
    chunks = tuple(_chunk(item) for item in raw["chunks"])
    sizes: dict[str, int] = {}
    end_by_path: dict[str, int] = {}
    for item in chunks:
        if sizes.setdefault(item.path, item.file_lines) != item.file_lines or item.start <= end_by_path.get(item.path, 0):
            raise ValueError("overlapping or inconsistent source chunks")
        end_by_path[item.path] = item.end
    return Index(raw["revision"], chunks, _releases(raw["releases"]))


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)


def _symbols(tree: ast.Module, count: int) -> list[str]:
    names = [""] * count

    def walk(body: list[ast.stmt], parent: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{parent}.{node.name}" if parent else node.name
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                names[start - 1:node.end_lineno] = [name] * (node.end_lineno - start + 1)
                walk(node.body, name)

    walk(tree.body)
    return names


def _credential_lines(tree: ast.Module) -> set[int]:
    """Keep likely embedded credentials out even if key and value span lines."""
    result = set()

    def mark(key: ast.AST, value: ast.AST | None) -> None:
        if isinstance(key, ast.Name):
            name = key.id
        elif isinstance(key, ast.Attribute):
            name = key.attr
        elif isinstance(key, ast.Constant) and isinstance(key.value, str):
            name = key.value
        else:
            return
        if value is not None and _CREDENTIAL_NAME.search(name) and any(
                isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)) and len(node.value) >= 4
                for node in ast.walk(value)):
            result.update(range(key.lineno, value.end_lineno + 1))

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                mark(target, node.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is not None:
                    mark(key, value)
    return result


def source_chunks(path: str, data: bytes) -> list[Chunk]:
    encoding, _ = tokenize.detect_encoding(BytesIO(data).readline)
    text = data.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.removesuffix("\n").split("\n")
    tree = ast.parse(text, filename=path)
    names = _symbols(tree, len(lines))
    blocked = {i for i, line in enumerate(lines, 1) if _SENSITIVE.search(line)} | _credential_lines(tree)
    result = []
    pos = 0
    while pos < len(lines):
        if not lines[pos].strip() or len(lines[pos]) > MAX_CHUNK or pos + 1 in blocked:
            pos += 1
            continue
        start = pos
        symbol = names[pos]
        size = 0
        while (pos < len(lines) and names[pos] == symbol and pos - start < 64
               and size + len(lines[pos]) <= MAX_CHUNK and pos + 1 not in blocked):
            size += len(lines[pos]) + 1
            pos += 1
        result.append(Chunk(path, start + 1, pos, len(lines), symbol, "\n".join(lines[start:pos])))
    return result


def build_index(repo: Path, ref: str, output: Path, release_file: Path | None = None) -> Index:
    revision = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode("ascii").strip()
    if not REVISION.fullmatch(revision):
        raise ValueError("could not resolve a Git commit")
    releases = _releases(_read_json(release_file)) if release_file is not None else ()
    chunks = []
    for row in _git(repo, "ls-tree", "-r", "-z", revision).split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        path = name.decode("utf-8", errors="replace")
        if not allowed_source(path) or kind != "blob" or mode not in {"100644", "100755"}:
            continue
        data = _git(repo, "cat-file", "blob", oid)
        if len(data) > MAX_BYTES:
            raise ValueError("allowlisted Git blob too large")
        chunks.extend(source_chunks(path, data))
    payload = {"schema": 1, "revision": revision, "chunks": [asdict(c) for c in chunks],
               "releases": [asdict(item) for item in releases]}
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=output.parent, delete=False) as staged:
            staged_path = Path(staged.name)
            json.dump(payload, staged, ensure_ascii=False, separators=(",", ":"))
        result = load_index(staged_path)
        os.replace(staged_path, output)
        return result
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("--repo", required=True, type=Path)
    build.add_argument("--rev", default="HEAD")
    build.add_argument("--releases", type=Path)
    build.add_argument("--output", type=Path, default=DEFAULT_PATH)
    check = commands.add_parser("check")
    check.add_argument("--input", type=Path, default=DEFAULT_PATH)
    args = cli.parse_args()
    try:
        index = (build_index(args.repo, args.rev, args.output, args.releases) if args.command == "build"
                 else load_index(args.input))
    except (OSError, ValueError, subprocess.CalledProcessError, SyntaxError) as exc:
        cli.exit(1, f"Diagnostic snapshot {args.command} failed ({type(exc).__name__}).\n")
    print(f"Diagnostic snapshot {index.revision[:12]}: {len(index.chunks)} chunks, {len(index.releases)} releases.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
