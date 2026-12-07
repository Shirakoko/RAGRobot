import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from langchain_core.documents import Document
from lark_oapi.api.docx.v1 import Block

import bot
import build_knowledge
import config
from rag.feishu import FeishuDocs, FeishuError, SourceLink, load_sources, sources_digest
from rag.pipeline import rag_answer
from rag.retriever import build_retriever
from rag.store import SnapshotStore, build_snapshot, read_chunks


def link(kind, token):
    return SourceLink(f"https://example.feishu.cn/{kind}/{token}", kind, token)


def doc(token, text, *, url=None):
    return Document(page_content=f"# {token}\n\n{text}", metadata={
        "source": f"feishu/docx/{token}.md", "title": token, "url": url or link("docx", token).url,
    })


def response(data=None, *, status=200, code=0):
    return NS(data=data, code=code, raw=NS(status_code=status), success=lambda: code == 0, get_log_id=lambda: None)


def block(block_id, kind, children=(), **fields):
    return Block({"block_id": block_id, "block_type": kind, "children": list(children), **fields})


def text_field(content):
    return {"elements": [{"text_run": {"content": content}}]}


class LinksAndFeishuTests(unittest.TestCase):
    def test_sdk_client_uses_feishu_domain(self):
        api = FeishuDocs.connect("cli_test", "fake-secret")
        self.assertEqual(api.resolve(link("docx", "A")), "A")
        self.assertTrue(callable(api.client.docx.v1.document_block.list))

    def test_link_validation_and_dedup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sources.json"
            with self.assertRaisesRegex(ValueError, "无法读取"):
                load_sources(path)
            path.write_text(json.dumps({"urls": [link("wiki", "a").url + "?from=copy#anchor", link("wiki", "a").url + "/"]}), encoding="utf-8-sig")
            self.assertEqual(load_sources(path), [link("wiki", "a")])
            for invalid in ("https://feishu.cn.attacker.test/docx/a", "https://u@example.feishu.cn/docx/a", "https://example.feishu.cn/sheets/a"):
                path.write_text(json.dumps({"urls": [invalid]}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "第 1 项"):
                    load_sources(path)

    def test_sdk_wiki_alias_pagination_layout_and_unsupported_type(self):
        wiki_get = Mock(side_effect=[
            response(NS(node=NS(obj_type="docx", obj_token="A"))),
            response(NS(node=NS(obj_type="sheet", obj_token="Sheet"))),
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

    @patch("rag.feishu.time.sleep")
    def test_sdk_errors_are_distinguished_and_transient_errors_retry(self, sleep):
        for code, status, fatal in ((177003, 403, False), (99991672, 400, True)):
            call = Mock(return_value=response(status=status, code=code))
            with self.assertRaises(FeishuError) as raised:
                FeishuDocs._request("读取", call, None)
            self.assertEqual(raised.exception.fatal, fatal)
            self.assertEqual(call.call_count, 1)
        call = Mock(side_effect=[response(status=429, code=99991400), response("ok")])
        self.assertEqual(FeishuDocs._request("读取", call, None), "ok")
        sleep.assert_called_once_with(1)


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
                retriever = build_retriever(collection, snapshot.count, embed_query=lambda _: [1.0, 0.0])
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
        self.assertEqual(retriever.invoke("anything"), [])

    def test_published_index_reopens_in_new_process(self):
        self.build([doc("A", "跨进程索引验证")])
        script = (
            "import sys; from pathlib import Path; from rag.store import SnapshotStore, read_chunks; "
            "snapshot, collection = SnapshotStore(Path(sys.argv[1])).open_active('allowlist', 'test-model'); "
            "assert snapshot.count == 1 and '\\u8de8\\u8fdb\\u7a0b' in read_chunks(collection)[0].page_content"
        )
        result = subprocess.run([sys.executable, "-c", script, str(self.store.directory)],
                                capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_build_entrypoint_omits_revoked_text_and_preserves_snapshot_on_outage(self):
        source_file = self.path / "sources.json"
        links = [link("docx", "A"), link("docx", "B")]
        source_file.write_text(json.dumps({"urls": [entry.url for entry in links]}), encoding="utf-8")
        self.build([doc("A", "撤回正文"), doc("B", "可访问正文")], sources_digest(links))
        api = Mock()
        api.resolve.side_effect = lambda entry: entry.token
        api.fetch.side_effect = [FeishuError("文档无权限"), doc("B", "可访问正文")]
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


class BotTests(unittest.TestCase):
    def test_answer_cites_only_context_and_skips_model_for_empty_context(self):
        first, second = doc("A", "短文档"), doc("B", "其他内容" * 100)
        retriever = NS(ainvoke=AsyncMock(return_value=[first, second, first]))
        llm = NS(ainvoke=AsyncMock(return_value=NS(content="答案", usage_metadata=None)))
        with patch("rag.pipeline.get_llm", return_value=llm), patch.object(config, "RAG_CONTEXT_MAX_CHARS", 100):
            reply = asyncio.run(rag_answer("问题", [], retriever))
        self.assertEqual(reply.count(first.metadata["url"]), 1)
        self.assertNotIn(second.metadata["url"], reply)
        self.assertNotIn("其他内容", llm.ainvoke.call_args.args[0][0].content)
        with patch("rag.pipeline.get_llm", side_effect=AssertionError("must not call DeepSeek")):
            retriever.ainvoke.return_value = []
            self.assertIn("没有可用", asyncio.run(rag_answer("问题", [], retriever)))

    def test_group_allowlist_rejects_dms_other_groups_and_empty_configuration(self):
        def event(chat_id, kind):
            return NS(event=NS(sender=None, message=NS(
                chat_id=chat_id, chat_type=kind, message_id="id", create_time=str(bot._BOT_START_TIME * 1000),
                message_type="text", content='{"text": "问题"}',
            )))
        retriever = object()
        with patch.object(bot, "_processed_ids", set()), patch.object(config, "ALLOWED_CHAT_IDS", {"allowed"}), \
                patch.object(bot, "_handle_text_message") as handle:
            bot.do_p2_im_message_receive_v1(event("other", "group"), retriever)
            bot.do_p2_im_message_receive_v1(event("allowed", "p2p"), retriever)
            handle.assert_not_called()
            bot.do_p2_im_message_receive_v1(event("allowed", "group"), retriever)
            handle.assert_called_once_with("allowed", "unknown", "问题", retriever)
        with patch.object(config, "ALLOWED_CHAT_IDS", set()), patch.object(bot.lark.ws, "Client") as ws:
            self.assertEqual(bot.main(), 1)
            ws.assert_not_called()


if __name__ == "__main__":
    unittest.main()
