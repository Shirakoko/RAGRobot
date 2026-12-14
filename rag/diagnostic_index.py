"""Build and read the private TaskEditorDataTools source-directory index."""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from dataclasses import dataclass, asdict
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import tokenize
from urllib.parse import urlsplit


DEFAULT_PATH = Path(__file__).resolve().parents[1] / "local_state" / "diagnostics" / "active.json"
DEFAULT_REPO = Path(r"S:\SilverDev\Project\Designer\TaskEditorDataTools")
MAX_BLOB = 8 * 1024 * 1024
MAX_SNAPSHOT = 32 * 1024 * 1024
MAX_CHUNK = 1200
REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
SNAPSHOT_ID = re.compile(r"[a-f0-9]{64}")
BUILD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_PATH_PART = re.compile(r"[\w][\w .-]*\Z")
_PYTHON_SUFFIXES = {".py", ".pyi", ".pyw", ".spec"}
_SOURCE_SUFFIXES = _PYTHON_SUFFIXES | {".bat", ".cmd", ".ps1", ".sh"}
_SKIPPED_DIRS = {"__pycache__", "venv", "build", "dist", "site-packages", "htmlcov", "node_modules"}
_CONFIG = re.compile(r"^_?(?:config|settings|credentials?|secrets?)[\w .-]*\Z", re.I)
_SYMBOL = re.compile(r"[\w.]{1,160}\Z")
_KEY_START = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", re.I)
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----", re.I)
_SENSITIVE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-[\w-]{16,}|gh[opusr]_[A-Za-z0-9]{20,})"
    r"|\b[\w-]*(?:api[_-]?key|password|secret|access[_-]?token|credential)[\w-]*[\x22\x27]?\s*[:=]\s*[\x22\x27][^\x22\x27\r\n]{4,}[\x22\x27]"
    r"|\bhttps?://[^/\s@]+:[^/\s@]+@",
    re.I,
)
_CREDENTIAL_NAME = re.compile(r"api[_-]?key|password|secret|access[_-]?token|credential", re.I)
_WORDS = re.compile(r"[A-Za-z_][A-Za-z_0-9]+")


def _source_dir(name: str) -> bool:
    folded = name.casefold()
    return bool(_PATH_PART.fullmatch(name) and folded not in _SKIPPED_DIRS
                and not folded.endswith(".egg-info") and not _CONFIG.search(name))


def allowed_source(path: str) -> bool:
    """Accept source scripts, not repository metadata, settings or build outputs."""
    parts = path.split("/")
    name = parts[-1]
    suffix = Path(name).suffix.casefold()
    return bool(len(path) <= 512 and suffix in _SOURCE_SUFFIXES and _PATH_PART.fullmatch(name)
                and all(_source_dir(part) for part in parts[:-1])
                and not _CONFIG.fullmatch(name[:-len(suffix)]))


def source_repo(env_value: str | None = None) -> Path | None:
    if env_value is None:
        from dotenv import load_dotenv
        load_dotenv()
        raw = os.environ.get("TASK_EDITOR_REPO", "")
    else:
        raw = env_value
    path = Path(raw.strip()) if raw.strip() else DEFAULT_REPO
    return path if path.is_dir() else None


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
class Call:
    """One statically resolved call from a function to another indexed function."""

    caller_path: str
    caller: str
    callee_path: str
    callee: str


@dataclass(frozen=True)
class Release:
    build: str
    revision: str
    url: str
    directories: tuple[str, ...]
    steps: tuple[str, ...]


class Index:
    def __init__(self, source_id: str, chunks: tuple[Chunk, ...], releases: tuple[Release, ...],
                 calls: tuple[Call, ...] = (), *, from_workspace: bool = False):
        self.source_id = source_id
        self.legacy_revision = None if from_workspace else source_id
        self.chunks = chunks
        self.calls = calls
        self.releases = {item.build.casefold(): item for item in releases}
        self.by_file: dict[str, set[int]] = defaultdict(set)
        self.by_token: dict[str, set[int]] = defaultdict(set)
        grouped: dict[tuple[str, str], list[Call]] = defaultdict(list)
        for edge in calls:
            grouped[(edge.caller_path, edge.caller)].append(edge)
        self.callees = {key: tuple(value) for key, value in grouped.items()}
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
            or not 0 < chunk.start <= chunk.end <= chunk.file_lines <= MAX_BLOB
            or not isinstance(chunk.symbol, str) or (chunk.symbol and not _SYMBOL.fullmatch(chunk.symbol))
            or not isinstance(chunk.text, str) or not 0 < len(chunk.text) <= MAX_CHUNK
            or len(chunk.text.split("\n")) != chunk.end - chunk.start + 1
            or _SENSITIVE.search(chunk.text)):
        raise ValueError("invalid source chunk")
    return chunk


