import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import bot
from rag import dialogue


class SingleTurnTextTests(unittest.TestCase):
    def test_same_chat_does_not_carry_question_or_clarification_into_next_message(self):
        questions = ("发布失败怎么排查？", "通用", "帮我润色这句话：请确认任务状态")
        outputs = (
            {"route": "clarify", "answer": "你想查内部资料，还是要通用建议？"},
            {"route": "clarify", "answer": "你想排查什么问题？"},
            {"route": "general", "answer": "麻烦确认一下当前任务状态。"},
        )
        model = NS(ainvoke=AsyncMock(side_effect=[NS(content=json.dumps(output)) for output in outputs]))
        with patch.object(dialogue, "get_llm", return_value=model), patch.object(bot, "_send_message_sync") as send:
            for question in questions:
                bot._handle_text_message("same-chat", question, NS(rules={}))

        payloads = [json.loads(call.args[0][-1].content) for call in model.ainvoke.await_args_list]
        self.assertEqual(payloads, [{"question": question, "quoted": ""} for question in questions])
        self.assertEqual(send.call_count, 3)
        first_reply = send.call_args_list[0].args[1]
        self.assertIn(questions[0], first_reply)
        self.assertIn("回复这条消息补充范围", first_reply)
        send.assert_called_with("same-chat", outputs[-1]["answer"])


class SingleTurnKnowledgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_quoted_alert_is_passed_to_knowledge_without_history(self):
        quoted = "任务检查告警 [QuestMain 123]\n1. 【错误配置】 ServerActionLink P2"
        retriever = NS()
        model = NS(ainvoke=AsyncMock(return_value=NS(content='{"route":"knowledge"}')))
        with patch.object(dialogue, "rag_answer", new_callable=AsyncMock, return_value="先检查 Step。") as rag, \
                patch.object(dialogue, "get_llm", return_value=model):
            result = await dialogue.reply_to_text("这个告警怎么修？", retriever, quoted=quoted)

        self.assertEqual(result, dialogue.TextReply("先检查 Step。", "knowledge"))
        rag.assert_awaited_once_with("这个告警怎么修？", [], retriever, quoted=quoted,
                                     document_images=True, search_query="")
        model.ainvoke.assert_awaited_once()
