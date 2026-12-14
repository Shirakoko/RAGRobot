import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from rag import diagnostics, dialogue, vision
from rag.diagnostic_index import Call, Index, Release, build_index, extract_calls, load_index, source_chunks
from rag.intent import DiagnosticIntent
from tests.test_vision import PNG


REVISION = "ab" * 20
EXPLAIN = DiagnosticIntent()
ENUM_TRACE = '''Traceback (most recent call last):
  File "_core.py", line 217, in _dump_to_json_dict_impl
  File "enum.py", line 1163, in __new__
ValueError: '9.9' is not a valid ETaskVersion
Exception: _dump_to_json_dict_impl - PioneerVersion: '9.9' is not a valid ETaskVersion'''
PARSE_TRACE = '''TaskEditorDataTools 打不开
Traceback (most recent call last):
  File "C:/private/person/TaskEditorDataTools/Datastruct/data_loader.py", line 4, in parse_rows
ValueError: row format is invalid'''
SOURCES = {
    "datastruct/_enum.py": b'from enum import Enum\n\nclass ETaskVersion(Enum):\n    V1_0 = "1.0"\n    V9_9 = "9.9"\n',
    "datastruct/data_task.py": b'import json\n\nclass Task:\n    _json = [JsonDefineStringEnum("PioneerVersion", None, ETaskVersion, "PioneerVersion")]\n',
    "Datastruct/data_loader.py": b'from json import loads\n\ndef parse_rows(raw):\n    if not raw:\n        raise ValueError("row format is invalid")\n    return loads(raw)\n',
}


def fixture(*releases):
    return Index(tuple(chunk for path, data in SOURCES.items() for chunk in source_chunks(path, data)), releases)


