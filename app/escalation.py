from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import db, triage
from app.config import settings
from app.language import ui, use_language
from app.templates import render


def _next_attempt_time() -> str:
    due = datetime.now(timezone.utc) + timedelta(seconds=max(5, settings.retry_interval_seconds))
    return due.isoformat(timespec="seconds")


def emergency_contacts_text() -> str:
    all_contacts = db.list_emergency_contacts()
    contacts = all_contacts[:5]
    if not contacts:
        return ui("ಯಾವುದೇ ನೇರ ಸಂಪರ್ಕ ಸಂಖ್ಯೆಯನ್ನು ಹೊಂದಿಸಿಲ್ಲ.", "No direct contact numbers are configured.")
    lines = [f"{item['display_name']}: {item['phone_number']}" for item in contacts]
    if len(all_contacts) > len(contacts):
        lines.append(ui("ಹೆಚ್ಚಿನ ಸಂಪರ್ಕಗಳು ಸ್ಥಳೀಯ ಡ್ಯಾಶ್‌ಬೋರ್ಡ್‌ನಲ್ಲಿ ಇವೆ.", "The operator can see more contacts on the dashboard."))
    lines.append(ui(
        "ಈ ವಿವರಗಳು ಬಳಕೆದಾರರು ನಮೂದಿಸಿದವು ಮತ್ತು ಸ್ವತಂತ್ರವಾಗಿ ಪರಿಶೀಲಿಸಲ್ಪಟ್ಟಿಲ್ಲ; ಈ ವ್ಯವಸ್ಥೆ ಕರೆ ಅಥವಾ SMS ಮಾಡುವುದಿಲ್ಲ.",
        "The team entered these numbers and hasn't independently verified them. The bot does not call or text them.",
    ))
    return "\n".join(lines)


def _summary(case: dict[str, Any]) -> str:
    priority_requested = case.get("contact_priority") == "priority"
    explicit_human_request = case.get("source") in {
        "telegram_text_help_request",
        "telegram_voice_help_request",
        "telegram_button_help_request",
    }
    animal = case.get("animal_name") or ("unregistered / identity not required" if priority_requested else "not confirmed")
    facts = case.get("facts") or {}
    quotes = facts.get("reported_quotes", [])
    excerpts = "\n".join(f"- {item}" for item in quotes) if quotes else (case.get("transcript") or case.get("source_text") or "No transcript available.")
    approved_urgent = (
        case.get("triage_status") == "urgent"
        and triage.CLINICAL_TRIAGE_ACTIVATION_REVIEWED
        and case.get("rule_version") not in {None, "", "disabled", "unavailable"}
    )
    # The prototype's clinical rules stay disabled until a qualified
    # livestock veterinarian approves the full versioned package.
    routing_line = (
        f"Clinical urgency: veterinarian-approved rule version {case['rule_version']} selected human review."
        if approved_urgent
        else "Clinical urgency: disabled; this is an operational human-review request."
    )
    attachments = db.case_attachments(case["id"])
    image_note = f"\nPhoto attachments: {len(attachments)}. Open the photo for human review." if attachments else ""
    if explicit_human_request:
        request_line = "Caretaker explicitly requested a human now; clinical urgency has not been assessed."
    elif approved_urgent:
        request_line = "A veterinarian-approved rule selected priority contact; this message is not a diagnosis or treatment instruction."
    else:
        request_line = "This is an operational human-review request."
    return (
        f"SIMULATED DEMO CONTACT — NOT A VETERINARIAN REVIEW\n"
        f"PASHU SAATHI — human review requested\n"
        f"Case: {case['id']}\nAnimal: {animal}\n{request_line}\n{routing_line}\n"
        f"Reported words (not a diagnosis):\n{excerpts}{image_note}\n\n"
        "A team member is playing a simulated contact for this demo. This message is not veterinary review, diagnosis, treatment, or a promise that help is coming.\n"
        f"Tap Acknowledge receipt or send /ack {case['id']} to record receipt."
    )


def _targets_for_case(case: dict[str, Any]) -> tuple[tuple[int, ...], str, int]:
    farmer_chat_id = case.get("chat_id")
    standard = tuple(chat_id for chat_id in dict.fromkeys(settings.escalation_chat_ids) if chat_id != farmer_chat_id)
    if case.get("contact_priority") != "priority":
        return standard, "standard", 0
    priority = tuple(
        chat_id for chat_id in dict.fromkeys(getattr(settings, "urgent_escalation_chat_ids", ()))
        if chat_id != farmer_chat_id
    )
    targets = tuple(dict.fromkeys((*priority, *standard)))
    return targets, "priority", len(priority)


