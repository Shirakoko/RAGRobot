from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import lark_oapi as lark
from lark_oapi.core.enum import HttpMethod

from document_actions.check_whitelist import cards, handle_card_action
from document_actions.check_whitelist.journal import Journal
from document_actions.check_whitelist.protocol import ADD, REMOVE, Alert, Rejected, command_action, requested_rule
from document_actions.check_whitelist.sheet import (
    HEADERS, Merge, REASON, FeishuSheet, Snapshot, Step, WritePlan, plan_remove, plan_write,
)
from document_actions.check_whitelist.tasktool import TaskToolPolicy, parse_alert
from document_actions.check_whitelist.workflow import FeishuMessages, Settings, Workflow


CHAT = 'oc_test'
OWNER = 'ou_owner'
RULE = 'NoSavepointStepInterval'
OTHER = 'OpenLevelInvalid'
THIRD = 'AnotherRule'
JOB = 'om_reply'
PARENT = 'om_alert'
CARD_ID = 'om_choice_card'
ACTOR = 'ou_maintainer'
REMOVE_COMMAND = '帮我去除白名单'
EMPTY = (None,) * 4


POLICY = TaskToolPolicy(frozenset({RULE, OTHER}), {'Tester': OWNER})


def alert_card(*, title='任务检查告警 [QuestMain 11631] 示例', tag_owner=None, rules=(RULE,), extra=''):
    if tag_owner is None:
        tag_owner = f'Tester <at id={OWNER}></at>'
    failures = [f'**{index}. 【建议配置】** [{rule}](https://example.feishu.cn/wiki/Test#rule) **P3 问题**'
                for index, rule in enumerate(rules, 1)]
    content = '\n'.join([
        '- **CL号**：1489075', f'- **负责人**：{tag_owner}', f'- **问题数**：{len(failures)}  P3={len(failures)}',
        '- **配置类型**：错误配置=0', '- **备注**：示例', '', *failures, extra,
    ])
    return json.dumps({'header': {'title': {'tag': 'plain_text', 'content': title}},
                       'elements': [{'tag': 'markdown', 'content': content}]}, ensure_ascii=False)


def alert_response(**overrides):
    message = dict(message_id=PARENT, chat_id=CHAT, sender={'sender_type': 'app', 'id_type': 'app_id', 'id': 'cli_test'},
                   body={'content': alert_card()}, msg_type='interactive', mentions=[])
    message.update(overrides)
    return {'items': [message]}


