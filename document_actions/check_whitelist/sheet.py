"""Whitelist-specific Sheets layout, staging, and API calls."""

from dataclasses import dataclass, replace
import json
import re

import lark_oapi as lark
from lark_oapi.api.sheets.v3 import GetSpreadsheetSheetRequest
from lark_oapi.api.wiki.v2 import GetNodeSpaceRequest
from lark_oapi.core.enum import AccessTokenType, HttpMethod

from .protocol import ADD, ALL_RULES, REMOVE, RULE, Rejected, fingerprint


HEADERS = ("规则", "任务", "白名单原因", "负责人")
REASON = "飞书群内申请加入白名单"
SHEET_NAME = "白名单"
_EMPTY = (None, None, None, None)
_MAX_ROWS = 10000
_BATCH_ROWS = 1000


class FeishuCallError(RuntimeError):
    pass


class GlobalWhitelistOnly(Rejected):
    """The task is globally exempt but has no entry for the requested rule."""


def _api_data(response, action):
    if not response.success() or response.data is None:
        raise FeishuCallError(f"{action}失败 (Feishu {response.code})")
    return response.data


def raw_request(client, method, uri, paths, *, queries=(), body=None, response_key="data"):
    request = (lark.BaseRequest.builder().http_method(method).uri(uri)
               .token_types({AccessTokenType.TENANT}).paths(paths).queries(list(queries)).body(body).build())
    response = client.request(request)
    try:
        result = json.loads(response.raw.content)
    except (AttributeError, ValueError, TypeError):
        raise FeishuCallError("飞书接口没有返回有效 JSON。") from None
    if not isinstance(result, dict):
        raise FeishuCallError("飞书接口没有返回有效对象。")
    if not response.success() or result.get("code") != 0:
        raise FeishuCallError(f"飞书接口失败 (Feishu {result.get('code')})")
    return result.get(response_key)


@dataclass(frozen=True, order=True)
class Merge:
    # All coordinates are 1-based and inclusive inside this module.
    first: int
    last: int
    left: int = 1
    right: int = 1

    def shifted(self, offset=1):
        return replace(self, first=self.first + offset, last=self.last + offset)


@dataclass(frozen=True)
class Snapshot:
    target: str
    rows: tuple
    merges: tuple[Merge, ...]

    def digest(self, ignore_owner_at=0):
        rows = self.rows
        if ignore_owner_at:
            i = ignore_owner_at - 1
            rows = rows[:i] + (rows[i][:3],) + rows[i + 1:]
        merges = [(m.first, m.last, m.left, m.right) for m in sorted(self.merges)]
        return fingerprint((self.target, rows, merges))


@dataclass(frozen=True)
class Step:
    kind: str
    row: int
    end: int
    before: str
    after: str


@dataclass(frozen=True)
class WritePlan:
    rule: str
    task: str
    owner: str
    # For an existing group, A is in the merged range and must not be written.
    new_group: bool
    steps: tuple[Step, ...]
    action: str = ADD
    still_ignored: bool = False
    original_entry: tuple | None = None

    def step_matches(self, snapshot, step):
        if step.kind != "write":
            return snapshot.digest() == step.after
        return (snapshot.digest(step.row) == step.after
                and _resolved_mention(snapshot.rows[step.row - 1][3], self.owner))


def _resolved_mention(value, owner):
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if not isinstance(value, dict) or value.get("type") != "mention":
        return False
    token = str(value.get("token") or "")
    # Feishu resolves a submitted openId asynchronously, and can return its
    # internal numeric person token instead of that open_id in the values API.
    return token == owner or (value.get("mentionType") == 0 and token.isascii() and token.isdecimal())


def _task_key(cell):
    if not isinstance(cell, str) or not re.fullmatch(r"\s*[0-9]+\s*#\s*[0-9]+\s*", cell):
        raise Rejected("白名单里有不符合 TaskType#TaskID 的任务，请联系维护者检查表格。")
    kind, task_id = map(int, cell.split("#"))
    if kind not in (1, 2, 3, 4) or not 0 < task_id < 2**64:
        raise Rejected("白名单里有无效任务类型或 ID，请联系维护者检查表格。")
    return f"{kind}#{task_id}"