async def send_attempt(application: Any, case_id: str) -> str:
    case = db.get_case(case_id)
    if not case or case["status"] not in {"routing_pending", "delivery_unconfirmed", "awaiting_human_ack"}:
        return "not_pending"
    targets, route, priority_contact_count = _targets_for_case(case)
    if route == "priority" and getattr(settings, "emergency_windows_enabled", False):
        return await _send_emergency_window(application, case, targets, priority_contact_count)
    if not targets:
        db.update_case(case_id, status="human_review_required", next_attempt_at=None)
        db.log_event("escalation_contacts_not_configured", case_id=case_id, actor="scheduler")
        return "no_contacts"

    cutoff = os.getenv("TELEGRAM_ROLEPLAY_PHOTOS_AFTER")
    assessment = None
    photo = None
    vision_allowed = (
        not getattr(settings, "open_farmer_registration", False)
        or getattr(settings, "analyze_registered_farmer_photos", False)
        or case["chat_id"] in settings.photo_analysis_chat_ids
    )
    if cutoff and route == "standard" and case["source"].startswith("telegram_") and case["created_at"] >= cutoff:
        attachments = db.case_attachments(case_id)
        if len(attachments) == 1 and attachments[0]["media_type"] == "image":
            photo = attachments[0]
            assessments = db.demo_photo_assessments(case_id, cutoff) if vision_allowed else []
            assessment = assessments[0] if assessments else {"status": "unavailable"}
            deadline = datetime.fromisoformat(case["created_at"]) + timedelta(minutes=4)
            if assessment["status"] == "pending" and datetime.now(timezone.utc) < deadline:
                return "assessment_pending"
            if any(event["event_type"] == "roleplay_photo_assessment_bypassed" for event in db.events_for_case(case_id)):
                assessment = {"status": "unavailable"}

    if route == "standard" and getattr(settings, "standard_broadcast_enabled", False):
        return await _broadcast_standard(application, case, targets, photo, assessment)

    attempts_per_contact = max(1, settings.retries_before_fallback + 1)
    maximum_attempts = attempts_per_contact * len(targets)
    if int(case["attempt_count"]) >= maximum_attempts:
        already_delivered = any(
            event["event_type"] == "escalation_summary_sent"
            for event in db.events_for_case(case_id)
        )
        if not db.update_case(
            case_id,
            expected_status=case["status"],
            status="awaiting_human_ack" if already_delivered else "delivery_unconfirmed",
            next_attempt_at=None,
        ):
            return "not_pending"
        await _finish_exhausted_attempts(application, case_id, already_delivered)
        return "exhausted"

    attempt_number = db.claim_escalation_attempt(
        case_id,
        case["status"],
        int(case["attempt_count"]),
    )
    if attempt_number is None:
        return "already_in_flight"
    if assessment and assessment["status"] == "pending":
        db.log_event("roleplay_photo_assessment_bypassed", case_id=case_id, actor="scheduler")

    target_index = min((attempt_number - 1) // attempts_per_contact, len(targets) - 1)
    contact_stage = (
        "priority_contact" if route == "priority" and target_index < priority_contact_count
        else "backup_contact" if route == "priority"
        else "standard_contact"
    )
    earlier_photo_delivery = case["source"] == "telegram_photo" and any(
        event["event_type"] == "escalation_summary_sent" for event in db.events_for_case(case_id)
    )
    result, summary_sent = await _deliver_offer(
        application, case, targets[target_index], target_index, route, contact_stage, photo, assessment,
    )

    attempt_count = attempt_number
    exhausted = attempt_count >= maximum_attempts
    already_delivered = summary_sent or any(
        event["event_type"] == "escalation_summary_sent"
        for event in db.events_for_case(case_id)
    )
    status = "awaiting_human_ack" if already_delivered else "delivery_unconfirmed"
    db.update_case(
        case_id,
        expected_status="sending_contact",
        status=status,
        attempt_count=attempt_count,
        # Even the final recipient gets a complete acknowledgement window after
        # the last notification before we tell the caretaker nobody replied.
        next_attempt_at=_next_attempt_time(),
    )
    db.log_event(
        "escalation_attempt",
        case_id=case_id,
        actor="telegram",
        payload={
            "result": result,
            "target_index": target_index,
            "route": route,
            "contact_stage": contact_stage,
            "attempt": attempt_count,
            "simulated": True,
        },
    )
    if summary_sent and not earlier_photo_delivery:
        await _notify_photo_sent(application, case)
    if exhausted:
        return "awaiting_final_ack_window"
    return result


async def _deliver_offer(
    application: Any, case: dict, contact: int, target_index: int, route: str,
    contact_stage: str, photo: dict | None, assessment: dict | None,
) -> tuple[str, bool]:
    case_id = case["id"]
    summary_sent = False
    try:
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("📩 ಸ್ವೀಕೃತಿ ದಾಖಲಿಸಿ / Acknowledge receipt", callback_data=f"contact_ack:{case_id}")]]
        )
        if photo is not None:
            caption = _roleplay_photo_report(case, assessment)
            try:
                with open(photo["path"], "rb") as photo_file:
                    await application.bot.send_photo(
                        chat_id=contact, photo=photo_file, caption=caption, reply_markup=markup,
                    )
            except FileNotFoundError:
                await application.bot.send_message(
                    chat_id=contact, text=caption + "\nOriginal photo unavailable.", reply_markup=markup,
                )
        else:
            await application.bot.send_message(
                chat_id=contact, text=_summary(case), reply_markup=markup,
            )
        summary_sent = True
        db.log_event(
            "escalation_summary_sent",
            case_id=case_id,
            actor="telegram",
            payload={"target_index": target_index, "reviewer_actor": f"simulated_team_member:{contact}",
                     "route": route, "contact_stage": contact_stage, "simulated": True},
        )
        for attachment in [] if photo is not None else db.case_attachments(case_id):
            path = attachment.get("path", "")
            if path:
                try:
                    with open(path, "rb") as photo_file:
                        sent_photo = await application.bot.send_photo(
                            chat_id=contact,
                            photo=photo_file,
                            caption=(
                                "SIMULATED DEMO CONTACT — NOT A VETERINARIAN REVIEW. "
                                f"Report {case_id} · Caretaker-provided photo for reviewer inspection."
                            ),
                        )
                    db.log_event(
                        "escalation_photo_sent", case_id=case_id, actor="telegram",
                        payload={
                            "target_index": target_index,
                            "simulated": True,
                            "attachment_id": attachment["id"],
                            "reviewer_actor": f"simulated_team_member:{contact}",
                            "message_id": getattr(sent_photo, "message_id", None)
                            if isinstance(getattr(sent_photo, "message_id", None), int) else None,
                        },
                    )
                except Exception as exc:
                    db.log_event(
                        "escalation_photo_send_failed",
                        case_id=case_id,
                        actor="telegram",
                        payload={"target_index": target_index, "error_type": type(exc).__name__, "simulated": True},
                    )
                    result = "partial"
                    break
        else:
            result = "sent"
    except Exception as exc:
        result = "partial" if summary_sent else "failed"
        db.log_event(
            "escalation_send_unconfirmed",
            case_id=case_id,
            actor="telegram",
            payload={
                "target_index": target_index,
                "route": route,
                "contact_stage": contact_stage,
                "stage": "attachment" if summary_sent else "summary",
                "error_type": type(exc).__name__,
                "simulated": True,
            },
        )

    return result, summary_sent


