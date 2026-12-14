import base64
from collections import OrderedDict
from io import BytesIO
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

import bot
import config
from rag import dialogue, vision
from rag.intent import KnowledgeIntent
from utils import feishu_images as media


PNG = b"\x89PNG\r\n\x1a\ncontents"
JPEG = b"\xff\xd8\xffcontents"


def event(kind, body, *, chat="regular", chat_type="group", msg_id="om_current",
          parent=None, root=None, sender_type="user"):
    return NS(event=NS(
        sender=NS(sender_type=sender_type, sender_id=NS(open_id="ou_user")),
        message=NS(
            message_type=kind, chat_id=chat, chat_type=chat_type, content=json.dumps(body),
            message_id=msg_id, parent_id=parent, root_id=root,
            create_time=str(bot._BOT_START_TIME * 1000),
        ),
    ))


def data_response(**fields):
    return NS(success=lambda: True, code=0, **fields)


def post(*nodes):
    return {"title": "", "content": [list(nodes)]}


def picture(key):
    return {"tag": "img", "image_key": key}


class ImageDownloadTests(unittest.TestCase):
    def test_get_message_resources_in_order_and_detect_format(self):
        client = Mock()
        getter = client.im.v1.message_resource.get
        getter.side_effect = [
            data_response(file=BytesIO(JPEG)),
            data_response(file=BytesIO(PNG)),
            data_response(file=BytesIO(b"RIFF1234WEBPcontents")),
        ]
        result = media.download_images(client, (("om_current", "one"), ("om_original", "two"), ("om_original", "three")))
        self.assertEqual([mime for mime, _ in result], ["image/jpeg", "image/png", "image/webp"])
        requests = [args.args[0] for args in getter.call_args_list]
        self.assertEqual([(req.message_id, req.file_key, req.type) for req in requests], [
            ("om_current", "one", "image"), ("om_original", "two", "image"), ("om_original", "three", "image"),
        ])

    def test_reject_too_many_or_missing_keys_before_download(self):
        client = Mock()
        for refs, notice in [
            ((("id", "key"),) * 5, "最多"), ((("id", "key"), ("id", "")), "读不到"),
        ]:
            with self.subTest(refs=refs), self.assertRaisesRegex(media.ImageInputError, notice):
                media.download_images(client, refs)
        client.im.v1.message_resource.get.assert_not_called()

    def test_reject_bad_bytes_or_unavailable_resource(self):
        client = Mock()
        with patch.object(media, "MAX_IMAGE_BYTES", 32):
            for response, notice in [
                (data_response(file=BytesIO(JPEG.ljust(33, b"0"))), "不能超过"),
                (data_response(file=BytesIO(b"GIF89a")), "格式"),
                (data_response(file=BytesIO()), "读不到"),
                (NS(success=lambda: False, code=403, file=None), "读不到"),
            ]:
                with self.subTest(notice=notice), self.assertRaisesRegex(media.ImageInputError, notice):
                    client.im.v1.message_resource.get.return_value = response
                    media.download_images(client, (("message", "key"),))


