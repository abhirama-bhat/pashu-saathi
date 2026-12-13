from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app import db, vaccination


class VaccinationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(db, "settings", SimpleNamespace(database_path=root / "vaccinations.sqlite3")))
        db.init_db()
        self.animal_ids = []
        for chat, area, opted_in in ((101, "North", True), (102, "South", True), (103, "North", False), (104, "North", True)):
            household = db.telegram_household(chat)
            db.set_data_processing_consent(household, True, "test")
            db.set_cooperative_sharing(household, opted_in)
            db.set_farmer_profile_field(chat, household, "locality", area)
            self.animal_ids.append(db.create_animal(household, "Synthetic cow"))
        self.starts = datetime.now(vaccination._ZONE) + timedelta(days=5)
        self.fields = {"area": "North", "vaccine": "Scheduled vaccine", "venue": "Test venue",
                       "starts_at": self.starts.replace(tzinfo=None).isoformat()}
        self.send = AsyncMock()
        self.application = SimpleNamespace(bot=SimpleNamespace(send_message=self.send))

    async def test_area_scope_confirmation_order_and_no_duplicate_reminders(self):
        self.assertFalse(vaccination.save_campaign("coop", ("south",), self.fields))
        self.assertTrue(vaccination.save_campaign("coop", ("north",), self.fields))
        self.assertEqual(vaccination.campaigns("other", ("north",)), [])
        day = self.starts.date()
        await vaccination.send_due(self.application, day - timedelta(days=1))
        await vaccination.send_due(self.application, day - timedelta(days=1))
        self.assertEqual(sorted(call.kwargs["chat_id"] for call in self.send.await_args_list), [101, 104])
        self.send.reset_mock()
        await vaccination.send_due(self.application, day + timedelta(days=1))
        record = next(call for call in self.send.await_args_list if call.kwargs["chat_id"] == 101)
        record_id = int(record.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":")[1])
        self.assertFalse(vaccination.confirm(record_id, 102, True, day + timedelta(days=1)))
        self.assertTrue(vaccination.confirm(record_id, 101, True, day + timedelta(days=1)))
        await vaccination.send_due(self.application, day + timedelta(days=2))
        self.assertEqual(self.send.await_args_list[-1].kwargs["chat_id"], 104)
        await vaccination.send_due(self.application, day + timedelta(days=3))
        self.assertEqual(vaccination.animal_history(101, self.animal_ids[0])[0]["status"], "completed")
        self.assertEqual(vaccination.animal_history(104, self.animal_ids[3])[0]["status"], "unconfirmed")

    async def test_reschedule_and_cancel_make_old_confirmation_ineligible(self):
        self.assertTrue(vaccination.save_campaign("coop", ("north",), self.fields))
        campaign = vaccination.campaigns("coop", ("north",))[0]
        with db.connection() as conn:
            record_id = conn.execute("SELECT id FROM vaccination_records WHERE chat_id=101").fetchone()[0]
        self.assertTrue(vaccination.save_campaign("coop", ("north",), {**self.fields, "id": campaign["id"]}))
        self.assertFalse(vaccination.confirm(record_id, 101, True, self.starts.date() + timedelta(days=1)))
        db.set_chat_language(101, "en")
        db.set_chat_language(104, "en")
        await vaccination.send_due(self.application, self.starts.date())
        self.assertEqual(self.send.await_count, 2)
        self.assertIn("Vaccination schedule updated", self.send.await_args.kwargs["text"])
        self.send.reset_mock()
        self.assertTrue(vaccination.cancel_campaign("coop", ("north",), campaign["id"]))
        await vaccination.send_due(self.application, self.starts.date() - timedelta(days=1))
        await vaccination.send_due(self.application, self.starts.date() + timedelta(days=1))
        self.assertTrue(all("cancelled" in call.kwargs["text"] or "ರದ್ದಾಗಿದೆ" in call.kwargs["text"]
                            for call in self.send.await_args_list))