async def _notify_photo_sent(application: Any, case: dict) -> None:
    case_id = case["id"]
    if case["source"] == "telegram_photo" and case.get("chat_id"):
        try:
            with use_language(db.chat_language(case["chat_id"])):
                message = ui(
                    "<b>ವರದಿ ಕಳುಹಿಸಲಾಗಿದೆ</b>\nವಿಮರ್ಶಕರ ಸ್ವೀಕೃತಿಗಾಗಿ ಕಾಯುತ್ತಿದೆ.",
                    "<b>Report sent</b>\nWaiting for the reviewer to acknowledge it.",
                )
            await application.bot.send_message(chat_id=case["chat_id"], text=message, parse_mode="HTML")
        except Exception as exc:
            db.log_event("caretaker_sent_status_failed", case_id=case_id, actor="telegram",
                         payload={"error_type": type(exc).__name__})


async def _broadcast_standard(
    application: Any, case: dict, targets: tuple[int, ...], photo: dict | None, assessment: dict | None,
) -> str:
    case_id = case["id"]
    events = db.events_for_case(case_id)
    offered = {
        event["payload"].get("reviewer_actor")
        for event in events if event["event_type"] == "escalation_summary_sent"
    }
    pending = [(index, chat_id) for index, chat_id in enumerate(targets)
               if f"simulated_team_member:{chat_id}" not in offered]
    attempt = db.claim_escalation_attempt(case_id, case["status"], case["attempt_count"])
    if attempt is None:
        return "already_in_flight"
    if not any(event["event_type"] == "standard_broadcast_started" for event in events):
        db.log_event("standard_broadcast_started", case_id=case_id, actor="scheduler")
    if assessment and assessment["status"] == "pending":
        db.log_event("roleplay_photo_assessment_bypassed", case_id=case_id, actor="scheduler")
    results = await asyncio.gather(*(
        _deliver_offer(application, case, chat_id, index, "standard", "standard_contact", photo, assessment)
        for index, chat_id in pending
    ))
    sent_count = sum(summary_sent for _, summary_sent in results)
    should_retry = sent_count < len(pending) and attempt <= settings.retries_before_fallback
    db.update_case(
        case_id, expected_status="sending_contact",
        status="awaiting_human_ack" if offered or sent_count else "delivery_unconfirmed",
        next_attempt_at=_next_attempt_time() if should_retry else None,
    )
    if sent_count and not offered:
        await _notify_photo_sent(application, case)
    if sent_count:
        return "partial" if any(result != "sent" for result, _ in results) else "sent"
    return "already_delivered" if offered else "failed"


