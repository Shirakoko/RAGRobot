"""Lossless logical rows. Coordinates and values come from Feishu, never parsed out of chunks."""

import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from langchain_core.documents import Document


class SheetDocument(Document):
    grid: dict[int, dict[int, str]]


def norm(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def column_name(number: int) -> str:
    name = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        name = chr(65 + remainder) + name
    return name


def row_documents(sheet: SheetDocument) -> list[Document]:
    grid = sheet.grid
    if not grid:
        return []
    first = min(grid)
    headers = grid[first]
    remaining = sorted(n for n in grid if n != first)
    tab = norm(sheet.metadata["title"].rsplit("·", 1)[-1])
    side = {"客户端action": "客户端", "服务器action": "服务端", "服务端action": "服务端"}.get(tab, "")
    aliases = {}
    if side and remaining and any(norm(value) == "actionid" for value in grid[remaining[0]].values()):
        aliases = grid[remaining.pop(0)]
    id_cols = [col for col in headers if norm(headers[col]) == "actionid" or norm(aliases.get(col, "")) == "actionid"
               or norm(headers[col]).startswith("类型代号")]
    rows = []
    for n in remaining or [first]:
        cells = grid[n]
        fields = {column_name(col): [headers.get(col, ""), aliases.get(col, ""), cells.get(col, "")]
                  for col in sorted(headers.keys() | cells.keys())}
        parts = [f"{h or col}（{col}）：{value}" for col, (h, _, value) in fields.items() if value]
        meta = {**sheet.metadata, "kind": "sheet_row", "row": n,
                "cells": json.dumps(fields, ensure_ascii=False, separators=(",", ":"))}
        key = norm(cells.get(id_cols[0], "")) if len(id_cols) == 1 else ""
        if side and n != first and re.fullmatch(r"[0-9]+", key):
            meta.update(action_side=side, action_key=key)
        rows.append(Document(page_content=f"{sheet.metadata['title']} 第 {n} 行：" + "；".join(parts), metadata=meta))
    return rows


_FAMILIES = (
    ("能否配存档", r"存档|savepoint|supports?save", ("存档", "savepoint", "supportsave", "cansave")),
    ("回滚是否重置进度", r"回滚.{0,8}重置|rollback\s*reset", ("回滚是否重置进度", "rollbackreset")),
    ("回滚能否越过", r"回滚.{0,8}越过|rollback\s*skip", ("回滚能否越过", "rollbackskip")),
    ("Action功能描述", r"做什么|什么作用|功能描述|action作用|description", ("action功能描述", "action作用", "description")),
)
_COLUMN = re.compile(r"(?<![a-z])([a-z]{1,3})\s*列", re.I)
_NAMED = re.compile(r"字段(?:名)?\s*[:：]?\s*[「“\"'\x60]?([a-z][a-z0-9_.]*|[\u4e00-\u9fff]{1,24}(?=[」”\"'\x60]))", re.I)
_INTENT = re.compile(r"是否|能否|可不可以|支不支持|能不能|能.{0,2}吗|什么|多少|哪个|哪[里列]|怎么[知道查]|[?？]|查(?:一?下)?|字段|列")
_ACTION = re.compile(r"action\b|actionid|客户端动作|服务端动作|服务器动作", re.I)
_FOLLOWUP = re.compile(r"^(?:那|那么|还有)?\s*(?:[0-9]+|这两个|这条|它们?)\s*(?:呢|怎么样)[?？。]?$")
_ROW_REF = re.compile(r"第\s*([0-9]+)\s*行")
_OTHER_NUMBER = re.compile(r"(?:任务(?:编号|id)?|step(?:\s*id)?|questmain|poiquest|wanted|dailytask|第)"
                           r"\s*[:#]?\s*[0-9]+", re.I)


def _side(text: str) -> set[str]:
    return {side for side, pattern in (("客户端", r"客户端|\bclient\b"), ("服务端", r"服务器|服务端|\bserver\b"))
            if re.search(pattern, text, re.I)}


def _ids(text: str) -> list[str]:
    text = _OTHER_NUMBER.sub(" ", unicodedata.normalize("NFKC", text))
    text = re.sub(r"(?:action\s*id|action)\s*[:=#]?\s*(?=[0-9])", " ", text, flags=re.I)
    return list(dict.fromkeys(re.findall(r"(?<![0-9a-z_.#-])[0-9]{1,20}(?![0-9a-z_.#-])", text, re.I)))


@dataclass(frozen=True)
class RowAnswer:
    body: str
    evidence: tuple[tuple[Document, str, str, str], ...] = ()


class ActionTable:
    def __init__(self, documents: list[Document]):
        self.by_id = defaultdict(list)
        self.fields = set()
        for doc in documents:
            if "action_key" not in doc.metadata:
                continue
            cells = json.loads(doc.metadata["cells"])
            self.by_id[doc.metadata["action_key"]].append((doc, cells))
            self.fields.update(name for h, alias, _ in cells.values() for name in (h, alias) if name)
        self.fields = sorted(self.fields, key=lambda name: (-len(name), name))

    def answer(self, question: str, clues: list[str]) -> RowAnswer | None:
        question = unicodedata.normalize("NFKC", question)
        column = _COLUMN.search(question)
        named = _NAMED.search(question)
        families = [family for family in _FAMILIES if re.search(family[1], question, re.I)]
        names = []
        for field in self.fields:
            if len(field) < (3 if field.isascii() else 2) or norm(field) in {"actionid", "类型代号(配置在server_target_type)"}:
                continue
            pattern = r"(?<![a-z0-9_])" + re.escape(field) + r"(?![a-z0-9_])" if field.isascii() else re.escape(field)
            if re.search(pattern, question, re.I) and not any(norm(field) in norm(name) for name in names):
                names.append(field)
        ids = _ids(question)
        sides = _side(question)
        action = bool(_ACTION.search(question) or sides)
        relevant_clues = [clue for clue in clues if _ACTION.search(clue)]
        followup = _FOLLOWUP.fullmatch(question.strip())
        if followup:
            for clue in clues:
                candidate = [family for family in _FAMILIES if re.search(family[1], clue, re.I)]
                if candidate and (relevant_clues or _ids(clue)):
                    families, action = candidate, True
                    break
        if not action and (families or names or named or column):
            action = bool(relevant_clues or ids and families and families[0][0] != "Action功能描述")
        if not action or not (followup or _INTENT.search(question)) or not (ids or named or column or names or families):
            return None
        if re.search(r"怎么修|如何修|怎么配置|如何配置|配置方法|为什么|什么是|工作原理", question):
            return None
        if not ids and re.search(r"这[个条两些]|它[们俩]?|刚才|上面", question):
            for clue in relevant_clues:
                referred = _ids(clue)
                if len(referred) == 1 or (len(referred) == 2 and re.search(r"这两个|它俩", question)):
                    ids = referred
                    break
        if not ids:
            return RowAnswer("要查哪个 ActionID？")
        if len(ids) > 10:
            return RowAnswer("一次可查 10 个 ActionID，请分批发送。")
        if not sides:
            for clue in relevant_clues:
                clue_sides = _side(clue)
                if len(clue_sides) == 1:
                    sides = clue_sides
                    break

        def selected(cells):
            if column:
                col = column[1].upper()
                return [col] if col in cells else []
            if named or (names and not families):
                keys = {norm(named[1])} if named else {norm(name) for name in names}
                direct = [c for c, (h, alias, _) in cells.items() if keys & {norm(h), norm(alias)}]
                if direct or named:
                    return direct
            wanted = families or [_FAMILIES[-1]]
            return [c for c, (h, alias, _) in cells.items()
                    if any(term in norm(label) for _, _, terms in wanted for term in terms for label in (h, alias))]

        found = []
        issues = []
        for key in ids:
            rows = [(doc, cells) for doc, cells in self.by_id.get(key, ())
                    if not sides or doc.metadata["action_side"] in sides]
            if row_ref := _ROW_REF.search(question):
                rows = [(doc, cells) for doc, cells in rows if doc.metadata["row"] == int(row_ref[1])]
            specified = [(doc, cells) for doc, cells in rows if norm(doc.metadata["title"]) in norm(question)]
            if specified:
                rows = specified
            if not sides and len(rows) > 1:
                with_field = [(doc, cells) for doc, cells in rows if selected(cells)] if (families or names or named or column) else rows
                if len(with_field) == 1 and len({doc.metadata["action_side"] for doc, _ in rows}) == len(rows):
                    rows = with_field
            if len(rows) > 1:
                if len({doc.metadata["action_side"] for doc, _ in rows}) > 1:
                    return RowAnswer(f"{key} 在客户端和服务端都有记录，要查哪张表？")
                return RowAnswer(f"{key} 在同侧有多条记录，请指定工作表或行号。")
            if not rows:
                issues.append(f"{key}：本轮未查到对应行")
                continue
            doc, cells = rows[0]
            cols = selected(cells)
            if not cols:
                issues.append(f"{key}：本轮未确认所问字段")
                continue
            found.extend((key, doc, c, cells[c][0] or cells[c][1] or c, cells[c][2]) for c in cols)

        values = defaultdict(list)
        for key, doc, col, field, value in found:
            values[(doc.metadata["url"], col, field, value)].append((key, doc))
        lines = []
        for (_, col, field, value), group in values.items():
            keys = "、".join(key for key, _ in group)
            coords = "、".join(f"{col}{doc.metadata['row']}" for _, doc in group)
            safe_value = _plain(value) if value else "空白，不能据此判断"
            lines.append(f"**{keys}** 的「{_plain(field)}」：**{safe_value}**（{coords}）。")
        lines.extend(issue + "。" for issue in issues)
        return RowAnswer("\n".join(lines), tuple((doc, col, field, value) for _, doc, col, field, value in found))


def _plain(text: str) -> str:
    return re.sub(r"([\\\x60*_{}\[\]<>])", r"\\\1", " ".join(text.split()))
