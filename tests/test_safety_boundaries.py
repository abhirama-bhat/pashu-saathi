from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import triage
from app import bot as bot_module
from app import transcription
from app.intents import classify_voice_query
from app.llm import _validate_facts
from app.transcription import UnsupportedTranscriptionScriptError, VoiceTranscript


class FailClosedTriageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.rules_path = Path(self.temp_dir.name) / "rules.json"
        self.settings_patch = patch.object(triage, "settings", SimpleNamespace(rules_path=self.rules_path))
        self.settings_patch.start()

    def tearDown(self) -> None:
        self.settings_patch.stop()
        self.temp_dir.cleanup()

    def write_rules(self, value: object) -> None:
        self.rules_path.write_text(json.dumps(value), encoding="utf-8")

    def approved_fixture_rules(self, rules: list[dict[str, object]], *, expires_at: str = "2099-12-31") -> dict[str, object]:
        return {
            "enabled": True,
            "version": "synthetic-validator-fixture",
            "approved_by": "synthetic fixture only; not veterinarian approval",
            "approved_at": "2026-12-01T00:00:00+00:00",
            "expires_at": expires_at,
            "rules": rules,
        }

    def assert_human_review(self, facts: object | None = None) -> None:
        result = triage.evaluate(facts if facts is not None else {"reported_quotes": ["synthetic sample words"]})
        self.assertEqual(result.status, "human_review_required")

    def test_missing_rules_file_fails_closed(self) -> None:
        self.assert_human_review()

    def test_malformed_json_fails_closed(self) -> None:
        self.rules_path.write_text("{", encoding="utf-8")
        self.assert_human_review()

    def test_non_object_json_fails_closed(self) -> None:
        self.rules_path.write_text("[]", encoding="utf-8")
        self.assert_human_review()

    def test_disabled_unconfigured_rules_fail_closed(self) -> None:
        self.write_rules(
            {
                "enabled": False,
                "version": "unconfigured",
                "approved_by": None,
                "approved_at": None,
                "rules": [],
            }
        )
        self.assert_human_review()

    def test_enabled_rules_without_approval_fail_closed(self) -> None:
        self.write_rules(
            {
                "enabled": True,
                "version": "unapproved",
                "approved_by": None,
                "approved_at": None,
                "rules": [],
            }
        )
        self.assert_human_review()

    def test_clinical_gate_stays_locked_even_if_json_claims_approval(self) -> None:
        self.write_rules(
            {
                "enabled": True,
                "version": "synthetic-only",
                "approved_by": "synthetic fixture, not a real veterinarian",
                "approved_at": "2099-01-01",
                "rules": [{"match_quotes": ["synthetic observation"], "outcome": "urgent"}],
            }
        )
        self.assert_human_review({"reported_quotes": ["synthetic observation"], "unclear_quotes": []})

    def test_conflicting_synthetic_rules_fail_closed_when_testing_validator(self) -> None:
        self.write_rules(self.approved_fixture_rules([
            {"match_quotes": ["synthetic observation"], "outcome": "urgent"},
            {"match_quotes": ["synthetic observation"], "outcome": "not_urgent", "template_key": "synthetic"},
        ]))
        with patch.object(triage, "CLINICAL_TRIAGE_ACTIVATION_REVIEWED", True):
            self.assert_human_review({"reported_quotes": ["synthetic observation"], "unclear_quotes": []})

    def test_missing_or_unclear_observations_fail_closed_with_active_validator_fixture(self) -> None:
        self.write_rules(self.approved_fixture_rules([
            {"match_quotes": ["synthetic observation"], "outcome": "urgent"},
        ]))
        with patch.object(triage, "CLINICAL_TRIAGE_ACTIVATION_REVIEWED", True):
            self.assert_human_review({"reported_quotes": ["synthetic observation"]})
            self.assert_human_review({"reported_quotes": [], "unclear_quotes": []})
            self.assert_human_review({"reported_quotes": ["synthetic observation"], "unclear_quotes": ["unclear synthetic phrase"]})

    def test_conflicting_observation_values_fail_closed(self) -> None:
        self.write_rules(self.approved_fixture_rules([
            {"match_quotes": ["synthetic observation A"], "outcome": "urgent"},
            {"match_quotes": ["synthetic observation B"], "outcome": "not_urgent", "template_key": "synthetic"},
        ]))
        with patch.object(triage, "CLINICAL_TRIAGE_ACTIVATION_REVIEWED", True):
            self.assert_human_review({
                "reported_quotes": ["synthetic observation A", "synthetic observation B"],
                "unclear_quotes": [],
            })

    def test_veterinarian_defined_conflict_quote_fails_closed(self) -> None:
        self.write_rules(self.approved_fixture_rules([
            {
                "match_quotes": ["synthetic observation A"],
                "conflicts_with_quotes": ["synthetic contradictory observation"],
                "outcome": "urgent",
            },
        ]))
        with patch.object(triage, "CLINICAL_TRIAGE_ACTIVATION_REVIEWED", True):
            self.assert_human_review({
                "reported_quotes": ["synthetic observation A", "synthetic contradictory observation"],
                "unclear_quotes": [],
            })

    def test_expired_rules_fail_closed(self) -> None:
        self.write_rules(self.approved_fixture_rules([
            {"match_quotes": ["synthetic observation"], "outcome": "urgent"},
        ], expires_at="2000-01-01"))
        with patch.object(triage, "CLINICAL_TRIAGE_ACTIVATION_REVIEWED", True):
            self.assert_human_review({"reported_quotes": ["synthetic observation"], "unclear_quotes": []})

    def test_unconfigured_triage_stays_fail_closed_with_missing_facts(self) -> None:
        self.write_rules(
            {
                "enabled": False,
                "version": "unconfigured",
                "approved_by": None,
                "approved_at": None,
                "rules": [],
            }
        )
        result = triage.evaluate(None)
        self.assertEqual(result.status, "human_review_required")


