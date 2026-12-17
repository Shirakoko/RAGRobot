import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from langchain_core.documents import Document
from lark_oapi.api.docx.v1 import Block
from lark_oapi.api.sheets.v3 import Sheet

import build_knowledge
import config
from rag.feishu import FeishuDocs, FeishuError, SourceLink, sources_digest
from rag.retriever import build_retriever
from rag.store import SnapshotStore, build_snapshot, read_chunks


def link(kind, token, sheet_id=None):
    query = f"?sheet={sheet_id}" if sheet_id else ""
    return SourceLink(f"https://example.feishu.cn/{kind}/{token}{query}", kind, token, sheet_id)


def doc(token, text, *, url=None):
    return Document(page_content=f"# {token}\n\n{text}", metadata={
        "source": f"feishu/docx/{token}.md", "title": token, "url": url or link("docx", token).url,
    })


def response(data=None, *, status=200, code=0):
    wire = json.dumps({"code": code, "data": data}).encode() if isinstance(data, dict) else None
    return NS(data=data, code=code, raw=NS(status_code=status, content=wire), success=lambda: code == 0, get_log_id=lambda: None)


def block(block_id, kind, children=(), **fields):
    return Block({"block_id": block_id, "block_type": kind, "children": list(children), **fields})


def text_field(content):
    return {"elements": [{"text_run": {"content": content}}]}


