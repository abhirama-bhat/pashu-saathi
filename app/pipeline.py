from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app import db
from app.llm import extract_facts
from app.transcription import transcribe_kannada


def _finish_case(
    *,
    case_id: str,
    transcript: str,
    animal_id: int | None,
) -> dict[str, Any]:
    try:
        facts, cache_hit, model = extract_facts(transcript)
        db.update_case(
            case_id,
            transcript=transcript,
            facts_json=json.dumps(facts, ensure_ascii=False),
            status="awaiting_caretaker_confirmation",
            triage_status="pending_confirmation",
            llm_cache_hit=int(cache_hit),
        )
        db.log_event(
            "facts_ready_for_caretaker_confirmation",
            case_id=case_id,
            actor="system",
            payload={"animal_id": animal_id, "cache_hit": cache_hit, "model": model},
        )
        return {"case_id": case_id, "transcript": transcript, "facts": facts, "cache_hit": cache_hit, "error": None}
    except Exception as exc:
        db.update_case(
            case_id,
            transcript=transcript,
            status="awaiting_caretaker_confirmation",
            triage_status="human_review_required",
        )
        db.log_event(
            "fact_extraction_unavailable",
            case_id=case_id,
            actor="system",
            payload={"error_type": type(exc).__name__},
        )
        return {"case_id": case_id, "transcript": transcript, "facts": {}, "cache_hit": False, "error": str(exc)}


def process_voice(audio_path: Path, *, chat_id: int, animal_id: int | None) -> dict[str, Any]:
    try:
        transcription = transcribe_kannada(audio_path)
        if transcription.review_reasons:
            raise ValueError("The transcript needs caretaker review.")
    except Exception as exc:
        return transcription_failure(chat_id=chat_id, animal_id=animal_id, error=exc)

    result = process_transcript(transcription.text, chat_id=chat_id, animal_id=animal_id, source="telegram_voice")
    db.log_event("transcription_completed", case_id=result["case_id"], actor="local_whisper", payload={"language": "kn"})
    return result


def transcription_failure(*, chat_id: int, animal_id: int | None, error: Exception) -> dict[str, Any]:
    db.log_event(
        "transcription_failed",
        actor="local_whisper",
        payload={"error_type": type(error).__name__},
    )
    return {
        "case_id": None,
        "transcript": "",
        "facts": {},
        "cache_hit": False,
        "error": "Transcription failed; no report was routed.",
    }


def process_transcript(
    transcript: str,
    *,
    chat_id: int,
    animal_id: int | None,
    source: str = "telegram_voice",
) -> dict[str, Any]:
    """Continue the report pipeline from a reviewed local transcript."""
    case_id = db.create_case(
        chat_id=chat_id,
        animal_id=animal_id,
        source=source,
        source_text=transcript if source == "telegram_text" else "",
        transcript=transcript,
        status="extraction_pending",
    )
    db.add_case_transcript_version(case_id, chat_id, source, transcript)
    db.log_event("transcript_ready_for_extraction", case_id=case_id, actor="python_orchestrator", payload={"source": source})
    return _finish_case(case_id=case_id, transcript=transcript, animal_id=animal_id)


def process_text(text: str, *, chat_id: int, animal_id: int | None) -> dict[str, Any]:
    return process_transcript(text, chat_id=chat_id, animal_id=animal_id, source="telegram_text")


def revise_transcript(case_id: str, transcript: str, *, chat_id: int) -> dict[str, Any] | None:
    """Re-extract a caretaker-corrected transcript for an owned draft case."""
    clean = transcript.strip()
    case = db.get_case_for_chat(case_id, chat_id)
    if (
        not clean
        or len(clean) > 4000
        or not case
        or case.get("status") != "awaiting_caretaker_confirmation"
    ):
        return None
    db.add_case_transcript_version(case_id, chat_id, "caretaker_correction", clean)
    db.update_case(
        case_id,
        transcript=clean,
        source_text=clean if case.get("source") == "telegram_text" else case.get("source_text", ""),
        facts_json="{}",
        status="extraction_pending",
        triage_status="pending_confirmation",
        rule_version="disabled",
        llm_cache_hit=0,
    )
    db.log_event("caretaker_corrected_transcript", case_id=case_id, actor="caretaker")
    return _finish_case(case_id=case_id, transcript=clean, animal_id=case.get("animal_id"))


def confirm_facts(case_id: str) -> tuple[bool, str]:
    case = db.get_case(case_id)
    if not case or case["status"] != "awaiting_caretaker_confirmation":
        return False, "This report is not awaiting confirmation."
    db.update_case(case_id, status="routing_pending")
    db.log_event("caretaker_confirmed_facts", case_id=case_id, actor="caretaker")
    return True, case["triage_status"]