class DeterministicVoiceIntentTests(unittest.TestCase):
    def test_kannada_herd_option_maps_to_fixed_intent(self) -> None:
        self.assertEqual(classify_voice_query("ನನ್ನ ಹಿಂಡು"), ("herd", False))

    def test_kannada_rejection_maps_to_fixed_intent(self) -> None:
        self.assertEqual(classify_voice_query("ತಪ್ಪಾಗಿದೆ"), ("reject", False))

    def test_unclear_navigation_does_not_guess_an_intent(self) -> None:
        self.assertEqual(classify_voice_query("ಈ ಆಯ್ಕೆಯನ್ನು ತೆರೆ"), (None, True))

    def test_kannada_and_english_registration_map_to_fixed_intent(self) -> None:
        self.assertEqual(classify_voice_query("ಹಸು ಸೇರಿಸಿ"), ("add_animal", False))
        self.assertEqual(classify_voice_query("register a cow"), ("add_animal", False))

    def test_reminder_lookup_history_status_and_human_help_are_supported(self) -> None:
        self.assertEqual(classify_voice_query("ನನ್ನ ನೆನಪುಗಾರಿಕೆ ತೋರಿಸು"), ("reminder_lookup", False))
        self.assertEqual(classify_voice_query("ಪ್ರಾಣಿ ವರದಿ ಇತಿಹಾಸ"), ("history", False))
        self.assertEqual(classify_voice_query("ನನ್ನ ಪ್ರಕರಣದ ಸ್ಥಿತಿ"), ("case_status", False))
        self.assertEqual(classify_voice_query("ನನಗೆ ಈಗ ಮಾನವ ಸಹಾಯ ಬೇಕು"), ("request_help", False))

    def test_feature_questions_do_not_become_illness_reports(self) -> None:
        self.assertEqual(classify_voice_query("ಪ್ರಾಣಿಯನ್ನು ಹೇಗೆ ನೋಂದಾಯಿಸುವುದು?"), (None, True))
        self.assertEqual(classify_voice_query("How do I open reminders?"), (None, True))

    def test_contact_command_is_not_taken_from_part_of_a_report(self) -> None:
        self.assertEqual(classify_voice_query("ಹಸು ಮೇವು ತಿಂದಿಲ್ಲ. ಈಗ ಮಾನವ ಸಹಾಯ ಬೇಕು"), (None, False))
        self.assertEqual(classify_voice_query("ದೃಢೀಕರಿಸಿ?"), (None, True))
        self.assertEqual(classify_voice_query("ಹೌದು, ಕಳುಹಿಸಿ."), ("confirm", False))