def _read_json(path: Path) -> object:
    with path.open("rb") as stream:
        raw = stream.read(MAX_SNAPSHOT + 1)
    if len(raw) > MAX_SNAPSHOT:
        raise ValueError("diagnostic input too large")
    return json.loads(raw)


_SCHEMA_FIELDS = {
    1: {"schema", "revision", "chunks", "releases"},
    2: {"schema", "revision", "chunks", "releases", "calls"},
    3: {"schema", "snapshot_id", "chunks", "releases", "calls"},
}


def _snapshot_id(payload: dict) -> str:
    data = {key: value for key, value in payload.items() if key != "snapshot_id"}
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def _call(raw: dict, symbols: dict[str, set[str]]) -> Call:
    if not isinstance(raw, dict) or set(raw) != {"caller_path", "caller", "callee_path", "callee"}:
        raise ValueError("invalid call fields")
    edge = Call(**raw)
    if (not all(isinstance(value, str) for value in (edge.caller_path, edge.caller, edge.callee_path, edge.callee))
            or not allowed_source(edge.caller_path) or not allowed_source(edge.callee_path)
            or not _SYMBOL.fullmatch(edge.caller) or not _SYMBOL.fullmatch(edge.callee)
            or edge.caller not in symbols.get(edge.caller_path, ())
            or edge.callee not in symbols.get(edge.callee_path, ())):
        raise ValueError("invalid call")
    return edge


def load_index(path: Path) -> Index:
    raw = _read_json(path)
    schema = raw.get("schema") if isinstance(raw, dict) else None
    if (type(schema) is not int or schema not in _SCHEMA_FIELDS or set(raw) != _SCHEMA_FIELDS[schema]
            or not isinstance(raw["chunks"], list) or not raw["chunks"]):
        raise ValueError("unsupported or empty diagnostic snapshot")
    from_workspace = schema == 3
    source_id = raw["snapshot_id" if from_workspace else "revision"]
    if (not isinstance(source_id, str) or not (SNAPSHOT_ID if from_workspace else REVISION).fullmatch(source_id)
            or (from_workspace and source_id != _snapshot_id(raw))):
        raise ValueError("invalid diagnostic snapshot identity")
    chunks = tuple(_chunk(item) for item in raw["chunks"])
    sizes: dict[str, int] = {}
    end_by_path: dict[str, int] = {}
    symbols: dict[str, set[str]] = defaultdict(set)
    for item in chunks:
        if sizes.setdefault(item.path, item.file_lines) != item.file_lines or item.start <= end_by_path.get(item.path, 0):
            raise ValueError("overlapping or inconsistent source chunks")
        end_by_path[item.path] = item.end
        if item.symbol:
            symbols[item.path].add(item.symbol)
    calls = ()
    if schema >= 2:
        if not isinstance(raw["calls"], list):
            raise ValueError("invalid call list")
        calls = tuple(_call(item, symbols) for item in raw["calls"])
    return Index(source_id, chunks, _releases(raw["releases"]), calls, from_workspace=from_workspace)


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


def _source_text(data: bytes) -> str:
    encoding, _ = tokenize.detect_encoding(BytesIO(data).readline)
    return data.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")


