from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from telegram import Update

from app import bot


class TelegramPromptTests(IsolatedAsyncioTestCase):
    async def test_prompt_is_replaced_and_old_button_is_ignored(self):
        transport = SimpleNamespace(delete_message=AsyncMock())
        context = SimpleNamespace(chat_data={"active_prompt": 10}, bot=transport)
        update = Mock(spec=Update)
        update.effective_chat = SimpleNamespace(id=1)
        update.callback_query = None
        message = SimpleNamespace(
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=11)),
            chat_id=1,
            get_bot=lambda: transport,
        )

        async def next_prompt(update, context):
            await bot._reply_step(message, "Next", reply_markup=True)

        managed = bot._manage_prompts(next_prompt)
        with patch.object(bot, "_allowed", return_value=True):
            await managed(update, context)
            transport.delete_message.assert_awaited_once_with(chat_id=1, message_id=10)
            self.assertEqual(context.chat_data["active_prompt"], 11)

            update.callback_query = SimpleNamespace(
                message=SimpleNamespace(message_id=10), data="menu",
                answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
            )
            await managed(update, context)
            update.callback_query.answer.assert_awaited_once()
            self.assertEqual(message.reply_text.await_count, 1)

            update.callback_query.message.message_id = 11
            message.reply_text.return_value = SimpleNamespace(message_id=12)
            await managed(update, context)
            self.assertEqual(context.chat_data["active_prompt"], 12)
            transport.delete_message.assert_awaited_with(chat_id=1, message_id=11)