class KannadaTranscriptionScriptTests(unittest.TestCase):
    def test_english_transcribes_locally_in_english_without_translation(self) -> None:
        with patch.object(transcription, "_whisper_model") as model:
            model.return_value.transcribe.return_value = (
                iter([SimpleNamespace(text="My herd")]),
                SimpleNamespace(language_probability=1.0),
            )
            result = transcription.transcribe_english(Path("sample.oga"))
        self.assertEqual(result, VoiceTranscript("My herd"))
        self.assertEqual(model.return_value.transcribe.call_args.kwargs["language"], "en")
        self.assertEqual(model.return_value.transcribe.call_args.kwargs["task"], "transcribe")

    def test_non_kannada_script_is_rejected(self) -> None:
        model = SimpleNamespace(
            transcribe=lambda *_args, **_kwargs: (
                iter([SimpleNamespace(text="नत्रा हिंदु")]),
                SimpleNamespace(language_probability=1.0),
            )
        )
        with patch.object(transcription, "_whisper_model", return_value=model):
            with self.assertRaises(UnsupportedTranscriptionScriptError):
                transcription.transcribe_kannada(Path("synthetic.oga"))

    def test_kannada_transcript_is_preserved(self) -> None:
        model = SimpleNamespace(
            transcribe=lambda *_args, **_kwargs: (
                iter([SimpleNamespace(text=" ನನ್ನ ಹಿಂಡು ")]),
                SimpleNamespace(language_probability=1.0),
            )
        )
        with patch.object(transcription, "_whisper_model", return_value=model):
            result = transcription.transcribe_kannada(Path("synthetic.oga"))
        self.assertEqual(result, VoiceTranscript("ನನ್ನ ಹಿಂಡು"))

    def test_forced_language_score_does_not_override_weak_decoding(self) -> None:
        with patch.object(transcription, "_whisper_model") as model:
            model.return_value.transcribe.return_value = (
                iter([SimpleNamespace(text="ನನ್ನ ಹಿಂಡು", avg_logprob=-1.5, compression_ratio=1.0)]),
                SimpleNamespace(
                    language_probability=1.0,
                    transcription_options=SimpleNamespace(log_prob_threshold=-1.0, compression_ratio_threshold=2.4),
                ),
            )
            result = transcription.transcribe_kannada(Path("synthetic.oga"))
        self.assertEqual(result, VoiceTranscript("ನನ್ನ ಹಿಂಡು", ("low_decoder_score",)))

    def test_digits_only_are_accepted_only_when_answering_the_count_prompt(self) -> None:
        model = SimpleNamespace(
            transcribe=lambda *_args, **_kwargs: (
                iter([SimpleNamespace(text="12.")]),
                SimpleNamespace(language_probability=1.0),
            )
        )
        with patch.object(transcription, "_whisper_model", return_value=model):
            self.assertEqual(transcription.transcribe_kannada(Path("sample.oga"), allow_count=True).text, "12")
            with self.assertRaises(UnsupportedTranscriptionScriptError):
                transcription.transcribe_kannada(Path("sample.oga"))


