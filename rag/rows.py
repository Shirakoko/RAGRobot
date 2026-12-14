"""Lossless logical rows. Coordinates and values come from Feishu, never parsed out of chunks."""

import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from langchain_core.documents import Document

from rag.intent import ActionLookup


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


_DESCRIPTION_FIELDS = {"action功能描述", "action作用", "description"}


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

    def answer(self, lookup: ActionLookup) -> RowAnswer:
        if not lookup.ids:
            return RowAnswer("要查哪个 ActionID？")
        if len(lookup.ids) > 10:
            return RowAnswer("一次可查 10 个 ActionID，请分批发送。")
        wanted = {norm(field) for field in lookup.fields}
        sheet = norm(lookup.sheet)

        def selected(cells, *, fallback=True):
            keys = wanted or (_DESCRIPTION_FIELDS if fallback and not lookup.columns else set())
            return [c for c, (h, alias, _) in cells.items()
                    if c in lookup.columns or keys & {norm(h), norm(alias)}]

        found = []
        issues = []
        for key in lookup.ids:
            rows = [(doc, cells) for doc, cells in self.by_id.get(key, ())
                    if (not lookup.sides or doc.metadata["action_side"] in lookup.sides)
                    and (lookup.row is None or doc.metadata["row"] == lookup.row)
                    and (not sheet or sheet in {norm(doc.metadata["title"]),
                                                 norm(doc.metadata["title"].rsplit("·", 1)[-1])})]
            if not lookup.sides and len(rows) > 1:
                with_field = [(doc, cells) for doc, cells in rows if selected(cells, fallback=False)]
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
