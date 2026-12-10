"""Shared command syntax and task-check alert model."""

from dataclasses import dataclass
import hashlib
import json
import re


ADD = "add"
REMOVE = "remove"
COMMANDS = {ADD: "帮我加白名单", REMOVE: "帮我去除白名单"}
_LEGACY_MARKER = "白名单凭据："  # Keep previously issued footers out of RAG quotes.
RULE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,95}")
OPEN_ID = re.compile(r"ou_[A-Za-z0-9_-]+")
CHAT_ID = re.compile(r"oc_[A-Za-z0-9_-]+")
MESSAGE_ID = re.compile(r"om_[A-Za-z0-9_-]+")
ALL_RULES = "IGNORE_ALL_RULES"


class Rejected(ValueError):
    """Safe, user-facing rejection with no external write attempted."""


@dataclass(frozen=True)
class Alert:
    chat_id: str
    task_type: int
    task_id: int
    owner_open_id: str
    rules: tuple[str, ...]

    @property
    def task(self) -> str:
        return f"{self.task_type}#{self.task_id}"


def is_command(text: str) -> bool:
    return command_action(text) is not None


def command_action(text: str) -> str | None:
    add, remove = "加" in text, "去" in text
    if "白名单" not in text or add == remove:
        return None
    return ADD if add else REMOVE


def without_credentials(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith(_LEGACY_MARKER))


def requested_rule(text: str) -> str:
    words = text.split()
    # A whitespace-separated ASCII suffix is reserved for a single rule code.
    end = len(words)
    while end and words[end - 1].isascii():
        end -= 1
    if command_action(text) is not None:
        if end == len(words):
            return ""
        if end == len(words) - 1 and RULE.fullmatch(words[-1]):
            return words[-1]
    raise Rejected("请直接回复原告警，使用白名单指令并可在后面指定一个规则代号。")


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()
