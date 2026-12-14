from collections import OrderedDict
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import bot
from rag import diagnostics, dialogue, vision
from rag.diagnostic_index import Index, Release, build_index, load_index, source_chunks
from rag.intent import DiagnosticIntent
from tests.test_vision import PNG, event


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
    return Index(REVISION, tuple(chunk for path, data in SOURCES.items() for chunk in source_chunks(path, data)), releases)


class IndexTests(unittest.TestCase):
    def test_build_uses_git_objects_and_filters_configs_and_embedded_credentials(self):
        with tempfile.TemporaryDirectory() as work, patch.dict("os.environ", {"GIT_CONFIG_COUNT": "0"}):
            repo = Path(work).resolve()

            def git(*args):
                process = subprocess.run(["git", *args], cwd=repo, capture_output=True)
                self.assertEqual(process.returncode, 0, process.stderr.decode(errors="replace"))
                return process.stdout

            git("init", "--template=", "-q")
            (repo / "Datastruct").mkdir()
            source = repo / "Datastruct" / "schema.py"
            source.write_text("import enum\n\nclass ETaskVersion(enum.Enum):\n    V9_9 = '9.9'\n\n"
                              "api_key = (\n    'DEMO_KEY_NOT_FOR_EXPORT'\n)\n", encoding="utf-8")
            (repo / "Datastruct" / "config.py").write_text("SETTINGS_SHOULD_NOT_INDEX = True\n", encoding="utf-8")
            (repo / "config.yaml").write_text("key: no\n", encoding="utf-8")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false",
                "commit", "-qm", "test fixture")
            source.write_text("different_dirty_content = 1\n", encoding="utf-8")
            output = repo / "active.json"
            index = build_index(repo, "HEAD", output)
            self.assertEqual(index.revision, git("rev-parse", "HEAD").decode().strip())
            self.assertEqual({c.path for c in index.chunks}, {"Datastruct/schema.py"})
            self.assertTrue(any("9.9" in c.text for c in index.chunks))
            snapshot = output.read_text(encoding="utf-8")
            for forbidden in ("DEMO_KEY_NOT_FOR_EXPORT", "SETTINGS_SHOULD_NOT_INDEX", "different_dirty_content"):
                self.assertNotIn(forbidden, snapshot)
            self.assertEqual(load_index(output).chunks, index.chunks)
            releases = repo / "releases.json"
            record = {"build": "build-42", "revision": index.revision, "url": "https://example.test/release",
                      "directories": ["//depot/Editor"], "steps": ["使用发布包里的入口"]}
            releases.write_text(json.dumps([record]), encoding="utf-8")
            self.assertEqual(build_index(repo, "HEAD", output, releases).releases["build-42"].build, "build-42")
            valid = output.read_bytes()
            releases.write_text(json.dumps([record, record]), encoding="utf-8")
            with self.assertRaises(ValueError):
                build_index(repo, "HEAD", output, releases)
            self.assertEqual(output.read_bytes(), valid)

    def test_do_not_send_a_whole_source_file_even_when_it_matches(self):
        chunks = source_chunks("Datastruct/tiny.py", b"def run(): raise ValueError('example error string')\n")
        index = Index(REVISION, tuple(chunks), ())
        trace = diagnostics.parse_trace('File "Datastruct/tiny.py", line 1, in run\nValueError: example error string')
        self.assertEqual(diagnostics.evidence_for(index, trace), [])

    def test_missing_and_corrupt_indices_do_not_abort_bot_initialization(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "active.json"
            self.assertIsNone(diagnostics.Diagnostics.open(path).index)
            path.write_text('{"schema":1,"chunks":[]}', encoding="utf-8")
            self.assertIsNone(diagnostics.Diagnostics.open(path).index)


class AnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_and_image_send_same_general_pipeline_evidence_before_existing_routes(self):
        service = diagnostics.Diagnostics(fixture())
        with patch.object(dialogue, "get_llm") as text_router, patch.object(vision, "_vision_llm") as model, \
                patch.object(diagnostics, "get_llm") as provider, \
                patch.object(vision, "rag_answer", new_callable=AsyncMock) as rag:
            def explain(messages, **kwargs):
                payload = json.loads(messages[1].content)
                member = next(r for r in payload["evidence"] if 'V9_9 = "9.9"' in r["code"])
                field = next(r for r in payload["evidence"] if "JsonDefineStringEnum" in r["code"])
                self.assertFalse(any(frame["path"].rsplit("/", 1)[-1] in {"enum.py", "_core.py"}
                                     for frame in payload.get("frames", [])))
                return NS(content=json.dumps({"claims": [
                    {"text": "索引源码包含 9.9", "evidence_id": member["id"],
                     "quote": 'V1_0 = "1.0"\n    V9_9 = "9.9"'},
                    {"text": "PioneerVersion 使用这个枚举，核对实际运行包中的枚举定义",
                     "evidence_id": field["id"], "quote": "JsonDefineStringEnum"},
                ]}))
            ds = provider.return_value.ainvoke = AsyncMock(side_effect=explain)
            text_router.return_value.ainvoke = AsyncMock(return_value=NS(content='{"route":"diagnostics"}'))
            text = await dialogue.reply_to_text(ENUM_TRACE, object(), diagnostics=service)
            endpoint = AsyncMock(return_value=NS(content=json.dumps({
                "visible_text": ENUM_TRACE, "description": "修改版本号",
            })))
            model.return_value.ainvoke = endpoint
            image = await vision.answer_images("", [("image/png", PNG)], object(), diagnostics=service)
        self.assertEqual(text.route, "diagnostics")
        self.assertEqual(text.body, image)
        self.assertEqual(ds.await_count, 2)
        for part in ("包含 9.9", "PioneerVersion 使用这个枚举", "核对实际运行包", "构建号是多少", "datastruct/_enum.py"):
            self.assertIn(part, image)
        self.assertNotIn("修改版本号", image)
        self.assertEqual(text_router.return_value.ainvoke.await_count, 2)
        payload = json.loads(text_router.return_value.ainvoke.await_args_list[0].args[0][-1].content)
        self.assertIn("ValueError", payload["question"])
        self.assertNotIn("PioneerVersion", payload["question"])
        self.assertNotIn("_core.py", payload["question"])
        rag.assert_not_awaited()

    async def test_followup_requires_a_confirmed_release_before_listing_directories(self):
        release = Release("TE-42", REVISION, "https://example.test/releases", ("//depot/Designer/Editor",), ("使用发布包",))
        service = diagnostics.Diagnostics(fixture(release))
        with patch.object(diagnostics, "get_llm") as provider:
            provider.return_value.ainvoke = AsyncMock(return_value=NS(content='{"claims":[]}'))
            first = await service.answer(ENUM_TRACE, intent=EXPLAIN)
        question = "换到新包时工作区要跟着带上什么？"
        unknown = await service.answer(question, quoted=first, intent=DiagnosticIntent("release", use_quote=True))
        self.assertIn("需要先确认构建号", unknown)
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
            self.assertIn("实际启动", await service.answer("TE-42", quoted=first,
                                                        intent=DiagnosticIntent(build="TE-42", use_quote=True)))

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

    async def test_no_match_and_unreadable_do_not_guess(self):
        service = diagnostics.Diagnostics(fixture())
        with patch.object(diagnostics, "get_llm") as provider:
            provider.return_value.ainvoke = AsyncMock(return_value=NS(content='{"terms":["not_in_index"]}'))
            unknown = await service.answer("任务编辑器报错\nValueError: non-indexed custom failure", intent=EXPLAIN)
        provider.return_value.ainvoke.assert_not_awaited()
        self.assertIn("没有匹配", unknown)
        self.assertIn("完整报错", unknown)
        blurred = await service.answer("又卡在启动画面了", intent=EXPLAIN)
        self.assertIn("完整报错", blurred)
        unavailable = await diagnostics.Diagnostics(None).answer(ENUM_TRACE, intent=EXPLAIN)
        self.assertIn("索引暂不可用", unavailable)

    async def test_unrelated_error_asks_for_the_log_without_inventing_search_terms(self):
        service = diagnostics.Diagnostics(fixture())
        incident = "RuntimeError: task processing failed"
        with patch.object(diagnostics, "get_llm") as provider:
            endpoint = provider.return_value.ainvoke = AsyncMock(return_value=NS(content=json.dumps(
                {"claims": [{"text": "空输入会触发格式异常", "evidence_id": 1, "quote": "row format is invalid"}]})))
            answer = await service.answer(incident, intent=EXPLAIN)
        endpoint.assert_not_awaited()
        self.assertIn("没有匹配", answer)
        self.assertIn("完整报错", answer)
        self.assertNotIn("空输入会触发格式异常", answer)

    async def test_bounded_generic_analysis_and_checked_model_references(self):
        service = diagnostics.Diagnostics(fixture())
        valid = {"claims": [
            {"text": "空行会在解析前触发格式异常", "evidence_id": 1, "quote": "row format is invalid"},
            {"text": "这里有另一个原因", "evidence_id": 99, "quote": "no such evidence"},
        ]}
        with patch.object(diagnostics, "get_llm") as provider:
            model = provider.return_value.ainvoke = AsyncMock(return_value=NS(content=json.dumps(valid)))
            answer = await service.answer(PARSE_TRACE, intent=EXPLAIN)
        self.assertIn("空行会在解析前触发格式异常 [1]", answer)
        self.assertIn("data_loader.py:", answer)
        self.assertNotIn("另一个原因", answer)
        payload = json.loads(model.call_args.args[0][1].content)
        self.assertLessEqual(len(payload["evidence"]), 5)
        self.assertLessEqual(len(json.dumps(payload["evidence"], ensure_ascii=False)), 6000)
        self.assertNotIn("private/person", json.dumps(payload))
        self.assertNotIn("Traceback", json.dumps(payload))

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
        self.assertIn("data_loader.py", failed)
        self.assertNotIn("无证据的猜测", failed)


class ConversationTests(unittest.TestCase):
    def test_group_and_private_messages_dispatch_text_and_images_with_diagnostics(self):
        service = diagnostics.Diagnostics(fixture())
        retriever = object()
        with patch.object(bot, "_processed_ids", set()), patch.object(bot, "_sent_messages", OrderedDict()), \
                patch.object(bot, "_recent_turns", {}), patch.object(bot, "_handle_text_message") as text, \
                patch.object(bot, "_handle_image_message") as image:
            for chat, kind in (("regular", "group"), ("direct", "p2p")):
                with self.subTest(chat_type=kind):
                    text.reset_mock()
                    image.reset_mock()
                    image_id = f"om_image_{chat}"
                    bot.do_p2_im_message_receive_v1(
                        event("text", {"text": "问题"}, chat=chat, chat_type=kind, msg_id=f"om_text_{chat}"),
                        retriever, diagnostics=service,
                    )
                    bot.do_p2_im_message_receive_v1(
                        event("image", {"image_key": "test"}, chat=chat, chat_type=kind, msg_id=image_id),
                        retriever, diagnostics=service,
                    )
                    text.assert_called_once_with(chat, "问题", retriever, quoted="", diagnostics=service)
                    image.assert_called_once_with(
                        chat, "", ((image_id, "test"),), retriever, quoted="", diagnostics=service,
                    )
