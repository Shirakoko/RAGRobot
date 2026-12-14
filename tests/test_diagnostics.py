from collections import OrderedDict
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import bot
from rag import diagnostics, dialogue, vision
from rag.diagnostic_index import (Call, Index, Release, build_index, default_ref, extract_calls,
                                 load_index, source_chunks, source_repo, sync_decision)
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
            (repo / "Scripts").mkdir()
            (repo / "FutureLib").mkdir()
            (repo / "Tests").mkdir()
            (repo / "build").mkdir()
            source = repo / "Datastruct" / "schema.py"
            source.write_text("import enum\nfrom Scripts.export import write_rows\n\n"
                              "class ETaskVersion(enum.Enum):\n    V9_9 = '9.9'\n\n"
                              "def publish(raw):\n    return write_rows(raw)\n\n"
                              "api_key = (\n    'DEMO_KEY_NOT_FOR_EXPORT'\n)\n", encoding="utf-8")
            (repo / "Scripts" / "export.py").write_text("def write_rows(raw):\n    return raw\n", encoding="utf-8")
            (repo / "FutureLib" / "tool.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            (repo / "Tests" / "test_schema.py").write_text("def test_hidden():\n    return 'TEST_SHOULD_NOT_INDEX'\n",
                                                          encoding="utf-8")
            (repo / "build" / "generated.py").write_text("BUILD_SHOULD_NOT_INDEX = True\n", encoding="utf-8")
            (repo / "setup.py").write_text("SETUP_SHOULD_NOT_INDEX = True\n", encoding="utf-8")
            (repo / "Datastruct" / "config.py").write_text("SETTINGS_SHOULD_NOT_INDEX = True\n", encoding="utf-8")
            (repo / "config.yaml").write_text("key: no\n", encoding="utf-8")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false",
                "commit", "-qm", "test fixture")
            source.write_text("different_dirty_content = 1\n", encoding="utf-8")
            output = repo / "active.json"
            index = build_index(repo, "HEAD", output)
            self.assertEqual(index.revision, git("rev-parse", "HEAD").decode().strip())
            self.assertEqual({c.path for c in index.chunks},
                             {"Datastruct/schema.py", "Scripts/export.py", "FutureLib/tool.py"})
            self.assertIn(Call("Datastruct/schema.py", "publish", "Scripts/export.py", "write_rows"), index.calls)
            self.assertTrue(any("9.9" in c.text for c in index.chunks))
            snapshot = output.read_text(encoding="utf-8")
            for forbidden in ("DEMO_KEY_NOT_FOR_EXPORT", "SETTINGS_SHOULD_NOT_INDEX", "different_dirty_content",
                              "TEST_SHOULD_NOT_INDEX", "BUILD_SHOULD_NOT_INDEX", "SETUP_SHOULD_NOT_INDEX"):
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
            (repo / "FutureLib" / "broken.py").write_text("def (\n", encoding="utf-8")
            git("add", "FutureLib/broken.py")
            git("-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false",
                "commit", "-qm", "broken")
            with self.assertRaises(SyntaxError):
                build_index(repo, "HEAD", output)
            self.assertEqual(output.read_bytes(), valid)

    def test_default_branch_is_indexed_when_the_checkout_has_moved(self):
        with tempfile.TemporaryDirectory() as work, patch.dict("os.environ", {"GIT_CONFIG_COUNT": "0"}):
            repo = Path(work).resolve()

            def git(*args):
                process = subprocess.run(["git", *args], cwd=repo, capture_output=True)
                self.assertEqual(process.returncode, 0, process.stderr.decode(errors="replace"))

            git("init", "-b", "main", "--template=", "-q")
            (repo / "Scripts").mkdir()
            (repo / "Scripts" / "export.py").write_text("def write_rows(raw):\n    return raw\n", encoding="utf-8")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false",
                "commit", "-qm", "main")
            git("checkout", "-b", "feature", "-q")
            (repo / "Scripts" / "export.py").unlink()
            (repo / "feature_only.py").write_text("def feature():\n    return 0\n", encoding="utf-8")
            git("add", "-A")
            git("-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false",
                "commit", "-qm", "feature")
            git("update-ref", "refs/remotes/origin/main", "main")
            git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
            output = repo / "active.json"
            self.assertEqual(default_ref(repo), "origin/main")
            index = build_index(repo, default_ref(repo), output)
            paths = {chunk.path for chunk in index.chunks}
            self.assertIn("Scripts/export.py", paths)
            self.assertNotIn("feature_only.py", paths)

    def test_static_calls_cross_directories_and_skip_ambiguous_or_dynamic_names(self):
        direct = {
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
        calls = extract_calls(list(direct.items()))
        self.assertEqual(calls, (Call("Datastruct/data_loader.py", "parse_rows", "Scripts/export.py", "write_rows"),))
        cased = [
            ("datastruct/data_task.py", b"from Helper.logger import emit\n\ndef load(raw):\n    return emit(raw)\n"),
            ("helper/logger.py", b"def emit(raw):\n    return raw\n"),
        ]
        self.assertEqual(extract_calls(cased),
                         (Call("datastruct/data_task.py", "load", "helper/logger.py", "emit"),))
        ambiguous = [
            ("Datastruct/data_task.py", b"from Helper.logger import emit\n\ndef load(raw):\n    return emit(raw)\n"),
            ("Helper/logger.py", b"def emit(raw):\n    return raw\n"),
            ("helper/logger.py", b"def emit(raw):\n    return raw\n"),
        ]
        self.assertEqual(extract_calls(ambiguous), ())
        method = [("Datastruct/task.py", b"class Task:\n    def save(self):\n        return self.write()\n"
                                         b"    def write(self):\n        return 1\n")]
        self.assertEqual(extract_calls(method),
                         (Call("Datastruct/task.py", "Task.save", "Datastruct/task.py", "Task.write"),))
        alias = [
            ("Scripts/generate_level_action.py",
             b"from Scripts import generate_client_level_action as client_generator\n\n"
             b"def main():\n    return client_generator.load_action_catalog()\n"),
            ("Scripts/generate_client_level_action.py", b"def load_action_catalog():\n    return []\n"),
        ]
        self.assertEqual(extract_calls(alias), (
            Call("Scripts/generate_level_action.py", "main", "Scripts/generate_client_level_action.py",
                 "load_action_catalog"),
        ))

    def test_schema_one_snapshot_loads_without_call_tracing(self):
        chunk = source_chunks("Datastruct/data_loader.py",
                              b"def parse_rows(raw):\n    raise ValueError('row format is invalid')\n")[0]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "active.json"
            path.write_text(json.dumps({"schema": 1, "revision": REVISION, "chunks": [asdict(chunk)],
                                        "releases": []}), encoding="utf-8")
            index = load_index(path)
        self.assertEqual(index.calls, ())
        self.assertEqual(index.callees, {})

    def test_sync_decision_publishes_only_a_different_commit(self):
        other = "cd" * 20
        self.assertEqual(sync_decision(REVISION, REVISION), "skip")
        self.assertEqual(sync_decision(REVISION, "missing"), "publish")
        self.assertEqual(sync_decision(REVISION, other), "publish")
        with self.assertRaises(ValueError):
            sync_decision(REVISION, "not-a-commit")
        self.assertIsNone(source_repo(r"C:\no\such\task-editor"))

    def test_knowledge_archive_does_not_carry_the_diagnostic_snapshot(self):
        script = Path("deploy/upload_knowledge.ps1").read_text(encoding="utf-8")
        pack = script.split("tar.exe", 1)[1].split("\n", 1)[0]
        self.assertIn("feishu_sources.json", pack)
        self.assertNotIn("diagnostic", pack.lower())
        self.assertIn("sync-decision", script)
        self.assertIn("already matches this commit", script)
        self.assertIn("was not changed", script)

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
        self.assertIn("完整调用栈", unknown)
        blurred = await service.answer("又卡在启动画面了", intent=EXPLAIN)
        self.assertIn("完整调用栈", blurred)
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
        self.assertIn("完整调用栈", answer)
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
        service = diagnostics.Diagnostics(Index(REVISION, chunks, (), calls))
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
        for part in ("当前源码中的候选原因", "parse_rows", "Scripts/export.py", "write_rows",
                     "data_loader.py:", "现场版本未确认", REVISION[:12]):
            self.assertIn(part, image)
        for hidden in ("unrelated", "DECOY_NOT_CALLED", "DYNAMIC_NOT_TRACED", "报错截图"):
            self.assertNotIn(hidden, image)

    async def test_document_advice_stays_apart_from_source_evidence(self):
        service = diagnostics.Diagnostics(fixture())
        seen = {}

        async def docs(question, history, retriever, **kwargs):
            seen["question"] = question
            return "先核对输入格式。\n\n来源：[手册](https://example.feishu.cn/docx/Guide)"

        retriever = NS(ainvoke=AsyncMock(), table=object())
        with patch.object(diagnostics, "rag_answer", side_effect=docs), patch.object(diagnostics, "get_llm") as provider:
            provider.return_value.ainvoke = AsyncMock(return_value=NS(content=json.dumps({"claims": [
                {"text": "空行会在解析前触发格式异常", "evidence_id": 1, "quote": "row format is invalid"},
            ]})))
            reply = await service.answer(PARSE_TRACE, intent=EXPLAIN, retriever=retriever)
        self.assertLess(reply.index("当前源码中的候选原因"), reply.index("操作建议（飞书文档）"))
        self.assertIn("[手册](https://example.feishu.cn/docx/Guide)", reply)
        self.assertNotIn('File "', seen["question"])
        self.assertNotIn("def parse_rows", seen["question"])
        self.assertNotIn("private/person", seen["question"])

    async def test_ordinary_question_does_not_search_source(self):
        service = diagnostics.Diagnostics(fixture())
        model = NS(ainvoke=AsyncMock(return_value=NS(content=json.dumps({
            "route": "knowledge", "answer": "", "search_query": "请假流程",
            "intent": {"mode": "fact", "rule_scope": "", "name_list": "", "detailed": False, "action": None},
        }))))
        with patch.object(dialogue, "get_llm", return_value=model), \
                patch.object(dialogue, "rag_answer", new_callable=AsyncMock, return_value="按文档办理。") as rag, \
                patch.object(diagnostics, "select_evidence", wraps=diagnostics.select_evidence) as evidence:
            result = await dialogue.reply_to_text("请假流程是什么？", object(), diagnostics=service)
        self.assertEqual((result.route, result.body), ("knowledge", "按文档办理。"))
        evidence.assert_not_called()
        rag.assert_awaited()

    async def test_missing_index_still_answers_from_feishu(self):
        service = diagnostics.Diagnostics(None)
        model = NS(ainvoke=AsyncMock(return_value=NS(content=json.dumps({
            "route": "knowledge", "answer": "", "search_query": "",
            "intent": {"mode": "fact", "rule_scope": "", "name_list": "", "detailed": False, "action": None},
        }))))
        with patch.object(dialogue, "get_llm", return_value=model), \
                patch.object(dialogue, "rag_answer", new_callable=AsyncMock, return_value="文档里的规则。"):
            result = await dialogue.reply_to_text("Action 47 怎么配？", object(), diagnostics=service)
        self.assertEqual(result.body, "文档里的规则。")
        self.assertEqual(result.route, "knowledge")

    async def test_mismatched_build_does_not_infer_sync_directories(self):
        other = "cd" * 20
        release = Release("TE-7", other, "https://example.test/r", (), ())
        chunks = tuple(source_chunks(
            "Datastruct/schema.py",
            b"SYNC_PATH = '//depot/FromSourceOnly'\n\ndef publish():\n    return SYNC_PATH\n",
        ))
        service = diagnostics.Diagnostics(Index(REVISION, chunks, (release,)))
        answer = await service.answer("要同步哪些目录？构建号：TE-7",
                                      intent=DiagnosticIntent("release", "TE-7", True))
        self.assertIn("不一致", answer)
        self.assertIn("不能从源码推断", answer)
        self.assertNotIn("FromSourceOnly", answer)
        self.assertNotIn("//depot", answer)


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
