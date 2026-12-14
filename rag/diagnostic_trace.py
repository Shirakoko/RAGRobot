"""Parse logs and validate screenshot-derived clues before they reach source lookup."""

from __future__ import annotations

from dataclasses import dataclass, replace
import re

from rag.diagnostic_index import redact_excerpt


TITLE = "任务工具链"
_LIMIT = 12
_SUFFIX = r"\.(?:py[iw]?|spec)"
_NAME = r"(?:[^\W\d]\w*)(?:\.[^\W\d]\w*)*"
_FRAME = re.compile(
    rf'''\bFile\s+(?:"(?P<double>[^"\r\n]{{1,400}})"|'(?P<single>[^'\r\n]{{1,400}})')'''
    rf''',\s*line\s+(?P<line>\d{{1,7}}),\s*in\s+(?P<function>{_NAME}|<module>)\b''', re.I,
)
_FILE_NAME = re.compile(rf"\w[\w .-]*{_SUFFIX}", re.I)
_ERROR_KIND = r"(?:[A-Za-z_]\w{0,55})?(?:Error|Exception)|error|fatal|错误|报错|异常"
_ERROR = rf"(?:[A-Za-z_]\w*\.)*(?P<kind>{_ERROR_KIND})[ \t]*:[ \t]*(?P<message>[^\r\n]{{0,320}})"
_EXCEPTION = re.compile(rf"(?m)^[ \t]*(?:(?:{TITLE}|任务编辑器诊断) · )?{_ERROR}")
_INLINE_EXCEPTION = re.compile(rf"[ \t,;|]+{_ERROR}")
_TRACEBACK = re.compile(rf"\bTraceback\s*\(\s*most\s+recent\s+call\s+last\s*\)\s*:|{TITLE} · ", re.I)


@dataclass(frozen=True)
class Frame:
    path: str
    line: int | None = None
    function: str = ""


@dataclass(frozen=True)
class Trace:
    frames: tuple[Frame, ...]
    errors: tuple[tuple[str, str], ...]
    text: str = ""
    start: int | None = None
    image: bool = False

    @property
    def heading(self) -> str:
        """Include only a redacted exception, not the raw path or line number."""
        if not self.errors:
            return TITLE
        kind, message = self.errors[0]
        return f"{TITLE} · {kind}: {redact_excerpt(message)}".rstrip()


def _path(value: str) -> str:
    if len(value) > 400 or any(ord(ch) < 32 for ch in value):
        return ""
    parts = [p for p in value.replace("\\", "/").strip().split("/") if p and p != "."]
    return "/".join(parts) if parts and ".." not in parts and _FILE_NAME.fullmatch(parts[-1]) else ""


def _function(value: str | None) -> str:
    if value == "<module>":
        return value
    if value and len(value) <= 160 and all(p.isidentifier() for p in value.split(".")):
        return value
    return ""


def _line(value: str | None) -> int | None:
    if value and re.fullmatch(r"[0-9]{1,7}", value):
        return int(value) or None
    return None


def _scan(text: str) -> tuple[list[tuple[int, int, Frame]], dict[int, tuple[str, str]], int | None]:
    frames = []
    errors = {}
    markers = [m.start() for m in _TRACEBACK.finditer(text)]
    matches = list(_EXCEPTION.finditer(text))
    for match in _FRAME.finditer(text):
        path = _path(match["double"] or match["single"])
        line = _line(match["line"])
        function = _function(match["function"])
        if not path or line is None or not function:
            continue
        markers.append(match.start())
        frames.append((match.start(), match.end(), Frame(path, line, function)))
        if inline := _INLINE_EXCEPTION.match(text, match.end()):
            matches.append(inline)
    for match in matches:
        markers.append(match.start())
        start, end = match.span("message")
        # A flattened log can put the next frame on the same line as this exception.
        end = min((offset for offset, _, _ in frames if start <= offset < end), default=end)
        errors[match.start("kind")] = (match["kind"], text[start:end].strip())
    return frames, errors, min(markers) if markers else None


def _trace(text: str, frames: list[tuple[int, int, Frame]], errors: dict[int, tuple[str, str]],
           start: int | None, *, image: bool = False) -> Trace:
    ordered_frames = (frame for _, _, frame in sorted(frames, key=lambda row: row[0], reverse=True))
    ordered_errors = (error for _, error in sorted(errors.items()))
    # Keep frame order (including repeated frames) so caller/callee corroboration uses actual neighbors.
    return Trace(tuple(ordered_frames)[:_LIMIT], tuple(dict.fromkeys(ordered_errors))[:_LIMIT], text, start, image)


def parse_trace(text: str) -> Trace:
    return _trace(text, *_scan(text))


def _clue_items(data: object, field: str):
    if isinstance(data, dict) and isinstance(items := data.get(field), list):
        yield from (item for item in items[:_LIMIT] if isinstance(item, dict))


