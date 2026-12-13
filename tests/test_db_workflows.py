from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import db


class DatabaseWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "isolated-demo.sqlite3"
        uploads_path = Path(self.temp_dir.name) / "uploads"
        uploads_path.mkdir()
        self.settings_patch = patch.object(
            db,
            "settings",
            SimpleNamespace(database_path=database_path, uploads_path=uploads_path),
        )
        self.settings_patch.start()
        db.init_db()

    def tearDown(self) -> None:
        self.settings_patch.stop()
        self.temp_dir.cleanup()

    def test_unregistered_case_preserves_caretaker_words(self) -> None:
        case_id = db.create_case(
            chat_id=101,
            animal_id=None,
            source="telegram_text",
            source_text="synthetic caretaker wording",
            transcript="synthetic caretaker wording",
        )

        case = db.get_case(case_id)
        self.assertIsNotNone(case)
        self.assertIsNone(case["animal_id"])
        self.assertEqual(case["source_text"], "synthetic caretaker wording")
        self.assertEqual(case["transcript"], "synthetic caretaker wording")

    def test_cases_and_reminders_are_scoped_to_their_telegram_chat(self) -> None:
        first_household = db.telegram_household(201)
        second_household = db.telegram_household(202)
        first_animal = db.create_animal(first_household, "Synthetic cow one")
        second_animal = db.create_animal(second_household, "Synthetic cow two")
        first_case = db.create_case(chat_id=101, animal_id=first_animal, source="synthetic_test")
        second_case = db.create_case(chat_id=202, animal_id=second_animal, source="synthetic_test")
        first_reminder = db.add_reminder(first_animal, 101, "vaccination", "2099-01-01T00:00:00+00:00")
        second_reminder = db.add_reminder(second_animal, 202, "breeding", "2099-01-02T00:00:00+00:00")

        self.assertIsNotNone(db.get_case_for_chat(first_case, 101))
        self.assertIsNone(db.get_case_for_chat(first_case, 202))
        self.assertEqual([row["id"] for row in db.list_cases_for_chat(101)], [first_case])
        self.assertEqual([row["id"] for row in db.list_cases_for_chat(202)], [second_case])
        self.assertEqual([row["id"] for row in db.list_reminders_for_chat(101)], [first_reminder])
        self.assertEqual([row["id"] for row in db.list_reminders_for_chat(202)], [second_reminder])

    def test_case_location_is_visible_only_to_the_assigned_reviewer(self) -> None:
        case_id = db.create_case(chat_id=101, animal_id=None, source="telegram_photo", status="awaiting_human_ack")
        self.assertFalse(db.request_case_location(case_id, 202))
        self.assertTrue(db.request_case_location(case_id, 101))
        self.assertFalse(db.update_case_location(case_id, 202, "shared", landmark="wrong chat"))
        self.assertTrue(db.update_case_location(case_id, 101, "shared", latitude=12.5, longitude=77.5))
        assigned = "simulated_team_member:3001"
        other = "simulated_team_member:3002"
        self.assertIsNone(db.reviewer_case_location(case_id, assigned))
        self.assertTrue(db.acknowledge_case(case_id, assigned))
        self.assertEqual(db.reviewer_case_location(case_id, assigned)["latitude"], 12.5)
        self.assertIsNone(db.reviewer_case_location(case_id, other))
        self.assertTrue(db.delete_case_content(case_id, 101)[0])
        self.assertIsNone(db.reviewer_case_location(case_id, assigned))

    def test_farmer_contact_requires_assignment_and_current_consent(self) -> None:
        household = db.telegram_household(101)
        db.set_data_processing_consent(household, True, "test")
        db.set_farmer_profile_field(101, household, "name", "Synthetic Farmer")
        db.set_farmer_profile_field(101, household, "phone", "2025550147")
        case = db.create_case(chat_id=101, animal_id=None, source="telegram_photo", status="awaiting_human_ack")
        actor = "simulated_team_member:301"
        self.assertIsNone(db.assigned_farmer_contact(case, actor))
        self.assertTrue(db.acknowledge_case(case, actor))
        self.assertIsNone(db.assigned_farmer_contact(case, "simulated_team_member:302"))
        self.assertEqual(db.assigned_farmer_contact(case, actor)["phone"], "2025550147")
        db.set_data_processing_consent(household, False, "test")
        self.assertIsNone(db.assigned_farmer_contact(case, actor))

    def test_cooperative_counts_only_opted_in_completions_with_associated_reviewers(self) -> None:
        for farmer, reviewer, opted_in in ((101, 301, True), (102, 301, False), (103, 302, True)):
            household = db.telegram_household(farmer)
            db.set_data_processing_consent(household, True, "test")
            db.set_cooperative_sharing(household, opted_in)
            animal = db.create_animal(household, "Synthetic cow")
            case = db.create_case(chat_id=farmer, animal_id=animal, source="telegram_photo", status="awaiting_human_ack")
            actor = f"simulated_team_member:{reviewer}"
            self.assertTrue(db.acknowledge_case(case, actor))
            self.assertTrue(db.record_outcome(case, actor, "completed", only_acknowledger=True))
        self.assertEqual(db.cooperative_dashboard_metrics((301,))["closed_cases"], 1)
        self.assertEqual(db.cooperative_dashboard_metrics(())["closed_cases"], 0)
        self.assertEqual(db.cooperative_dashboard_metrics((301,), ("test village",))["closed_cases"], 0)

    def test_recommendations_are_scoped_and_only_decided_once(self) -> None:
        self.assertTrue(db.recommend_reviewer(310, 411, "Synthetic reviewer"))
        self.assertFalse(db.recommend_reviewer(310, 411, "Duplicate"))
        self.assertEqual(db.reviewer_recommendations(320), [])
        row = db.reviewer_recommendations(310)[0]
        self.assertNotIn("nominee_chat_id", row)
        self.assertEqual(db.reviewer_recommendations()[0]["nominee_chat_id"], 411)
        self.assertTrue(db.decide_reviewer_recommendation(row["id"], 511, "approved"))
        self.assertFalse(db.decide_reviewer_recommendation(row["id"], 512, "declined"))
        self.assertEqual(db.reviewer_recommendations(310)[0]["state"], "approved")

    def test_fee_quote_records_one_uncollected_commission_at_the_applicable_rate(self) -> None:
        case_id = db.create_case(chat_id=101, animal_id=None, source="telegram_text", status="awaiting_human_ack")
        actor = "simulated_team_member:9001"
        self.assertTrue(db.acknowledge_case(case_id, actor))
        self.assertFalse(db.quote_cash_fee(case_id, "simulated_team_member:9002", 350))
        self.assertTrue(db.quote_cash_fee(case_id, actor, 350))
        self.assertFalse(db.quote_cash_fee(case_id, actor, 500))
        with db.connection() as conn:
            rows = conn.execute("SELECT fee_rupees,rate_bps,payable_paise,collected_paise FROM consultation_commissions").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(350, 500, 1750, 0)])

    def test_admin_commission_collection_is_bounded_and_audited(self) -> None:
        case_id = db.create_case(chat_id=101, animal_id=None, source="telegram_text", status="awaiting_human_ack")
        actor = "simulated_team_member:9001"
        self.assertTrue(db.acknowledge_case(case_id, actor))
        self.assertTrue(db.quote_cash_fee(case_id, actor, 350))
        self.assertFalse(db.record_commission_collection(case_id, "test-admin", 1751))
        self.assertTrue(db.record_commission_collection(case_id, "test-admin", 1200))
        self.assertFalse(db.record_commission_collection(case_id, "test-admin", 1200))
        self.assertEqual(db.commission_register()[0]["collected_paise"], 1200)
        with db.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM events WHERE case_id=? AND event_type='commission_collection_recorded'",
                (case_id,),
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_case_content_deletion_removes_local_transcript_and_photo_but_keeps_workflow_audit(self) -> None:
        household_id = db.telegram_household(203)
        animal_id = db.create_animal(household_id, "Synthetic deletion cow")
        uploads_path = db.settings.uploads_path
        photo_path = uploads_path / "case-photo.jpg"
        photo_path.write_bytes(b"synthetic image")
        case_id = db.create_case(
            chat_id=101,
            animal_id=animal_id,
            source="synthetic_test",
            source_text="synthetic source wording",
            transcript="synthetic transcript wording",
            facts={"reported_quotes": ["synthetic transcript wording"], "unclear_quotes": []},
        )
        db.add_case_attachment(case_id, photo_path)
        db.add_case_transcript_version(case_id, 101, "synthetic_test", "synthetic transcript wording")
        db.put_cache(
            "synthetic-cache-key",
            "synthetic transcript wording",
            "schema-v1",
            "synthetic-model",
            {"reported_quotes": ["synthetic transcript wording"], "unclear_quotes": []},
        )

        deleted, removed_photo_records, file_failures = db.delete_case_content(case_id, 101)

        case = db.get_case_for_chat(case_id, 101)
        events = db.events_for_case(case_id)
        self.assertTrue(deleted)
        self.assertEqual(removed_photo_records, 1)
        self.assertEqual(file_failures, 0)
        self.assertFalse(photo_path.exists())
        self.assertEqual(case["source_text"], "")
        self.assertEqual(case["transcript"], "")
        self.assertEqual(case["facts"], {})
        self.assertIsNone(db.get_cache("synthetic-cache-key"))
        self.assertIn("case_content_deleted", {event["event_type"] for event in events})
        self.assertTrue(all("synthetic transcript wording" not in str(event["payload"]) for event in events))
        self.assertEqual(db.delete_case_content(case_id, 202), (False, 0, 0))

    def test_human_outcome_requires_acknowledgement(self) -> None:
        case_id = db.create_case(
            chat_id=101,
            animal_id=None,
            source="synthetic_test",
            status="awaiting_human_ack",
        )

        self.assertFalse(db.record_outcome(case_id, "simulated_team_member", "completed"))
        self.assertTrue(db.acknowledge_case(case_id, "simulated_team_member"))
        self.assertTrue(db.record_outcome(case_id, "simulated_team_member", "completed"))
        self.assertEqual(db.get_case(case_id)["status"], "closed")

    def test_configured_contact_can_ack_delivery_that_was_unconfirmed(self) -> None:
        case_id = db.create_case(
            chat_id=101,
            animal_id=None,
            source="synthetic_test",
            status="delivery_unconfirmed",
        )

        self.assertTrue(db.acknowledge_case(case_id, "simulated_team_member:9001"))
        self.assertFalse(db.acknowledge_case(case_id, "simulated_team_member:9002"))
        self.assertEqual(db.get_case(case_id)["status"], "acknowledged")
        acknowledgement_events = [event for event in db.events_for_case(case_id) if event["event_type"] == "case_acknowledged"]
        self.assertEqual(len(acknowledgement_events), 1)

    def test_reminder_is_claimed_once_and_completion_is_chat_owned(self) -> None:
        household_id = db.telegram_household(204)
        animal_id = db.create_animal(household_id, "Synthetic animal")
        reminder_id = db.add_reminder(
            animal_id,
            chat_id=101,
            kind="vaccination",
            due_at="2000-01-01T00:00:00+00:00",
        )

        self.assertIn(reminder_id, {row["id"] for row in db.due_reminders("9999-01-01T00:00:00+00:00")})
        self.assertTrue(db.claim_reminder(reminder_id))
        self.assertFalse(db.claim_reminder(reminder_id))
        self.assertFalse(db.mark_reminder_completed(reminder_id, "caretaker:202", chat_id=202))
        db.mark_reminder_sent(reminder_id)
        self.assertTrue(db.mark_reminder_completed(reminder_id, "caretaker:101", chat_id=101))
        self.assertEqual(db.list_reminders_for_chat(101)[0]["status"], "completed")

if __name__ == "__main__":
    unittest.main()