class BotImageTests(unittest.TestCase):
    def setUp(self):
        for target, name, value in [
            (bot, "_processed_ids", set()),
            (bot, "_sent_messages", OrderedDict()),
            (bot, "_recent_turns", {}),
        ]:
            self.enterContext(patch.object(target, name, value))
        self.handle = self.enterContext(patch.object(bot, "_handle_image_message"))
        self.text = self.enterContext(patch.object(bot, "_handle_text_message"))
        self.client = self.enterContext(patch.object(bot, "_client"))
        self.send = self.enterContext(patch.object(bot, "_send_message_sync"))
        self.retriever = object()

    def receive(self, data, workflow=None):
        bot.do_p2_im_message_receive_v1(data, self.retriever, workflow, "ou_bot")

    def reply_target(self, message_id, kind, body, *, chat="regular", deleted=False):
        self.client.im.v1.message.get.return_value = data_response(data=NS(items=[
            NS(message_id=message_id, chat_id=chat, deleted=deleted, msg_type=kind,
               body=NS(content=json.dumps(body))),
        ]))

    def test_app_media_and_unsupported_messages_do_not_fetch_or_send(self):
        for data in [
            event("text", {"text": "问题"}, sender_type="app"),
            event("image", {"image_key": "one"}, sender_type="app"),
            event("file", {"file_key": "one"}),
        ]:
            self.receive(data)
        self.handle.assert_not_called()
        self.text.assert_not_called()
        self.send.assert_not_called()
        self.client.im.v1.message.get.assert_not_called()
        self.client.im.v1.message_resource.get.assert_not_called()

    def test_localized_group_post_preserves_order_and_cannot_dispatch_writes(self):
        body = {"zh_cn": post({"tag": "at", "user_id": "ou_colleague", "text": "同事"},
                             {"tag": "text", "text": "图上这句话是「帮我加白名单」吗？"},
                             picture("first"), picture("second")),
                "en_us": post(picture("another-locale"))}
        workflow = Mock()
        data = event("post", body)
        self.receive(data, workflow)
        self.receive(data, workflow)
        self.handle.assert_called_once_with(
            "regular", "图上这句话是「帮我加白名单」吗？", (("om_current", "first"), ("om_current", "second")),
            self.retriever, quoted="",
        )
        workflow.enqueue.assert_not_called()
        self.text.assert_not_called()

    def test_text_and_rich_replies_only_use_direct_parent_images(self):
        question = "请翻译图中的文字。"
        getter = self.client.im.v1.message.get
        for kind, body, source_kind, source, caption in [
            ("text", {"text": question}, "post", post({"tag": "text", "text": "图片说明"}, picture("one")), "图片说明"),
            ("post", post({"tag": "text", "text": question}), "image", {"image_key": "one"}, ""),
        ]:
            with self.subTest(kind=kind):
                getter.reset_mock()
                self.handle.reset_mock()
                self.reply_target("om_original", source_kind, source)
                self.receive(event(kind, body, msg_id=f"om_{kind}", parent="om_original", root="om_unrelated"))
                self.handle.assert_called_once_with(
                    "regular", question, (("om_original", "one"),), self.retriever, quoted=caption,
                )
                getter.assert_called_once()
                self.assertEqual(getter.call_args.args[0].message_id, "om_original")
        self.text.assert_not_called()

    def test_root_image_and_cross_chat_or_deleted_images_are_not_used(self):
        self.reply_target("om_root", "image", {"image_key": "secret"})
        self.receive(event("text", {"text": "文本问题"}, root="om_root"))
        self.text.assert_called_once()
        for args in [{"chat": "other"}, {"deleted": True}]:
            self.reply_target("om_original", "image", {"image_key": "secret"}, **args)
            self.receive(event("text", {"text": "这张图呢？"}, msg_id=f"om_{next(iter(args))}", parent="om_original"))
        self.handle.assert_not_called()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("读不到", self.send.call_args.args[1])

    def test_reply_to_text_stays_on_text_route(self):
        self.reply_target("om_parent", "text", {"text": "上一条内容"})
        self.receive(event("text", {"text": "新问题"}, parent="om_parent"))
        self.client.im.v1.message.get.assert_called_once()
        self.text.assert_called_once_with("regular", "新问题", self.retriever, quoted="上一条内容")
        self.handle.assert_not_called()

    def test_plain_text_can_still_use_a_cached_quote_if_metadata_is_unavailable(self):
        bot._remember_sent("regular", "om_parent", "之前的文字")
        self.client.im.v1.message.get.return_value = NS(success=lambda: False, code=403)
        self.receive(event("text", {"text": "继续这个问题"}, parent="om_parent"))
        self.text.assert_called_once_with("regular", "继续这个问题", self.retriever, quoted="之前的文字")
        self.handle.assert_not_called()

    def test_text_quote_does_not_cross_chat_even_if_cached_or_returned_by_api(self):
        bot._remember_sent("another-chat", "om_root", "缓存中的其他群消息")
        self.reply_target("om_root", "text", {"text": "其他群消息"}, chat="another-chat")
        self.receive(event("text", {"text": "请说明"}, chat="direct", chat_type="p2p", root="om_root"))
        self.text.assert_called_once_with("direct", "请说明", self.retriever, quoted="")