class KannadaVoiceFallbackTests(unittest.TestCase):
    def test_transient_audio_cleanup_only_removes_voice_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "uploads"
            root.mkdir()
            audio_path = root / "voice-orphan.oga"
            photo_path = root / "case-photo.jpg"
            audio_path.write_bytes(b"synthetic audio")
            photo_path.write_bytes(b"synthetic photo")

            with patch.object(bot_module.db, "log_event") as log_event:
                removed, failures = bot_module.cleanup_transient_audio_files(root)

            self.assertEqual((removed, failures), (1, 0))
            self.assertFalse(audio_path.exists())
            self.assertTrue(photo_path.exists())
            log_event.assert_called_once_with(
                "temporary_audio_cleanup",
                actor="system",
                payload={"removed": 1, "failures": 0},
            )

    def test_wrong_script_prompts_repeat_without_creating_case_or_calling_llm(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            async def run_inline(function, *args, **kwargs):
                return function(*args, **kwargs)

            message = SimpleNamespace(
                voice=SimpleNamespace(file_size=100, file_id="synthetic-voice"),
                reply_text=AsyncMock(),
            )
            update = SimpleNamespace(
                message=message,
                effective_message=message,
                effective_chat=SimpleNamespace(id=101, type="private"),
            )
            telegram_file = SimpleNamespace(download_to_drive=AsyncMock())
            context = SimpleNamespace(
                bot=SimpleNamespace(get_file=AsyncMock(return_value=telegram_file)),
                user_data={},
            )
            fake_settings = SimpleNamespace(
                allowed_chat_ids=(101,),
                uploads_path=Path(temp_dir),
            )

            with (
                patch.object(bot_module, "settings", fake_settings),
                patch.object(bot_module.db, "chat_language", return_value="kn"),
                patch.object(bot_module, "_has_demo_data_consent", return_value=True),
                patch.object(bot_module.asyncio, "to_thread", side_effect=run_inline),
                patch.object(
                    bot_module,
                    "transcribe_kannada",
                    side_effect=UnsupportedTranscriptionScriptError("wrong script"),
                ),
                patch.object(bot_module.db, "log_event") as log_event,
                patch.object(bot_module, "transcription_failure") as transcription_failure,
                patch.object(bot_module, "process_transcript") as process_transcript,
            ):
                asyncio.run(asyncio.wait_for(bot_module.voice_message(update, context), timeout=3))

            telegram_file.download_to_drive.assert_awaited_once()
            self.assertEqual(message.reply_text.await_count, 2)
            self.assertIn("ವರದಿ ಕಳುಹಿಸಿಲ್ಲ", message.reply_text.await_args.args[0])
            self.assertIsNotNone(message.reply_text.await_args.kwargs["reply_markup"])
            log_event.assert_called_once_with(
                "voice_transcription_rejected",
                actor="local_whisper",
                payload={"reason": "no_kannada_letters"},
            )
            transcription_failure.assert_not_called()
            process_transcript.assert_not_called()


class ExtractedQuoteValidationTests(unittest.TestCase):
    def test_exact_substring_is_preserved(self) -> None:
        result = _validate_facts(
            {"reported_quotes": ["sample phrase"], "unclear_quotes": []},
            "The caretaker said sample phrase today.",
        )
        self.assertEqual(result["reported_quotes"], ["sample phrase"])

    def test_text_not_in_transcript_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            _validate_facts(
                {"reported_quotes": ["invented phrase"], "unclear_quotes": []},
                "The caretaker said sample phrase today.",
            )

    def test_extra_output_fields_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            _validate_facts(
                {"reported_quotes": [], "unclear_quotes": [], "urgency": "urgent"},
                "sample phrase",
            )


class ReportSummaryButtonTests(unittest.TestCase):
    def test_unallowlisted_button_press_shows_access_alert(self) -> None:
        query = SimpleNamespace(
            data="menu:help",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_chat=SimpleNamespace(id=202),
        )
        context = SimpleNamespace(user_data={})

        with patch.object(bot_module, "settings", SimpleNamespace(allowed_chat_ids=(101,))):
            asyncio.run(asyncio.wait_for(bot_module.callback(update, context), timeout=3))

        query.answer.assert_awaited_once_with(
            "ಈ ಡೆಮೋ ಒಂದೇ allowlisted private caretaker ಚಾಟ್‌ಗೆ ಮಾತ್ರ. ನಿರ್ವಾಹಕರನ್ನು ಸಂಪರ್ಕಿಸಿ.",
            show_alert=True,
        )
        query.edit_message_text.assert_not_awaited()

    def test_reject_button_records_rejection_without_routing(self) -> None:
        case_id = "SYNTHETIC1"
        query = SimpleNamespace(
            data=f"reject:{case_id}",
            message=SimpleNamespace(text="summary"),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_chat=SimpleNamespace(id=101, type="private"),
        )
        context = SimpleNamespace(
            user_data={"awaiting_fact_confirmation_case_id": case_id},
            application=object(),
        )
        case = {
            "id": case_id,
            "chat_id": 101,
            "status": "awaiting_caretaker_confirmation",
            "transcript_revision": 1,
        }

        with (
            patch.object(bot_module, "settings", SimpleNamespace(allowed_chat_ids=(101,))),
            patch.object(bot_module.db, "chat_language", return_value="kn"),
            patch.object(bot_module, "_has_demo_data_consent", return_value=True),
            patch.object(bot_module.db, "get_case", return_value=case),
            patch.object(bot_module.db, "update_case") as update_case,
            patch.object(bot_module.db, "log_event") as log_event,
            patch.object(bot_module, "queue_human_review", new_callable=AsyncMock) as queue,
        ):
            asyncio.run(asyncio.wait_for(bot_module.callback(update, context), timeout=3))

        query.answer.assert_awaited_once()
        query.edit_message_text.assert_awaited_once()
        self.assertIn(case_id, query.edit_message_text.await_args.args[0])
        self.assertIn("ಮಾನವ ಸಂಪರ್ಕಕ್ಕೆ ಕಳುಹಿಸಿಲ್ಲ", query.edit_message_text.await_args.args[0])
        update_case.assert_called_once_with(
            case_id,
            status="human_review_required",
            triage_status="human_review_required",
        )
        log_event.assert_called_once()
        queue.assert_not_awaited()
        self.assertNotIn("awaiting_fact_confirmation_case_id", context.user_data)

    def test_uncertain_voice_stays_unrouted_until_transcript_button_is_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            async def run_inline(function, *args, **kwargs):
                return function(*args, **kwargs)

            message = SimpleNamespace(
                voice=SimpleNamespace(file_size=100, file_id="synthetic-voice"),
                reply_text=AsyncMock(),
            )
            update = SimpleNamespace(
                message=message,
                effective_message=message,
                effective_chat=SimpleNamespace(id=101, type="private"),
            )
            telegram_file = SimpleNamespace(download_to_drive=AsyncMock())
            context = SimpleNamespace(
                bot=SimpleNamespace(get_file=AsyncMock(return_value=telegram_file)),
                user_data={},
                application=SimpleNamespace(),
            )
            fake_settings = SimpleNamespace(allowed_chat_ids=(101,), uploads_path=Path(temp_dir))
            extracted = {
                "case_id": "SYNTHETIC1",
                "transcript": "ಹಸು ಆಹಾರ ತಿನ್ನುತ್ತಿಲ್ಲ",
                "facts": {"reported_quotes": ["ಹಸು ಆಹಾರ ತಿನ್ನುತ್ತಿಲ್ಲ"], "unclear_quotes": []},
                "error": None,
            }
            with (
                patch.object(bot_module, "settings", fake_settings),
                patch.object(bot_module.db, "chat_language", return_value="kn"),
                patch.object(bot_module, "_has_demo_data_consent", return_value=True),
                patch.object(bot_module.asyncio, "to_thread", side_effect=run_inline),
                patch.object(
                    bot_module, "transcribe_kannada",
                    return_value=VoiceTranscript("ಹಸು ಆಹಾರ ತಿನ್ನುತ್ತಿಲ್ಲ", ("low_decoder_score",)),
                ),
                patch.object(bot_module.db, "log_event") as log_event,
                patch.object(bot_module, "process_transcript", return_value=extracted) as process_transcript,
                patch.object(bot_module, "_send_result", new_callable=AsyncMock) as send_result,
            ):
                asyncio.run(asyncio.wait_for(bot_module.voice_message(update, context), timeout=3))
                self.assertEqual(context.user_data["pending_uncertain_voice_transcript"], "ಹಸು ಆಹಾರ ತಿನ್ನುತ್ತಿಲ್ಲ")
                self.assertIn("ಹಸು ಆಹಾರ ತಿನ್ನುತ್ತಿಲ್ಲ", message.reply_text.await_args.args[0])
                use_button = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
                self.assertTrue(use_button.callback_data.startswith("voice-uncertain:"))
                self.assertTrue(use_button.callback_data.endswith(":use"))
                process_transcript.assert_not_called()
                log_event.assert_any_call(
                    "voice_transcription_uncertain",
                    actor="local_whisper",
                    payload={"language": "kn", "reasons": ["low_decoder_score"]},
                )

                query = SimpleNamespace(
                    data=use_button.callback_data,
                    message=message,
                    answer=AsyncMock(),
                    edit_message_text=AsyncMock(),
                )
                callback_update = SimpleNamespace(
                    callback_query=query,
                    effective_chat=SimpleNamespace(id=101, type="private"),
                    effective_message=message,
                )
                asyncio.run(asyncio.wait_for(bot_module.callback(callback_update, context), timeout=3))

            process_transcript.assert_called_once_with(
                "ಹಸು ಆಹಾರ ತಿನ್ನುತ್ತಿಲ್ಲ",
                chat_id=101,
                animal_id=None,
                source="telegram_voice",
            )
            send_result.assert_awaited_once_with(callback_update, context, extracted)


if __name__ == "__main__":
    unittest.main()