def _layout(snapshot: Snapshot):
    if not snapshot.rows or snapshot.rows[0] != HEADERS:
        raise Rejected("白名单表头已变化，未写入；请联系维护者。")

    groups = []  # [rule, start, last nonempty row]
    entries = {}
    for index, (code, task_value, reason, person) in enumerate(snapshot.rows[1:], 2):
        if (code, task_value, reason, person) == _EMPTY:
            continue  # The checker also skips completely empty rows.
        if code is not None:
            if not isinstance(code, str) or not RULE.fullmatch(code.strip()):
                raise Rejected("白名单的规则列格式不正确，未写入。")
            groups.append([code.strip(), index, index])
        if not groups or task_value is None:
            raise Rejected("白名单有缺少规则或任务的记录，未写入。")
        groups[-1][2] = index
        key = (groups[-1][0], _task_key(task_value))
        if key in entries:
            raise Rejected("白名单已有重复记录，未写入；请联系维护者。")
        entries[key] = index

    a_merges = {}
    boundaries = {group[1]: following[1] for group, following in zip(groups, groups[1:])}
    anchors = {group[1] for group in groups}
    for m in snapshot.merges:
        if m.left > 4:
            continue
        if (m.left != 1 or m.right != 1 or m.first not in anchors or m.first in a_merges
                or m.last >= boundaries.get(m.first, len(snapshot.rows) + 1)):
            raise Rejected("白名单合并范围与规则分组不一致，未写入。")
        a_merges[m.first] = m
    return groups, entries, a_merges


def _stage(steps, kind, row, end, before, after):
    steps.append(Step(kind, row, end, before.digest(), after.digest(row if kind == "write" else 0)))
    return after


def plan_write(snapshot: Snapshot, rule: str, task: str, owner: str) -> WritePlan | None:
    groups, entries, a_merges = _layout(snapshot)
    if (rule, task) in entries or (ALL_RULES, task) in entries:
        return None

    matches = [group for group in groups if group[0] == rule]
    if len(matches) > 1:
        raise Rejected("该规则有多个独立分组，未写入；请联系维护者合并分组。")
    state = snapshot
    steps = []

    def transition(kind, row, end, following):
        nonlocal state
        state = _stage(steps, kind, row, end, state, following)

    new_group = not matches
    if new_group:
        last = max(groups[-1][2], a_merges.get(groups[-1][1], Merge(0, 0)).last) if groups else 1
        row = last + 1
    else:
        _, start, last = matches[0]
        old = a_merges.get(start)
        row = max(last, old.last if old else 0) + 1
        if row <= len(state.rows):
            if old is not None:
                other = tuple(m for m in state.merges if m != old)
                transition("unmerge", old.first, old.last, replace(state, merges=other))
            if any(m.first < row <= m.last for m in state.merges):
                raise Rejected("新行会穿过其他合并区域，未写入。")
            shifted = tuple(m.shifted() if m.first >= row else m for m in state.merges)
            transition("insert", row, row, replace(state, rows=state.rows[:row - 1] + (_EMPTY,) + state.rows[row - 1:],
                                                   merges=shifted))
            transition("merge", start, row, replace(state, merges=state.merges + (Merge(start, row),)))

    if row > len(state.rows) or state.rows[row - 1] != _EMPTY:
        raise Rejected("未找到安全的白名单写入位置，请联系维护者检查或扩充工作表。")
    new_row = (rule if new_group else None, task, REASON, None)
    transition("write", row, row, replace(state, rows=state.rows[:row - 1] + (new_row,) + state.rows[row:]))
    return WritePlan(rule, task, owner, new_group, tuple(steps))


def _replace_row(snapshot, index, cells):
    return replace(snapshot, rows=snapshot.rows[:index - 1] + (cells,) + snapshot.rows[index:])


