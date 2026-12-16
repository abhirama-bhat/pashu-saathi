from __future__ import annotations

import json
import os

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import bot, db, pipeline
from app.transcription import VoiceTranscript


class TelegramJourneyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = SimpleNamespace(
            allowed_chat_ids=(101,), uploads_path=root / "uploads", database_path=root / "demo.sqlite3",
        )
        self.enterContext(patch.object(bot, "settings", settings))
        self.enterContext(patch.object(db, "settings", settings))
        db.init_db()
        self.household = db.ensure_demo_household()
        db.set_data_processing_consent(self.household, True, bot.DATA_CONSENT_VERSION)
        self.extract = self.enterContext(patch.object(
            pipeline, "extract_facts",
            side_effect=lambda text: ({"reported_quotes": [text], "unclear_quotes": []}, False, "mock"),
        ))
        self.route = self.enterContext(patch.object(bot, "queue_human_review", new_callable=AsyncMock))
        self.route.return_value = "no_contacts"
        self.enterContext(patch.object(bot, "emergency_contacts_text", return_value=""))
        self.chat = SimpleNamespace(id=101, type="private")
        self.context = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(
                get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock())),
                send_message=AsyncMock(),
            ),
            application=object(),
        )

    async def type_text(self, text: str):
        message = SimpleNamespace(text=text, reply_text=AsyncMock())
        update = SimpleNamespace(message=message, effective_message=message, effective_chat=self.chat)
        await bot.text_message(update, self.context)
        return message.reply_text.await_args

    async def say(self, transcript: str, review_reasons: tuple[str, ...] = ()):
        message = SimpleNamespace(voice=SimpleNamespace(file_size=100, file_id="test"), reply_text=AsyncMock())
        update = SimpleNamespace(message=message, effective_message=message, effective_chat=self.chat)
        with patch.object(bot, "transcribe_kannada", return_value=VoiceTranscript(transcript, review_reasons)):
            await bot.voice_message(update, self.context)
        return message.reply_text.await_args

    async def tap(self, data: str):
        message = SimpleNamespace(reply_text=AsyncMock())
        query = SimpleNamespace(data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock())
        update = SimpleNamespace(callback_query=query, effective_message=message, effective_chat=self.chat)
        await bot.callback(update, self.context)
        query.answer.assert_awaited_once()
        return query.edit_message_text.await_args or message.reply_text.await_args

    @staticmethod
    def buttons(reply):
        return {
            button.text: button.callback_data for row in reply.kwargs["reply_markup"].inline_keyboard for button in row
        }

    async def test_open_registration_isolates_new_households(self) -> None:
        bot.settings.open_farmer_registration = True
        bot.settings.escalation_chat_ids = (404,)
        db.create_animal(self.household, "Gauri")

        self.chat.id = 202
        first = await self.type_text("Hi")
        self.assertIn("privacy:accept", self.buttons(first).values())
        await self.tap("privacy:accept")
        await self.tap("herd:add")
        await self.type_text("Lakshmi")
        first_household = db.telegram_household(202)
        self.assertEqual([a["nickname"] for a in db.list_animals(first_household)], ["Lakshmi"])
        self.assertEqual([a["nickname"] for a in db.list_animals(self.household)], ["Gauri"])

        self.chat.id = 303
        second = await self.type_text("Hi")
        self.assertIn("privacy:accept", self.buttons(second).values())
        self.assertEqual(db.list_animals(db.telegram_household(303)), [])

        self.chat.id = 404
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(message=message, effective_message=message, effective_chat=self.chat)
        await bot.start(update, self.context)
        keyboard = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(keyboard[0][0].url, "https://pashu-saathi-reviewer.vercel.app/")

    async def test_managed_cooperative_start_opens_its_dashboard(self) -> None:
        self.chat.id = 303
        db.set_chat_language(303, "en")
        previous_household = db.telegram_household(303)
        bot.settings.open_farmer_registration = True
        bot.settings.reviewer_dashboard_url = "https://portal.example.test/"
        roster = {"REVIEWER_ACCOUNTS": "{}", "STAFF_ACCOUNTS": "{}", "MANAGE_STAKEHOLDER_ACCOUNTS": "1"}
        with patch.dict(os.environ, roster):
            self.assertTrue(db.save_managed_stakeholder({
                "chat_id": 303, "display_name": "Test cooperative", "role": "cooperative",
                "enabled": True, "vip": False, "reviewer_ids": [], "areas": ["Test area"],
            }, 404))
            message = SimpleNamespace(reply_text=AsyncMock())
            update = SimpleNamespace(message=message, effective_message=message, effective_chat=self.chat)
            await bot.start(update, self.context)
        reply = message.reply_text.await_args
        self.assertIn("cooperative account", reply.args[0])
        keyboard = reply.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(len(keyboard), 1)
        self.assertEqual(len(keyboard[0]), 1)
        self.assertEqual(keyboard[0][0].text, "Open cooperative dashboard")
        self.assertEqual(keyboard[0][0].url, bot.settings.reviewer_dashboard_url)
        self.assertEqual(db.telegram_household(303), previous_household)

    async def test_cooperative_start_does_not_use_another_accounts_link(self) -> None:
        self.chat.id = 303
        roster = {
            "REVIEWER_ACCOUNTS": "{}",
            "STAFF_ACCOUNTS": json.dumps({"303": {"chat_id": 304, "role": "cooperative"}}),
            "MANAGE_STAKEHOLDER_ACCOUNTS": "0",
        }
        with patch.dict(os.environ, roster):
            message = SimpleNamespace(reply_text=AsyncMock())
            update = SimpleNamespace(message=message, effective_message=message, effective_chat=self.chat)
            await bot.start(update, self.context)
        reply = message.reply_text.await_args
        self.assertIn("Setup required", reply.args[0])
        self.assertIsNone(reply.kwargs.get("reply_markup"))

    async def test_reviewer_role_takes_precedence_over_legacy_farmer_role(self) -> None:
        bot.settings.escalation_chat_ids = (101,)
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(message=message, effective_message=message, effective_chat=self.chat)
        await bot.start(update, self.context)
        reply = message.reply_text.await_args
        buttons = [button for row in reply.kwargs["reply_markup"].inline_keyboard for button in row]
        self.assertFalse(bot._allowed(update))
        self.assertFalse(any(button.callback_data == "menu:report" for button in buttons))
        self.assertTrue(any(button.url == "https://pashu-saathi-reviewer.vercel.app/" for button in buttons))

    async def test_cash_quote_actions_return_to_the_farmer_menu(self) -> None:
        case_id = db.create_case(chat_id=101, animal_id=None, source="telegram_photo", status="acknowledged")
        for action in ("fee-status", "fee-home"):
            reply = await self.tap(f"{action}:{case_id}")
            self.assertIn("menu:report", self.buttons(reply).values())
            self.assertIn("menu:herd", self.buttons(reply).values())

    async def test_register_by_name_and_finish_without_photo(self) -> None:
        await self.tap("herd:add")
        reply = await self.type_text("Gauri")
        animals = db.list_animals(self.household)
        self.assertEqual([animal["nickname"] for animal in animals], ["Gauri"])
        self.assertEqual(list(self.buttons(reply).values()), ["menu:herd"])
        await self.tap("menu:herd")
        self.route.assert_not_awaited()

    async def test_hi_opens_main_choices_and_tap_matches_spoken_label(self) -> None:
        home = await self.type_text("Hi!")
        actions = self.buttons(home)
        self.assertEqual(actions.pop("ಕನ್ನಡ / English"), "language:open")
        self.assertEqual(list(actions.values()), ["menu:report", "menu:status", "menu:herd", "help:request"])
        actions.pop("ತುರ್ತು ಸಂಪರ್ಕ")
        for label, callback in actions.items():
            with self.subTest(label=label):
                tapped = await self.tap(callback)
                spoken = await self.say(label.removeprefix("📋 "))
                self.assertEqual(spoken.args[0], tapped.args[0])
                self.assertEqual(list(self.buttons(spoken)), list(self.buttons(tapped)))
        self.extract.assert_not_called()
        self.route.assert_not_awaited()

    async def test_hi_keeps_consent_gate(self) -> None:
        db.set_data_processing_consent(self.household, False, bot.DATA_CONSENT_VERSION)
        reply = await self.type_text("ನಮಸ್ಕಾರ")
        self.assertIn("privacy:accept", self.buttons(reply).values())
        self.extract.assert_not_called()

    async def test_farmer_profile_resumes_and_standard_menu_opens_after_onboarding(self) -> None:
        bot.settings.farmer_profiles_enabled = True
        db.set_chat_language(self.chat.id, "en")
        reply = await self.type_text("Hi")
        self.assertIn("Enter your name", reply.args[0])
        self.assertIn("help:request", self.buttons(reply).values())
        await self.type_text("Synthetic Farmer")
        reply = await self.type_text("invalid phone")
        self.assertIn("Enter your contact number", reply.args[0])
        await self.type_text("2025550147")
        self.context.user_data = {}
        reply = await self.type_text("Hi")
        self.assertIn("village or area", reply.args[0])
        await self.type_text("Synthetic Area")
        reply = await self.type_text("Hi")
        self.assertIn("menu:report", self.buttons(reply).values())
        self.assertEqual(db.farmer_profile(self.chat.id)["locality"], "Synthetic Area")

    async def test_emergency_contact_from_consent_screen_does_not_require_an_animal(self) -> None:
        db.set_data_processing_consent(self.household, False, bot.DATA_CONSENT_VERSION)
        entry = await self.type_text("Hi")
        self.assertIn("help:request", self.buttons(entry).values())
        await self.tap("help:request")
        case = db.list_cases_for_chat(self.chat.id)[0]
        self.assertIsNone(case["animal_id"])
        self.assertEqual(db.get_case(case["id"])["contact_priority"], "priority")
        self.assertFalse(bot._has_demo_data_consent())
        self.assertEqual(db.case_attachments(case["id"]), [])
        prompt = self.context.bot.send_message.await_args.kwargs["reply_markup"]
        self.assertTrue(prompt.keyboard[0][0].request_location)
        self.route.assert_awaited_once()
        self.extract.assert_not_called()

    async def test_english_choice_changes_consent_menu_and_voice_for_this_chat(self) -> None:
        db.set_data_processing_consent(self.household, False, bot.DATA_CONSENT_VERSION)
        consent = await self.type_text("Hi")
        choices = await self.tap(self.buttons(consent)["ಕನ್ನಡ / English"])
        english_consent = await self.tap(self.buttons(choices)["English"])
        self.assertIn("This is a demo prototype", english_consent.args[0])
        self.assertFalse(bot._has_demo_data_consent())
        self.assertEqual(db.chat_language(202), "kn")
        home = await self.tap(self.buttons(english_consent)["I agree"])
        self.assertIn("Herd Book", self.buttons(home))

        # A fresh chat context still uses the saved choice.
        self.context.user_data = {}
        home = await self.type_text("Hi")
        tapped = await self.tap(self.buttons(home)["Herd Book"])
        with patch.object(bot, "transcribe_english", return_value=VoiceTranscript("My herd")) as english_whisper:
            spoken = await self.say("unused Kannada transcript")
        english_whisper.assert_called_once()
        self.assertEqual(spoken.args[0], tapped.args[0])
        self.assertIn("Approximate herd count", spoken.args[0])
        self.extract.assert_not_called()

        choices = await self.type_text("Language")
        kannada = await self.tap(self.buttons(choices)["ಕನ್ನಡ"])
        self.assertIn("ಹಿಂಡು ಪುಸ್ತಕ", self.buttons(kannada))

    async def test_english_report_uses_original_words_and_needs_confirmation(self) -> None:
        db.set_chat_language(self.chat.id, "en")
        db.create_animal(self.household, "Gauri")
        choices = await self.tap("menu:report")
        step = await self.tap(next(data for label, data in self.buttons(choices).items() if label.startswith("Gauri")))
        self.assertIn("Send what you noticed", step.args[0])
        report = "The cow did not eat this morning."
        with patch.object(bot, "transcribe_english", return_value=VoiceTranscript(report)):
            preview = await self.say("unused Kannada transcript")
        self.assertIn(report, preview.args[0])
        self.assertIn("What we heard:", preview.args[0])
        self.route.assert_not_awaited()
        await self.tap(self.buttons(preview)["Don't send"])
        self.route.assert_not_awaited()

    async def test_weak_audio_offers_human_help_without_acting_on_misheard_words(self) -> None:
        response = await self.say(bot.HUMAN_HELP_LABEL, ("low_decoder_score",))
        self.extract.assert_not_called()
        self.route.assert_not_awaited()
        self.assertEqual(db.list_cases_for_chat(self.chat.id), [])
        await self.tap(self.buttons(response)[bot.HUMAN_HELP_LABEL])
        self.route.assert_awaited_once()
        case_id = db.list_cases_for_chat(self.chat.id)[0]["id"]
        self.assertEqual(db.get_case(case_id)["source"], "telegram_button_help_request")

    async def test_unnamed_report_requests_a_name_and_help_can_bypass_it(self) -> None:
        db.create_animal(self.household, "ಲಕ್ಷ್ಮಿ")
        choice = await self.tap("menu:report")
        self.assertNotIn(bot.UNKNOWN_ANIMAL_LABEL, self.buttons(choice))
        self.route.assert_not_awaited()
        await self.tap("help:request")
        case_id = self.route.await_args.args[1]
        self.assertIsNone(db.get_case(case_id)["animal_id"])
        self.assertEqual(db.get_case(case_id)["contact_priority"], "priority")

    async def test_report_allows_inline_registration_when_herd_is_empty(self) -> None:
        choice = await self.tap("menu:report")
        add = next(data for data in self.buttons(choice).values() if data.endswith(":add"))
        await self.tap(add)
        await self.type_text("Gauri")
        draft = await self.type_text("ಹಸು ಮೇವು ತಿನ್ನುತ್ತಿದೆ")
        case_id = self.context.user_data["awaiting_fact_confirmation_case_id"]
        self.assertIsNotNone(draft)
        self.assertEqual(db.get_case(case_id)["animal_name"], "Gauri")
        self.route.assert_not_awaited()

    async def test_photo_submits_automatically_after_selecting_animal(self) -> None:
        animal = db.create_animal(self.household, "Gauri")
        self.context.user_data["report_animal_id"] = animal
        path = db.settings.database_path.with_suffix(".jpg")
        path.write_bytes(b"synthetic test data")
        message = SimpleNamespace(reply_text=AsyncMock(), photo=[SimpleNamespace(file_size=100)])
        update = SimpleNamespace(message=message, effective_message=message, effective_chat=self.chat)
        self.route.return_value = "assessment_pending"
        with patch.object(bot, "_save_photo", new=AsyncMock(return_value=path)):
            await bot.photo_message(update, self.context)
        self.route.assert_awaited_once()
        case_id = self.route.await_args.args[1]
        self.assertEqual(db.get_case(case_id)["animal_id"], animal)
        self.assertEqual(len(db.case_attachments(case_id)), 1)
        actions = list(self.buttons(message.reply_text.await_args).values())
        self.assertEqual(actions[:2], ["menu:report", f"case-status:{case_id}"])

    async def test_home_clears_current_step_and_old_animal_button_expires(self) -> None:
        db.create_animal(self.household, "ಲಕ್ಷ್ಮಿ")
        report = await self.tap("menu:report")
        animal_button = next(data for label, data in self.buttons(report).items() if label.startswith("ಲಕ್ಷ್ಮಿ"))
        home = await self.tap(self.buttons(report)["ಮುಖ್ಯ ಮೆನು"])
        self.assertIn("ಹಿಂಡು ಪುಸ್ತಕ", self.buttons(home))
        await self.tap(animal_button)
        self.assertNotIn("report_animal_id", self.context.user_data)
        self.extract.assert_not_called()

    async def test_old_preview_cannot_confirm_corrected_report(self) -> None:
        animal_id = db.create_animal(self.household, "Gauri")
        self.context.user_data["report_animal_id"] = animal_id
        draft = await self.type_text("ಹಸು ಮೇವು ತಿನ್ನುತ್ತಿದೆ")
        old_confirm = self.buttons(draft)["ದೃಢೀಕರಿಸಿ"]
        await self.say("ತಿದ್ದುಪಡಿ ಮಾಡಿ")
        await self.tap(old_confirm)
        self.route.assert_not_awaited()
        corrected = await self.type_text("ಹಸು ಮೇವು ತಿನ್ನುತ್ತಿಲ್ಲ")
        new_confirm = self.buttons(corrected)["ದೃಢೀಕರಿಸಿ"]
        self.assertNotEqual(old_confirm, new_confirm)
        await self.tap(old_confirm)
        self.route.assert_not_awaited()
        await self.tap(new_confirm)
        self.route.assert_awaited_once()

    async def test_reminder_menu_leads_to_the_selected_animal(self) -> None:
        cow = db.create_animal(self.household, "ಲಕ್ಷ್ಮಿ")
        options = await self.say("ನೆನಪುಗಾರಿಕೆ")
        self.assertIn("ನನ್ನ ನೆನಪುಗಾರಿಕೆಗಳು", self.buttons(options))
        choose = await self.tap(self.buttons(options)["ಹೊಸ ನೆನಪುಗಾರಿಕೆ"])
        self.assertIn("ಲಕ್ಷ್ಮಿ", self.buttons(choose))
        date_prompt = await self.say("ಲಕ್ಷ್ಮಿ")
        self.assertIn("ಲಕ್ಷ್ಮಿ", date_prompt.args[0])
        await self.type_text("2026-12-12 ಲಸಿಕೆ")
        reminders = db.list_reminders_for_chat(self.chat.id)
        self.assertEqual([(row["animal_id"], row["kind"]) for row in reminders], [(cow, "vaccination")])
        self.extract.assert_not_called()