def _script_text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
    if "\0" in text:
        raise ValueError("script contains binary data")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def source_chunks(path: str, data: bytes) -> list[Chunk]:
    is_python = Path(path).suffix.casefold() in _PYTHON_SUFFIXES
    text = _source_text(data) if is_python else _script_text(data)
    lines = text.removesuffix("\n").split("\n")
    tree = ast.parse(text, filename=path) if is_python else None
    names = _symbols(tree, len(lines)) if tree is not None else [""] * len(lines)
    blocked = _credential_lines(tree) if tree is not None else set()
    key_block = False
    for i, line in enumerate(lines, 1):
        key_block = key_block or bool(_KEY_START.search(line))
        if key_block or _SENSITIVE.search(line) or (not is_python and _CREDENTIAL_NAME.search(line)):
            blocked.add(i)
        if _KEY_END.search(line):
            key_block = False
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


def _module_file(module: str, files: set[str]) -> str | None:
    parts = module.split(".")
    if not parts or any(not part.isidentifier() for part in parts):
        return None
    found = []
    for option in ("/".join(parts) + ".py", "/".join(parts) + "/__init__.py"):
        matches = [item for item in files if item.casefold() == option.casefold()]
        if len(matches) > 1:
            return None
        found.extend(matches)
    return found[0] if len(found) == 1 else None


def _is_package(module: str, files: set[str]) -> bool:
    prefix = "/".join(module.split(".")) + "/"
    folded = prefix.casefold()
    return any(item.casefold().startswith(folded) for item in files)


def _absolute_module(path: str, module: str | None, level: int) -> str | None:
    if level == 0:
        return module or None
    parts = path.split("/")[:-1]
    if level - 1 > len(parts):
        return None
    base = parts[:len(parts) - (level - 1)]
    if module:
        base.extend(module.split("."))
    return ".".join(base) if base else None


def _stored_names(node: ast.AST) -> set[str]:
    names = set()

    def walk(item: ast.AST) -> None:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
            names.add(item.id)
        for child in ast.iter_child_nodes(item):
            walk(child)

    walk(node)
    return names


def _definitions(tree: ast.AST, path: str):
    """Top-level bindings and methods. Nested functions stay with their caller."""
    defs: dict[str, tuple] = {}
    methods: dict[tuple[str, str], str] = {}
    classes: set[str] = set()

    def walk(body: list[ast.stmt], parent: str = "", in_class: bool = False) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{parent}.{node.name}" if parent else node.name
                if in_class:
                    methods[(parent, node.name)] = qual
                elif not parent:
                    defs[node.name] = ("func", path, qual)
                walk(node.body, qual, False)
            elif isinstance(node, ast.ClassDef):
                qual = f"{parent}.{node.name}" if parent else node.name
                if not parent:
                    defs[node.name] = ("class", path, qual)
                classes.add(qual)
                walk(node.body, qual, True)

    walk(tree.body)
    return defs, methods, classes


def _local_final(tree: ast.AST, defs: dict[str, tuple]) -> dict[str, tuple | None]:
    namespace: dict[str, tuple | None] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.name in defs:
            namespace[stmt.name] = defs[stmt.name]
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            for name in _stored_names(stmt):
                namespace[name] = None
    return namespace


def _imported(abs_module: str | None, name: str, files: set[str],
              local_final: dict[str, dict[str, tuple | None]]):
    child = f"{abs_module}.{name}" if abs_module else name
    sub_file = _module_file(child, files)
    parent = _module_file(abs_module, files) if abs_module else None
    member = local_final.get(parent, {}).get(name) if parent else None
    if sub_file and member:
        return None
    if member:
        return member
    if sub_file or _is_package(child, files):
        return ("mod", child, sub_file or "")
    return None


def _namespace(tree: ast.AST, path: str, defs: dict[str, tuple], files: set[str],
               local_final: dict[str, dict[str, tuple | None]]) -> dict[str, tuple | None]:
    namespace: dict[str, tuple | None] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.name in defs:
            namespace[stmt.name] = defs[stmt.name]
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    dotted = _module_file(alias.name, files)
                    namespace[alias.asname] = (
                        ("mod", alias.name, dotted or "") if dotted or _is_package(alias.name, files) else None)
                else:
                    top = alias.name.split(".", 1)[0]
                    namespace[top] = _imported(None, top, files, local_final)
        elif isinstance(stmt, ast.ImportFrom):
            base = _absolute_module(path, stmt.module, stmt.level)
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                namespace[alias.asname or alias.name] = _imported(base, alias.name, files, local_final)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            for name in _stored_names(stmt):
                namespace[name] = None
    return namespace


