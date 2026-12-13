from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import db, scheduler


class ReminderDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "isolated-reminders.sqlite3"
        self.settings_patch = patch.object(db, "settings", SimpleNamespace(database_path=database_path))
        self.settings_patch.start()
        db.init_db()
        household_id = db.telegram_household(101)
        self.animal_id = db.create_animal(household_id, "Synthetic reminder animal")

    def tearDown(self) -> None:
        self.settings_patch.stop()
        self.temp_dir.cleanup()

    def make_due_reminder(self) -> int:
        return db.add_reminder(
            self.animal_id,
            chat_id=101,
            kind="vaccination",
            due_at="2000-01-01T00:00:00+00:00",
        )

    def test_due_reminder_is_claimed_sent_and_logged(self) -> None:
        reminder_id = self.make_due_reminder()
        send_message = AsyncMock()
        application = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))

        asyncio.run(scheduler._send_reminders(application))

        reminder = db.list_reminders_for_chat(101)[0]
        self.assertEqual(reminder["id"], reminder_id)
        self.assertEqual(reminder["status"], "sent")
        self.assertEqual(send_message.await_count, 1)
        self.assertEqual(send_message.await_args.kwargs["chat_id"], 101)
        self.assertIn("Synthetic reminder animal", send_message.await_args.kwargs["text"])
        self.assertIn(
            "reminder_sent",
            {event["event_type"] for event in db.events_for_case(None)},
        )

    def test_failed_delivery_is_visible_and_not_marked_sent(self) -> None:
        reminder_id = self.make_due_reminder()
        send_message = AsyncMock(side_effect=RuntimeError("simulated transport failure"))
        application = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))

        asyncio.run(scheduler._send_reminders(application))

        reminder = db.list_reminders_for_chat(101)[0]
        self.assertEqual(reminder["id"], reminder_id)
        self.assertEqual(reminder["status"], "delivery_uncertain")
        self.assertEqual(send_message.await_count, 1)
        self.assertIn(
            "reminder_send_unconfirmed",
            {event["event_type"] for event in db.events_for_case(None)},
        )

    def test_reminder_uses_the_recipient_language_without_a_chat_session(self) -> None:
        self.make_due_reminder()
        db.set_chat_language(101, "en")
        send_message = AsyncMock()
        application = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))

        asyncio.run(scheduler._send_reminders(application))

        send_message.assert_awaited_once()
        self.assertIn("Reminder for Synthetic reminder animal", send_message.await_args.kwargs["text"])

    def test_restart_marks_interrupted_delivery_unknown(self) -> None:
        reminder_id = self.make_due_reminder()
        self.assertTrue(db.claim_reminder(reminder_id))

        recovered = db.recover_interrupted_reminder_sends()
        reminder = db.list_reminders_for_chat(101)[0]
        self.assertEqual(recovered, 1)
        self.assertEqual(reminder["status"], "delivery_uncertain")
        self.assertNotIn("reminder_sent", {event["event_type"] for event in db.events_for_case(None)})
        self.assertIn("reminder_send_interrupted", {event["event_type"] for event in db.events_for_case(None)})

    def test_reminder_date_uses_asia_kolkata(self) -> None:
        formatted = scheduler._india_date("2026-12-10T04:30:00+00:00")
        self.assertEqual(formatted, "10 Dec 2026")

    def test_web_acknowledgement_is_delivered_before_the_cash_quote(self) -> None:
        case_id = db.create_case(
            chat_id=101, animal_id=self.animal_id, source="telegram_photo", status="awaiting_human_ack",
        )
        actor = "simulated_team_member:202"
        self.assertTrue(db.acknowledge_case(case_id, actor, notify_in_telegram=True))
        self.assertTrue(db.quote_cash_fee(case_id, actor, 200))
        db.set_chat_language(101, "en")
        self.assertEqual(db.pending_cash_fees(), [])
        send_message = AsyncMock()
        application = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
        asyncio.run(scheduler._send_review_updates(application))
        asyncio.run(scheduler._send_review_updates(application))
        acknowledgement, fee = send_message.await_args_list
        self.assertIn("recorded an acknowledgement", acknowledgement.kwargs["text"])
        self.assertIn("₹200", fee.kwargs["text"])
        self.assertEqual(fee.kwargs["reply_markup"].inline_keyboard[0][0].text, "Main menu")


if __name__ == "__main__":
    unittest.main()
