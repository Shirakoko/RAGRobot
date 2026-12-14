"""Feishu JSON 2.0 rule selection card and its callback response."""

from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

from .protocol import COMMANDS, REMOVE


CHOICE_CALLBACK = "check_whitelist.choose_rule"
RULE_FIELD = "rule_code"
CONFIRM = "confirm_whitelist_rule"
CHOICE_TTL_SECONDS = 15 * 60


def _plain(text):
    return {"tag": "plain_text", "content": text}


def _card(title, elements):
    return {"schema": "2.0", "config": {"update_multi": True},
            "header": {"title": _plain(title)}, "body": {"elements": elements}}


def choice_card(command_id, action, task, rules):
    verb = "去除" if action == REMOVE else "加入"
    return _card(f"{verb}任务白名单", [
        {"tag": "markdown", "content": f"任务：`{task}`。请核对规则后确认；卡片只能提交一次。"},
        {"tag": "form", "name": "check_whitelist_rule", "elements": [
            {"tag": "multi_select_static", "type": "default", "width": "fill", "name": RULE_FIELD, "required": True,
             "placeholder": _plain("选择规则（可多选）"), "behaviors": [{"type": "callback", "value": {"field": RULE_FIELD}}],
             "options": [{"text": _plain(rule), "value": rule} for rule in rules]},
            {"tag": "button", "type": "primary", "text": _plain(f"确认{verb}"),
             "name": CONFIRM, "form_action_type": "submit", "behaviors": [
                {"type": "callback", "value": {"operation": CHOICE_CALLBACK, "command_id": command_id}}
             ]},
        ]},
        {"tag": "markdown", "content": f"卡片 15 分钟内有效。也可回复原告警：`{COMMANDS[action]} 规则代号`。"},
    ])


def submitted_card(action, task, rules):
    verb = "去除" if action == REMOVE else "加入"
    choices = "、".join(f"`{rule}`" for rule in rules)
    return _card(f"已提交{verb}白名单请求", [
        {"tag": "markdown", "content": f"任务：`{task}`\n规则（{len(rules)} 条）：{choices}\n处理结果将回复到原告警。"},
    ])


def toast(text, kind="info", card=None):
    payload = {"toast": {"type": kind, "content": text}}
    if card is not None:
        payload["card"] = {"type": "raw", "data": card}
    return P2CardActionTriggerResponse(payload)


def dispatch(callback, workflow):
    if workflow is None:
        return toast("白名单功能当前未启用。", "warning")
    return workflow.choose_rule(callback)