async def _send_emergency_window(application: Any, case: dict, targets: tuple[int, ...], vip_count: int) -> str:
    case_id = case["id"]
    now = datetime.fromisoformat(db.now_iso())
    backup = now + timedelta(seconds=settings.emergency_vip_seconds)
    expiry = backup + timedelta(seconds=settings.emergency_regular_seconds)
    window = db.emergency_window(case_id, backup.isoformat(), expiry.isoformat())
    events = db.events_for_case(case_id)
    delivered = {
        event["payload"].get("reviewer_actor")
        for event in events if event["event_type"] == "escalation_summary_sent"
    }
    if now >= datetime.fromisoformat(window["expires_at"]):
        if db.update_case(case_id, expected_status=case["status"], status="routing_unsuccessful", next_attempt_at=None):
            await _finish_exhausted_attempts(application, case_id, bool(delivered))
            return "exhausted"
        return "not_pending"
    if db.claim_escalation_attempt(case_id, case["status"], case["attempt_count"]) is None:
        return "already_in_flight"

    backup_phase = now >= datetime.fromisoformat(window["backup_at"])
    recipients = targets[vip_count:] if backup_phase else targets[:vip_count]
    stage = "backup_contact" if backup_phase else "priority_contact"
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(
        "Acknowledge receipt / ಸ್ವೀಕೃತಿ ದಾಖಲಿಸಿ", callback_data=f"contact_ack:{case_id}",
    )]])

    async def offer(contact: int) -> bool:
        actor = f"simulated_team_member:{contact}"
        if actor in delivered:
            return False
        try:
            await application.bot.send_message(chat_id=contact, text=_summary(case), reply_markup=markup)
        except Exception as exc:
            db.log_event("escalation_summary_failed", case_id=case_id, actor="telegram",
                         payload={"contact_stage": stage, "error_type": type(exc).__name__, "simulated": True})
            return False
        db.log_event("escalation_summary_sent", case_id=case_id, actor="telegram",
                     payload={"reviewer_actor": actor, "contact_stage": stage, "simulated": True})
        for attachment in db.case_attachments(case_id):
            if attachment["media_type"] != "image":
                continue
            try:
                with open(attachment["path"], "rb") as image:
                    await application.bot.send_photo(
                        chat_id=contact, photo=image,
                        caption=f"Simulated contact · Not veterinary review\nPhoto for report {case_id}",
                    )
            except Exception as exc:
                db.log_event("escalation_photo_send_failed", case_id=case_id, actor="telegram",
                             payload={"error_type": type(exc).__name__, "simulated": True})
        return True

    results = await asyncio.gather(*(offer(contact) for contact in recipients))
    sent = any(results)
    db.update_case(case_id, expected_status="sending_contact",
                   status="awaiting_human_ack" if sent or delivered else "delivery_unconfirmed",
                   next_attempt_at=window["expires_at"] if backup_phase else window["backup_at"])
    return "sent" if sent else "pending"