class ProtocolTests(unittest.TestCase):
    def test_whitelist_commands_match_keywords_in_either_order(self):
        for text, expected in (
            ('帮我加白名单', ADD), ('帮我去除白名单', REMOVE),
            ('麻烦加一下白名单，谢谢！', ADD), ('白名单 麻烦加一下', ADD),
            ('去掉这条规则的白名单', REMOVE), ('把任务从白名单里去掉', REMOVE),
            ('白名单是什么', None), ('加一下', None), ('去掉这条', None),
            ('白名单是加还是去？', None),
        ):
            with self.subTest(text=text):
                self.assertEqual(command_action(text), expected)
                if expected is not None:
                    self.assertEqual(requested_rule(text), '')
                    self.assertEqual(requested_rule(f'{text} {RULE}'), RULE)
        with self.assertRaises(Rejected):
            requested_rule(f'白名单加一下 {RULE} {OTHER}')

    def test_original_card_without_signature_accepts_old_at_new_at_and_resolved_placeholder(self):
        api = FeishuMessages(Mock(), 'cli_test')
        for tag_owner, mentions in [(f'Tester <at id={OWNER}></at>', []), (f'Tester <at id="{OWNER}"></at>', []),
                                     ('Tester @_user_1', [{'key': '@_user_1', 'id': OWNER, 'id_type': 'open_id'}])]:
            response = alert_response(body={'content': alert_card(tag_owner=tag_owner)}, mentions=mentions)
            with patch('document_actions.check_whitelist.workflow.raw_request', return_value=response) as req, \
                    patch.object(TaskToolPolicy, 'read', return_value=POLICY):
                self.assertEqual(api.alert(PARENT, CHAT), Alert(CHAT, 1, 11631, OWNER, (RULE,)))
                self.assertIn(('card_msg_content_type', 'user_card_content'), req.call_args.kwargs['queries'])

    def test_rejects_bad_source_no_actual_at_and_recalled(self):
        api = FeishuMessages(Mock(), 'cli_test')
        attempts = [alert_response(msg_type='text'), alert_response(deleted=True),
                    alert_response(chat_id='oc_another'), alert_response(message_id='om_forward'),
                    alert_response(sender={'sender_type': 'user', 'id_type': 'open_id', 'id': OWNER}),
                    alert_response(sender={'sender_type': 'app', 'id_type': 'app_id', 'id': 'cli_other'}),
                    alert_response(msg_type='merge_forward')]
        for result in attempts:
            with self.subTest(result=result['items'][0]['msg_type']), \
                    patch('document_actions.check_whitelist.workflow.raw_request', return_value=result):
                with self.assertRaises(Rejected):
                    api.alert(PARENT, CHAT)

    def test_card_ignores_non_whitelist_rules_and_rejects_wrong_shape_or_wrong_owner(self):
        alert = parse_alert(alert_card(rules=(RULE, 'RepeatAreaInstance', OTHER, RULE)), CHAT, (), POLICY)
        self.assertEqual(alert.rules, (RULE, OTHER))
        for card in (alert_card(rules=('IGNORE_ALL_RULES',)), alert_card(title='总分表比对告警 [QuestMain 11631]'),
                     alert_card(tag_owner='Tester <at id=ou_fallback></at>'), alert_card(tag_owner='Tester'),
                     alert_card(tag_owner=f'Tester <at id={OWNER}></at> <at id=ou_fallback></at>'),
                     alert_card(extra='**1. 【建议配置】** OpenLevelInvalid **P3 随备注注入**')):
            with self.assertRaises(Rejected):
                parse_alert(card, CHAT, (), POLICY)

    def test_tasktool_policy_reads_only_registered_classes_and_actual_existing_owner_map(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'check_rule_list.py').write_text(
                f'Code = "{RULE}"\nRuleDict = {{Code: {{"class_path": "Example"}}, '
                '"Standalone": {"execution_mode": "standalone"}}\nraise Exception("do not import")', encoding='utf-8')
            (root / 'config.yaml').write_text(
                'feishu:\n  notify:\n    owner_user_map:\n      Tester: ou_owner\n', encoding='utf-8')
            self.assertEqual(TaskToolPolicy.read(root), TaskToolPolicy(frozenset({RULE}), {'Tester': OWNER}))

    def test_choice_card_is_interactive_reply_with_separate_text_fallback_id(self):
        client = Mock()
        client.im.v1.message.reply.return_value = NS(success=lambda: True, data=NS(message_id=CARD_ID))
        messages = FeishuMessages(client, 'cli_test')
        card = cards.choice_card(JOB, 'add', '1#11631', (RULE, OTHER))
        self.assertEqual(messages.choice_card(JOB, PARENT, card), CARD_ID)
        messages.reply(JOB, PARENT, 'text fallback')
        card_req, text_req = [c.args[0] for c in client.im.v1.message.reply.call_args_list]
        self.assertEqual(card_req.message_id, PARENT)
        self.assertEqual(card_req.request_body.msg_type, 'interactive')
        self.assertEqual(json.loads(card_req.request_body.content), card)
        self.assertNotEqual(card_req.request_body.uuid, text_req.request_body.uuid)


def sample_sheet():
    return Snapshot('mock:tab', (HEADERS,
        (RULE, '1#111', 'first', None),
        (None, '2#11631', 'other task type', None),
        (OTHER, '1#11631', 'other rule', None),
        ('IGNORE_ALL_RULES', '1#112', 'all', None), EMPTY, EMPTY), (Merge(2, 3),))


class MemorySheet:
    def __init__(self, state=None):
        self.state = state or sample_sheet()
        self.calls = []
        self.fail_before = None
        self.fail_after = None
        self.defer_owner = False
        self._resolve = None

    def snapshot(self):
        current = self.state
        if self._resolve:
            self.state, self._resolve = self._resolve, None
        return current

    def execute(self, step, plan):
        self.calls.append(step.kind)
        if step.kind == self.fail_before:
            raise TimeoutError
        rows = list(self.state.rows)
        merges = list(self.state.merges)
        if step.kind == 'unmerge':
            merges.remove(Merge(step.row, step.end))
        elif step.kind == 'insert':
            rows.insert(step.row - 1, EMPTY)
            merges = [m.shifted() if m.first >= step.row else m for m in merges]
        elif step.kind == 'delete':
            if any(m.first <= step.row <= m.last for m in merges):
                raise AssertionError('delete crosses a merge')
            rows.pop(step.row - 1)
            merges = [m.shifted(-1) if m.first > step.row else m for m in merges]
        elif step.kind == 'merge':
            merges.append(Merge(step.row, step.end))
        elif step.kind == 'clear_anchor':
            rows[step.row - 1] = EMPTY
        elif step.kind == 'clear_entry':
            rows[step.row - 1] = (rows[step.row - 1][0], None, None, None)
        elif step.kind == 'anchor':
            rows[step.row - 1] = (plan.rule,) + rows[step.row - 1][1:]
        elif step.kind == 'write':
            row = (plan.rule if plan.new_group else None, plan.task, REASON)
            rows[step.row - 1] = row + ({'type': 'mention', 'mentionType': 0, 'token': '1234567890'},)
            if self.defer_owner:
                self._resolve = replace(self.state, rows=tuple(rows), merges=tuple(sorted(merges)))
                rows[step.row - 1] = row + (None,)
        else:
            raise AssertionError(step.kind)
        self.state = replace(self.state, rows=tuple(rows), merges=tuple(sorted(merges)))
        if step.kind == self.fail_after:
            raise TimeoutError


