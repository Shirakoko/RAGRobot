"""Application boundary for the check-whitelist document action."""

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import lark_oapi as lark
from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody
from lark_oapi.core.enum import HttpMethod
from requests.exceptions import RequestException

from . import cards
from .journal import Journal
from .protocol import CHAT_ID, COMMANDS, MESSAGE_ID, OPEN_ID, REMOVE, RULE, Rejected, command_action, requested_rule
from .sheet import FeishuCallError, FeishuSheet, GlobalWhitelistOnly, plan_remove, plan_write, raw_request
from .tasktool import DEFAULT_SCRIPT_DIR, TaskToolPolicy, parse_alert


LOG = logging.getLogger("lark_oapi")
_PAUSED = "白名单自动写入已暂停。请联系维护者检查上一笔写入和表格合并范围。"
_ERROR = "未能完成白名单操作，请稍后重试或联系维护者。"


@dataclass(frozen=True)
class Settings:
    chats: frozenset[str]
    maintainers: frozenset[str]
    wiki_token: str
    sheet_id: str
    database: Path
    tasktool_script_dir: Path = DEFAULT_SCRIPT_DIR

    @classmethod
    def from_env(cls, base_dir, allowed_chats):
        configured_url = os.getenv("CHECK_WHITELIST_WIKI_URL", "").strip()
        sheet_id = os.getenv("CHECK_WHITELIST_SHEET_ID", "").strip()
        if not configured_url and not sheet_id:
            return None
        chats = frozenset(allowed_chats)
        maintainers = _tokens("CHECK_WHITELIST_MAINTAINER_OPEN_IDS")
        url = urlsplit(configured_url)
        wiki = re.fullmatch(r"/wiki/([A-Za-z0-9_-]+)/?", url.path)
        if not chats or any(not CHAT_ID.fullmatch(id) for id in chats):
            raise ValueError("请配置有效的 ALLOWED_CHAT_IDS 飞书群 ID。")
        if any(not OPEN_ID.fullmatch(id) for id in maintainers):
            raise ValueError("CHECK_WHITELIST_MAINTAINER_OPEN_IDS 只接受本应用的 open_id。")
        host = url.hostname or ""
        if (url.scheme != "https" or not (host == "feishu.cn" or host.endswith(".feishu.cn"))
                or url.username or url.password or not wiki or not re.fullmatch(r"[A-Za-z0-9_-]+", sheet_id)):
            raise ValueError("请配置固定的飞书白名单 Wiki 链接与工作表 ID。")
        script_dir = os.getenv("CHECK_WHITELIST_TASKTOOL_SCRIPT_DIR", "").strip()
        return cls(chats, maintainers, wiki[1], sheet_id, database_path(base_dir),
                   Path(script_dir) if script_dir else DEFAULT_SCRIPT_DIR)


def _tokens(env):
    return frozenset(value.strip() for value in os.getenv(env, "").split(",") if value.strip())


def database_path(base_dir):
    return Path(base_dir) / (os.getenv("CHECK_WHITELIST_DB", "").strip() or "local_state/check_whitelist.sqlite3")