def _roleplay_photo_report(case: dict, assessment: dict) -> str:
    observation = case.get("transcript") or case.get("source_text") or "Photo only"
    lines = [
        "Simulated contact · Not veterinary review",
        f"Report {case['id']} · {str(case.get('animal_name') or 'Unregistered animal')[:48]}",
        f"Caretaker report: {observation[:140]}",
    ]
    if assessment["status"] != "ready":
        lines.append("Photo assessment unavailable.")
    else:
        findings = "; ".join(assessment["findings"][:2]) or "No clear finding"
        conditions = ", ".join(
            f"{item['name'][:35]} ({item['confidence']} model confidence)"
            for item in assessment["possible_conditions"][:2]
        ) or "No condition suggested"
        lines.extend([f"AI findings: {findings[:130]}", f"Possible conditions: {conditions}"])
    lines.append("Unverified model output. Clinical urgency was not assessed.")
    return "\n".join(lines)


async def _finish_exhausted_attempts(application: Any, case_id: str, already_delivered: bool) -> None:
    case = db.get_case(case_id)
    if not case:
        return
    targets, route, _ = _targets_for_case(case)
    previous = db.events_for_case(case_id)
    if not any(event["event_type"] == "automated_escalation_attempts_exhausted" for event in previous):
        db.log_event(
            "automated_escalation_attempts_exhausted",
            case_id=case_id,
            actor="scheduler",
            payload={"attempts": int(case["attempt_count"]), "contacts": len(targets), "route": route},
        )
    if case.get("chat_id") is None:
        return
    expected_event = "no_acknowledgement_status_sent" if already_delivered else "delivery_exhaustion_status_sent"
    if any(event["event_type"] == expected_event for event in previous):
        return
    try:
        with use_language(db.chat_language(case["chat_id"])):
            status_message = render(
                "no_acknowledged" if already_delivered else "delivery_attempts_exhausted",
                case_id=case_id,
                emergency_contacts=emergency_contacts_text(),
            )
        await application.bot.send_message(chat_id=case["chat_id"], text=status_message)
        db.log_event(expected_event, case_id=case_id, actor="telegram")
    except Exception as exc:
        db.log_event(
            "no_acknowledgement_status_send_failed",
            case_id=case_id,
            actor="telegram",
            payload={"error_type": type(exc).__name__},
        )


async def queue_human_review(application: Any, case_id: str, triage_status: str = "human_review_required") -> str:
    case = db.get_case(case_id)
    if not case:
        return "missing_case"
    # Priority is only a contact-order choice. A caretaker's explicit request
    # may select it now. Clinical urgency can select it only after the explicit
    # activation gate and a stored ruleset version are valid.
    approved_urgent = (
        triage_status == "urgent"
        and triage.CLINICAL_TRIAGE_ACTIVATION_REVIEWED
        and case.get("rule_version") not in {None, "", "disabled", "unavailable"}
    )
    effective_triage_status = (
        "human_review_required"
        if triage_status == "urgent" and not approved_urgent
        else triage_status
    )
    contact_priority = "priority" if case.get("contact_priority") == "priority" or approved_urgent else "standard"
    if case["status"] in {"acknowledged", "closed", "sending_contact", "awaiting_human_ack", "delivery_unconfirmed", "routing_unsuccessful"}:
        return "already_routed"
    if case["status"] == "routing_pending":
        return await send_attempt(application, case_id)
    if not db.update_case(
        case_id,
        expected_status=case["status"],
        status="routing_pending",
        triage_status=effective_triage_status,
        contact_priority=contact_priority,
        next_attempt_at=None,
    ):
        return "already_routed"
    db.log_event(
        "human_review_routing_started",
        case_id=case_id,
        actor="python_orchestrator",
        payload={"triage_status": effective_triage_status, "contact_priority": contact_priority, "animal_identity_required": False},
    )
    return await send_attempt(application, case_id)
