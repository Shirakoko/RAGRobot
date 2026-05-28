"""
多轮对话历史管理（内存，进程内）。
对应原 index.js 的 conversationHistories Map。
"""
from __future__ import annotations

import time

import config

# {key: {"messages": [...], "last_activity": float}}
_store: dict[str, dict] = {}


def _key(chat_id: str, sender_id: str) -> str:
    return f"{chat_id}:{sender_id}"


def get_history(chat_id: str, sender_id: str) -> list[dict]:
    k = _key(chat_id, sender_id)
    entry = _store.get(k)
    if not entry:
        return []
    ttl = config.HISTORY_TTL_MINUTES * 60
    if time.time() - entry["last_activity"] > ttl:
        del _store[k]
        return []
    return entry["messages"]


def append_history(
    chat_id: str, sender_id: str, user_message: str, assistant_reply: str
) -> None:
    k = _key(chat_id, sender_id)
    entry = _store.setdefault(k, {"messages": [], "last_activity": 0.0})
    entry["messages"].append({"role": "user", "content": user_message})
    entry["messages"].append({"role": "assistant", "content": assistant_reply})
    max_msgs = config.MAX_HISTORY_TURNS * 2
    if len(entry["messages"]) > max_msgs:
        entry["messages"] = entry["messages"][-max_msgs:]
    entry["last_activity"] = time.time()


def clear_history(chat_id: str, sender_id: str) -> None:
    _store.pop(_key(chat_id, sender_id), None)