def _ground(item: dict, normalized: str) -> tuple[int, int, str] | None:
    excerpt = item.get("excerpt")
    if not isinstance(excerpt, str) or not excerpt.strip() or len(excerpt) > 480:
        return None
    excerpt = excerpt.strip()
    if not normalized:
        return 0, len(excerpt), excerpt
    pattern = r"(?<![\w./\\-])" + r"\s+".join(re.escape(word) for word in excerpt.split()) + r"(?![\w./\\-])"
    if match := re.search(pattern, normalized):
        return match.start(), match.end(), match[0]
    return None


def _field(item: dict, name: str, limit: int) -> str:
    value = item.get(name)
    return value.strip() if isinstance(value, str) and len(value) <= limit else ""


def _in_excerpt(value: str, excerpt: str, *, path: bool = False) -> bool:
    # A basename or partial identifier inside a longer token is not independent support.
    prefix = r"/*" if path else ""
    return bool(value and re.search(rf"(?<![\w./-]){prefix}{re.escape(value)}(?![\w./-])", excerpt))


def read_image_trace(visible: str, data: object) -> Trace:
    """Merge grounded image clues with parsed text; inferred values cannot replace observed ones."""
    frames, errors, first = _scan(visible)
    proposals: dict[int, list[Frame]] = {}
    new_frames: list[tuple[int, int, Frame]] = []
    snippets: dict[str, int] = {}
    for item in _clue_items(data, "frames"):
        if not (grounded := _ground(item, visible)):
            continue
        start, end, excerpt = grounded
        path = _path(_field(item, "path", 400))
        function = _function(_field(item, "function", 160))
        if not _in_excerpt(path, excerpt.replace("\\", "/"), path=True):
            continue
        if not _in_excerpt(function, excerpt):
            function = ""
        parsed = parse_trace(excerpt)
        if len(parsed.frames) > 1 or (parsed.frames and parsed.frames[0].path != path):
            continue
        observed = parsed.frames[0] if parsed.frames else Frame(path)
        value = item.get("line")
        line = value if type(value) is int and value == observed.line else None
        if observed.function and function != observed.function:
            function = ""
        proposal = Frame(path, line, function)
        overlaps = [i for i, (a, b, _) in enumerate(frames) if visible and a < end and start < b]
        if len(overlaps) == 1:
            i = overlaps[0]
            if frames[i][2].path != path:
                continue
        elif not overlaps:
            previous = ([j for j, (a, b, _) in enumerate(new_frames) if a < end and start < b]
                        if visible else ([snippets[excerpt]] if excerpt in snippets else []))
            if len(previous) > 1 or (previous and new_frames[previous[0]][2].path != path):
                continue
            if previous:
                i = len(frames) + previous[0]
            else:
                i = len(frames) + len(new_frames)
                snippets[excerpt] = len(new_frames)
                new_frames.append((start if visible else i, end, Frame(path)))
        else:
            continue
        proposals.setdefault(i, []).append(proposal)
        start = visible.rfind("\n", 0, start) + 1
        first = start if first is None else min(first, start)
    frames.extend(new_frames)
    for i, candidates in proposals.items():
        start, end, frame = frames[i]
        functions = {f.function for f in candidates if f.function}
        lines = {f.line for f in candidates if f.line is not None}
        line = frame.line or (next(iter(lines)) if len(lines) == 1 else None)
        function = frame.function or (next(iter(functions)) if len(functions) == 1 else "")
        frames[i] = start, end, replace(frame, line=line, function=function)

    for item in _clue_items(data, "exceptions"):
        if not (grounded := _ground(item, visible)):
            continue
        start, _, excerpt = grounded
        kind, message = _field(item, "type", 80), _field(item, "message", 320)
        # Accept only the exception as written, never a model-generated paraphrase.
        if kind and (kind, message) in parse_trace(excerpt).errors:
            if not any(k == kind and m == message for k, m in errors.values()):
                errors[start if visible else len(errors)] = kind, message
            start = visible.rfind("\n", 0, start) + 1
            first = start if first is None else min(first, start)
    return _trace(visible, frames, errors, first, image=True)


def routing_text(text: str, trace: Trace | None = None, *, keep_prefix: bool = True) -> str:
    """Keep raw traceback bodies out of the general router and knowledge prompts."""
    trace = parse_trace(text) if trace is None else trace
    if trace.start is None:
        return text
    before = redact_excerpt(text[:trace.start], 600) if keep_prefix else ""
    kinds = "、".join(dict.fromkeys(name for name, _ in trace.errors[:4]))
    signature = f"调用栈，异常类型：{kinds}" if kinds else "调用栈或诊断记录"
    return "\n".join(part for part in (before, f"[任务工具链线索：{signature}；原文未发送]") if part)