def plan_remove(snapshot: Snapshot, rule: str, task: str, owner: str) -> WritePlan | None:
    """Delete the row for a rule-specific record and repair its group's merge."""
    if rule == ALL_RULES:
        raise Rejected("不能通过群指令去除全规则白名单。")
    groups, entries, a_merges = _layout(snapshot)
    row = entries.get((rule, task))
    global_entry = (ALL_RULES, task) in entries
    if row is None:
        if global_entry:
            raise GlobalWhitelistOnly(f"{task} 没有 {rule} 的单独白名单记录，但仍在全规则白名单内，未改动。")
        return None

    _, start, last = next(group for group in groups if group[1] <= row <= group[2])
    state, steps = snapshot, []
    original = state.rows[row - 1]
    group_merge = a_merges.get(start)
    affected = group_merge if group_merge is not None and row <= group_merge.last else None
    if any(m != affected and m.first <= row <= m.last for m in state.merges):
        raise Rejected("目标行穿过其他合并区域，未删除；请联系维护者检查表格。")
    if affected is not None:
        state = _stage(steps, "unmerge", affected.first, affected.last, state,
                       replace(state, merges=tuple(m for m in state.merges if m != affected)))

    anchor = start
    if row == start:
        anchor = next((i for i in range(start + 1, last + 1) if state.rows[i - 1][1] is not None), None)
        if anchor is not None:
            # Keep the surviving records under the same rule even if the
            # process stops between moving the anchor and deleting the row.
            cells = (rule,) + state.rows[anchor - 1][1:]
            state = _stage(steps, "anchor", anchor, anchor, state, _replace_row(state, anchor, cells))

    shifted = tuple(m.shifted(-1) if m.first > row else m for m in state.merges)
    state = _stage(steps, "delete", row, row, state,
                   replace(state, rows=state.rows[:row - 1] + state.rows[row:], merges=shifted))
    if affected is not None and anchor is not None:
        first = anchor - int(anchor > row)
        end = affected.last - 1
        if first < end:
            _stage(steps, "merge", first, end, state,
                   replace(state, merges=state.merges + (Merge(first, end),)))

    return WritePlan(rule, task, owner, False, tuple(steps), action=REMOVE,
                     still_ignored=global_entry, original_entry=original)