class IndexTests(unittest.TestCase):
    def test_build_reads_current_directory_without_git_and_filters_private_files(self):
        with tempfile.TemporaryDirectory() as work:
            repo = Path(work).resolve()
            (repo / "Datastruct").mkdir()
            (repo / "Scripts").mkdir()
            (repo / "Tests").mkdir()
            (repo / "build").mkdir()
            (repo / ".venv").mkdir()
            source = repo / "Datastruct" / "schema.py"
            source.write_text("old_content = 1\n", encoding="utf-8")
            (repo / "Scripts" / "export.py").write_text("def write_rows(raw):\n    return raw\n", encoding="utf-8")
            (repo / "Tests" / "test_schema.py").write_text("def test_example():\n    return 1\n", encoding="utf-8")
            (repo / "run.bat").write_text("@echo off\nset password=HIDE_SHELL_SECRET\npython Scripts/export.py\n",
                                          encoding="utf-8")
            (repo / "build" / "generated.py").write_text("BUILD_SHOULD_NOT_INDEX = True\n", encoding="utf-8")
            (repo / ".venv" / "local.py").write_text("ENV_SHOULD_NOT_INDEX = True\n", encoding="utf-8")
            (repo / "Datastruct" / "config.py").write_text("SETTINGS_SHOULD_NOT_INDEX = True\n", encoding="utf-8")
            (repo / "config.yaml").write_text("key: no\n", encoding="utf-8")
            output = repo / "active.json"
            previous = build_index(repo, output)
            source.write_text("from Scripts.export import write_rows\n\ndef publish(raw):\n    return write_rows(raw)\n"
                              "\napi_key = (\n    'DEMO_KEY_NOT_FOR_EXPORT'\n)\n", encoding="utf-8")
            (repo / "FutureLib").mkdir()
            (repo / "FutureLib" / "新工具.py").write_text("def run():\n    return 'current source'\n", encoding="utf-8")
            index = build_index(repo, output)
            self.assertNotEqual({chunk.text for chunk in index.chunks}, {chunk.text for chunk in previous.chunks})
            self.assertEqual({c.path for c in index.chunks},
                             {"Datastruct/schema.py", "Scripts/export.py", "FutureLib/新工具.py",
                              "Tests/test_schema.py", "run.bat"})
            self.assertIn(Call("Datastruct/schema.py", "publish", "Scripts/export.py", "write_rows"), index.calls)
            snapshot = output.read_text(encoding="utf-8")
            self.assertIn("current source", snapshot)
            for forbidden in ("DEMO_KEY_NOT_FOR_EXPORT", "SETTINGS_SHOULD_NOT_INDEX", "old_content",
                              "BUILD_SHOULD_NOT_INDEX", "ENV_SHOULD_NOT_INDEX", "HIDE_SHELL_SECRET"):
                self.assertNotIn(forbidden, snapshot)
            self.assertEqual(load_index(output).chunks, index.chunks)
            releases = repo / "releases.json"
            record = {"build": "build-42", "revision": REVISION, "url": "https://example.test/release",
                      "directories": ["//depot/Editor"], "steps": ["使用发布包里的入口"]}
            releases.write_text(json.dumps([record]), encoding="utf-8")
            with_release = build_index(repo, output, releases)
            self.assertEqual(with_release.releases["build-42"].revision, REVISION)
            self.assertNotIn("snapshot_id", output.read_text(encoding="utf-8"))
            self.assertNotIn('"schema"', output.read_text(encoding="utf-8"))
            valid = output.read_bytes()
            releases.write_text(json.dumps([record, record]), encoding="utf-8")
            with self.assertRaises(ValueError):
                build_index(repo, output, releases)
            self.assertEqual(output.read_bytes(), valid)
            (repo / "FutureLib" / "broken.py").write_text("def (\n", encoding="utf-8")
            with self.assertRaises(SyntaxError):
                build_index(repo, output)
            self.assertEqual(output.read_bytes(), valid)

    def test_error_window_is_searched_when_the_path_does_not_match(self):
        chunks = tuple(source_chunks(
            "Datastruct/_core.py",
            "def value_from_excel(self, value):\n"
            "    key = 'TaskGroup'\n"
            "    return int(value)\n".encode()))
        index = Index(chunks)
        self.assertEqual(diagnostics.indexed_path(index, "Datastruct_core.py"), "")
        window = ("列11 属性定义 'TaskGroup', Excel字段 'comment_main'\n"
                  'File "Datastruct_core.py", line 75, in value_from_excel\n'
                  "ValueError: invalid literal for int() with base 10: '第三章第三节 决裂'")
        found = diagnostics.evidence_for(index, diagnostics.parse_trace(window))
        self.assertTrue(any(chunk.symbol == "value_from_excel" for chunk in found))

    def test_source_publication_is_separate_from_knowledge(self):
        script = Path("deploy/upload_knowledge.ps1").read_text(encoding="utf-8")
        pack = script.split("tar.exe", 1)[1].split("\n", 1)[0]
        self.assertIn("feishu_sources.json", pack)
        self.assertNotIn("diagnostic", script.lower())
        apply = Path("deploy/apply_diagnostics.sh").read_text(encoding="utf-8")
        self.assertNotIn("systemctl restart", apply)

    def test_do_not_send_a_whole_source_file_even_when_it_matches(self):
        chunks = source_chunks("Datastruct/tiny.py", b"def run(): raise ValueError('example error string')\n")
        index = Index(tuple(chunks))
        trace = diagnostics.parse_trace('File "Datastruct/tiny.py", line 1, in run\nValueError: example error string')
        self.assertEqual(diagnostics.evidence_for(index, trace), [])

    def test_replaced_snapshot_is_read_without_restarting(self):
        with tempfile.TemporaryDirectory() as work:
            repo = Path(work) / "src"
            repo.mkdir()
            output = Path(work) / "active.json"
            (repo / "one.py").write_text("def first():\n    return 1\n", encoding="utf-8")
            service = diagnostics.Diagnostics.open(output)
            self.assertIsNone(service.refresh())
            build_index(repo, output)
            loaded = service.refresh()
            self.assertEqual({chunk.symbol for chunk in loaded.chunks}, {"first"})
            (repo / "one.py").write_text("def second():\n    return 2\n", encoding="utf-8")
            build_index(repo, output)
            replaced = service.refresh()
            self.assertEqual({chunk.symbol for chunk in replaced.chunks}, {"second"})
            self.assertIs(service.refresh(), replaced)


class AnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_equal_candidates_do_not_fall_through_to_model_or_loose_keywords(self):
        path = "data_loader.py"
        content = (b'class First:\n    def parse_rows(self):\n        raise ValueError("row format is invalid")\n\n'
                   b'class Second:\n    def parse_rows(self):\n        raise ValueError("row format is invalid")\n')
        service = diagnostics.Diagnostics(Index(tuple(source_chunks(path, content))))
        with patch.object(diagnostics, "get_llm") as provider:
            model = provider.return_value.ainvoke = AsyncMock()
            text = f'File "{path}", line 2, in parse_rows\nValueError: row format is invalid'
            answer = await service.answer(text, intent=EXPLAIN)
            self.assertIn("完整调用栈", answer)
            self.assertNotIn("源码依据", answer)
            model.assert_not_awaited()

    async def test_followup_requires_a_confirmed_release_before_listing_directories(self):
        release = Release("TE-42", REVISION, "https://example.test/releases", ("//depot/Designer/Editor",), ("使用发布包",))
        service = diagnostics.Diagnostics(fixture(release))
        with patch.object(diagnostics, "get_llm") as provider:
            provider.return_value.ainvoke = AsyncMock(return_value=NS(content='{"claims":[]}'))
            first = await service.answer(ENUM_TRACE, intent=EXPLAIN)
        question = "换到新包时工作区要跟着带上什么？"
        unknown = await service.answer(question, quoted=first, intent=DiagnosticIntent("release", use_quote=True))
        self.assertIn("还没有构建号", unknown)
        self.assertNotIn("//depot", unknown)
        missing = await service.answer(question + " 构建号：TE-99", quoted=first,
                                       intent=DiagnosticIntent("release", "TE-99", True))
        self.assertIn("没有查到构建 `TE-99` 的已核实发布记录", missing)
        known = await service.answer(question + " 构建号：TE-42", quoted=first,
                                     intent=DiagnosticIntent("release", "TE-42", True))
        self.assertIn("//depot/Designer/Editor", known)
        self.assertIn("[发布说明](https://example.test/releases)", known)
        invented = await service.answer(question + " 构建号：TE-420", quoted=first,
                                        intent=DiagnosticIntent("release", "TE-42", True))
        self.assertNotIn("//depot", invented)
        with patch.object(diagnostics, "get_llm") as provider:
            provider.return_value.ainvoke = AsyncMock(return_value=NS(content='{"claims":[]}'))
            explained = await service.answer("TE-42", quoted=first,
                                              intent=DiagnosticIntent(build="TE-42", use_quote=True))
            self.assertIn("已定位到相关源码，但还不能确认根因", explained)
            self.assertNotIn("候选原因", explained)
            self.assertNotIn("//depot", explained)

    async def test_quoted_trace_does_not_override_an_unrelated_text_route(self):
        service = NS(answer=AsyncMock())
        model = NS(ainvoke=AsyncMock(return_value=NS(content='{"route":"general","answer":"改写后的句子"}')))
        with patch.object(dialogue, "get_llm", return_value=model):
            result = await dialogue.reply_to_text("帮我把‘我下午请假’写得客气些", object(),
                                                  quoted=PARSE_TRACE, diagnostics=service)
        self.assertEqual(result, dialogue.TextReply("改写后的句子", "general"))
        service.answer.assert_not_awaited()
        payload = json.loads(model.ainvoke.await_args.args[0][-1].content)
        self.assertNotIn("private/person", payload["quoted"])
        self.assertNotIn("row format is invalid", payload["quoted"])
        system = model.ainvoke.await_args.args[0][0].content
        self.assertIn("任务工具链线索：调用栈", system)
        self.assertIn("咋办", system)

    async def test_timeout_and_unanchored_model_output_fall_back_to_checked_locations(self):
        service = diagnostics.Diagnostics(fixture())
        unverified = NS(content=json.dumps({
            "claims": [{"text": "无证据的猜测", "evidence_id": 1, "quote": "not in source"}],
        }))
        with patch.object(diagnostics, "get_llm") as provider:
            endpoint = provider.return_value.ainvoke = AsyncMock(side_effect=[TimeoutError(), unverified])
            failed = await service.answer(PARSE_TRACE, intent=EXPLAIN)
            invalid = await service.answer(PARSE_TRACE, intent=EXPLAIN)
        self.assertEqual(endpoint.await_count, 2)
        self.assertEqual(failed, invalid)
        self.assertIn("已定位到相关源码，但还不能确认根因", failed)
        self.assertNotIn("源码依据", failed)
        self.assertNotIn("无证据的猜测", failed)

    async def test_moved_line_text_and_image_cite_the_function_and_one_call(self):
        files = {
            "Datastruct/data_loader.py": b"from Scripts.export import write_rows\n\n"
                                         b"def unrelated():\n    marker = 1\n    return marker\n\n"
                                         b"def dynamic_target(raw):\n    return 'DYNAMIC_NOT_TRACED'\n\n"
                                         b"def parse_rows(raw):\n"
                                         b"    if not raw:\n        raise ValueError('row format is invalid')\n"
                                         b"    callback = dynamic_target\n"
                                         b"    return write_rows(raw) if raw else callback(raw)\n",
            "Scripts/export.py": b"def write_rows(raw):\n    return raw\n",
            "Helper/other.py": b"def write_rows(raw):\n    return 'DECOY_NOT_CALLED'\n",
        }
        calls = extract_calls(list(files.items()))
        chunks = tuple(chunk for path, data in files.items() for chunk in source_chunks(path, data))
        service = diagnostics.Diagnostics(Index(chunks, (), calls))
        moved = ('Traceback (most recent call last):\n'
                 '  File "C:/private/TaskEditorDataTools/Datastruct/data_loader.py", line 4, in parse_rows\n'
                 'ValueError: row format is invalid')
        with patch.object(dialogue, "get_llm") as text_router, patch.object(vision, "_vision_llm") as model, \
                patch.object(diagnostics, "get_llm") as provider:
            def explain(messages, **kwargs):
                payload = json.loads(messages[1].content)
                self.assertTrue(any(item["path"] == "Scripts/export.py" and item["function"] == "write_rows"
                                    for item in payload["evidence"]))
                self.assertTrue(any(item["function"] == "parse_rows" for item in payload["evidence"]))
                blob = json.dumps(payload, ensure_ascii=False)
                for hidden in ("marker = 1", "DECOY_NOT_CALLED", "DYNAMIC_NOT_TRACED", "unrelated"):
                    self.assertNotIn(hidden, blob)
                self.assertLessEqual(len(payload["evidence"]), 5)
                self.assertLessEqual(len(json.dumps(payload["evidence"], ensure_ascii=False)), 6000)
                hit = next(item for item in payload["evidence"] if item["function"] == "parse_rows")
                return NS(content=json.dumps({"claims": [
                    {"text": "空输入会在解析时触发格式异常", "evidence_id": hit["id"],
                     "quote": "row format is invalid"},
                ]}))
            provider.return_value.ainvoke = AsyncMock(side_effect=explain)
            text_router.return_value.ainvoke = AsyncMock(return_value=NS(content='{"route":"diagnostics"}'))
            text = await dialogue.reply_to_text(moved, object(), diagnostics=service)
            model.return_value.ainvoke = AsyncMock(return_value=NS(content=json.dumps({
                "visible_text": moved, "description": "报错截图",
            })))
            image = await vision.answer_images("", [("image/png", PNG)], object(), diagnostics=service)
        self.assertEqual(text.body, image)
        for part in ("报错原因：", "parse_rows", "Scripts/export.py", "write_rows"):
            self.assertIn(part, image)
        self.assertNotIn("源码依据", image)
        self.assertNotIn("快照", image)
        for hidden in ("unrelated", "DECOY_NOT_CALLED", "DYNAMIC_NOT_TRACED", "报错截图"):
            self.assertNotIn(hidden, image)

    async def test_document_advice_stays_apart_from_source_evidence(self):
        service = diagnostics.Diagnostics(fixture())
        seen = {}

        async def docs(question, history, retriever, **kwargs):
            seen["question"] = question
            seen["images"] = kwargs.get("document_images", False)
            return "先核对输入格式。\n\n来源：[手册](https://example.feishu.cn/docx/Guide)"

        retriever = NS(ainvoke=AsyncMock(), table=object())
        with patch.object(diagnostics, "rag_answer", side_effect=docs), patch.object(diagnostics, "get_llm") as provider:
            provider.return_value.ainvoke = AsyncMock(return_value=NS(content=json.dumps({"claims": [
                {"text": "空行会在解析前触发格式异常", "evidence_id": 1, "quote": "row format is invalid"},
            ]})))
            reply = await service.answer(PARSE_TRACE, intent=EXPLAIN, retriever=retriever)
        self.assertLess(reply.index("报错原因："), reply.index("操作建议："))
        self.assertIn("[手册](https://example.feishu.cn/docx/Guide)", reply)
        self.assertFalse(seen["images"])
        self.assertIn("TaskEditorDataTools 打不开", seen["question"])
        self.assertNotIn('File "', seen["question"])
        self.assertNotIn("def parse_rows", seen["question"])
        self.assertNotIn("private/person", seen["question"])

    async def test_unmatched_source_still_searches_docs_with_the_data_errors(self):
        service = diagnostics.Diagnostics(fixture())
        incident = (
            "Action 310360700 配置了服务端 Action 31，Excel字段 comment_main，单元格「第三章第三节 决裂」\n"
            "Traceback (most recent call last):\n"
            '  File "C:/private/person/missing_tool.py", line 9, in load_rows\n'
            "ValueError: cannot convert chapter title"
        )
        seen = {}

        async def docs(question, history, retriever, **kwargs):
            seen["question"] = question
            return "把该格改成数字。\n\n来源：[手册](https://example.feishu.cn/docx/Guide)"

        retriever = NS(ainvoke=AsyncMock(), table=object())
        with patch.object(diagnostics, "rag_answer", side_effect=docs), \
                patch.object(diagnostics, "get_llm") as provider:
            provider.return_value.ainvoke = AsyncMock()
            reply = await service.answer(incident, intent=EXPLAIN, retriever=retriever)
        self.assertIn("没有匹配", reply)
        self.assertIn("操作建议：", reply)
        self.assertLess(reply.index("没有匹配"), reply.index("操作建议"))
        self.assertIn("310360700", seen["question"])
        self.assertIn("comment_main", seen["question"])
        self.assertIn("第三章第三节 决裂", seen["question"])
        self.assertIn("ValueError", seen["question"])
        for hidden in ("missing_tool.py", "private/person", 'File "', "load_rows"):
            self.assertNotIn(hidden, seen["question"])
        provider.return_value.ainvoke.assert_not_awaited()