class FeishuMessages:
    def __init__(self, client, app_id, tasktool_script_dir=DEFAULT_SCRIPT_DIR):
        self.client = client
        self.app_id = app_id
        self.tasktool_script_dir = tasktool_script_dir

    def bot_open_id(self):
        bot = raw_request(self.client, HttpMethod.GET, "/open-apis/bot/v3/info", {}, response_key="bot")
        open_id = (bot or {}).get("open_id")
        if not isinstance(open_id, str) or not OPEN_ID.fullmatch(open_id):
            raise FeishuCallError("飞书没有返回本机器人的 open_id。")
        return open_id

    def alert(self, message_id, chat):
        data = raw_request(self.client, HttpMethod.GET, "/open-apis/im/v1/messages/:id", {"id": message_id},
                           queries=(("user_id_type", "open_id"), ("card_msg_content_type", "user_card_content")))
        items = (data or {}).get("items") or []
        if len(items) != 1:
            raise Rejected("读不到直接回复的原告警，请直接回复任务检查告警卡片。")
        message = items[0]
        sender = message.get("sender") or {}
        msg_type = message.get("msg_type")
        if (message.get("message_id") != message_id or message.get("chat_id") != chat or message.get("deleted")
                or msg_type != "interactive" or sender.get("sender_type") != "app"
                or sender.get("id_type") != "app_id" or sender.get("id") != self.app_id):
            raise Rejected("只能对本应用在本群发送的原任务检查告警卡片操作。")
        content = (message.get("body") or {}).get("content")
        return parse_alert(content, chat, message.get("mentions") or (), TaskToolPolicy.read(self.tasktool_script_dir))

    def reply(self, job_id, message_id, text):
        self._reply(job_id, message_id, "text", {"text": text})

    def choice_card(self, job_id, message_id, card):
        data = self._reply(job_id, message_id, "interactive", card)
        card_id = getattr(data, "message_id", None)
        if not isinstance(card_id, str) or not MESSAGE_ID.fullmatch(card_id):
            raise FeishuCallError("发送规则选择卡片后未获得消息 ID。")
        return card_id

    def _reply(self, job_id, message_id, msg_type, content):
        interaction = "/card" if msg_type == "interactive" else ""
        req = ReplyMessageRequest.builder().message_id(message_id).request_body(
            ReplyMessageRequestBody.builder().msg_type(msg_type).content(json.dumps(content, ensure_ascii=False))
            .uuid(str(uuid5(NAMESPACE_URL, f"check-whitelist/{job_id}{interaction}"))).build()).build()
        response = self.client.im.v1.message.reply(req)
        if not response.success():
            raise FeishuCallError(f"发送白名单回执失败 (Feishu {response.code})")
        return response.data