def _body_scope(body: list[ast.stmt], parent: str) -> tuple[dict[str, str], set[str]]:
    funcs: dict[str, str] = {}
    assigned: set[str] = set()

    def walk(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.setdefault(node.name, f"{parent}.{node.name}" if parent else node.name)
            return
        if isinstance(node, (ast.ClassDef, ast.Lambda)):
            if isinstance(node, ast.ClassDef):
                assigned.add(node.name)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            assigned.add(node.id)
        for child in ast.iter_child_nodes(node):
            walk(child)

    for stmt in body:
        walk(stmt)
    return funcs, assigned


def _iter_calls(node: ast.AST):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Call):
        yield node
    for child in ast.iter_child_nodes(node):
        yield from _iter_calls(child)


def _attribute(base, attr: str, methods: dict[str, dict[tuple[str, str], str]], files: set[str],
               finals: dict[str, dict[str, tuple | None]]):
    if not isinstance(base, tuple):
        return None
    kind = base[0]
    if kind in {"self", "class"}:
        qual = methods.get(base[1], {}).get((base[2], attr))
        return ("func", base[1], qual) if qual else None
    if kind == "mod":
        module, mod_path = base[1], base[2]
        child = f"{module}.{attr}"
        sub = _module_file(child, files)
        member = finals.get(mod_path, {}).get(attr) if mod_path else None
        if sub and member:
            return None
        if isinstance(member, tuple) and member[0] == "func":
            return member
        if sub or _is_package(child, files):
            return ("mod", child, sub or "")
    return None


def _resolve_expr(node: ast.AST, dynamic: set[str], body_assigned: set[str], local_funcs: dict[str, str],
                  namespace: dict, path: str, class_qual: str | None, methods, files, finals):
    if isinstance(node, ast.Name):
        if node.id in {"self", "cls"} and node.id not in body_assigned and class_qual:
            return ("self", path, class_qual)
        if node.id in dynamic or node.id in local_funcs and node.id in body_assigned:
            return None
        if node.id in local_funcs:
            return ("func", path, local_funcs[node.id])
        return namespace.get(node.id) or None
    if isinstance(node, ast.Attribute):
        return _attribute(_resolve_expr(node.value, dynamic, body_assigned, local_funcs, namespace, path,
                                        class_qual, methods, files, finals),
                          node.attr, methods, files, finals)
    return None


