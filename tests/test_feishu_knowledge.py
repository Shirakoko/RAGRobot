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
from lark_oapi.api.sheets.v3 import Sheet

import bot
import build_knowledge
import config
from rag.feishu import FeishuDocs, FeishuError, ResourceRef, SourceLink, load_sources, sources_digest
from rag.pipeline import rag_answer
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
    def test_sdk_client_uses_feishu_domain(self):
        api = FeishuDocs.connect("cli_test", "fake-secret")
        self.assertEqual(api.resolve(link("docx", "A")), ResourceRef("docx", "A"))
        self.assertTrue(callable(api.client.sheets.v3.spreadsheet_sheet.query))
        self.assertTrue(callable(api.client.docx.v1.document_block.list))

    def test_link_validation_and_dedup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sources.json"
            with self.assertRaisesRegex(ValueError, "无法读取"):
                load_sources(path)
            path.write_text(json.dumps({"urls": [link("wiki", "a").url + "?from=copy#anchor", link("wiki", "a").url + "/"]}), encoding="utf-8-sig")
            self.assertEqual(load_sources(path), [link("wiki", "a")])
            sheets = [link("sheets", "A", "Tab"), link("wiki", "Node", "Tab"), link("sheets", "A")]
            path.write_text(json.dumps({"urls": [entry.url for entry in sheets] + [sheets[0].url + "&from=copy#anchor"]}),
                            encoding="utf-8")
            self.assertEqual(load_sources(path), sheets)
            for invalid in ("https://feishu.cn.attacker.test/docx/a", "https://u@example.feishu.cn/docx/a",
                            "https://example.feishu.cn/base/a", "https://example.feishu.cn/sheets/a?sheet=A&sheet=B"):
                path.write_text(json.dumps({"urls": [invalid]}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "第 1 项"):
                    load_sources(path)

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

    def test_sheet_wiki_and_direct_deduplicate_read_rectangles_and_keep_coordinates(self):
        responses = {
            "Tab!A1:AX200": [["编号", "状态"], [0, False]],
            "Tab!AY1:AY200": [["备注"], [[{"type": "text", "text": "可用 "}, {"type": "url", "text": "链接", "link": "https://elsewhere.invalid/"}]]],
            "Tab!A201:AX201": [["下页记录"]],
            "Tab!AY201:AY201": None,
        }
        client = self.sheet_client()
        client.request.side_effect = lambda request: response({"valueRange": {"values": responses[request.paths["range"]]}})
        wiki = link("wiki", "Node", "Tab")
        documents, failed = build_knowledge.sync_documents([wiki, link("sheets", "Book", "Tab")], FeishuDocs(client))
        self.assertEqual(failed, 0)
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0].metadata, {"source": "feishu/sheets/Book/Tab.md", "title": "任务表 · 主表", "url": wiki.url})
        for text in ("第 2 行", "编号（A）：0", "状态（B）：FALSE", "备注（AY）：可用 链接", "第 201 行：编号（A）：下页记录"):
            self.assertIn(text, documents[0].page_content)
        self.assertNotIn("elsewhere.invalid", documents[0].page_content)
        requests = [call.args[0] for call in client.request.call_args_list]
        self.assertEqual([request.paths["range"] for request in requests], list(responses))
        for request in requests:
            self.assertEqual(request.uri, "/open-apis/sheets/v2/spreadsheets/:spreadsheet_token/values/:range")
            self.assertEqual(request.queries, [("valueRenderOption", "FormattedValue")])
            self.assertEqual({kind.name for kind in request.token_types}, {"TENANT"})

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

    def test_sheet_index_and_citation_only_use_selected_tab_after_rebuild(self):
        client = LinksAndFeishuTests.sheet_client()

        def range_response(request):
            cells = {
                "Tab!A1:AX200": [["名称", "说明"], ["巡检", "每周三"]],
                "Second!A1:A1": [["附表内容"]],
            }
            return response({"valueRange": {"values": cells.get(request.paths["range"])}})

        client.request.side_effect = range_response
        api = FeishuDocs(client)
        whole = link("sheets", "Book")
        picked = link("sheets", "Book", "Tab")
        documents, _ = build_knowledge.sync_documents([whole], api)
        self.build(documents, sources_digest([whole]))
        self.embed.reset_mock()
        documents, _ = build_knowledge.sync_documents([picked], api)
        current, stats = self.build(documents, sources_digest([picked]))
        self.assertEqual((stats["移除"], stats["复用向量"]), (1, 1))
        self.embed.assert_not_called()
        collection = self.store.open(current)
        llm = NS(ainvoke=AsyncMock(return_value=NS(content="每周三", usage_metadata=None)))
        with patch.object(config, "USE_HYBRID", True), patch("rag.pipeline.get_llm", return_value=llm):
            retriever = build_retriever(collection, current.count, embed_query=lambda _: [1.0, 0.0])
            reply = asyncio.run(rag_answer("巡检什么时候？", [], retriever))
        self.assertIn(picked.url, reply)
        self.assertNotIn("附表内容", llm.ainvoke.call_args.args[0][0].content)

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
            handle.assert_called_once_with("allowed", "unknown", "问题", retriever, quoted="")
        with patch.object(config, "ALLOWED_CHAT_IDS", set()), patch.object(bot.lark.ws, "Client") as ws:
            self.assertEqual(bot.main(), 1)
            ws.assert_not_called()

    def test_reply_to_bot_message_includes_the_sent_text(self):
        bot._sent_messages.clear()
        resp = NS(success=lambda: True, code=0, msg="", data=NS(message_id="om_bot"))
        with patch.object(bot._client.im.v1.message, "create", return_value=resp):
            bot._send_message_sync("oc_chat", "每周三巡检")
        self.assertEqual(bot._sent_messages["om_bot"], "每周三巡检")

        event = NS(event=NS(sender=None, message=NS(
            chat_id="allowed", chat_type="group", message_id="om_reply", parent_id="om_bot",
            create_time=str(bot._BOT_START_TIME * 1000),
            message_type="text", content='{"text": "展开说说"}',
        )))
        retriever = object()
        with patch.object(bot, "_processed_ids", set()), patch.object(config, "ALLOWED_CHAT_IDS", {"allowed"}), \
                patch.object(bot, "_handle_text_message") as handle:
            bot.do_p2_im_message_receive_v1(event, retriever)
        handle.assert_called_once_with("allowed", "unknown", "展开说说", retriever, quoted="每周三巡检")

    def test_uncached_reply_reads_any_parent_message(self):
        bot._sent_messages.clear()

        def fetched(request):
            if request.message_id == "om_bot_remote":
                content = json.dumps({"zh_cn": {"title": "", "content": [[{"tag": "md", "text": "每周三巡检"}]]}})
                item = NS(msg_type="post", sender=NS(sender_type="app", id_type="app_id", id=config.APP_ID),
                          body=NS(content=content))
            else:
                item = NS(msg_type="text", sender=NS(sender_type="user", id_type="open_id", id="ou_other"),
                          body=NS(content=json.dumps({"text": "同事的问题"})))
            return NS(success=lambda: True, code=0, data=NS(items=[item]))

        with patch.object(bot._client.im.v1.message, "get", side_effect=fetched):
            self.assertEqual(bot._quoted_message("om_bot_remote"), "每周三巡检")
            self.assertEqual(bot._quoted_message("om_user_remote"), "同事的问题")

    def test_reply_reads_alert_card_and_ignores_immediate_duplicate(self):
        bot._sent_messages.clear()
        bot._recent_turns.clear()
        content = json.dumps({
            "header": {"title": {"tag": "plain_text", "content": "任务检查告警"}},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "[QuestMain 11113] 金枝叶落之时尾声"}}],
        }, ensure_ascii=False)
        item = NS(msg_type="interactive", body=NS(content=content))
        resp = NS(success=lambda: True, code=0, msg="ok", data=NS(items=[item]))

        def event(message_id):
            return NS(event=NS(sender=None, message=NS(
                chat_id="allowed", chat_type="group", message_id=message_id, parent_id="om_card",
                create_time=str(bot._BOT_START_TIME * 1000),
                message_type="text", content='{"text": "这个bug怎么修"}',
            )))

        retriever = object()
        with patch.object(bot, "_processed_ids", set()), patch.object(config, "ALLOWED_CHAT_IDS", {"allowed"}), \
                patch.object(bot._client.im.v1.message, "get", return_value=resp), \
                patch.object(bot, "_handle_text_message") as handle:
            bot.do_p2_im_message_receive_v1(event("om_reply_1"), retriever)
            bot.do_p2_im_message_receive_v1(event("om_reply_2"), retriever)
        handle.assert_called_once_with(
            "allowed", "unknown", "这个bug怎么修", retriever,
            quoted="任务检查告警\n[QuestMain 11113] 金枝叶落之时尾声",
        )

    def test_quoted_bot_message_reaches_model_without_new_documents(self):
        retriever = NS(ainvoke=AsyncMock(return_value=[]))
        llm = NS(ainvoke=AsyncMock(return_value=NS(content="简化说明", usage_metadata=None)))
        with patch("rag.pipeline.get_llm", return_value=llm):
            reply = asyncio.run(rag_answer("说得再简单一点", [], retriever, quoted="每周三巡检"))
        self.assertEqual(reply, "简化说明")
        self.assertIn("每周三巡检", retriever.ainvoke.call_args.args[0])
        self.assertIn("每周三巡检", llm.ainvoke.call_args.args[0][-1].content)


if __name__ == "__main__":
    unittest.main()