class SheetTests(unittest.TestCase):
    def test_remove_moves_first_anchor_and_preserves_other_tasks_and_merges(self):
        person = {'type': 'mention', 'mentionType': 0, 'token': '1234'}
        initial = Snapshot('mock:tab', (HEADERS, (OTHER, '1#11631', 'same task different rule', None),
            (RULE, '1#11631', 'remove', person), EMPTY, (None, '2#11631', 'same id another type', person),
            (None, '1#333', 'keep', None), ('AnotherRule', '1#444', 'keep group', None),
            (None, '1#555', 'keep group', person)), (Merge(3, 6), Merge(7, 8)))
        plan = plan_remove(initial, RULE, '1#11631', OWNER)
        self.assertEqual([(s.kind, s.row, s.end) for s in plan.steps],
                         [('unmerge', 3, 6), ('anchor', 5, 5), ('delete', 3, 3), ('merge', 4, 5)])
        self.assertEqual(plan.original_entry, initial.rows[2])
        sheet = MemorySheet(initial)
        for step in plan.steps:
            sheet.execute(step, plan)
            self.assertTrue(plan.step_matches(sheet.state, step))
            # Even between requests the checker sees the surviving task under the same rule.
            self.assertIsNone(plan_write(sheet.state, RULE, '2#11631', OWNER))
        self.assertEqual(sheet.state.rows,
                         initial.rows[:2] + (EMPTY, (RULE,) + initial.rows[4][1:]) + initial.rows[5:])
        self.assertEqual(sheet.state.merges, (Merge(4, 5), Merge(6, 7)))
        self.assertIsNone(plan_remove(sheet.state, RULE, '1#11631', OWNER))

    def test_remove_rejects_delete_through_unrelated_merge(self):
        initial = sample_sheet()
        state = replace(initial, merges=initial.merges + (Merge(3, 5, 5, 5),))
        with self.assertRaisesRegex(Rejected, '穿过其他合并区域'):
            plan_remove(state, RULE, '2#11631', OWNER)

    def test_remove_uses_delete_dimension_with_inclusive_one_based_indices(self):
        initial = sample_sheet()
        sheet = FeishuSheet(Mock(), 'wiki', 'tab')
        sheet._spreadsheet = 'book'
        with patch('document_actions.check_whitelist.sheet.raw_request') as call:
            for rule, task in ((RULE, '2#11631'), (OTHER, '1#11631')):
                plan = plan_remove(initial, rule, task, OWNER)
                step, = (step for step in plan.steps if step.kind == 'delete')
                sheet.execute(step, plan)
        for item in call.call_args_list:
            self.assertEqual(item.args[1:4], (
                HttpMethod.DELETE, '/open-apis/sheets/v2/spreadsheets/:token/dimension_range', {'token': 'book'}))
        self.assertEqual([item.kwargs['body'] for item in call.call_args_list], [
            {'dimension': dict(sheetId='tab', majorDimension='ROWS', startIndex=3, endIndex=3)},
            {'dimension': dict(sheetId='tab', majorDimension='ROWS', startIndex=4, endIndex=4)},
        ])

    def test_remove_does_not_touch_global_entry_and_unmerges_empty_group(self):
        initial = sample_sheet()
        self.assertIsNone(plan_write(initial, RULE, '1#112', OWNER))
        with self.assertRaisesRegex(Rejected, '仍在全规则白名单'):
            plan_remove(initial, RULE, '1#112', OWNER)
        with self.assertRaisesRegex(Rejected, '不能通过群指令'):
            plan_remove(initial, 'IGNORE_ALL_RULES', '1#112', OWNER)
        initial = replace(initial, rows=initial.rows[:1] + ((RULE, '1#112', 'also local', None), EMPTY) + initial.rows[3:])
        plan = plan_remove(initial, RULE, '1#112', OWNER)
        self.assertTrue(plan.still_ignored)
        self.assertEqual([step.kind for step in plan.steps], ['unmerge', 'delete'])
        sheet = MemorySheet(initial)
        for step in plan.steps:
            sheet.execute(step, plan)
        self.assertEqual(sheet.state.rows, initial.rows[:1] + initial.rows[2:])
        self.assertEqual(sheet.state.merges, ())

    def test_rejects_rows_owned_by_other_merge_and_bad_headers(self):
        sheet = sample_sheet()
        with self.assertRaises(Rejected):
            plan_write(replace(sheet, merges=sheet.merges + (Merge(3, 5, 5, 5),)), RULE, '1#11631', OWNER)
        with self.assertRaises(Rejected):
            plan_write(replace(sheet, rows=(('wrong', None, None, None),) + sheet.rows[1:]), RULE, '1#11631', OWNER)

    def test_wire_indices_person_payload_and_fixed_ranges(self):
        plan = plan_write(sample_sheet(), RULE, '1#11631', OWNER)
        sheet = FeishuSheet(Mock(), 'wiki', 'tab')
        sheet._spreadsheet = 'book'
        with patch('document_actions.check_whitelist.sheet.raw_request') as call:
            for step in plan.steps:
                sheet.execute(step, plan)
        payloads = [args.kwargs['body'] for args in call.call_args_list]
        self.assertEqual(payloads[0], {'range': 'tab!A2:A3'})
        self.assertEqual(payloads[1]['dimension'], dict(sheetId='tab', majorDimension='ROWS', startIndex=3, endIndex=4))
        self.assertEqual(payloads[2], {'range': 'tab!A2:A4', 'mergeType': 'MERGE_ALL'})
        self.assertEqual(payloads[3], {'valueRange': {'range': 'tab!B4:D4', 'values': [[
            '1#11631', REASON, {'type': 'mention', 'textType': 'openId', 'text': OWNER,
                               'notify': False, 'grantReadPermission': False}]]}})


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'audit.sqlite3'
        self.journal = Journal(self.path)
        self.settings = Settings(frozenset({CHAT}), frozenset({ACTOR}), 'node', 'tab', self.path)
        self.messages = Mock()
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (RULE,))
        self.messages.choice_card.return_value = CARD_ID
        self.sheet = MemorySheet()

    def workflow(self):
        return Workflow(self.settings, self.messages, self.sheet, Journal(self.path), sleep=lambda _: None)

    def queue(self, flow, actor=OWNER, job=JOB, text='帮我加白名单', parent=PARENT, root=None, chat=CHAT):
        sender = NS(sender_id=NS(open_id=actor), sender_type='user')
        flow.enqueue(NS(chat_id=chat, message_id=job, parent_id=parent, root_id=root), sender, text)

    def test_maintainer_addition_verifies_timed_out_insert_and_deduplicates(self):
        flow = self.workflow()
        self.sheet.fail_after = 'insert'
        self.sheet.defer_owner = True
        self.queue(flow, actor=ACTOR)
        self.queue(flow, actor=ACTOR)  # Duplicate delivery of same reply.
        self.assertTrue(flow.run_one())
        self.assertFalse(flow.run_one())
        self.assertEqual(self.sheet.calls, ['unmerge', 'insert', 'merge', 'write'])
        self.assertEqual(self.sheet.state.rows[3][:3], (None, '1#11631', REASON))
        self.assertIn(Merge(2, 4), self.sheet.state.merges)
        self.assertEqual(self.sheet.state.rows[4], sample_sheet().rows[3])
        job = self.journal.get(JOB)
        self.assertEqual((job['outcome'], job['actor'], job['owner'], job['reply_to']), ('written', ACTOR, OWNER, PARENT))
        self.assertIn('成功同步后生效', job['reply_text'])
        self.queue(self.workflow(), job='om_second')
        self.workflow().run_one()
        self.assertEqual(self.journal.get('om_second')['outcome'], 'already')
        self.assertEqual(self.sheet.calls.count('insert'), 1)

    def test_rejects_unauthorized_or_invalid_commands_without_writes(self):
        flow = self.workflow()
        self.queue(flow, actor='ou_stranger')
        self.queue(flow, job='om_no_parent', parent=None, root=PARENT)
        self.queue(flow, job='om_no_identity', actor=None)
        self.queue(flow, job='om_wrong_chat', chat='oc_other')
        self.queue(flow, job='om_ambiguous', text='把白名单去掉再加回来')
        for _ in range(3):
            self.assertTrue(flow.run_one())
        self.assertFalse(flow.run_one())
        self.assertIsNone(self.journal.get('om_wrong_chat'))
        self.assertIsNone(self.journal.get('om_ambiguous'))
        self.assertEqual(self.sheet.calls, [])
        self.messages.alert.assert_called_once_with(PARENT, CHAT)

    @staticmethod
    def card_callback(flow, *, chat=CHAT, card_id=CARD_ID, actor=OWNER, rule=RULE, command_id=JOB):
        # Use the same SDK-typed handler and event shape as the authenticated WebSocket.
        dispatcher = lark.EventDispatcherHandler.builder('', '').register_p2_card_action_trigger(
            lambda data: handle_card_action(data, flow)).build()
        event = {'schema': '2.0', 'header': {'event_type': 'card.action.trigger', 'event_id': 'callback-id'},
                 'event': {'operator': {'open_id': actor}, 'host': 'im_message',
                           'context': {'open_chat_id': chat, 'open_message_id': card_id},
                           'action': {'tag': 'button', 'name': cards.CONFIRM,
                                      'value': {'operation': cards.CHOICE_CALLBACK, 'command_id': command_id},
                                      'form_value': {cards.RULE_FIELD: rule}}}}
        return dispatcher._do_without_validation(json.dumps(event).encode())

    def test_card_add_confirms_multiple_rules_once_and_replies_with_one_summary(self):
        new_rule, unselected = 'NewRule', 'UnselectedRule'
        rules = (OTHER, RULE, THIRD, new_rule, unselected)
        initial = self.sheet.state
        self.sheet.state = replace(initial, rows=initial.rows[:5] + ((THIRD, '1#999', 'keep', None), EMPTY, EMPTY))
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, rules)
        flow = self.workflow()
        self.queue(flow)
        self.assertTrue(flow.run_one())
        self.assertEqual(self.sheet.calls, [])
        job, parent, card = self.messages.choice_card.call_args.args
        self.assertEqual((job, parent), (JOB, PARENT))
        self.assertEqual(card['schema'], '2.0')
        select, button = card['body']['elements'][1]['elements']
        self.assertEqual(select['tag'], 'multi_select_static')
        self.assertTrue(select['required'])
        self.assertEqual([option['value'] for option in select['options']], list(rules))
        self.assertEqual(button['text']['content'], '确认加入')
        self.assertEqual(button['form_action_type'], 'submit')

        restart = self.workflow()
        response = self.card_callback(restart, rule=[OTHER, RULE, THIRD, new_rule, RULE])
        wire = json.loads(lark.JSON.marshal(response))
        self.assertIn('已提交', wire['toast']['content'])
        self.assertNotIn('form', [node['tag'] for node in wire['card']['data']['body']['elements']])
        self.assertIn('规则（4 条）', wire['card']['data']['body']['elements'][0]['content'])
        self.assertIn('已提交', self.card_callback(restart, rule=[unselected]).toast.content)
        self.assertEqual(self.sheet.calls, [])
        self.messages.alert.assert_called_once()
        self.assertTrue(restart.run_one())
        self.assertFalse(restart.run_one())
        self.assertEqual(self.messages.alert.call_count, 2)
        self.assertEqual(self.journal.get(CARD_ID)['outcome'], 'written')
        self.assertEqual(self.sheet.calls.count('write'), 3)
        for rule in (RULE, THIRD, new_rule):
            with self.subTest(rule=rule):
                self.assertIsNone(plan_write(self.sheet.state, rule, '1#11631', OWNER))
        self.assertIsNotNone(plan_write(self.sheet.state, unselected, '1#11631', OWNER))
        reply = self.journal.get(CARD_ID)['reply_text']
        self.assertIn(f'已加入：{RULE}、{THIRD}、{new_rule}', reply)
        self.assertIn(f'已在白名单（未重复添加）：{OTHER}', reply)
        self.messages.reply.assert_called_once_with(CARD_ID, PARENT, reply)

    def test_card_rejects_invalid_selection_and_rechecks_original_rules_before_writing(self):
        flow = self.workflow()
        for action, command, selected, explanation in (
                (ADD, '帮我加白名单', [RULE, OTHER], '所选规则已不全在原告警中'),
                (REMOVE, REMOVE_COMMAND, OTHER, f'可选：{RULE}')):  # Legacy single-choice card payload.
            with self.subTest(action=action):
                command_id, card_id = f'{JOB}_{action}', f'{CARD_ID}_{action}'
                self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (RULE, OTHER))
                self.messages.choice_card.return_value = card_id
                self.queue(flow, job=command_id, text=command)
                self.assertTrue(flow.run_one())
                for invalid in ([], [RULE, 'Unknown'], [RULE, {'value': OTHER}]):
                    with self.subTest(selection=invalid):
                        response = self.card_callback(flow, command_id=command_id, card_id=card_id, rule=invalid)
                        self.assertEqual(response.toast.type, 'warning')
                        self.assertIsNone(self.journal.get(card_id))
                response = self.card_callback(flow, command_id=command_id, card_id=card_id, rule=selected)
                self.assertEqual(response.toast.type, 'success')
                self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (RULE,))
                self.assertTrue(flow.run_one())
                rejected = self.journal.get(card_id)
                self.assertEqual(rejected['outcome'], 'rejected')
                self.assertIn(explanation, rejected['reply_text'])
                self.assertEqual(self.sheet.calls, [])

    def test_card_batch_resumes_verified_progress_and_does_not_replay_a_started_step(self):
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (THIRD, RULE))
        flow = self.workflow()
        self.queue(flow)
        flow.run_one()
        self.assertEqual(self.card_callback(flow, rule=[THIRD, RULE]).toast.type, 'success')

        def stop_after_first_rule(id, results):
            self.journal.advance_batch(id, results)
            flow._stop.set()

        with patch.object(flow.journal, 'advance_batch', side_effect=stop_after_first_rule):
            flow.run_one()
        self.assertEqual(self.sheet.calls, ['write'])
        self.messages.reply.assert_not_called()

        plan = plan_write(self.sheet.state, RULE, '1#11631', OWNER)
        self.journal.remember_target(CARD_ID, RULE, plan.task, plan.owner)
        self.journal.remember_plan(CARD_ID, plan)
        self.journal.stage(CARD_ID, 0, True)
        self.sheet.execute(plan.steps[0], plan)
        self.workflow().run_one()
        self.assertEqual(self.sheet.calls, ['write', 'unmerge', 'insert', 'merge', 'write'])
        self.assertIn(f'已加入：{THIRD}、{RULE}', self.messages.reply.call_args.args[2])

    def test_card_batch_stops_on_unconfirmed_write_and_reports_each_status(self):
        extra = 'NotYetProcessed'
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (THIRD, RULE, extra))
        flow = self.workflow()
        self.queue(flow)
        flow.run_one()
        self.assertEqual(self.card_callback(flow, rule=[THIRD, RULE, extra]).toast.type, 'success')
        self.sheet.fail_before = 'insert'
        flow.run_one()
        self.assertEqual(self.sheet.calls, ['write', 'unmerge', 'insert'])
        self.assertEqual(self.journal.get(CARD_ID)['outcome'], 'blocked')
        self.assertEqual(self.journal.held()[0]['target_rule'], RULE)
        reply = self.messages.reply.call_args.args[2]
        self.assertIn(f'已加入：{THIRD}', reply)
        self.assertIn(f'写入结果待核对：{RULE}', reply)
        self.assertIn(f'未处理：{extra}', reply)
        self.assertTrue(self.journal.release(CARD_ID))
        self.assertFalse(self.workflow().run_one())

    def test_card_remove_rejects_wrong_actor_group_card_rule_and_expiry(self):
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (RULE, OTHER))
        flow = self.workflow()
        self.queue(flow, text=REMOVE_COMMAND)
        flow.run_one()
        select, button = self.messages.choice_card.call_args.args[2]['body']['elements'][1]['elements']
        self.assertEqual(select['tag'], 'multi_select_static')
        self.assertEqual(button['text']['content'], '确认去除')
        for overrides, expected in [({'actor': ACTOR}, '只有发起'), ({'chat': 'oc_elsewhere'}, '无法确认'),
                                    ({'card_id': 'om_forwarded'}, '卡片无效'), ({'rule': 'Unknown'}, '范围内'),
                                    ({'rule': None}, '先选择')]:
            with self.subTest(overrides=overrides):
                self.assertIn(expected, self.card_callback(flow, **overrides).toast.content)
        with self.journal.connect() as db:
            db.execute('UPDATE rule_choices SET expires_at = 0 WHERE command_id = ?', (JOB,))
        self.assertIn('已过期', self.card_callback(flow, rule=OTHER).toast.content)
        self.assertIsNone(self.journal.get(CARD_ID))
        self.assertEqual(self.sheet.calls, [])

    def test_card_remove_uses_same_multiselect_and_only_deletes_selected_rows(self):
        missing = 'NoRecordRule'
        rules = (RULE, OTHER, THIRD, missing)
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, rules)
        initial = self.sheet.state
        self.sheet.state = replace(initial, rows=(initial.rows[:1] + ((RULE, '1#11631', 'remove', None),)
                                   + initial.rows[2:5] + ((THIRD, '1#11631', 'keep', None), EMPTY)))
        flow = self.workflow()
        self.queue(flow, text=REMOVE_COMMAND)
        flow.run_one()
        remove_form = self.messages.choice_card.call_args.args[2]['body']['elements'][1]
        add_form = cards.choice_card(JOB, 'add', '1#11631', rules)['body']['elements'][1]
        self.assertEqual(remove_form['elements'][0], add_form['elements'][0])
        self.assertEqual(self.card_callback(flow, rule=[RULE, missing, OTHER]).toast.type, 'success')
        self.assertEqual(self.sheet.calls, [])
        flow.run_one()
        self.assertFalse(flow.run_one())
        self.assertEqual(self.sheet.calls, ['unmerge', 'anchor', 'delete', 'delete'])
        self.assertEqual(self.sheet.state.rows, (HEADERS, (RULE,) + initial.rows[2][1:], initial.rows[4],
                                                 (THIRD, '1#11631', 'keep', None), EMPTY))
        job = self.journal.get(CARD_ID)
        self.assertEqual(job['outcome'], 'removed')
        self.assertIn(f'已去除：{RULE}、{OTHER}', job['reply_text'])
        self.assertIn(f'不在白名单（未改动）：{missing}', job['reply_text'])
        self.messages.reply.assert_called_once_with(CARD_ID, PARENT, job['reply_text'])

    def test_card_remove_batch_keeps_global_exemption_and_continues_past_missing_record(self):
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (RULE, OTHER))
        initial = self.sheet.state
        global_entry = ('IGNORE_ALL_RULES', '1#11631', 'keep global', None)
        self.sheet.state = replace(initial, rows=initial.rows[:4] + (global_entry,) + initial.rows[5:])
        flow = self.workflow()
        self.queue(flow, text=REMOVE_COMMAND)
        flow.run_one()
        self.assertEqual(self.card_callback(flow, rule=[RULE, OTHER]).toast.type, 'success')
        flow.run_one()
        self.assertEqual(self.sheet.calls, ['delete'])
        self.assertEqual(self.sheet.state.rows[3], global_entry)
        reply = self.messages.reply.call_args.args[2]
        self.assertIn(f'没有单独记录（仍在全规则白名单）：{RULE}', reply)
        self.assertIn(f'已去除单独记录（仍在全规则白名单）：{OTHER}', reply)
        self.assertNotIn('恢复检查', reply)

    def test_card_failure_falls_back_to_text_without_enabling_a_callback(self):
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (RULE, OTHER))
        self.messages.choice_card.side_effect = TimeoutError
        flow = self.workflow()
        self.queue(flow)
        flow.run_one()
        self.assertIn(OTHER, self.messages.reply.call_args.args[2])
        self.assertIn('卡片无效', self.card_callback(flow).toast.content)
        self.assertEqual(self.sheet.calls, [])
        self.queue(flow, job='om_pick', text=f'白名单加一下 {RULE}')
        self.assertTrue(flow.run_one())
        picked = self.journal.get('om_pick')
        self.assertEqual((picked['target_rule'], picked['outcome']), (RULE, 'written'))

    def test_restart_after_insert_recovers_by_readback(self):
        self.queue(self.workflow())
        plan = plan_write(self.sheet.state, RULE, '1#11631', OWNER)
        self.journal.remember_plan(JOB, plan)
        self.sheet.execute(plan.steps[0], plan)
        self.journal.stage(JOB, 1, True)
        self.sheet.execute(plan.steps[1], plan)
        self.assertTrue(self.workflow().run_one())
        self.assertEqual(self.sheet.calls, ['unmerge', 'insert', 'merge', 'write'])
        self.assertEqual(self.journal.get(JOB)['outcome'], 'written')

    def test_unconfirmed_sheet_change_freezes_writes_across_restart(self):
        initial = sample_sheet()
        for command, rule, failed_step, calls, expected_sheet in (
                ('帮我加白名单', RULE, 'insert', ['unmerge', 'insert'], replace(initial, merges=())),
                (REMOVE_COMMAND, OTHER, 'delete', ['delete'], initial)):
            with self.subTest(step=failed_step):
                path = self.path.with_name(f'{failed_step}.sqlite3')
                settings = replace(self.settings, database=path)
                journal = Journal(path)
                sheet = MemorySheet(initial)
                sheet.fail_before = failed_step
                self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (rule,))
                flow = Workflow(settings, self.messages, sheet, journal, sleep=lambda _: None)
                self.queue(flow, text=command)
                self.assertTrue(flow.run_one())
                self.assertEqual(journal.get(JOB)['outcome'], 'blocked')
                self.assertEqual(len(journal.held()), 1)

                restarted = Workflow(settings, self.messages, sheet, Journal(path), sleep=lambda _: None)
                self.queue(restarted, job='om_pending', text=command)
                self.assertTrue(restarted.run_one())
                self.assertEqual(journal.get('om_pending')['outcome'], 'paused')
                self.assertEqual(sheet.calls, calls)
                self.assertEqual(sheet.state, expected_sheet)

    def test_remove_requires_rule_selection_and_authorization_then_is_idempotent(self):
        self.messages.alert.return_value = Alert(CHAT, 1, 11631, OWNER, (RULE, OTHER))
        flow = self.workflow()
        self.queue(flow, text=REMOVE_COMMAND)
        self.queue(flow, actor='ou_stranger', job='om_denied', text=f'{REMOVE_COMMAND} {OTHER}')
        self.queue(flow, job='om_unlisted', text=f'{REMOVE_COMMAND} SomeOtherRule')
        for _ in range(3):
            flow.run_one()
        self.assertEqual(self.sheet.calls, [])
        self.assertIn(REMOVE_COMMAND + ' 规则代号', self.journal.get(JOB)['reply_text'])
        self.assertEqual(self.journal.get('om_denied')['outcome'], 'rejected')
        self.assertEqual(self.journal.get('om_unlisted')['outcome'], 'rejected')
        for id in ('om_delete', 'om_delete', 'om_already_deleted'):
            self.queue(flow, actor=ACTOR, job=id, text=f'把任务从白名单里去掉 {OTHER}')
        flow.run_one()
        flow.run_one()
        self.assertFalse(flow.run_one())
        self.assertEqual(self.sheet.calls, ['delete'])
        deleted = self.journal.get('om_delete')
        self.assertEqual((deleted['action'], deleted['outcome'], deleted['reply_to']), ('remove', 'removed', PARENT))
        self.assertIn('恢复检查', deleted['reply_text'])
        self.assertEqual(self.journal.read_plan(deleted).original_entry, sample_sheet().rows[3])
        self.assertEqual(self.journal.get('om_already_deleted')['outcome'], 'absent')

    def test_remove_restart_after_delete_verifies_without_deleting_again(self):
        sample = self.sheet.state
        initial = replace(sample, rows=sample.rows[:3] + ((None, '1#222', 'keep', None),) + sample.rows[3:],
                          merges=(Merge(2, 4),))
        self.sheet.state = initial
        self.messages.alert.return_value = Alert(CHAT, 2, 11631, OWNER, (RULE,))
        self.queue(self.workflow(), text=REMOVE_COMMAND)
        plan = plan_remove(self.sheet.state, RULE, '2#11631', OWNER)
        self.journal.remember_plan(JOB, plan)
        self.sheet.execute(plan.steps[0], plan)
        self.journal.stage(JOB, 1, True)
        self.sheet.execute(plan.steps[1], plan)
        self.workflow().run_one()
        self.assertEqual(self.sheet.calls, ['unmerge', 'delete', 'merge'])
        self.assertEqual(self.sheet.state.merges, (Merge(2, 3),))
        self.assertEqual(self.sheet.state.rows, initial.rows[:2] + initial.rows[3:])
        self.assertEqual(self.journal.get(JOB)['outcome'], 'removed')

    def test_remove_resumes_legacy_clear_plan_without_switching_to_delete(self):
        self.messages.alert.return_value = Alert(CHAT, 2, 11631, OWNER, (RULE,))
        self.queue(self.workflow(), text=REMOVE_COMMAND)
        before = sample_sheet()
        after = replace(before, rows=before.rows[:2] + (EMPTY,) + before.rows[3:])
        step = Step('clear_entry', 3, 3, before.digest(), after.digest())
        plan = WritePlan(RULE, '2#11631', OWNER, False, (step,), action='remove', original_entry=before.rows[2])
        self.journal.remember_plan(JOB, plan)
        self.workflow().run_one()
        self.assertEqual(self.sheet.calls, ['clear_entry'])
        self.assertEqual(self.sheet.state, after)
        self.assertEqual(self.journal.get(JOB)['outcome'], 'removed')

    def test_legacy_db_and_inflight_plan_default_to_add(self):
        prior_path = Path(self.temp.name) / 'prior.sqlite3'
        db = sqlite3.connect(prior_path)
        with db:
            db.execute('CREATE TABLE commands(id TEXT PRIMARY KEY, chat TEXT, parent TEXT, actor TEXT, '
                       'requested_rule TEXT, plan TEXT)')
            prior_plan = {'rule': RULE, 'task': '1#11631', 'owner': OWNER, 'new_group': False, 'steps': []}
            db.execute('INSERT INTO commands VALUES (?,?,?,?,?,?)', (JOB, CHAT, PARENT, OWNER, '', json.dumps(prior_plan)))
        db.close()
        old = Journal(prior_path)
        self.assertEqual(old.get(JOB)['action'], 'add')
        self.assertEqual(old.read_plan(old.get(JOB)).action, 'add')
        old.enqueue('om_new', CHAT, PARENT, OWNER, '', 'remove')
        self.assertEqual(old.get('om_new')['action'], 'remove')


if __name__ == '__main__':
    unittest.main()
