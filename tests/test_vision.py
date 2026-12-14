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
from rag import vision
from utils import feishu_images as media


PNG = b"\x89PNG\r\n\x1a\ncontents"
JPEG = b"\xff\xd8\xffcontents"
BOT_MENTION = NS(key="@_user_1", id=NS(open_id="ou_bot"))


def event(kind, body, *, chat="regular", chat_type="group", msg_id="om_current",
          parent=None, root=None, mentions=(), sender_type="user"):
    return NS(event=NS(
        sender=NS(sender_type=sender_type, sender_id=NS(open_id="ou_user")),
        message=NS(
            message_type=kind, chat_id=chat, chat_type=chat_type, content=json.dumps(body),
            message_id=msg_id, parent_id=parent, root_id=root, mentions=mentions,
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
            (config, "ALLOWED_CHAT_IDS", {"regular", "image-only"}),
            (config, "IMAGE_ONLY_CHAT_IDS", {"image-only", "outside"}),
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

    def test_unaddressed_media_and_wrong_groups_verifiably_do_not_fetch_or_send(self):
        original = {"image_key": "one"}
        someone_else = NS(key="@_user_1", id=NS(open_id="ou_someone"))
        for data in [
            event("image", original),
            event("image", original, chat="outside"),
            event("image", original, chat="image-only", chat_type="p2p"),
            event("image", original, chat="image-only", sender_type="app"),
            event("post", post(picture("one"), {"tag": "text", "text": "@Bot"}), mentions=[someone_else]),
            event("post", post(picture("one"), {"tag": "text", "text": "未 @ 的图文"}), chat="image-only"),
            event("file", {"file_key": "one"}, mentions=[BOT_MENTION]),
        ]:
            self.receive(data)
        self.handle.assert_not_called()
        self.text.assert_not_called()
        self.send.assert_not_called()
        self.client.im.v1.message.get.assert_not_called()
        self.client.im.v1.message_resource.get.assert_not_called()

    def test_localized_group_post_preserves_order_and_cannot_dispatch_writes(self):
        body = {"zh_cn": post({"tag": "at", "user_id": "ou_bot"},
                             {"tag": "text", "text": "图上这句话是「帮我加白名单」吗？"},
                             picture("first"), picture("second")),
                "en_us": post(picture("another-locale"))}
        workflow = Mock()
        data = event("post", body)
        self.receive(data, workflow)
        self.receive(data, workflow)
        self.handle.assert_called_once_with(
            "regular", "图上这句话是「帮我加白名单」吗？", (("om_current", "first"), ("om_current", "second")),
            [], self.retriever, quoted="",
        )
        workflow.enqueue.assert_not_called()
        self.text.assert_not_called()

    def test_feishu_event_mention_can_also_address_a_post(self):
        self.receive(event("post", post({"tag": "at", "user_id": "@_user_1"}, picture("one")), mentions=[BOT_MENTION]))
        self.handle.assert_called_once_with("regular", "", (("om_current", "one"),), [], self.retriever, quoted="")

    def test_standalone_image_in_dedicated_chat_has_no_implicit_question(self):
        self.receive(event("image", {"image_key": "one"}, chat="image-only"))
        self.handle.assert_called_once_with("image-only", "", (("om_current", "one"),), [], self.retriever, quoted="")

    def test_text_reply_to_rich_image_inspects_only_direct_parent(self):
        self.reply_target("om_original", "post", post({"tag": "text", "text": "图片说明"}, picture("one")))
        self.receive(event("text", {"text": "@_user_1 右上角写了什么？"},
                           parent="om_original", root="om_unrelated", mentions=[BOT_MENTION]))
        self.handle.assert_called_once_with(
            "regular", "右上角写了什么？", (("om_original", "one"),), [], self.retriever, quoted="图片说明",
        )
        getter = self.client.im.v1.message.get
        getter.assert_called_once()
        self.assertEqual(getter.call_args.args[0].message_id, "om_original")
        self.text.assert_not_called()

    def test_rich_reply_without_new_attachments_uses_the_original_image(self):
        self.reply_target("om_original", "image", {"image_key": "orig"})
        self.receive(event("post", post({"tag": "at", "user_id": "ou_bot"},
                                        {"tag": "text", "text": "请翻译图中的文字。"}), parent="om_original"))
        self.handle.assert_called_once_with(
            "regular", "请翻译图中的文字。", (("om_original", "orig"),), [], self.retriever, quoted="",
        )

    def test_root_image_and_cross_chat_or_deleted_images_are_not_used(self):
        self.reply_target("om_root", "image", {"image_key": "secret"})
        self.receive(event("text", {"text": "@_user_1 文本问题"}, root="om_root", mentions=[BOT_MENTION]))
        self.text.assert_called_once()
        for args in [{"chat": "other"}, {"deleted": True}]:
            self.reply_target("om_original", "image", {"image_key": "secret"}, **args)
            self.receive(event("text", {"text": "@_user_1 这张图呢？"}, msg_id=f"om_{next(iter(args))}",
                               parent="om_original", mentions=[BOT_MENTION]))
        self.handle.assert_not_called()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("读不到", self.send.call_args.args[1])

    def test_text_reply_and_reset_do_not_turn_into_media_requests(self):
        self.reply_target("om_parent", "text", {"text": "上一条内容"})
        self.receive(event("text", {"text": "@_user_1 新问题"}, parent="om_parent", mentions=[BOT_MENTION]))
        self.text.assert_called_once_with("regular", "ou_user", "新问题", self.retriever, quoted="上一条内容")
        self.client.im.v1.message.get.assert_called_once()
        self.receive(event("text", {"text": "@_user_1 /reset"}, msg_id="om_reset",
                           parent="om_parent", mentions=[BOT_MENTION]))
        self.client.im.v1.message.get.assert_called_once()
        self.assertEqual(self.text.call_args.args[2], "/reset")
        self.handle.assert_not_called()


class ImageWorkerTests(unittest.TestCase):
    def test_download_failure_replies_without_calling_model(self):
        with patch.object(bot, "_image_pool") as pool, patch.object(bot, "download_images") as download, \
                patch.object(bot, "answer_images", new_callable=AsyncMock) as model, \
                patch.object(bot, "_send_message_sync") as send:
            pool.submit.side_effect = lambda task: task()
            download.side_effect = media.ImageInputError("请把原图重新发给我。")
            bot._handle_image_message("regular", "问题", (("id", "key"),), [], object(), quoted="")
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

    async def test_general_comparison_sends_real_image_parts_and_does_not_use_rag(self):
        self.output(route="visual", answer="第一张是示意图，第二张是照片。")
        answer = await vision.answer_images("对比两张图", [("image/png", PNG), ("image/jpeg", JPEG)],
                                           [], self.retriever)
        self.assertEqual(answer, "第一张是示意图，第二张是照片。")
        parts = self.llm.ainvoke.call_args.args[0][1].content
        self.assertEqual(json.loads(parts[0]["text"])["question"], "对比两张图")
        for part, mime, original in zip(parts[1:], ["image/png", "image/jpeg"], [PNG, JPEG], strict=True):
            self.assertEqual(part["type"], "image_url")
            header, encoded = part["image_url"]["url"].split(",", 1)
            self.assertEqual(header, f"data:{mime};base64")
            self.assertEqual(base64.b64decode(encoded), original)
        self.rag.assert_not_awaited()

    async def test_internal_question_cannot_bypass_rag_with_a_visual_answer(self):
        self.output(route="visual", answer="肯定符合", search_question="按钮命名有哪些要求？", observations="按钮写着继续")
        self.rag.return_value = "必须有明确动词。\n\n来源：规范"
        history = [{"role": "user", "content": "界面设计"}]
        result = await vision.answer_images("符合公司规范吗？", [("image/png", PNG)],
                                           history, self.retriever, quoted="页面背景")
        self.assertEqual(result, self.rag.return_value)
        self.rag.assert_awaited_once_with("按钮命名有哪些要求？", history, self.retriever,
                                         quoted="页面背景\n\n图片线索（仅供检索）：\n按钮写着继续")

    async def test_knowledge_route_preserves_no_evidence_outcome(self):
        self.output(route="knowledge", answer="编造的步骤", search_question="怎样处理 E100？")
        self.rag.return_value = "暂无可引用资料。"
        result = await vision.answer_images("这要怎么修？", [("image/png", PNG)], [], self.retriever)
        self.assertEqual(result, "暂无可引用资料。")

    async def test_empty_question_prompts_for_description_and_bad_output_is_safe(self):
        self.llm.ainvoke.return_value = NS(content="[not valid JSON]")
        result = await vision.answer_images("", [("image/png", PNG)], [], self.retriever)
        self.assertIn("更清晰", result)
        parts = self.llm.ainvoke.call_args.args[0][1].content
        self.assertIn("简要描述", json.loads(parts[0]["text"])["question"])
        self.rag.assert_not_awaited()


class DeepSeekWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_client_sends_image_url_in_provider_payload(self):
        def respond(request):
            self.assertEqual(request.url.path, "/chat/completions")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "deepseek-flash")
            self.assertEqual(payload["thinking"], {"type": "disabled"})
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            image = payload["messages"][-1]["content"][1]
            self.assertEqual(image["image_url"]["url"], "data:image/png;base64," + base64.b64encode(PNG).decode())
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 0, "model": "deepseek-flash",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": '{"route":"visual","answer":"图中是一朵花。"}',
                }}],
            })

        real_client = vision.ChatOpenAI
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            with patch.object(config, "DEEPSEEK_API_KEY", "test-key"), \
                    patch.object(config, "DEEPSEEK_BASE_URL", "https://api.deepseek.com"), \
                    patch.object(vision, "ChatOpenAI",
                                 side_effect=lambda **kwargs: real_client(http_async_client=transport, **kwargs)):
                result = await vision.answer_images("图中是什么？", [("image/png", PNG)], [], object())
        self.assertEqual(result, "图中是一朵花。")


if __name__ == "__main__":
    unittest.main()
