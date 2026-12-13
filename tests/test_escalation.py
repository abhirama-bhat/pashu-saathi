from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import tempfile
from threading import Thread
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import db, escalation, reviewer_api, scheduler
from app import bot as bot_module


class EscalationWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "isolated-escalation.sqlite3"
        self.db_settings_patch = patch.object(db, "settings", SimpleNamespace(database_path=self.database_path))
        self.db_settings_patch.start()
        self.escalation_settings_patch = patch.object(
            escalation,
            "settings",
            SimpleNamespace(
                escalation_chat_ids=(9001, 9002),
                urgent_escalation_chat_ids=(9101, 9102),
                retries_before_fallback=0,
                retry_interval_seconds=30,
            ),
        )
        self.escalation_settings_patch.start()
        db.init_db()

    def tearDown(self) -> None:
        self.escalation_settings_patch.stop()
        self.db_settings_patch.stop()
        self.temp_dir.cleanup()

    def create_open_case(
        self,
        status: str = "routing_pending",
        contact_priority: str = "standard",
        source: str = "telegram_text",
    ) -> str:
        return db.create_case(
            chat_id=101,
            animal_id=None,
            source=source,
            transcript="synthetic caretaker wording",
            status=status,
            triage_status="human_review_required",
            contact_priority=contact_priority,
        )

    def create_application(
        self,
        send_message: AsyncMock | None = None,
        send_photo: AsyncMock | None = None,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            bot=SimpleNamespace(
                send_message=send_message or AsyncMock(),
                send_photo=send_photo or AsyncMock(),
            )
        )

    def test_standard_demo_photo_waits_and_delivers_one_captioned_report(self) -> None:
        for module in (db, escalation):
            module.settings.open_farmer_registration = True
            module.settings.analyze_registered_farmer_photos = True
            module.settings.photo_analysis_chat_ids = (999,)
        case_id = self.create_open_case(source="telegram_photo")
        photo = Path(self.temp_dir.name) / "fixture.jpg"
        photo.write_bytes(b"mock photo")
        db.add_case_attachment(case_id, photo)
        application = self.create_application()
        with patch.dict(escalation.os.environ, {"TELEGRAM_ROLEPLAY_PHOTOS_AFTER": "2020"}):
            self.assertEqual(asyncio.run(escalation.send_attempt(application, case_id)), "assessment_pending")
            self.assertEqual(db.get_case(case_id)["attempt_count"], 0)
            application.bot.send_photo.assert_not_awaited()
            db.save_demo_photo_assessment(db.next_demo_photo("2020")["id"], {
                "status": "ready", "findings": ["Prepared finding"],
                "possible_conditions": [{"name": "Prepared hypothesis", "confidence": "low"}],
            })
            self.assertEqual(asyncio.run(escalation.send_attempt(application, case_id)), "sent")
        application.bot.send_message.assert_awaited_once()
        self.assertEqual(application.bot.send_message.await_args.kwargs["chat_id"], 101)
        application.bot.send_photo.assert_awaited_once()
        kwargs = application.bot.send_photo.await_args.kwargs
        self.assertIn("Prepared hypothesis (low model confidence)", kwargs["caption"])
        self.assertIn("Unregistered animal", kwargs["caption"])
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"contact_ack:{case_id}")

    def test_photo_report_otp_web_acknowledgement_and_cash_quote(self) -> None:
        db.set_chat_language(101, "en")
        case_id = self.create_open_case(source="telegram_photo")
        photo = Path(self.temp_dir.name) / "fixture.jpg"
        photo.write_bytes(b"synthetic photo fixture")
        db.add_case_attachment(case_id, photo)
        application = self.create_application()
        self.assertEqual(asyncio.run(escalation.send_attempt(application, case_id)), "sent")
        application.bot.send_photo.assert_awaited_once()
        self.assertEqual(application.bot.send_photo.await_args.kwargs["chat_id"], 9001)
        application.bot.send_message.reset_mock()

        self.enterContext(patch.dict(reviewer_api.os.environ, {
            "REVIEWER_ACCOUNTS": '{"9001":{"chat_id":9001}}',
        }))
        self.enterContext(patch.object(reviewer_api, "settings", SimpleNamespace(
            escalation_chat_ids=(9001, 9002), urgent_escalation_chat_ids=(), telegram_token="synthetic",
        )))
        self.enterContext(patch.object(reviewer_api, "_codes", {}))
        self.enterContext(patch.object(reviewer_api, "_sessions", {}))
        telegram = self.enterContext(patch.object(reviewer_api.httpx, "post"))
        with ThreadingHTTPServer(("127.0.0.1", 0), reviewer_api.ReviewerHandler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            client = HTTPConnection(*server.server_address, timeout=5)

            def request(path="", data=None, auth=""):
                client.request(
                    "GET" if data is None else "POST", "/api/reviewer" + path,
                    body=None if data is None else json.dumps(data),
                    headers={"Content-Type": "application/json", "Authorization": auth},
                )
                response = client.getresponse()
                return response.status, json.loads(response.read())

            try:
                self.assertEqual(request()[0], 401)
                self.assertEqual(request("/send-code", {"contact": "9001"})[0], 202)
                telegram.assert_called_once()
                delivery = telegram.call_args.kwargs["json"]
                self.assertEqual(delivery["chat_id"], 9001)
                code = delivery["text"].split(": ", 1)[1].split(".", 1)[0]
                status, session = request("/verify-code", {"contact": "9001", "code": code})
                self.assertEqual(status, 200)
                auth = "Basic " + base64.b64encode(f'9001:{session["token"]}'.encode()).decode()
                status, dashboard = request(auth=auth)
                self.assertEqual(status, 200)
                self.assertEqual(dashboard["cases"][0]["id"], case_id)
                self.assertEqual(dashboard["cases"][0]["photo_count"], 1)
                self.assertEqual(request("/fee", {"id": case_id, "rupees": 300}, auth)[0], 409)
                self.assertEqual(request("/ack", {"id": case_id}, auth)[0], 200)
                self.assertEqual(request("/fee", {"id": case_id, "rupees": 300}, auth)[0], 200)
                self.assertEqual(request(auth=auth)[1]["cases"][0]["cash_fee"], 300)
            finally:
                client.close()
                server.shutdown()
                thread.join()

        asyncio.run(scheduler._send_review_updates(application))
        messages = [call.kwargs for call in application.bot.send_message.await_args_list]
        self.assertEqual([message["chat_id"] for message in messages], [101, 101])
        self.assertIn("acknowledgement", messages[0]["text"].lower())
        self.assertIn("Consultation fee · ₹300", messages[1]["text"])
        self.assertIn("Cash quote", messages[1]["text"])
        self.assertEqual(
            messages[1]["reply_markup"].inline_keyboard[0][0].callback_data, f"fee-home:{case_id}",
        )

    def test_demo_photo_timeout_and_priority_bypass(self) -> None:
        photo = Path(self.temp_dir.name) / "fixture.jpg"
        photo.write_bytes(b"mock photo")
        standard = self.create_open_case(source="telegram_photo")
        db.add_case_attachment(standard, photo)
        with db.connection() as conn:
            conn.execute("UPDATE cases SET created_at='2021-01-01T00:00:00+00:00' WHERE id=?", (standard,))
        priority = self.create_open_case(contact_priority="priority", source="telegram_button_help_request")
        application = self.create_application()
        with patch.dict(escalation.os.environ, {"TELEGRAM_ROLEPLAY_PHOTOS_AFTER": "2020"}):
            self.assertEqual(asyncio.run(escalation.send_attempt(application, standard)), "sent")
            self.assertIn("Photo assessment unavailable", application.bot.send_photo.await_args.kwargs["caption"])
            self.assertEqual(asyncio.run(escalation.send_attempt(application, priority)), "sent")
            self.assertEqual(application.bot.send_message.await_args.kwargs["chat_id"], 9101)

    def test_standard_photo_without_analysis_still_delivers_one_report(self) -> None:
        escalation.settings.open_farmer_registration = True
        escalation.settings.photo_analysis_chat_ids = (999,)
        case_id = self.create_open_case(source="telegram_photo")
        photo = Path(self.temp_dir.name) / "fixture.jpg"
        photo.write_bytes(b"mock photo")
        db.add_case_attachment(case_id, photo)
        application = self.create_application()
        with patch.dict(escalation.os.environ, {"TELEGRAM_ROLEPLAY_PHOTOS_AFTER": "2020"}):
            self.assertEqual(asyncio.run(escalation.send_attempt(application, case_id)), "sent")
        application.bot.send_photo.assert_awaited_once()
        caption = application.bot.send_photo.await_args.kwargs["caption"]
        self.assertIn("Photo assessment unavailable.", caption)
        self.assertIn("Simulated contact · Not veterinary review", caption)
        self.assertEqual(application.bot.send_message.await_args.kwargs["chat_id"], 101)

    def test_normal_broadcast_stays_open_and_only_one_reviewer_can_accept(self) -> None:
        escalation.settings.standard_broadcast_enabled = True
        case_id = self.create_open_case(source="telegram_photo")
        photo = Path(self.temp_dir.name) / "fixture.jpg"
        photo.write_bytes(b"mock photo")
        db.add_case_attachment(case_id, photo)
        application = self.create_application()
        actors = ("simulated_team_member:9001", "simulated_team_member:9002")
        with patch.dict(escalation.os.environ, {"TELEGRAM_ROLEPLAY_PHOTOS_AFTER": "2020"}):
            attachment = db.next_demo_photo("2020")
            db.save_demo_photo_assessment(attachment["id"], {
                "status": "ready", "findings": ["Visible patch"], "possible_conditions": [],
            })
            self.assertEqual(asyncio.run(escalation.send_attempt(application, case_id)), "sent")
        self.assertEqual({call.kwargs["chat_id"] for call in application.bot.send_photo.await_args_list}, {9001, 9002})
        self.assertTrue(all("Visible patch" in call.kwargs["caption"] for call in application.bot.send_photo.await_args_list))
        self.assertIsNone(db.get_case(case_id)["next_attempt_at"])
        self.assertEqual([len(db.reviewer_cases(actor)) for actor in actors], [1, 1])
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda actor: db.acknowledge_case(case_id, actor, assigned_only=True), actors))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(db.get_case(case_id)["acknowledged_by"], actors[results.index(True)])
        self.assertEqual(db.reviewer_cases(actors[results.index(False)]), [])

    def test_failed_send_is_recorded_and_remains_retryable(self) -> None:
        case_id = self.create_open_case()
        send_message = AsyncMock(side_effect=RuntimeError("simulated transport failure"))

        result = asyncio.run(escalation.send_attempt(self.create_application(send_message), case_id))

        case = db.get_case(case_id)
        self.assertEqual(result, "failed")
        self.assertEqual(case["status"], "delivery_unconfirmed")
        self.assertEqual(case["attempt_count"], 1)
        self.assertIsNotNone(case["next_attempt_at"])
        self.assertEqual(db.pending_cases("9999-01-01T00:00:00+00:00")[0]["id"], case_id)
        self.assertEqual(send_message.await_count, 1)
        self.assertIn(
            "escalation_send_unconfirmed",
            {event["event_type"] for event in db.events_for_case(case_id)},
        )

    def test_interrupted_attempt_is_recovered_as_unconfirmed_and_resumed(self) -> None:
        case_id = self.create_open_case()
        self.assertIn(case_id, {row["id"] for row in db.pending_cases("9999-01-01T00:00:00+00:00")})
        self.assertEqual(db.claim_escalation_attempt(case_id, "routing_pending", 0), 1)
        self.assertIsNone(db.claim_escalation_attempt(case_id, "routing_pending", 0))

        recovered = db.recover_interrupted_escalation_sends()
        case = db.get_case(case_id)
        self.assertEqual(recovered, 1)
        self.assertEqual(case["status"], "delivery_unconfirmed")
        self.assertIsNotNone(case["next_attempt_at"])
        self.assertIn("escalation_send_interrupted", {event["event_type"] for event in db.events_for_case(case_id)})

        send_message = AsyncMock()
        application = self.create_application(send_message)
        result = asyncio.run(escalation.send_attempt(application, case_id))
        self.assertEqual(result, "awaiting_final_ack_window")
        self.assertIsNotNone(db.get_case(case_id)["next_attempt_at"])
        result = asyncio.run(escalation.send_attempt(application, case_id))
        self.assertEqual(result, "exhausted")
        self.assertEqual(db.get_case(case_id)["status"], "awaiting_human_ack")
        self.assertEqual(send_message.await_args_list[0].kwargs["chat_id"], 9002)

    def test_fallback_is_bounded_and_case_remains_open_after_no_ack(self) -> None:
        case_id = self.create_open_case()
        send_message = AsyncMock()
        application = self.create_application(send_message)

        first_result = asyncio.run(escalation.send_attempt(application, case_id))
        second_result = asyncio.run(escalation.send_attempt(application, case_id))
        case = db.get_case(case_id)
        self.assertEqual(second_result, "awaiting_final_ack_window")
        self.assertIsNotNone(case["next_attempt_at"])
        self.assertNotIn("no_acknowledgement_status_sent", {event["event_type"] for event in db.events_for_case(case_id)})
        final_result = asyncio.run(escalation.send_attempt(application, case_id))

        case = db.get_case(case_id)
        self.assertEqual(first_result, "sent")
        self.assertEqual(final_result, "exhausted")
        self.assertEqual([call.kwargs["chat_id"] for call in send_message.await_args_list], [9001, 9002, 101])
        self.assertEqual(case["status"], "awaiting_human_ack")
        self.assertEqual(case["attempt_count"], 2)
        self.assertIsNone(case["next_attempt_at"])
        self.assertIn("SIMULATED DEMO CONTACT — NOT A VETERINARIAN REVIEW", send_message.await_args_list[0].kwargs["text"])
        event_types = {event["event_type"] for event in db.events_for_case(case_id)}
        self.assertIn("automated_escalation_attempts_exhausted", event_types)
        self.assertIn("no_acknowledgement_status_sent", event_types)
        sent_event = next(event for event in db.events_for_case(case_id) if event["event_type"] == "escalation_summary_sent")
        self.assertTrue(sent_event["payload"]["simulated"])
        callback_data = send_message.await_args_list[0].kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        self.assertEqual(callback_data, f"contact_ack:{case_id}")

    def test_photo_follow_up_also_identifies_simulated_contact(self) -> None:
        case_id = self.create_open_case()
        photo_path = Path(self.temp_dir.name) / "synthetic-photo.jpg"
        photo_path.write_bytes(b"synthetic image bytes")
        send_message = AsyncMock()
        send_photo = AsyncMock(return_value=SimpleNamespace(message_id=12))
        application = self.create_application(send_message, send_photo)

        with patch.object(db, "case_attachments", return_value=[{"id": 4, "path": str(photo_path)}]):
            result = asyncio.run(escalation.send_attempt(application, case_id))

        self.assertEqual(result, "sent")
        send_photo.assert_awaited_once()
        self.assertIn("SIMULATED DEMO CONTACT", send_photo.await_args.kwargs["caption"])
        self.assertIn("NOT A VETERINARIAN REVIEW", send_photo.await_args.kwargs["caption"])
        event = next(event for event in db.events_for_case(case_id) if event["event_type"] == "escalation_photo_sent")
        self.assertTrue(event["payload"]["simulated"])
        self.assertEqual(event["payload"]["message_id"], 12)

    def test_no_configured_recipients_does_not_claim_a_send(self) -> None:
        case_id = self.create_open_case()
        send_message = AsyncMock()
        self.escalation_settings_patch.stop()
        self.escalation_settings_patch = patch.object(
            escalation,
            "settings",
            SimpleNamespace(
                escalation_chat_ids=(),
                urgent_escalation_chat_ids=(),
                retries_before_fallback=0,
                retry_interval_seconds=30,
            ),
        )
        self.escalation_settings_patch.start()

        result = asyncio.run(escalation.send_attempt(self.create_application(send_message), case_id))

        case = db.get_case(case_id)
        self.assertEqual(result, "no_contacts")
        self.assertEqual(case["status"], "human_review_required")
        self.assertEqual(case["attempt_count"], 0)
        self.assertIsNone(case["next_attempt_at"])
        send_message.assert_not_awaited()

    def test_simulated_escalation_summary_is_honest_about_review_boundary(self) -> None:
        case_id = self.create_open_case()
        case = db.get_case(case_id)
        with patch.object(db, "case_attachments", return_value=[]):
            summary = escalation._summary(case)

        self.assertIn("SIMULATED DEMO CONTACT", summary)
        self.assertIn("NOT A VETERINARIAN REVIEW", summary)
        self.assertIn("Clinical urgency: disabled", summary)

    def test_exhausted_delivery_failures_do_not_claim_no_acknowledgement(self) -> None:
        case_id = self.create_open_case()

        async def fail_contacts_but_accept_caretaker_status(*, chat_id: int, **_kwargs: object) -> None:
            if chat_id in {9001, 9002}:
                raise RuntimeError("simulated transport failure")

        send_message = AsyncMock(side_effect=fail_contacts_but_accept_caretaker_status)
        application = self.create_application(send_message)

        first_result = asyncio.run(escalation.send_attempt(application, case_id))
        second_result = asyncio.run(escalation.send_attempt(application, case_id))
        self.assertEqual(second_result, "awaiting_final_ack_window")
        final_result = asyncio.run(escalation.send_attempt(application, case_id))

        case = db.get_case(case_id)
        events = db.events_for_case(case_id)
        self.assertEqual(first_result, "failed")
        self.assertEqual(final_result, "exhausted")
        self.assertEqual(case["status"], "delivery_unconfirmed")
        self.assertEqual(case["attempt_count"], 2)
        self.assertIn("delivery_exhaustion_status_sent", {event["event_type"] for event in events})
        self.assertNotIn("no_acknowledgement_status_sent", {event["event_type"] for event in events})
        self.assertIn("Telegram ಯಾವುದೇ simulated demo ಸಂಪರ್ಕ ಸಂದೇಶ", send_message.await_args_list[-1].kwargs["text"])

    def test_priority_unregistered_request_uses_priority_then_standard_contacts(self) -> None:
        case_id = self.create_open_case(
            contact_priority="priority",
            source="telegram_text_help_request",
        )
        send_message = AsyncMock()
        application = self.create_application(send_message)

        first = asyncio.run(escalation.queue_human_review(application, case_id))
        second = asyncio.run(escalation.send_attempt(application, case_id))
        third = asyncio.run(escalation.send_attempt(application, case_id))

        self.assertEqual((first, second, third), ("sent", "sent", "sent"))
        self.assertEqual(
            [call.kwargs["chat_id"] for call in send_message.await_args_list],
            [9101, 9102, 9001],
        )
        self.assertIn("unregistered / identity not required", send_message.await_args_list[0].kwargs["text"])
        self.assertIn("clinical urgency has not been assessed", send_message.await_args_list[0].kwargs["text"])
        self.assertIn("NOT A VETERINARIAN REVIEW", send_message.await_args_list[0].kwargs["text"])
        sent_events = [event for event in db.events_for_case(case_id) if event["event_type"] == "escalation_summary_sent"]
        by_target_index = {event["payload"]["target_index"]: event for event in sent_events}
        self.assertEqual(by_target_index[0]["payload"]["contact_stage"], "priority_contact")
        self.assertEqual(by_target_index[2]["payload"]["contact_stage"], "backup_contact")

    def test_inline_acknowledgement_button_records_simulated_receipt(self) -> None:
        case_id = self.create_open_case(contact_priority="priority")
        send_message = AsyncMock()
        application = self.create_application(send_message)
        asyncio.run(escalation.queue_human_review(application, case_id))
        query = SimpleNamespace(
            data=f"contact_ack:{case_id}",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_chat=SimpleNamespace(id=9101, type="private"),
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock())),
            user_data={},
        )
        with patch.object(
            bot_module,
            "settings",
            SimpleNamespace(
                allowed_chat_ids=(101,),
                escalation_chat_ids=(9001, 9002),
                urgent_escalation_chat_ids=(9101, 9102),
            ),
        ):
            asyncio.run(bot_module.callback(update, context))

        case = db.get_case(case_id)
        self.assertEqual(case["status"], "acknowledged")
        self.assertEqual(case["acknowledged_by"], "simulated_team_member:9101")
        query.answer.assert_awaited_once()
        markup = query.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        self.assertEqual([button.callback_data for row in markup.inline_keyboard for button in row],
                         [f"contact_fee:{case_id}"])
        context.application.bot.send_message.assert_awaited_once()

        query.data = f"contact_outcome:{case_id}:completed"
        asyncio.run(bot_module.callback(update, context))
        self.assertEqual(db.get_case(case_id)["status"], "acknowledged")
        context.application.bot.send_message.assert_awaited_once()

    def test_acknowledgement_stops_further_contact_attempts(self) -> None:
        case_id = self.create_open_case(contact_priority="priority")
        send_message = AsyncMock()
        application = self.create_application(send_message)
        asyncio.run(escalation.queue_human_review(application, case_id))

        self.assertTrue(db.acknowledge_case(case_id, "simulated_team_member:9101"))
        result = asyncio.run(escalation.send_attempt(application, case_id))
        self.assertEqual(result, "not_pending")
        self.assertEqual(send_message.await_count, 1)
        self.assertEqual(db.get_case(case_id)["status"], "acknowledged")

    def test_contact_acceptance_during_retry_is_not_overwritten(self) -> None:
        case_id = self.create_open_case()
        application = self.create_application()
        asyncio.run(escalation.send_attempt(application, case_id))
        self.assertFalse(db.acknowledge_case(case_id, "simulated_team_member:9002", assigned_only=True))

        async def accept_during_send(**kwargs):
            self.assertEqual(kwargs["chat_id"], 9002)
            self.assertTrue(db.acknowledge_case(case_id, "simulated_team_member:9001", assigned_only=True))

        application.bot.send_message.side_effect = accept_during_send
        asyncio.run(escalation.send_attempt(application, case_id))
        case = db.get_case(case_id)
        self.assertEqual(case["status"], "acknowledged")
        self.assertIsNone(case["next_attempt_at"])

    def test_emergency_broadcast_windows_persist_and_late_acceptance_is_rejected(self) -> None:
        escalation.settings.emergency_windows_enabled = True
        escalation.settings.emergency_vip_seconds = 300
        escalation.settings.emergency_regular_seconds = 600
        application = self.create_application()
        with patch.object(db, "now_iso", return_value="2026-12-13T00:00:00+00:00"):
            case_id = self.create_open_case(contact_priority="priority", source="telegram_button_help_request")
            self.assertEqual(asyncio.run(escalation.send_attempt(application, case_id)), "sent")
            self.assertEqual({call.kwargs["chat_id"] for call in application.bot.send_message.await_args_list}, {9101, 9102})
            self.assertEqual(db.get_case(case_id)["next_attempt_at"], "2026-12-13T00:05:00+00:00")
            self.assertEqual(len(db.reviewer_cases("simulated_team_member:9101")), 1)
            self.assertEqual(db.reviewer_cases("simulated_team_member:9001"), [])
        application.bot.send_message.reset_mock()
        with patch.object(db, "now_iso", return_value="2026-12-13T00:05:00+00:00"):
            self.assertEqual(asyncio.run(escalation.send_attempt(application, case_id)), "sent")
            self.assertEqual({call.kwargs["chat_id"] for call in application.bot.send_message.await_args_list}, {9001, 9002})
            self.assertEqual(db.get_case(case_id)["next_attempt_at"], "2026-12-13T00:15:00+00:00")
        with patch.object(db, "now_iso", return_value="2026-12-13T00:15:00+00:00"):
            self.assertFalse(db.acknowledge_case(case_id, "simulated_team_member:9102", assigned_only=True))
            self.assertEqual(asyncio.run(escalation.send_attempt(application, case_id)), "exhausted")
            self.assertEqual(db.get_case(case_id)["status"], "routing_unsuccessful")

    def test_unapproved_urgent_label_fails_closed_to_standard_review(self) -> None:
        case_id = self.create_open_case()
        send_message = AsyncMock()
        application = self.create_application(send_message)

        result = asyncio.run(escalation.queue_human_review(application, case_id, "urgent"))

        case = db.get_case(case_id)
        self.assertEqual(result, "sent")
        self.assertEqual(case["triage_status"], "human_review_required")
        self.assertEqual(case["contact_priority"], "standard")
        self.assertEqual(send_message.await_args_list[0].kwargs["chat_id"], 9001)


if __name__ == "__main__":
    unittest.main()
