"""Identify whitelist commands before the generic RAG mention cleanup."""

import re

from .protocol import MESSAGE_ID, is_command
from .workflow import FeishuMessages


_MENTION = re.compile(r"@_user_[0-9]+")


def _leading_mentions(text):
    text = text.lstrip()
    keys = []
    while match := _MENTION.match(text):
        keys.append(match.group())
        text = text[match.end():].lstrip()
    return keys, text.strip()


def _only_mentions_this_bot(keys, message, app_id, bot_open_id):
    trusted_ids = {value for value in (app_id, bot_open_id) if value}
    matching_keys = set()
    for mention in (getattr(message, "mentions", None) or []):
        identity = getattr(mention, "id", None)
        identifiers = (getattr(identity, field, None) for field in ("open_id", "user_id"))
        if any(isinstance(value, str) and value in trusted_ids for value in identifiers):
            matching_keys.add(getattr(mention, "key", None))
    return all(key in matching_keys for key in keys)


def route_message(message, sender, text, *, workflow, client, app_id, bot_open_id=None):
    """Return True for command-shaped messages, even when no write is allowed."""
    if not isinstance(text, str):
        return False
    keys, command = _leading_mentions(text)
    if not is_command(command):
        return False

    message_id = getattr(message, "message_id", None)
    if (getattr(sender, "sender_type", None) != "user" or not isinstance(message_id, str)
            or not MESSAGE_ID.fullmatch(message_id)):
        return True

    if workflow is None:
        notice = "Bot 未配置可用的任务检查白名单表，请联系维护者检查配置并重启 Bot。"
    elif message.chat_type != "group" or message.chat_id not in workflow.settings.chats:
        notice = "当前群未启用任务检查白名单。请在已配置的群中直接回复原告警。"
    elif _MENTION.search(command) or not _only_mentions_this_bot(keys, message, app_id, bot_open_id):
        notice = "请直接回复原告警并发送白名单指令；如需 @，请只 @ 本机器人，并放在指令开头。"
    else:
        workflow.enqueue(message, sender, command)
        return True

    FeishuMessages(client, app_id).reply(message_id, message_id, notice)
    return True