class LinksAndFeishuTests(unittest.TestCase):
    def test_sdk_wiki_alias_pagination_layout_and_unsupported_type(self):
        wiki_get = Mock(side_effect=[
            response(NS(node=NS(obj_type="docx", obj_token="A"))),
            response(NS(node=NS(obj_type="bitable", obj_token="Base"))),
        ])
        get_doc = Mock(return_value=response(NS(document=NS(title="访问说明", revision_id=7))))
        list_page = Mock(side_effect=[
            response(NS(items=[block("root", 1, ["heading", "list", "table", "external"]),
                               block("heading", 3, heading1=text_field("安装步骤"))], has_more=True, page_token="next")),
            response(NS(items=[
                block("list", 12, bullet=text_field("阅读说明")),
                block("table", 31, ["cell1", "cell2"], table={"cells": ["cell1", "cell2"], "property": {"column_size": 2}}),
                block("cell1", 32, ["col1"]), block("cell2", 32, ["col2"]),
                block("col1", 2, text=text_field("名称")), block("col2", 2, text=text_field("内容")),
                block("external", 50, ["notAllowed"], reference_synced={}),
                block("notAllowed", 2, text=text_field("不应入库的内容")),
            ], has_more=False, page_token=None)),
        ])
        client = NS(wiki=NS(v2=NS(space=NS(get_node=wiki_get))),
                    docx=NS(v1=NS(document=NS(get=get_doc), document_block=NS(list=list_page))))
        wiki = link("wiki", "Node")
        documents, failed = build_knowledge.sync_documents([wiki, link("docx", "A"), link("wiki", "Unsupported")], FeishuDocs(client))
        self.assertEqual(failed, 1)
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0].metadata["url"], wiki.url)
        self.assertIn("## 安装步骤", documents[0].page_content)
        self.assertIn("- 阅读说明", documents[0].page_content)
        self.assertIn("| 名称 | 内容 |", documents[0].page_content)
        self.assertNotIn("不应入库", documents[0].page_content)
        self.assertEqual(get_doc.call_count, 1)
        second = list_page.call_args_list[1].args[0]
        self.assertEqual((second.document_id, second.page_token, second.document_revision_id), ("A", "next", 7))

    def test_workbook_only_indexes_visible_grids_but_selected_missing_sheet_does_not_fallback(self):
        client = self.sheet_client()
        client.request.return_value = response({"valueRange": {"values": [["记录"]]}})
        api = FeishuDocs(client)
        source = link("sheets", "Book")
        docs = api.fetch(api.resolve(source), source)
        self.assertEqual([doc.metadata["url"] for doc in docs], [link("sheets", "Book", "Tab").url, link("sheets", "Book", "Second").url])
        self.assertTrue(all(call.args[0].paths["range"].split("!")[0] in {"Tab", "Second"} for call in client.request.call_args_list))
        client.request.reset_mock()
        for sheet_id in ("Missing", "Hidden", "View"):
            selected = link("sheets", "Book", sheet_id)
            with self.assertRaisesRegex(FeishuError, "不存在、已隐藏或不是普通工作表"):
                api.fetch(api.resolve(selected), selected)
        client.request.assert_not_called()

    @staticmethod
    def sheet_client():
        def tab(sheet_id, title, *, hidden=False, kind="sheet", rows=1, cols=1):
            return Sheet({"sheet_id": sheet_id, "title": title, "hidden": hidden, "resource_type": kind,
                          "grid_properties": {"row_count": rows, "column_count": cols}})

        sheets = [tab("Tab", "主表", rows=201, cols=51), tab("Second", "附表"),
                  tab("Hidden", "隐藏表", hidden=True), tab("View", "视图", kind="bitable")]
        node = NS(obj_type="sheet", obj_token="Book")
        sheet_query = Mock(return_value=response(NS(sheets=sheets)))
        book_get = Mock(return_value=response(NS(spreadsheet=NS(title="任务表"))))
        return NS(
            request=Mock(),
            wiki=NS(v2=NS(space=NS(get_node=Mock(return_value=response(NS(node=node)))))),
            sheets=NS(v3=NS(spreadsheet=NS(get=book_get), spreadsheet_sheet=NS(query=sheet_query))),
        )


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.store = SnapshotStore(self.path / "index")
        self.addCleanup(lambda: self.store._client and self.store._client._system.stop())
        self.embed = Mock(side_effect=lambda texts: [[1.0, 0.0] for _ in texts])

    def build(self, documents, digest="allowlist", **kwargs):
        return build_snapshot(self.store, documents, digest, "test-model", self.embed, **kwargs)

    def test_increment_updates_and_removals_for_both_retrievers(self):
        self.build([doc("A", "旧版内容"), doc("B", "稳定内容"), doc("C", "撤回内容")])
        self.embed.reset_mock()
        new_link = link("wiki", "Replacement").url
        updated, stats = self.build([doc("A", "新版资料"), doc("B", "稳定内容", url=new_link)], "updated-links")
        self.assertEqual(stats, {"新增": 0, "更新": 2, "移除": 1, "复用向量": 1})
        self.assertEqual(self.embed.call_count, 1)
        self.assertTrue(any("新版资料" in text for text in self.embed.call_args.args[0]))
        snapshot, collection = self.store.open_active("updated-links", "test-model")
        self.assertEqual(updated, snapshot)
        with self.assertRaisesRegex(ValueError, "匹配"):
            self.store.open_active("old-links", "test-model")
        self.assertEqual(len(self.store.client.list_collections()), 1)
        for hybrid in (False, True):
            with patch.object(config, "USE_HYBRID", hybrid), patch.object(config, "RAG_TOP_K", 10):
                retriever = build_retriever(collection, snapshot.count, embed_query=lambda _: [1.0, 0.0]).semantic
                if hybrid:
                    bm25_hits = retriever.retrievers[1].invoke("新版资料")
                    self.assertIn("新版资料", bm25_hits[0].page_content)
                hits = retriever.invoke("新版资料")
                self.assertEqual(len(hits), snapshot.count)
                self.assertTrue(any("新版资料" in hit.page_content for hit in hits))
                self.assertTrue(any(hit.metadata["url"] == new_link for hit in hits))
                self.assertFalse(any("旧版内容" in hit.page_content or "撤回内容" in hit.page_content for hit in hits))

    def test_unchanged_force_clear_and_failed_write(self):
        previous, _ = self.build([doc("A", "旧版")])
        self.embed.reset_mock()
        unchanged, _ = self.build([doc("A", "旧版")])
        self.assertEqual(previous, unchanged)
        self.embed.assert_not_called()
        with patch.object(self.store, "publish", side_effect=OSError("cannot write pointer")):
            with self.assertRaises(OSError):
                self.build([doc("A", "新版")])
        self.assertEqual(self.store.active(), previous)
        self.assertEqual(len(self.store.client.list_collections()), 1)
        self.embed.reset_mock()
        forced, _ = self.build([doc("A", "旧版")], force=True)
        self.assertNotEqual(forced.collection, previous.collection)
        self.embed.assert_called_once()
        empty, _ = self.build([])
        embed = Mock(side_effect=AssertionError("Empty index should not embed"))
        retriever = build_retriever(self.store.open(empty), empty.count, embed_query=embed)
        self.assertEqual(retriever.semantic.invoke("anything"), [])

    def test_build_entrypoint_omits_revoked_text_and_preserves_snapshot_on_outage(self):
        source_file = self.path / "sources.json"
        links = [link("docx", "A"), link("docx", "B")]
        source_file.write_text(json.dumps({"urls": [entry.url for entry in links]}), encoding="utf-8")
        self.build([doc("A", "撤回正文"), doc("B", "可访问正文")], sources_digest(links))
        api = Mock()
        api.resolve.side_effect = lambda entry: entry.token
        api.fetch.side_effect = [FeishuError("文档无权限"), [doc("B", "可访问正文")]]
        with patch.object(config, "FEISHU_SOURCES_FILE", source_file), patch.object(config, "EMBEDDING_MODEL", "test-model"), \
                patch("build_knowledge.SnapshotStore", return_value=self.store), patch.object(FeishuDocs, "connect", return_value=api), \
                patch("build_knowledge.get_embeddings", side_effect=AssertionError("unchanged vector should be reused")):
            self.assertEqual(build_knowledge.run(force=False), 2)
            active = self.store.active()
            self.assertEqual([d.metadata["title"] for d in read_chunks(self.store.open(active))], ["B"])
            api.fetch.side_effect = FeishuError("网络超时", transient=True)
            self.assertEqual(build_knowledge.run(force=False), 1)
            self.assertEqual(self.store.active(), active)
            api.fetch.side_effect = FeishuError("API 鉴权失败", fatal=True)
            self.assertEqual(build_knowledge.run(force=False), 1)
            self.assertEqual(self.store.active(), active)


if __name__ == "__main__":
    unittest.main()
