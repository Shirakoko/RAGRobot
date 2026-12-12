"""Lossless logical rows. Coordinates and values come from Feishu, never parsed out of chunks."""

import json
import re
import unicodedata

from langchain_core.documents import Document


class SheetDocument(Document):
    grid: dict[int, dict[int, str]]


def norm(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def letter(number: int) -> str:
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
        fields = {letter(col): [headers.get(col, ""), aliases.get(col, ""), cells.get(col, "")]
                  for col in sorted(headers.keys() | cells.keys())}
        parts = [f"{h or col}（{col}）：{value}" for col, (h, _, value) in fields.items() if value]
        meta = {**sheet.metadata, "kind": "sheet_row", "row": n,
                "cells": json.dumps(fields, ensure_ascii=False, separators=(",", ":"))}
        key = cells.get(id_cols[0], "") if len(id_cols) == 1 else ""
        if side and n != first and re.fullmatch(r"[0-9]+", key):
            meta.update(action_side=side, action_key=key)
        rows.append(Document(page_content=f"{sheet.metadata['title']} 第 {n} 行：" + "；".join(parts), metadata=meta))
    return rows