class FeishuSheet:
    def __init__(self, client, wiki_token, sheet_id):
        self.client = client
        self.wiki_token = wiki_token
        self.sheet_id = sheet_id
        self._spreadsheet = None

    def _resolve(self):
        if self._spreadsheet is None:
            req = GetNodeSpaceRequest.builder().token(self.wiki_token).build()
            node = _api_data(self.client.wiki.v2.space.get_node(req), "解析白名单 Wiki").node
            if not node or node.obj_type != "sheet" or not node.obj_token:
                raise Rejected("配置的白名单 Wiki 不是电子表格，未写入。")
            self._spreadsheet = node.obj_token
        return self._spreadsheet

    def _request(self, method, endpoint, *, cells=None, body=None):
        location = {"token": self._resolve()}
        uri = "/open-apis/sheets/v2/spreadsheets/:token/" + endpoint
        queries = ()
        if cells is not None:
            location["range"] = cells
            uri += "/:range"
            queries = (("valueRenderOption", "UnformattedValue"),)
        return raw_request(self.client, method, uri, location, queries=queries, body=body)

    def snapshot(self) -> Snapshot:
        token = self._resolve()
        req = GetSpreadsheetSheetRequest.builder().spreadsheet_token(token).sheet_id(self.sheet_id).build()
        sheet = _api_data(self.client.sheets.v3.spreadsheet_sheet.get(req), "读取白名单表格布局").sheet
        if (not sheet or sheet.sheet_id != self.sheet_id or sheet.title != SHEET_NAME or sheet.hidden
                or sheet.resource_type not in (None, "sheet") or not sheet.grid_properties):
            raise Rejected("配置的目标不是可见的「白名单」工作表，未写入。")
        count = sheet.grid_properties.row_count
        columns = sheet.grid_properties.column_count
        if type(count) is not int or not 1 <= count <= _MAX_ROWS or type(columns) is not int or columns < 4:
            raise Rejected("白名单表格大小超出安全处理范围，未写入。")

        merges = []
        for merge in sheet.merges or []:
            indices = (merge.start_row_index, merge.end_row_index, merge.start_column_index, merge.end_column_index)
            if any(type(i) is not int for i in indices):
                raise Rejected("飞书返回了不完整的白名单合并范围，未写入。")
            m = Merge(*(i + 1 for i in indices))
            if not (1 <= m.first <= m.last <= count and 1 <= m.left <= m.right <= columns):
                raise Rejected("白名单表格返回了无效合并范围，未写入。")
            merges.append(m)

        rows = []
        for first in range(1, count + 1, _BATCH_ROWS):
            last = min(count, first + _BATCH_ROWS - 1)
            cells = f"{self.sheet_id}!A{first}:D{last}"
            data = self._request(HttpMethod.GET, "values", cells=cells)
            values = (data or {}).get("valueRange")
            if not isinstance(values, dict) or ("values" not in values and not values.get("range")):
                raise FeishuCallError("飞书没有返回完整白名单单元格数据。")
            raw_rows = values.get("values") or []
            if (not isinstance(raw_rows, list) or len(raw_rows) > last - first + 1
                    or any(not isinstance(line, list) or len(line) > 4 for line in raw_rows)):
                raise FeishuCallError("飞书返回了无效的白名单范围。")
            for line in raw_rows:
                row = tuple(None if value in (None, "", []) else value for value in line)
                rows.append(row + (None,) * (4 - len(row)))
            rows.extend([_EMPTY] * (last - first + 1 - len(raw_rows)))
        return Snapshot(f"{token}:{self.sheet_id}", tuple(rows), tuple(sorted(merges)))

    def execute(self, step: Step, plan: WritePlan):
        if step.kind == "insert":
            self._request(HttpMethod.POST, "insert_dimension_range", body={
                "dimension": {"sheetId": self.sheet_id, "majorDimension": "ROWS",
                              "startIndex": step.row - 1, "endIndex": step.row},
                "inheritStyle": "BEFORE",
            })
        elif step.kind == "delete":
            # Unlike insert_dimension_range, both delete indices are 1-based and inclusive.
            self._request(HttpMethod.DELETE, "dimension_range", body={
                "dimension": {"sheetId": self.sheet_id, "majorDimension": "ROWS",
                              "startIndex": step.row, "endIndex": step.row},
            })
        elif step.kind in {"merge", "unmerge"}:
            body = {"range": f"{self.sheet_id}!A{step.row}:A{step.end}"}
            if step.kind == "merge":
                body["mergeType"] = "MERGE_ALL"
            self._request(HttpMethod.POST, f"{step.kind}_cells", body=body)
        elif step.kind == "write":
            row = step.row
            first_col = "A" if plan.new_group else "B"
            person = {"type": "mention", "textType": "openId", "text": plan.owner,
                      "notify": False, "grantReadPermission": False}
            values = ([plan.rule] if plan.new_group else []) + [plan.task, REASON, person]
            self._write_row(first_col, "D", row, values)
        elif step.kind == "anchor":
            self._write_row("A", "A", step.row, [plan.rule])
        elif step.kind == "clear_anchor":
            # Old persisted plans must keep their original steps and snapshot hashes.
            self._write_row("A", "D", step.row, [""] * 4)
        elif step.kind == "clear_entry":
            self._write_row("B", "D", step.row, [""] * 3)
        else:
            raise ValueError("unknown whitelist write stage")

    def _write_row(self, first, last, row, values):
        self._request(HttpMethod.PUT, "values", body={
            "valueRange": {"range": f"{self.sheet_id}!{first}{row}:{last}{row}", "values": [values]},
        })
