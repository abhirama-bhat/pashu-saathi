from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import db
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


async def _send_cash_fees(application: Any) -> None:
    for fee in db.pending_cash_fees():
        case_id = fee["case_id"]
        amount = fee["rupees"]
        with use_language(db.chat_language(fee["chat_id"])):
            message = ui(
                f"<b>ಸಮಾಲೋಚನೆ ಶುಲ್ಕ · ₹{amount}</b>\nನಗದು · ಇದು ಮಾದರಿ ಶುಲ್ಕ. ಈಗ ಹಣ ಕೊಡಬೇಕಿಲ್ಲ.",
                f"<b>Consultation fee · ₹{amount}</b>\nCash · Demo quote. No payment is due.",
            )
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton(ui("ವರದಿಯ ಸ್ಥಿತಿ", "Report status"), callback_data=f"fee-status:{case_id}"),
            ]])
        try:
            await application.bot.send_message(chat_id=fee["chat_id"], text=message, parse_mode="HTML", reply_markup=markup)
        except Exception:
            continue
        db.log_event("cash_fee_sent", case_id=case_id, actor="telegram")


def start_scheduler(application: Any) -> AsyncIOScheduler:
    interrupted_reminders = db.recover_interrupted_reminder_sends()
    interrupted_escalations = db.recover_interrupted_escalation_sends()
    scheduler = AsyncIOScheduler(timezone=timezone.utc)
    scheduler.add_job(_retry_cases, "interval", seconds=5, args=[application], id="retry-escalations", coalesce=True, max_instances=1)
    scheduler.add_job(_send_reminders, "interval", seconds=5, args=[application], id="send-reminders", coalesce=True, max_instances=1)
    scheduler.add_job(_send_cash_fees, "interval", seconds=30, args=[application], id="send-cash-fees", coalesce=True, max_instances=1)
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