def _function_calls(node: ast.AST, path: str, qual: str, class_qual: str | None, namespace: dict,
                    methods, files, finals, edges: list[Call], seen: set) -> None:
    params = {arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
    if node.args.vararg:
        params.add(node.args.vararg.arg)
    if node.args.kwarg:
        params.add(node.args.kwarg.arg)
    local_funcs, body_assigned = _body_scope(node.body, qual)
    dynamic = body_assigned | params
    for stmt in node.body:
        for call in _iter_calls(stmt):
            target = _resolve_expr(call.func, dynamic, body_assigned, local_funcs, namespace, path, class_qual,
                                   methods, files, finals)
            if not (isinstance(target, tuple) and target[0] == "func"):
                continue
            callee_path, callee = target[1], target[2]
            if not callee or (callee_path, callee) == (path, qual):
                continue
            key = (path, qual, callee_path, callee)
            if key in seen:
                continue
            seen.add(key)
            edges.append(Call(path, qual, callee_path, callee))


def extract_calls(files: list[tuple[str, bytes]]) -> tuple[Call, ...]:
    """Direct calls that resolve to exactly one indexed function. Ambiguous names are omitted."""
    parsed = []
    definitions: dict[str, dict[str, tuple]] = {}
    methods: dict[str, dict[tuple[str, str], str]] = {}
    for path, data in files:
        if not allowed_source(path) or Path(path).suffix.casefold() not in _PYTHON_SUFFIXES:
            continue
        tree = ast.parse(_source_text(data), filename=path)
        definitions[path], methods[path], _classes = _definitions(tree, path)
        parsed.append((path, tree))
    file_set = set(definitions)
    finals = {path: _local_final(tree, definitions[path]) for path, tree in parsed}
    edges: list[Call] = []
    seen: set = set()
    for path, tree in parsed:
        namespace = _namespace(tree, path, definitions[path], file_set, finals)
        def walk(body: list[ast.stmt], parent: str = "", class_qual: str | None = None) -> None:
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qual = f"{parent}.{node.name}" if parent else node.name
                    _function_calls(node, path, qual, class_qual, namespace, methods, file_set, finals, edges, seen)
                    walk(node.body, qual, class_qual)
                elif isinstance(node, ast.ClassDef):
                    qual = f"{parent}.{node.name}" if parent else node.name
                    walk(node.body, qual, qual)
        walk(tree.body)
    return tuple(edges)


def _reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _walk_error(exc: OSError) -> None:
    raise exc


def _regular_entry(path: Path, mode_test) -> bool:
    info = path.lstat()
    return mode_test(info.st_mode) and not _reparse_point(info)


def _source_files(repo: Path):
    """Walk the live directory without following symlinks or Windows junctions."""
    root = repo.resolve(strict=True)
    for directory, dirs, files in os.walk(root, onerror=_walk_error, followlinks=False):
        folder = Path(directory)
        dirs[:] = [name for name in sorted(dirs)
                   if _source_dir(name) and _regular_entry(folder / name, stat.S_ISDIR)]
        for name in sorted(files):
            full_path = folder / name
            path = full_path.relative_to(root).as_posix()
            if not allowed_source(path):
                continue
            if not _regular_entry(full_path, stat.S_ISREG):
                continue
            with full_path.open("rb") as stream:
                data = stream.read(MAX_BLOB + 1)
            if len(data) > MAX_BLOB:
                raise ValueError("source file too large")
            yield path, data


def build_index(repo: Path, output: Path, release_file: Path | None = None) -> Index:
    releases = _releases(_read_json(release_file)) if release_file is not None else ()
    chunks = []
    files = list(_source_files(repo))
    for path, data in files:
        chunks.extend(source_chunks(path, data))
    symbols: dict[str, set[str]] = defaultdict(set)
    for chunk in chunks:
        if chunk.symbol:
            symbols[chunk.path].add(chunk.symbol)
    calls = tuple(edge for edge in extract_calls(files)
                  if edge.caller in symbols[edge.caller_path] and edge.callee in symbols[edge.callee_path])
    payload = {"schema": 3, "chunks": [asdict(c) for c in chunks],
               "calls": [asdict(edge) for edge in calls],
               "releases": [asdict(item) for item in releases]}
    payload["snapshot_id"] = _snapshot_id(payload)
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=output.parent, delete=False) as staged:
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
    build.add_argument("--repo", type=Path, help="source directory; defaults to TASK_EDITOR_REPO or the standard location")
    build.add_argument("--releases", type=Path)
    build.add_argument("--output", type=Path, default=DEFAULT_PATH)
    check = commands.add_parser("check")
    check.add_argument("--input", type=Path, default=DEFAULT_PATH)
    commands.add_parser("locate-repo")
    args = cli.parse_args()
    try:
        if args.command == "locate-repo":
            repo = source_repo()
            if repo is None:
                cli.exit(1, "Task editor source repo was not found.\n")
            print(repo)
            return 0
        if args.command == "build":
            repo = args.repo if args.repo is not None else source_repo()
            if repo is None or not repo.is_dir():
                cli.exit(1, "Task editor source directory was not found. Set TASK_EDITOR_REPO or pass --repo.\n")
            index = build_index(repo, args.output, args.releases)
        else:
            index = load_index(args.input)
    except SyntaxError as exc:
        if exc.filename and allowed_source(exc.filename):
            cli.exit(1, f"Diagnostic snapshot {args.command} failed: invalid Python syntax in "
                     f"{exc.filename}:{exc.lineno or 1}.\n")
        cli.exit(1, f"Diagnostic snapshot {args.command} failed (SyntaxError).\n")
    except (OSError, ValueError, RecursionError) as exc:
        cli.exit(1, f"Diagnostic snapshot {args.command} failed ({type(exc).__name__}).\n")
    print(f"Diagnostic snapshot {index.source_id[:12]}: {len(index.chunks)} chunks, "
          f"{len(index.calls)} calls, {len(index.releases)} releases.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
