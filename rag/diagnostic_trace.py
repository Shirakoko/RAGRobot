"""Parse logs and validate screenshot-derived clues before they reach source lookup."""

from __future__ import annotations

from dataclasses import dataclass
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
           start: int | None) -> Trace:
    ordered_frames = (frame for _, _, frame in sorted(frames, key=lambda row: row[0], reverse=True))
    ordered_errors = (error for _, error in sorted(errors.items()))
    # Innermost frame first, so lookup starts at the raising function.
    return Trace(tuple(ordered_frames)[:_LIMIT], tuple(dict.fromkeys(ordered_errors))[:_LIMIT], text, start)


def parse_trace(text: str) -> Trace:
    return _trace(text, *_scan(text))


def routing_text(text: str, trace: Trace | None = None, *, keep_prefix: bool = True) -> str:
    """Keep raw traceback bodies out of the general router and knowledge prompts."""
    trace = parse_trace(text) if trace is None else trace
    if trace.start is None:
        return text
    before = redact_excerpt(text[:trace.start], 600) if keep_prefix else ""
    kinds = "、".join(dict.fromkeys(name for name, _ in trace.errors[:4]))
    signature = f"调用栈，异常类型：{kinds}" if kinds else "调用栈或诊断记录"
    return "\n".join(part for part in (before, f"[任务工具链线索：{signature}；原文未发送]") if part)
