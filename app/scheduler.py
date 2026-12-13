from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import db, vaccination
from app.config import settings
from app.escalation import send_attempt
from app.language import ui, use_language
from app.templates import render


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _india_date(value: str) -> str:
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y")


async def _retry_cases(application: Any) -> None:
    for case in db.pending_cases(_now_iso()):
        await send_attempt(application, case["id"])


async def _send_reminders(application: Any) -> None:
    for reminder in db.due_reminders(_now_iso()):
        if not db.claim_reminder(reminder["id"]):
            continue
        try:
            with use_language(db.chat_language(reminder["chat_id"])):
                message = render(
                    "reminder",
                    animal_name=reminder["nickname"],
                    kind=reminder["kind"],
                    due_date=_india_date(reminder["due_at"]),
                )
            await application.bot.send_message(chat_id=reminder["chat_id"], text=message)
        except Exception as exc:
            db.mark_reminder_send_failed(reminder["id"], type(exc).__name__)
            continue
        db.mark_reminder_sent(reminder["id"])
        db.log_event("reminder_sent", actor="telegram", payload={"reminder_id": reminder["id"]})


async def _send_review_updates(application: Any) -> None:
    for case in db.pending_web_acknowledgements():
        try:
            with use_language(db.chat_language(case["chat_id"])):
                await application.bot.send_message(chat_id=case["chat_id"], text=render("acknowledged"))
        except Exception:
            continue
        db.log_event("web_acknowledgement_sent", case_id=case["case_id"], actor="telegram")

    for fee in db.pending_cash_fees():
        case_id = fee["case_id"]
        amount = fee["rupees"]
        with use_language(db.chat_language(fee["chat_id"])):
            if fee["corrected"]:
                title = ui("ತಿದ್ದುಪಡಿ ಮಾಡಿದ ಸಮಾಲೋಚನೆ ಶುಲ್ಕ", "Corrected consultation fee")
            else:
                title = ui("ಸಮಾಲೋಚನೆ ಶುಲ್ಕ", "Consultation fee")
            message = f"<b>{title} · ₹{amount}</b>\n" + ui(
                "ನಗದು · ಇದು ಮಾದರಿ ಶುಲ್ಕ. ಈಗ ಹಣ ಕೊಡಬೇಕಿಲ್ಲ.", "Cash quote · No payment is due.",
            )
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton(ui("ಮುಖ್ಯ ಮೆನು", "Main menu"), callback_data=f"fee-home:{case_id}"),
            ]])
        try:
            await application.bot.send_message(chat_id=fee["chat_id"], text=message, parse_mode="HTML", reply_markup=markup)
        except Exception:
            continue
        db.log_event("cash_fee_sent", case_id=case_id, actor="telegram", payload={"quote_id": fee["quote_id"]})


def start_scheduler(application: Any) -> AsyncIOScheduler:
    interrupted_reminders = db.recover_interrupted_reminder_sends()
    interrupted_escalations = db.recover_interrupted_escalation_sends()
    scheduler = AsyncIOScheduler(timezone=timezone.utc)
    scheduler.add_job(_retry_cases, "interval", seconds=5, args=[application], id="retry-escalations", coalesce=True, max_instances=1)
    scheduler.add_job(_send_reminders, "interval", seconds=5, args=[application], id="send-reminders", coalesce=True, max_instances=1)
    scheduler.add_job(_send_review_updates, "interval", seconds=5, args=[application], id="send-review-updates", coalesce=True, max_instances=1)
    scheduler.add_job(vaccination.send_due, "interval", seconds=60, args=[application], id="vaccination-updates", coalesce=True, max_instances=1)
    scheduler.start()
    db.log_event(
        "apscheduler_started",
        actor="system",
        payload={
            "retry_interval_seconds": settings.retry_interval_seconds,
            "interrupted_reminders": interrupted_reminders,
            "interrupted_escalations": interrupted_escalations,
        },
    )
    return scheduler