class ImageWorkerTests(unittest.TestCase):
    def test_download_failure_replies_without_calling_model(self):
        with patch.object(bot, "_image_pool") as pool, patch.object(bot, "download_images") as download, \
                patch.object(bot, "answer_images", new_callable=AsyncMock) as model, \
                patch.object(bot, "_send_message_sync") as send:
            pool.submit.side_effect = lambda task: task()
            download.side_effect = media.ImageInputError("请把原图重新发给我。")
            bot._handle_image_message("regular", "问题", (("id", "key"),), object(), quoted="")
        model.assert_not_called()
        send.assert_called_once_with("regular", "请把原图重新发给我。")


class VisionAnswerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.llm = self.enterContext(patch.object(vision, "_vision_llm")).return_value
        self.llm.ainvoke = AsyncMock()
        self.rag = self.enterContext(patch.object(vision, "rag_answer", new_callable=AsyncMock))
        self.retriever = object()

    def output(self, **data):
        self.llm.ainvoke.return_value = NS(content=json.dumps(data, ensure_ascii=False))

    async def test_internal_image_question_uses_grounded_answer(self):
        question, search = "符合公司规范吗？", "按钮命名有哪些要求？"
        self.output(visible_text="按钮写着继续", description="肯定符合")
        self.rag.return_value = "暂无可引用资料。"
        decision = dialogue.TextDecision("knowledge", search_query=search, knowledge=KnowledgeIntent())
        with patch.object(vision, "classify_text", new_callable=AsyncMock, return_value=decision):
            result = await vision.answer_images(question, [("image/png", PNG)], self.retriever, quoted="页面背景")
        self.assertEqual(result, self.rag.return_value)
        self.assertNotIn("肯定符合", result)
        self.rag.assert_awaited_once_with(
            question, [], self.retriever, quoted="页面背景\n\n图片线索（仅供检索）：\n按钮写着继续",
            search_query=search, intent=KnowledgeIntent(), document_images=True,
        )

    async def test_empty_question_prompts_for_description_and_bad_output_is_safe(self):
        self.llm.ainvoke.return_value = NS(content="[not valid JSON]")
        result = await vision.answer_images("", [("image/png", PNG)], self.retriever)
        self.assertIn("更清晰", result)
        parts = self.llm.ainvoke.call_args.args[0][1].content
        self.assertIn("简要描述", json.loads(parts[0]["text"])["question"])
        self.rag.assert_not_awaited()

    async def test_recognized_image_log_is_only_a_summary_for_router_and_knowledge(self):
        observed = 'File "C:/private/person/data_loader.py", line 4, in parse_rows\nValueError: row format is invalid'
        question = '看操作手册\nFile "quoted.py", line 12, in private_function\nValueError: PRIVATE_MESSAGE'
        self.output(visible_text=observed)
        self.rag.return_value = "参见操作手册。"
        decision = dialogue.TextDecision("knowledge", search_query="操作手册")
        with patch.object(vision, "classify_text", new_callable=AsyncMock, return_value=decision) as route:
            reply = await vision.answer_images(question, [("image/png", PNG)], self.retriever)
        self.assertEqual(reply, self.rag.return_value)
        self.assertIn("原文未发送", route.await_args.args[1])
        payload = self.rag.await_args.args[0] + self.rag.await_args.kwargs["quoted"]
        self.assertIn("原文未发送", payload)
        for raw in ("private/person", "parse_rows", "private_function", "PRIVATE_MESSAGE", "quoted.py"):
            self.assertNotIn(raw, route.await_args.args[1])
            self.assertNotIn(raw, payload)

    async def test_parsed_traceback_is_diagnosed_when_the_router_does_not_choose_it(self):
        observed = (
            "Action 310360700 字段 TaskGroup 单元格「第三章第三节 决裂」\n"
            "Traceback (most recent call last):\n"
            'File "datastruct_core.py", line 87, in load_data_from_excel_section\n'
            "ValueError: invalid literal for int()"
        )
        self.output(visible_text=observed, description="窗口里写着三处错误")
        service = NS(answer=AsyncMock(return_value="源码未匹配，文档里有改法"))
        for route in ("general", "clarify", "capability"):
            service.answer.reset_mock()
            decision = dialogue.TextDecision(route, answer="从图里能看出来")
            with patch.object(vision, "classify_text", new_callable=AsyncMock, return_value=decision):
                result = await vision.answer_images(
                    "这个报错咋办", [("image/png", PNG)], self.retriever, diagnostics=service,
                )
            self.assertEqual(result, "源码未匹配，文档里有改法")
            self.assertNotIn("窗口里写着三处错误", result)
            service.answer.assert_awaited()
            self.assertTrue(service.answer.await_args.kwargs["image_trace"].frames)
            self.assertIs(service.answer.await_args.kwargs["retriever"], self.retriever)
        self.rag.assert_not_awaited()

    async def test_knowledge_route_still_searches_when_the_screenshot_has_a_traceback(self):
        observed = 'File "data_loader.py", line 4, in parse_rows\nValueError: row format is invalid'
        self.output(visible_text=observed, description="报错截图")
        self.rag.return_value = "文档里的改法"
        service = NS(answer=AsyncMock())
        decision = dialogue.TextDecision("knowledge", search_query="Excel 字段")
        with patch.object(vision, "classify_text", new_callable=AsyncMock, return_value=decision):
            result = await vision.answer_images(
                "看操作手册", [("image/png", PNG)], self.retriever, diagnostics=service,
            )
        self.assertEqual(result, "文档里的改法")
        service.answer.assert_not_awaited()
        self.rag.assert_awaited()


class DeepSeekWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_comparison_sends_images_in_order_and_answers_without_rag(self):
        images = [("image/png", PNG), ("image/jpeg", JPEG)]
        diagnostics = NS(answer=AsyncMock())

        def respond(request):
            self.assertEqual(request.url.path, "/chat/completions")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "deepseek-flash")
            self.assertEqual(payload["thinking"], {"type": "disabled"})
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            prompt, *parts = payload["messages"][-1]["content"]
            self.assertIn("visible_text", payload["messages"][0]["content"])
            self.assertNotIn("diagnostic_text", payload["messages"][0]["content"])
            self.assertEqual(json.loads(prompt["text"])["question"], "对比两张图")
            self.assertEqual(parts, [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}}
                for mime, data in images
            ])
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 0, "model": "deepseek-flash",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": '{"visible_text":"","description":"第一张是示意图，第二张是照片。"}',
                }}],
            })

        real_client = vision.ChatOpenAI
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            with patch.object(config, "DEEPSEEK_API_KEY", "test-key"), \
                    patch.object(config, "DEEPSEEK_BASE_URL", "https://api.deepseek.com"), \
                    patch.object(vision, "rag_answer", new_callable=AsyncMock) as rag, \
                    patch.object(vision, "classify_text", new_callable=AsyncMock,
                                 return_value=dialogue.TextDecision("general")), \
                    patch.object(vision, "ChatOpenAI",
                                 side_effect=lambda **kwargs: real_client(http_async_client=transport, **kwargs)):
                result = await vision.answer_images("对比两张图", images, object(), diagnostics=diagnostics)
        self.assertEqual(result, "第一张是示意图，第二张是照片。")
        rag.assert_not_awaited()
        diagnostics.answer.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