class Workflow:
    def __init__(self, settings, messages, sheet, journal, *, sleep=time.sleep):
        self.settings = settings
        self.messages = messages
        self.sheet = sheet
        self.journal = journal
        self.sleep = sleep
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="check-whitelist", daemon=True)

    @classmethod
    def connect(cls, settings, app_id, app_secret):
        client = lark.Client.builder().app_id(app_id).app_secret(app_secret).timeout(8).build()
        return cls(settings, FeishuMessages(client, app_id, settings.tasktool_script_dir),
                   FeishuSheet(client, settings.wiki_token, settings.sheet_id),
                   Journal(settings.database))

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=10)

    def enqueue(self, message, sender, text):
        if message.chat_id not in self.settings.chats or not MESSAGE_ID.fullmatch(message.message_id or ""):
            return
        if getattr(sender, "sender_type", None) != "user":
            return
        actor = getattr(getattr(sender, "sender_id", None), "open_id", None)
        parent = getattr(message, "parent_id", None)
        action = command_action(text)
        if action is None:
            return
        try:
            rule = requested_rule(text)
        except Rejected:
            rule = None  # Keep malformed commands out of the RAG path, without storing their text.
        self.journal.enqueue(message.message_id, message.chat_id, parent, actor, rule, action)
        self._wake.set()

    def choose_rule(self, callback):
        event = getattr(callback, "event", None)
        action = getattr(event, "action", None)
        value = getattr(action, "value", None)
        if (not isinstance(value, dict) or value.get("operation") != cards.CHOICE_CALLBACK
                or getattr(action, "tag", None) != "button" or getattr(action, "name", None) != cards.CONFIRM):
            return cards.toast("无法识别此白名单卡片操作。", "warning")
        command_id = value.get("command_id")
        context = getattr(event, "context", None)
        card_id = getattr(context, "open_message_id", None)
        chat = getattr(context, "open_chat_id", None)
        actor = getattr(getattr(event, "operator", None), "open_id", None)
        if (not isinstance(command_id, str) or not MESSAGE_ID.fullmatch(command_id)
                or not isinstance(card_id, str) or not MESSAGE_ID.fullmatch(card_id)
                or not isinstance(chat, str) or chat not in self.settings.chats
                or not isinstance(actor, str) or not OPEN_ID.fullmatch(actor)):
            return cards.toast("无法确认此卡片或操作者身份。", "warning")
        form = getattr(action, "form_value", None)
        selection = form.get(cards.RULE_FIELD) if isinstance(form, dict) else None
        if isinstance(selection, str):  # Single-choice cards sent before the upgrade.
            selection = [selection]
        if (not isinstance(selection, list) or not selection
                or any(not isinstance(rule, str) or not RULE.fullmatch(rule) for rule in selection)):
            return cards.toast("请先选择要处理的规则。", "warning")
        rules = tuple(dict.fromkeys(selection))
        try:
            result, original = self.journal.claim_rules(command_id, card_id, chat, actor, rules)
        except Exception as exc:
            LOG.warning("白名单规则选择暂不可用 (%s)", type(exc).__name__)
            return cards.toast("暂时无法提交，请重试。", "error")
        if result == "queued":
            self._wake.set()
            return cards.toast("已提交，处理结果将回复到原告警。", "success",
                               cards.submitted_card(original["action"], original["task"], rules))
        if result == "duplicate":
            return cards.toast("这张卡片已提交，请查看原告警下的结果。")
        return cards.toast({
            "invalid": "卡片无效或尚未就绪，请从原告警重新发起。",
            "actor": "只有发起这次操作的人可以确认。",
            "expired": "卡片已过期，请回复原告警重新发起。",
            "rule": "所选规则不在这张卡片的范围内。",
        }[result], "warning")

    def _run(self):
        try:
            with self.journal.exclusive_writer():
                for job in self.journal.pending_replies():
                    self._send_reply(job)
                while not self._stop.is_set():
                    self._wake.clear()
                    while not self._stop.is_set() and self.run_one():
                        pass
                    self._wake.wait(5)
        except Exception as exc:
            LOG.error("白名单工作线程已停止 (%s)", type(exc).__name__)

    def run_one(self):
        job = self.journal.next()
        if job is None:
            return False
        id = job["id"]
        action = job["action"]
        selected = json.loads(job["selected_rules"]) if job["selected_rules"] else None
        results = json.loads(job["rule_results"])
        reply_to = job["parent"] if selected else id
        rule = job["target_rule"] if job["plan"] else None
        try:
            alert, rules = self._authorize(job, selected)
            reply_to = job["parent"]
            if self.journal.held():
                reply = self._batch_reply(action, alert.task, selected, results, problem=_PAUSED) if selected else _PAUSED
                self.journal.finish(id, "paused", reply_to, reply)
            elif rules is None:
                if job["plan"]:
                    raise Rejected("恢复中的白名单操作缺少已确认的规则。")
                self.journal.offer_rules(id, reply_to, alert.task, alert.owner_open_id, alert.rules,
                                         self._rule_prompt(action, alert.rules))
            else:
                for current in rules[len(results):]:
                    if selected and self._stop.is_set():
                        return True  # Resume the remaining rules after restart.
                    rule = current
                    outcome, reply = self._run_rule(job, alert, rule)
                    if selected:
                        next_results = [*results, outcome]
                        self.journal.advance_batch(id, next_results)
                        results = next_results
                        rule = None
                        job = self.journal.get(id)
                    else:
                        self.journal.finish(id, outcome, reply_to, reply)
                if selected:
                    if action == REMOVE:
                        outcome = "removed" if {"removed", "removed_global"}.intersection(results) else "absent"
                    else:
                        outcome = "written" if "written" in results else "already"
                    self.journal.finish(id, outcome, reply_to, self._batch_reply(action, alert.task, selected, results))
        except Exception as exc:
            # No secrets, message content, or raw Feishu bodies go into audit errors or logs.
            detail = str(exc) if isinstance(exc, (Rejected, FeishuCallError)) else type(exc).__name__
            if self.journal.get(id)["plan"]:
                LOG.error("白名单操作需核对 id=%s detail=%s", id, detail)
                outcome, reply = "blocked", _PAUSED
            elif isinstance(exc, Rejected):
                outcome, reply, detail = "rejected", detail, None
            else:
                LOG.warning("白名单操作未写入 id=%s detail=%s", id, detail)
                outcome, reply = "failed", _ERROR
            if selected:
                reply = self._batch_reply(action, job["task"], selected, results, problem=reply, current=rule,
                                          uncertain=outcome == "blocked")
            self.journal.finish(id, outcome, reply_to, reply, detail)
        self._send_reply(self.journal.get(id))
        return True

    def _run_rule(self, job, alert, rule):
        id, action = job["id"], job["action"]
        task, owner = alert.task, alert.owner_open_id
        self.journal.remember_target(id, rule, task, owner)
        if job["plan"]:
            plan = self.journal.read_plan(job)
            if (plan.action, plan.rule, plan.task, plan.owner) != (action, rule, task, owner):
                raise Rejected("恢复中的白名单操作与原告警不一致。")
        else:
            planner = plan_remove if action == REMOVE else plan_write
            try:
                plan = planner(self.sheet.snapshot(), rule, task, owner)
            except GlobalWhitelistOnly:
                if not job["selected_rules"]:
                    raise
                return "absent_global", None
            if plan is not None:
                self.journal.remember_plan(id, plan)
        if plan is None:
            if action == REMOVE:
                return "absent", f"{task} 不在 {rule} 的白名单内，未改动表格。"
            return "already", f"{task} 已在 {rule} 的适用白名单内，未改动原记录。"
        self._apply(job, plan)
        if action == REMOVE:
            scope = ("该任务仍在全规则白名单内，仍会跳过检查。" if plan.still_ignored else
                     "下次检查准备阶段成功同步后，该规则会恢复检查此任务。")
            outcome = "removed_global" if plan.still_ignored and job["selected_rules"] else "removed"
            return outcome, f"已将 {task} 从 {rule} 的白名单中去除。{scope}"
        return "written", f"已将 {task} 加入 {rule} 白名单；下次检查准备阶段成功同步后生效。"

    @staticmethod
    def _batch_reply(action, task, selected, results, *, problem=None, current=None, uncertain=False):
        remove = action == REMOVE
        lines = [f"任务 {task} 的批量{'去除白名单' if remove else '加白'}结果："]
        labels = (("removed", "已去除"), ("removed_global", "已去除单独记录（仍在全规则白名单）"),
                  ("absent", "不在白名单（未改动）"), ("absent_global", "没有单独记录（仍在全规则白名单）")) if remove else (
                  ("written", "已加入"), ("already", "已在白名单（未重复添加）"))
        for status, label in labels:
            matched = [rule for rule, result in zip(selected, results) if result == status]
            if matched:
                lines.append(f"{label}：{'、'.join(matched)}")
        remaining = selected[len(results):]
        if current in remaining:
            label = "写入结果待核对" if uncertain else "未去除" if remove else "未加入"
            lines.append(f"{label}：{current}")
            remaining = [rule for rule in remaining if rule != current]
        if remaining:
            lines.append(f"未处理：{'、'.join(remaining)}")
        if "written" in results:
            lines.append("已加入的规则在下次检查准备阶段成功同步后生效。")
        if "removed" in results:
            lines.append("下次检查准备阶段成功同步后，已去除的规则会恢复检查此任务。")
        if problem:
            lines.append(problem)
        return "\n".join(lines)

    def _authorize(self, job, selected):
        command = COMMANDS.get(job["action"])
        if command is None:
            raise Rejected("无法识别白名单操作。")
        if job["chat"] not in self.settings.chats or not OPEN_ID.fullmatch(job["actor"] or ""):
            raise Rejected("无法确认操作者身份，未改动白名单。")
        if not MESSAGE_ID.fullmatch(job["parent"] or ""):
            raise Rejected(f"请直接回复任务检查原告警「{command}」。")
        try:
            alert = self.messages.alert(job["parent"], job["chat"])
        except FeishuCallError as exc:
            LOG.warning("白名单原告警读取失败: %s", exc)
            raise Rejected("飞书未能读取原告警；请确认是直接回复原卡片，并让维护者检查机器人的消息读取权限。") from None
        if job["task"] is not None and (job["task"], job["owner"]) != (alert.task, alert.owner_open_id):
            raise Rejected("原告警的任务或负责人已变化，请重新发起白名单操作。")
        if job["actor"] != alert.owner_open_id and job["actor"] not in self.settings.maintainers:
            raise Rejected("只有原告警 @ 的负责人或指定维护者可以改动白名单。")
        if selected:
            if any(rule not in alert.rules for rule in selected):
                raise Rejected("所选规则已不全在原告警中，请重新发起操作。")
            return alert, selected
        rule = job["requested_rule"]
        if rule is None or (rule and rule not in alert.rules):
            raise Rejected(self._rule_prompt(job["action"], alert.rules))
        if not rule and len(alert.rules) > 1:
            return alert, None
        return alert, (rule or alert.rules[0],)

    @staticmethod
    def _rule_prompt(action, rules):
        choices = "、".join(rules)
        return f"请重新直接回复原告警「{COMMANDS[action]} 规则代号」。可选：{choices}"

    def _apply(self, job, plan):
        first_stage = job["stage"]
        if not 0 <= first_stage <= len(plan.steps):
            raise Rejected("白名单恢复阶段无效。")
        # A crash can happen after journaling the last completed stage and before
        # persisting the success reply. Recheck the final state in that case.
        if first_stage == len(plan.steps):
            self._verify(plan, plan.steps[-1])
            return
        for index in range(first_stage, len(plan.steps)):
            step = plan.steps[index]
            if index == first_stage and job["attempted"]:
                self._verify(plan, step)  # Never replay an operation that might have reached Feishu.
            else:
                if self.sheet.snapshot().digest() != step.before:
                    raise Rejected(f"第 {index + 1} 阶段前表格发生变化，未继续写入。")
                self.journal.stage(job["id"], index, True)
                try:
                    self.sheet.execute(step, plan)
                except Exception as exc:
                    detail = str(exc) if isinstance(exc, FeishuCallError) else type(exc).__name__
                    LOG.warning("白名单操作响应未确认 id=%s stage=%s detail=%s", job["id"], step.kind, detail)
                self._verify(plan, step)
            self.journal.stage(job["id"], index + 1, False)

    def _verify(self, plan, step):
        # The person reference in Sheets resolves asynchronously; allow time for
        # it to appear. Check the entire planned layout, not just the target row.
        for wait in (0, 0.5, 1, 2, 4) if step.kind == "write" else (0, 0.5, 1):
            if wait:
                self.sleep(wait)
            try:
                if plan.step_matches(self.sheet.snapshot(), step):
                    return
            except (FeishuCallError, RequestException):
                continue
        raise Rejected(f"无法确认 {step.kind} 阶段结果，目标行 {step.row}；不会自动再执行该阶段。")

    def _send_reply(self, job):
        if job["chat"] not in self.settings.chats:
            return
        try:
            if job["outcome"] == "choose":
                rules = self.journal.rules_to_offer(job["id"])
                if rules:
                    try:
                        card = cards.choice_card(job["id"], job["action"], job["task"], rules)
                        card_id = self.messages.choice_card(job["id"], job["reply_to"], card)
                    except Exception as exc:
                        LOG.warning("白名单规则选择卡片发送失败，改用文本 id=%s (%s)", job["id"], type(exc).__name__)
                    else:
                        self.journal.mark_choice_sent(job["id"], card_id)
                        return
            self.messages.reply(job["id"], job["reply_to"], job["reply_text"])
        except Exception as exc:
            # Retry on the next startup using the same Feishu idempotency UUID.
            LOG.warning("白名单回执未确认 id=%s (%s)", job["id"], type(exc).__name__)
        else:
            self.journal.mark_replied(job["id"])
