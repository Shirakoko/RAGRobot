import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from langchain_core.documents import Document

import config
from rag.grounded import ASK_ALERT, BAD_OUTPUT, NO_EVIDENCE, answer_grounded
from rag.retriever import GroundedRetriever, build_retriever
from rag.rows import ActionTable, SheetDocument, row_documents
from rag.store import SnapshotStore, build_snapshot


def sheet(side, grid):
    return SheetDocument(grid=grid, page_content=f"表格 {side}", metadata={
        "title": f"任务action表 · {side}action", "url": f"https://example.test/{side}",
        "source": f"sheet/{side}",
    })


def client():
    return sheet("客户端", {
        2: {1: "ActionID", 2: "Action功能描述", 7: "能否配存档", 13: "备注"},
        3: {1: "ActionID", 2: "Description", 7: "Save"},
        34: {1: "47", 2: "拉起线索板", 7: "不可用", 13: "说明" * 400},
        73: {1: "105", 2: "打开线索板", 7: "不可用"},
        74: {1: "106", 2: "其他动作"},
    })


def server():
    return sheet("服务器", {
        1: {1: "类型代号 （配置在 server_target_type）", 2: "Action作用", 6: "回滚是否重置进度 (默认否)"},
        2: {1: "ActionID", 2: "Description", 6: "RollbackReset"},
        3: {1: "47", 2: "示例服务器动作", 6: "否"},
    })


RULE = "若最后一个 Step 包含回滚不重置进度的服务端 Action，则其后若有 Step，该 Step 必须至少包含一个客户端 Action，且所有客户端 Action 均能配置存档"
RULE_DOC = Document(id="rule:1", page_content="### ServerActionLink\n- 【错误配置】P2\n" + RULE,
                    metadata={"title": "配置检查规则", "url": "https://example.test/rules", "h3": "ServerActionLink"})
RULE_SECTION = "### ServerActionLink  \n- 【错误配置】P2  \n- 规则详情：" + RULE
REPAIR = ("调整连续服务端 Action 段之后的第一个 Step，或在该位置插入踩点／监听类 Step。"
          "确保它至少有一个客户端 Action，且所有客户端 Action 都支持存档；本规则只检查能否存档，不要求开启 server_save。")
ALERT = "任务检查告警 [QuestMain 123]\n1. 【错误配置】 ServerActionLink P2"
OTHER = Document(id="other:1", page_content="使用其他配置时请先选择正确模板", metadata={"url": "https://example.test/other"})


class TableTests(unittest.TestCase):
    def test_lookup_scope_and_uncertainty(self):
        table = ActionTable(row_documents(client()) + row_documents(server()))
        cases = (
            ("Action 47 是做什么的？", [], "要查哪张表", []),
            ("服务端 ActionID 47 的字段 RollbackReset 是什么？", [], "F3", ["否"]),
            ("客户端 ActionID 106 字段 Save 是什么？", [], "空白，不能据此判断", [""]),
            ("客户端 ActionID 108 G 列是什么？", [], "未查到对应行", []),
            ("客户端 ActionID 47 字段 nonexistent 是什么？", [], "未确认所问字段", []),
            ("那 105 呢？", ["客户端 Action 47 支持存档吗？"], "G73", ["不可用"]),
        )
        for question, clues, expected, values in cases:
            with self.subTest(question=question):
                result = table.answer(question, clues)
                self.assertIn(expected, result.body)
                self.assertEqual([entry[-1] for entry in result.evidence], values)

    def test_snapshot_preserves_and_refreshes_rows(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as resources:
            store = SnapshotStore(Path(directory) / "index")
            resources.callback(lambda: store._client and store._client._system.stop())

            def build(doc):
                return build_snapshot(store, [doc], "sources", "model", lambda texts: [[1.0, 0.0] for _ in texts])[0]

            def lookup(snapshot):
                return build_retriever(store.open(snapshot), snapshot.count).table.answer(
                    "客户端 Action 47 的存档字段是什么？", [])

            doc = client()
            with patch.object(config, "USE_HYBRID", False):
                result = lookup(build(doc))
                self.assertGreater(len(result.evidence[0][0].page_content), 600)
                self.assertIn("不可用", result.body)
                del doc.grid[34][7]
                self.assertIn("空白", lookup(build(doc)).body)


class GroundedTests(unittest.IsolatedAsyncioTestCase):
    def setup_retrieval(self, response_claims, recall=None):
        semantic = SimpleNamespace(ainvoke=AsyncMock(return_value=recall or []))
        retriever = GroundedRetriever.create(semantic, [*row_documents(client()), RULE_DOC])
        payload = json.dumps({"claims": response_claims}, ensure_ascii=False)
        model = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content=payload)))
        return retriever, Mock(return_value=model), model

    async def test_screenshot_lookup_never_calls_model_or_retrieval(self):
        r, get_llm, _ = self.setup_retrieval([])
        result = await answer_grounded("我要怎么知道47和105是否支持存档？", [], r,
                                       quoted="47、105 这两个客户端 Action 都可以存档（旧回答）", get_llm=get_llm)
        self.assertEqual(result.body, "**47、105** 的「能否配存档」：**不可用**（G34、G73）。")
        self.assertEqual([(cell["coordinate"], cell["value"]) for cell in result.used],
                         [("G34", "不可用"), ("G73", "不可用")])
        self.assertEqual(len(result.sources), 1)
        get_llm.assert_not_called()
        r.semantic.ainvoke.assert_not_awaited()

    async def test_alert_uses_only_its_rule_and_keeps_the_full_condition(self):
        r, get_llm, _ = self.setup_retrieval([])
        r.rules["serveractionlink"] = [RULE_DOC.model_copy(update={
            "page_content": "### ServerActionLink\n- 规则详情：" + RULE,
        })]
        title = "任务检查告警 [QuestMain 12345] 任务名"
        history = [{"role": "user", "content": "刚才讨论 ServerActionLink"}]
        for quote in (title, title + "\n1. 【错误配置】 ServerActionLink P2"):
            with self.subTest(has_rule=quote != title):
                result = await answer_grounded("这个 Bug 怎么修？", history, r, quoted=quote, get_llm=get_llm)
                if quote == title:
                    self.assertEqual(result.body, ASK_ALERT)
                else:
                    self.assertEqual(result.body, "你贴的告警列出了 ServerActionLink。\n先核对这条规则：" + RULE + "。")
                    self.assertEqual(result.used[0]["quote"], RULE)
        get_llm.assert_not_called()
        r.semantic.ainvoke.assert_not_awaited()

    async def test_fix_uses_the_published_repair_instead_of_restating_the_rule(self):
        r, get_llm, _ = self.setup_retrieval([])
        r.rules["serveractionlink"] = [RULE_DOC.model_copy(update={
            "page_content": RULE_SECTION + "  \n- 修复方法：" + REPAIR + "  \n",
        })]
        for question, quote in (("这个 Bug 怎么修？", ALERT), ("这条告警怎么办？", ALERT),
                                ("ServerActionLink 的修复方法是什么？", "")):
            with self.subTest(question=question):
                result = await answer_grounded(question, [], r, quoted=quote, get_llm=get_llm)
                expected = "修复方法：" + REPAIR
                if quote:
                    expected = "你贴的告警列出了 ServerActionLink。\n" + expected
                self.assertEqual(result.body, expected)
                self.assertEqual(result.validation, "whole_rule_fix")
                self.assertEqual([item["quote"] for item in result.used], [REPAIR])
                self.assertEqual(result.sources, {RULE_DOC.metadata["url"]: RULE_DOC.metadata["title"]})
        for question in ("ServerActionLink 对下一个 Step 的要求是什么？", "为什么会触发 ServerActionLink？"):
            with self.subTest(question=question):
                result = await answer_grounded(question, [], r, quoted="", get_llm=get_llm)
                self.assertEqual(result.body, RULE + "。")
                self.assertEqual(result.validation, "whole_rule")
        get_llm.assert_not_called()
        r.semantic.ainvoke.assert_not_awaited()

    async def test_multiline_repair_is_not_truncated_or_hidden_by_the_rule_detail(self):
        steps = REPAIR.replace("。确保", "。\n  确保", 1)
        r, get_llm, model = self.setup_retrieval([{"text": REPAIR, "evidence_id": 1, "quote": steps}])
        r.rules["serveractionlink"] = [RULE_DOC.model_copy(update={
            "page_content": RULE_SECTION + "\n- 修复方法：" + steps,
        })]
        result = await answer_grounded("这个 Bug 怎么修？", [], r, quoted=ALERT, get_llm=get_llm)
        self.assertEqual(result.body, "你贴的告警列出了 ServerActionLink。\n" + REPAIR)
        self.assertEqual(result.validation, "verified_quotes")
        self.assertEqual([item["quote"] for item in result.used], [steps])
        model.ainvoke.assert_awaited_once()

    async def test_a_real_quote_reports_rule_but_never_promotes_old_reply_to_evidence(self):
        valid = {"text": "下一 Step 若存在，需要至少一个客户端 Action，且它们都必须能配置存档。",
                 "evidence_id": 1, "quote": RULE}
        unsupported = {"text": "Step 11113015 的实际配置已确认错了，改完即过。", "evidence_id": 1, "quote": RULE}
        r, get_llm, model = self.setup_retrieval([valid, valid, unsupported])
        result = await answer_grounded("这个 Bug 怎么修？", [{"role": "assistant", "content": "旧回答9999"}], r,
                                       quoted=ALERT,
                                       get_llm=get_llm)
        self.assertEqual(result.body, "你贴的告警列出了 ServerActionLink。\n" + valid["text"])
        self.assertEqual(len(result.used), 1)
        self.assertEqual(result.used[0]["quote"], RULE)
        r.semantic.ainvoke.assert_not_awaited()
        prompt = model.ainvoke.await_args.args[0][-1].content
        self.assertNotIn("旧回答", prompt)
        self.assertNotIn("QuestMain", prompt)
        model.ainvoke.assert_awaited_once()

    async def test_partial_answer_only_returns_supported_claims(self):
        valid = {"text": OTHER.page_content, "evidence_id": 1, "quote": OTHER.page_content}
        for extra in ("另一个模板需要 8888。", "其余部分，本轮资料未能确认。",
                      "仅凭目前的消息，不能确认这个 Step 的实际配置。"):
            with self.subTest(extra=extra):
                r, get_llm, _ = self.setup_retrieval([valid, {**valid, "text": extra}], [OTHER])
                result = await answer_grounded("有什么配置要求？", [], r, quoted="", get_llm=get_llm)
                self.assertEqual(result.body, valid["text"])
                self.assertEqual(result.validation, "rejected_claim")
                self.assertEqual(list(result.sources), [OTHER.metadata["url"]])

    async def test_notes_appended_to_a_claim_do_not_hide_supported_content(self):
        text = OTHER.page_content + "。"
        r, get_llm, _ = self.setup_retrieval([
            {"text": text + "其余部分，本轮资料未能确认。", "evidence_id": 1, "quote": OTHER.page_content}
        ], [OTHER])
        result = await answer_grounded("有什么配置要求？", [], r, quoted="", get_llm=get_llm)
        self.assertEqual(result.body, text)
        self.assertEqual([item["claim"] for item in result.used], [text])

    async def test_missing_evidence_is_distinct_from_invalid_output(self):
        question = "额度是多少？"
        for recall, expected in (([], NO_EVIDENCE), ([OTHER], BAD_OUTPUT)):
            with self.subTest(has_evidence=bool(recall)):
                r, get_llm, model = self.setup_retrieval([], recall)
                model.ainvoke.return_value = SimpleNamespace(content="not JSON")
                result = await answer_grounded(question, [], r, quoted="旧回复中的其他可能信息", get_llm=get_llm)
                self.assertEqual(result.body, expected)
                self.assertFalse(result.sources)
                r.semantic.ainvoke.assert_awaited_once_with(question)
                self.assertEqual(model.ainvoke.await_count, int(bool(recall)))

        r, get_llm, _ = self.setup_retrieval([], [OTHER])
        result = await answer_grounded(question, [], r, quoted="", get_llm=get_llm)
        self.assertEqual(result.body, NO_EVIDENCE)
        self.assertFalse(result.sources)

    async def test_list_excludes_extra_and_invented_items(self):
        quote = "请附带截图、合表工具日志、虚幻日志再联系。"
        doc = Document(page_content=quote, metadata={"url": "https://example.test/logs"})
        r, get_llm, _ = self.setup_retrieval(
            [{"text": name, "evidence_id": 1, "quote": quote} for name in ("截图", "合表工具日志", "虚幻日志")]
            + [{"text": "服务器日志", "evidence_id": 1, "quote": "请附带服务器日志再联系。"}], [doc])
        result = await answer_grounded("需要准备哪些日志？", [], r, quoted="", get_llm=get_llm)
        self.assertEqual(result.body, "合表工具日志、虚幻日志。")


if __name__ == "__main__":
    unittest.main()
