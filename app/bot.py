from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
import uuid
from contextvars import ContextVar
from datetime import datetime, time, timezone
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app import db, stakeholders, vaccination
from app.config import DEFAULT_REVIEWER_DASHBOARD_URL, ROOT, settings
from app.escalation import emergency_contacts_text, queue_human_review
from app.intents import classify_voice_query
from app.language import SUPPORTED_LANGUAGES, current_language, ui, use_language
from app.pipeline import confirm_facts, process_text, process_transcript, revise_transcript, transcription_failure
from app.reviewer_api import dashboard_account
from app.scheduler import start_scheduler
from app.templates import has_template, render
from app.transcription import UnsupportedTranscriptionScriptError, transcribe_english, transcribe_kannada
from app.triage import evaluate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("pashu_saathi.bot")

MAX_TELEGRAM_FILE_BYTES = 20 * 1024 * 1024
DATA_CONSENT_VERSION = "demo-data-v2"
VOICE_OR_TAP = "ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ ಅಥವಾ ಅದರ ಹೆಸರನ್ನು ಧ್ವನಿ ಸಂದೇಶದಲ್ಲಿ ಹೇಳಿ."
HUMAN_HELP_LABEL = "ಈಗ ಮಾನವ ಸಹಾಯ ಬೇಕು"
UNKNOWN_ANIMAL_LABEL = "ನೋಂದಾಯಿಸಿಲ್ಲ / ಖಚಿತವಿಲ್ಲ"
NO_ANIMAL_CHOICES = frozenset({
    UNKNOWN_ANIMAL_LABEL, "ನೋಂದಾಯಿಸಿಲ್ಲ", "ಖಚಿತವಿಲ್ಲ", "ಗೊತ್ತಿಲ್ಲ",
    "unregistered / not sure", "unregistered", "not sure", "no animal",
})
MENU_CALLBACKS = {
    "menu:home": "home",
    "menu:report": "report",
    "menu:herd": "herd",
    "menu:reminder": "reminders",
    "menu:help": "help",
    "menu:status": "case_status",
    "herd:count": "herd_count",
    "herd:add": "add_animal",
    "history:open": "history",
    "reminder:new": "reminder",
    "reminder:list": "reminder_lookup",
}


def cleanup_transient_audio_files(uploads_path: Path | None = None) -> tuple[int, int]:
    """Remove audio left behind if the process stopped before its finally block."""
    root = (uploads_path or settings.uploads_path).resolve()
    if not root.exists():
        return 0, 0
    removed = 0
    failed = 0
    for path in root.glob("voice-*.oga"):
        try:
            if path.is_file() or path.is_symlink():
                path.unlink()
                removed += 1
        except OSError:
            failed += 1
    if removed or failed:
        db.log_event(
            "temporary_audio_cleanup",
            actor="system",
            payload={"removed": removed, "failures": failed},
        )
    return removed, failed


def _main_menu(report_id: str | None = None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(ui("ವಿನಂತಿ ಕಳುಹಿಸಿ", "Send Request"), callback_data="menu:report")],
            [InlineKeyboardButton("📋 " + ui("ವರದಿಯ ಸ್ಥಿತಿ", "Report status"),
                                  callback_data=f"case-status:{report_id}" if report_id else "menu:status")],
            [
                InlineKeyboardButton(ui("ಹಿಂಡು ಪುಸ್ತಕ", "Herd Book"), callback_data="menu:herd"),
            ],
            [
                _emergency_contact_button(),
            ],
            [_language_button()],
        ]
    )


def _home_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(ui("ಮುಖ್ಯ ಮೆನು", "Main menu"), callback_data="menu:home")



def _human_help_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(ui(HUMAN_HELP_LABEL, "Get human help now"), callback_data="help:request")


def _emergency_contact_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(ui("ತುರ್ತು ಸಂಪರ್ಕ", "Emergency Contact"), callback_data="help:request")


def _language_button() -> InlineKeyboardButton:
    return InlineKeyboardButton("ಕನ್ನಡ / English", callback_data="language:open")


def _home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_home_button()]])


def _herd_actions() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(ui("ಒಂದು ಪ್ರಾಣಿ ಸೇರಿಸಿ", "Add an animal"), callback_data="herd:add")],
            [InlineKeyboardButton(ui("ಪ್ರಾಣಿ ವರದಿ ಇತಿಹಾಸ", "Report history"), callback_data="history:open")],
            [InlineKeyboardButton(ui("ಹಿಂಡಿನ ಅಂದಾಜು ದಾಖಲಿಸಿ", "Record herd count"), callback_data="herd:count")],
            [InlineKeyboardButton(ui("ನೆನಪುಗಾರಿಕೆಗಳು", "Reminders"), callback_data="menu:reminder")],
            [InlineKeyboardButton(ui("ಲಸಿಕೆ ದಾಖಲೆ", "Vaccinations"), callback_data="vax:history")],
            [InlineKeyboardButton(ui("ಸಹಕಾರ ಹಂಚಿಕೆ", "Cooperative sharing"), callback_data="cooperative:settings")],
            [_home_button()],
        ]
    )


def _cancel_setup_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(ui("ರದ್ದುಮಾಡಿ", "Cancel"), callback_data="menu:herd")]])


def _clear_setup_state(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in (
        "awaiting_herd_count",
        "awaiting_animal_nickname",
        "registering_report_animal",
        "report_animal_for_draft",
        "awaiting_report_animal",
        "report_animal_id",
        "report_flow_token",
        "awaiting_reminder_animal",
        "reminder_animal_id",
        "awaiting_fact_confirmation_case_id",
        "awaiting_fact_confirmation_revision",
        "awaiting_transcript_correction_case_id",
        "awaiting_uncertain_voice_correction",
        "pending_uncertain_voice_transcript",
        "pending_uncertain_voice_token",
    ):
        context.user_data.pop(key, None)


def _report_animal_keyboard(token: str, animals: list[dict]) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(f"{row['nickname']} (#{row['id']})", callback_data=f"report-animal:{token}:{row['id']}")]
        for row in animals
    ]
    buttons.append([InlineKeyboardButton(ui("ಪ್ರಾಣಿ ಸೇರಿಸಿ", "Add an animal"), callback_data=f"report-animal:{token}:add")])
    buttons.append([_human_help_button()])
    buttons.append([_home_button()])
    return InlineKeyboardMarkup(buttons)


def _reminder_animal_keyboard(animals: list[dict]) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(row["nickname"], callback_data=f"reminder-animal:{row['id']}")]
        for row in animals
    ]
    buttons.append([_home_button()])
    return InlineKeyboardMarkup(buttons)


def _normalize_choice(value: str) -> str:
    normalized = unicodedata.normalize("NFC", " ".join(value.casefold().split()))
    return normalized.strip(" .,!?;:")


def _animal_name_matches(value: str) -> list[dict]:
    normalized = _normalize_choice(value)
    if not normalized:
        return []
    return [
        row for row in db.list_animals(_farmer_household())
        if _normalize_choice(row["nickname"]) == normalized
    ]


# Only the caretaker's current interactive prompt is tracked for chat cleanup.
_ACTIVE_PROMPT = "active_prompt"
_prompt_state: ContextVar[dict | None] = ContextVar("prompt_state", default=None)


async def _retire_prompt(bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError:
        try:
            await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
        except TelegramError as exc:
            logger.debug("Could not remove an expired prompt: %s", type(exc).__name__)


async def _reply_step(message, *args, **kwargs):
    reply = await message.reply_text(*args, **kwargs)
    state = _prompt_state.get()
    if state is not None and kwargs.get("reply_markup") and reply:
        previous = state.get(_ACTIVE_PROMPT)
        state[_ACTIVE_PROMPT] = reply.message_id
        if previous is not None and previous != reply.message_id:
            await _retire_prompt(message.get_bot(), message.chat_id, previous)
    return reply


async def _edit_step(query, *args, **kwargs):
    try:
        reply = await query.edit_message_text(*args, **kwargs)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).casefold():
            raise
        reply = None
    state = _prompt_state.get()
    if state is not None:
        state["_edited_prompt"] = True
        if kwargs.get("reply_markup"):
            state[_ACTIVE_PROMPT] = query.message.message_id
    return reply


def _manage_prompts(handler):
    @wraps(handler)
    async def managed(update, context):
        if not isinstance(update, Update):
            return await handler(update, context)
        query = update.callback_query
        if not _allowed(update) or (query and (query.data or "").startswith("contact_ack:")):
            return await handler(update, context)

        state = context.chat_data
        chat_id = update.effective_chat.id
        current = state.get(_ACTIVE_PROMPT)
        if query and not (query.data or "").startswith(("fee-status:", "fee-home:", "vax:")):
            message_id = getattr(query.message, "message_id", None)
            if current is None or message_id != current:
                await query.answer(ui("ಇತ್ತೀಚಿನ ಮೆನು ಬಳಸಿ ಅಥವಾ /start ಕಳುಹಿಸಿ.",
                                      "Use the latest menu or send /start."), show_alert=True)
                if message_id is not None:
                    try:
                        await query.edit_message_reply_markup(reply_markup=None)
                    except TelegramError:
                        pass
                return

        state.pop(_ACTIVE_PROMPT, None)
        token = _prompt_state.set(state)
        try:
            return await handler(update, context)
        finally:
            _prompt_state.reset(token)
            edited = state.pop("_edited_prompt", False)
            if current is not None and (not query or not edited) and current != state.get(_ACTIVE_PROMPT):
                await _retire_prompt(context.bot, chat_id, current)

    return managed


async def _show_step(
    update: Update, text: str, *, reply_markup: InlineKeyboardMarkup | None = None, replace: bool = False,
) -> None:
    """Post the next prompt, or replace a used review prompt after a button tap."""
    query = getattr(update, "callback_query", None)
    if replace and query:
        await _edit_step(query, text, reply_markup=reply_markup)
        return
    message = update.effective_message
    if message:
        await _reply_step(message, text, reply_markup=reply_markup)


async def _show_home(update: Update) -> None:
    await _show_step(update, ui(
        "ಪ್ರಾಣಿಯ ಬಗ್ಗೆ ವರದಿ ಮಾಡಲು ಧ್ವನಿ ಸಂದೇಶ, ಫೋಟೋ ಅಥವಾ ಬರಹ ಕಳುಹಿಸಿ.\n\n"
        "ಹಿಂದಿನ ವರದಿಯನ್ನು ನೋಡಲು ವರದಿಯ ಸ್ಥಿತಿ ಒತ್ತಿ.",
        "Send a voice note, photo, or text to report a concern.\n\n"
        "To check an earlier report, tap Report status.",
    ), reply_markup=_main_menu())


def _voice_or_tap() -> str:
    return ui(VOICE_OR_TAP, "Tap an option or say its name in a voice note.")


async def _show_language_menu(update: Update) -> None:
    await _show_step(
        update, "ಭಾಷೆಯನ್ನು ಆರಿಸಿ / Choose a language",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("ಕನ್ನಡ", callback_data="language:kn"),
            InlineKeyboardButton("English", callback_data="language:en"),
        ]]),
    )


async def _show_help(update: Update) -> None:
    await _show_step(
        update,
        ui(
            "ವರದಿ ಕಳುಹಿಸಲು ಪ್ರಾಣಿ ನೋಂದಾಯಿಸಬೇಕಿಲ್ಲ. ನಿಮ್ಮ ವರದಿಯ ಸ್ಥಿತಿಯನ್ನು ಇಲ್ಲಿ ನೋಡಬಹುದು. "
            "ಮಾನವ ಸಹಾಯ ಕೇಳಿದರೆ ಡೆಮೋ ಸಂಪರ್ಕಕ್ಕೆ ವಿನಂತಿ ದಾಖಲಾಗುತ್ತದೆ.",
            "You can send a report before registering an animal. Check its status here. "
            "Asking for human help opens a request for a simulated contact.",
        ) + "\n\n" + _voice_or_tap(),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(ui("ವರದಿಯ ಸ್ಥಿತಿ", "Report status"), callback_data="menu:status")],
            [_human_help_button()],
            [_home_button()],
        ]),
    )


async def _start_report_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    token = uuid.uuid4().hex[:10]
    context.user_data["report_flow_token"] = token
    animals = db.list_animals(_farmer_household())
    context.user_data["awaiting_report_animal"] = True
    await _show_step(update, ui(
        "ವರದಿಗಾಗಿ ಪ್ರಾಣಿಯನ್ನು ಆರಿಸಿ ಅಥವಾ ಹೊಸ ಪ್ರಾಣಿಯನ್ನು ಸೇರಿಸಿ.",
        "Choose an animal for this report or add a new one.",
    ), reply_markup=_report_animal_keyboard(token, animals))


async def _show_reminder_menu(update: Update) -> None:
    await _show_step(
        update,
        ui("ನೆನಪುಗಾರಿಕೆ", "Reminders") + "\n" + _voice_or_tap(),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(ui("ಹೊಸ ನೆನಪುಗಾರಿಕೆ", "New reminder"), callback_data="reminder:new")],
            [InlineKeyboardButton(ui("ನನ್ನ ನೆನಪುಗಾರಿಕೆಗಳು", "My reminders"), callback_data="reminder:list")],
            [_home_button()],
        ]),
    )


async def _start_reminder_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    records = db.list_animals(_farmer_household())
    if not records:
        await _show_step(
            update,
            ui("ನೆನಪುಗಾರಿಕೆ ಸೇರಿಸಲು ಮೊದಲು ಒಂದು ಪ್ರಾಣಿಯ ಹೆಸರನ್ನು ದಾಖಲಿಸಿ.", "Add an animal before creating a reminder."),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(ui("ಒಂದು ಪ್ರಾಣಿ ಸೇರಿಸಿ", "Add an animal"), callback_data="herd:add")],
                [_home_button()],
            ]),
        )
        return
    context.user_data["awaiting_reminder_animal"] = True
    await _show_step(update, render("reminder_prompt"), reply_markup=_reminder_animal_keyboard(records))


async def _send_herd_summary(update: Update) -> None:
    household_id = _farmer_household()
    household = next((item for item in db.list_households() if item["id"] == household_id), None)
    animals = db.list_animals(household_id)
    count = household.get("herd_size_estimate", 0) if household else 0
    text = ui(
        f"ಕುಟುಂಬದ ಹಿಂಡಿನ ಅಂದಾಜು: {count} · ವೈಯಕ್ತಿಕ ಪ್ರೊಫೈಲ್‌ಗಳು: {len(animals)}.\n",
        f"Approximate herd count: {count} · Individual profiles: {len(animals)}.\n",
    )
    if animals:
        text += "\n".join(f"#{row['id']} · {row['nickname']}" for row in animals)
    else:
        text += render("no_individual_animals")
    await _show_step(update, text + "\n\n" + _voice_or_tap(), reply_markup=_herd_actions())


def _status_label(status: str) -> str:
    return {
        "awaiting_caretaker_confirmation": ui("ನಿಮ್ಮ ಪರಿಶೀಲನೆ/ದೃಢೀಕರಣ ಕಾಯುತ್ತಿದೆ", "Waiting for your review and confirmation"),
        "extraction_pending": ui("ಮಾಹಿತಿ ಹೊರತೆಗೆಯುವಿಕೆ ನಡೆಯುತ್ತಿದೆ", "Extracting observations"),
        "routing_pending": ui("ಮಾನವ ಸಂಪರ್ಕಕ್ಕೆ ಕಳುಹಿಸಲು ಕಾಯುತ್ತಿದೆ", "Waiting for a demo contact attempt"),
        "sending_contact": ui("ಡೆಮೋ ಸಂಪರ್ಕ ಪ್ರಯತ್ನ ನಡೆಯುತ್ತಿದೆ; Telegram ಸ್ವೀಕೃತಿ ಇನ್ನೂ ತಿಳಿದಿಲ್ಲ", "A demo contact attempt is in progress. Telegram acceptance is unconfirmed."),
        "delivery_unconfirmed": ui("Telegram ಸಂದೇಶ ಸ್ವೀಕರಿಸಿದ ದೃಢೀಕರಣ ಸಿಗಲಿಲ್ಲ; ವರದಿ ತೆರೆದಿದೆ", "Telegram acceptance is unconfirmed. The report remains open."),
        "routing_unsuccessful": ui("ಯಾರೂ ವಿನಂತಿಯನ್ನು ಸ್ವೀಕರಿಸಲಿಲ್ಲ.", "Nobody accepted this request."),
        "awaiting_human_ack": ui("Telegram ಡೆಮೋ ಸಂದೇಶವನ್ನು ಸ್ವೀಕರಿಸಿದೆ. ಸಂಪರ್ಕದ ವ್ಯಕ್ತಿಯಿಂದ ಇನ್ನೂ ದೃಢೀಕರಣ ದಾಖಲಾಗಿಲ್ಲ", "Telegram accepted the demo message. Nobody has recorded an acknowledgement yet."),
        "human_review_required": ui("ಮಾನವ ವಿಮರ್ಶೆಗೆ ಉಳಿಸಲಾಗಿದೆ", "Saved for human review"),
        "acknowledged": ui("ಸಿಮ್ಯುಲೇಟೆಡ್ ಸಂಪರ್ಕವು ಸ್ವೀಕೃತಿ ದಾಖಲಿಸಿದೆ; ಫಲಿತಾಂಶ ಬಾಕಿ ಇದೆ", "A simulated contact acknowledged. The outcome is pending."),
        "closed": ui("ಮಾನವ ಕಾರ್ಯಪ್ರವಾಹದ ಫಲಿತಾಂಶ ದಾಖಲಿಸಲಾಗಿದೆ", "A human recorded the workflow outcome"),
        "template_replied": ui("ಸ್ಥಿರ ಸಂದೇಶ ಕಳುಹಿಸಲಾಗಿದೆ", "The template reply was sent"),
    }.get(status, ui("ಪ್ರಕ್ರಿಯೆ ಸ್ಥಿತಿ: ", "Workflow status: ") + status)


async def _show_case_status_list(update: Update) -> None:
    cases = db.list_cases_for_chat(update.effective_chat.id, limit=8)
    if not cases:
        await _show_step(update, ui("ಇನ್ನೂ ಯಾವುದೇ ವರದಿ ದಾಖಲಾಗಿಲ್ಲ.", "No reports have been recorded yet."), reply_markup=_home_keyboard())
        return
    buttons = [
        [InlineKeyboardButton(f"{item['id']} · {_status_label(item['status'])}", callback_data=f"case-status:{item['id']}")]
        for item in cases
    ]
    buttons.append([_home_button()])
    await _show_step(update, ui("ಯಾವ ವರದಿಯ ಸ್ಥಿತಿಯನ್ನು ನೋಡಬೇಕು?", "Which report do you want to check?"), reply_markup=InlineKeyboardMarkup(buttons))


def _history_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(f"{row['nickname']} · #{row['id']}", callback_data=f"history-animal:{row['id']}")]
        for row in db.list_animals(_farmer_household())
    ]
    buttons.append([InlineKeyboardButton(ui("ಎಲ್ಲಾ ನನ್ನ ವರದಿಗಳು", "All my reports"), callback_data="history-all")])
    buttons.append([_home_button()])
    return InlineKeyboardMarkup(buttons)


def _history_text(chat_id: int, animal_id: int | None = None) -> str:
    rows = db.list_cases_for_chat(chat_id, animal_id=animal_id, limit=10)
    if not rows:
        return ui("ಈ ಆಯ್ಕೆಗೆ ಸಂಬಂಧಿಸಿದ ಹಿಂದಿನ ವರದಿ ದಾಖಲೆಗಳಿಲ್ಲ.", "No previous reports match this selection.")
    lines = [ui("ಇತ್ತೀಚಿನ ಪ್ರಕರಣ ದಾಖಲೆಗಳು (ಇದು ರೋಗನಿರ್ಣಯ ಇತಿಹಾಸವಲ್ಲ):", "Recent reports for human review:")]
    for row in rows:
        created = datetime.fromisoformat(row["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        local_time = created.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d-%m-%Y %I:%M %p")
        animal_name = row.get("animal_name") or ui("ಗುರುತು ಇಲ್ಲದ ಪ್ರಾಣಿ", "Animal not identified")
        lines.append(f"{row['id']} · {animal_name} · {local_time} · {_status_label(row['status'])}")
    return "\n".join(lines)


async def _show_history(update: Update) -> None:
    await _show_step(update, ui("ಯಾವ ಪ್ರಾಣಿಯ ಹಿಂದಿನ ವರದಿಗಳನ್ನು ನೋಡಬೇಕು?", "Which animal's reports do you want to see?"), reply_markup=_history_keyboard())


async def _show_reminders(update: Update) -> None:
    reminders = db.list_reminders_for_chat(update.effective_chat.id)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(ui("ಹೊಸ ನೆನಪುಗಾರಿಕೆ", "New reminder"), callback_data="reminder:new")],
        [_home_button()],
    ])
    if not reminders:
        await _show_step(update, ui("ಇನ್ನೂ ಯಾವುದೇ ನೆನಪುಗಾರಿಕೆ ಇಲ್ಲ.", "You don't have any reminders yet."), reply_markup=keyboard)
        return
    labels = {
        "scheduled": ui("ನಿಗದಿಯಾಗಿದೆ", "Scheduled"),
        "sending": ui("ಕಳುಹಿಸುವ ಪ್ರಯತ್ನ ನಡೆಯುತ್ತಿದೆ", "Send in progress"),
        "sent": ui("Telegram ಕಳುಹಿಸಿದೆ", "Accepted by Telegram"),
        "delivery_uncertain": ui("Telegram ಸ್ವೀಕೃತಿ ಅನಿಶ್ಚಿತ; ಪರಿಶೀಲನೆ ಬೇಕು", "Telegram acceptance unconfirmed"),
        "send_failed": ui("ಕಳುಹಿಸಲಾಗಲಿಲ್ಲ", "Send failed"),
        "completed": ui("ಮುಗಿದಿದೆ ಎಂದು ಮಾನವ ದಾಖಲಿಸಿದ್ದಾರೆ", "Marked complete by a person"),
    }
    lines = [ui("ನೀವು ನಮೂದಿಸಿದ ನೆನಪುಗಾರಿಕೆಗಳು:", "Your reminders:")]
    for row in reminders:
        due = datetime.fromisoformat(row["due_at"])
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        local_due = due.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d-%m-%Y")
        lines.append(f"#{row['id']} · {row['nickname']} · {row['kind']} · {local_due} · {labels.get(row['status'], row['status'])}")
    await _show_step(update, "\n".join(lines), reply_markup=keyboard)


async def _accept_herd_setup_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    value: str,
    actor: str,
) -> bool:
    message = update.effective_message
    if not message:
        return False

    if context.user_data.get("awaiting_herd_count"):
        try:
            count = int(value.strip())
            if not 0 <= count <= 10000:
                raise ValueError
        except ValueError:
            await _reply_step(message, ui("ಹಿಂಡಿನ ಅಂದಾಜನ್ನು 0 ರಿಂದ 10000ರೊಳಗಿನ ಸಂಖ್ಯೆಯಾಗಿ ಕಳುಹಿಸಿ.", "Send an approximate herd count from 0 to 10,000."), reply_markup=_cancel_setup_keyboard())
            return True
        context.user_data.pop("awaiting_herd_count", None)
        db.set_herd_size(_farmer_household(), count, actor=actor)
        await _reply_step(message, render("herd_count_saved", count=str(count)), reply_markup=_herd_actions())
        return True

    if context.user_data.get("awaiting_animal_nickname"):
        nickname = value.strip()
        if not nickname or len(nickname) > 64:
            await _reply_step(message, ui("ಪ್ರಾಣಿಗೆ 1 ರಿಂದ 64 ಅಕ್ಷರಗಳ ಸರಳ ಹೆಸರು ಕಳುಹಿಸಿ.", "Use a name between 1 and 64 characters."), reply_markup=_cancel_setup_keyboard())
            return True
        context.user_data.pop("awaiting_animal_nickname", None)
        animal_id = db.create_animal(_farmer_household(), nickname)
        if context.user_data.pop("registering_report_animal", False):
            await _select_report_animal(update, context, {"id": animal_id, "nickname": nickname}, actor)
        else:
            await _show_animal_saved(message, nickname)
        return True

    return False


async def _select_report_animal(
    update: Update, context: ContextTypes.DEFAULT_TYPE, animal: dict | None, method: str,
) -> None:
    context.user_data.pop("awaiting_report_animal", None)
    if context.user_data.pop("registering_report_animal", False):
        context.user_data.pop("awaiting_animal_nickname", None)
    context.user_data.pop("report_flow_token", None)
    context.user_data.pop("report_animal_id", None)
    prompt = render("report_input_prompt")
    if animal:
        context.user_data["report_animal_id"] = int(animal["id"])
        db.log_event(
            "caretaker_selected_report_animal",
            actor="caretaker",
            payload={"animal_id": animal["id"], "selection_method": method},
        )
        prompt = ui(f"{animal['nickname']} ಆಯ್ಕೆ ಮಾಡಿದ್ದೀರಿ.", f"You selected {animal['nickname']}.") + "\n" + prompt
        draft_id = context.user_data.pop("report_animal_for_draft", None)
        if draft_id:
            case = db.get_case_for_chat(draft_id, update.effective_chat.id)
            if case and case["status"] == "awaiting_caretaker_confirmation":
                db.update_case(draft_id, animal_id=int(animal["id"]))
                context.user_data.pop("report_animal_id", None)
                await _send_result(update, context, {
                    "case_id": draft_id, "facts": case["facts"],
                    "transcript": case["transcript"] or case["source_text"],
                })
                return
        if context.user_data.get("pending_report_photo"):
            await _submit_pending_photo_report(update, context)
            return
    await _show_step(update, prompt, reply_markup=_home_keyboard())


async def _accept_report_animal_choice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    value: str,
) -> bool:
    if not context.user_data.get("awaiting_report_animal") or not update.effective_message:
        return False

    if _normalize_choice(value) in NO_ANIMAL_CHOICES:
        await _start_report_flow(update, context)
        return True

    matches = _animal_name_matches(value)
    if len(matches) > 1:
        await _reply_step(update.effective_message,
            ui("ಈ ಹೆಸರಿನ ಒಂದಕ್ಕಿಂತ ಹೆಚ್ಚು ಪ್ರಾಣಿಗಳಿವೆ. ಕೆಳಗಿನ ಬಟನ್‌ಗಳಲ್ಲಿ ಸರಿಯಾದದನ್ನು ಆರಿಸಿ.", "More than one animal has that name. Tap the correct animal below."),
            reply_markup=_report_animal_keyboard(
                context.user_data["report_flow_token"], db.list_animals(_farmer_household()),
            ),
        )
        return True
    if len(matches) == 1:
        await _select_report_animal(update, context, matches[0], "spoken_or_typed_name")
        return True

    # An unmatched utterance is treated as the report itself, so selecting an
    # animal remains optional and never blocks intake.
    return False


async def _select_reminder_animal(
    update: Update, context: ContextTypes.DEFAULT_TYPE, animal: dict, method: str,
) -> None:
    context.user_data.pop("awaiting_reminder_animal", None)
    context.user_data["reminder_animal_id"] = int(animal["id"])
    db.log_event(
        "caretaker_selected_reminder_animal",
        actor="caretaker",
        payload={"animal_id": animal["id"], "selection_method": method},
    )
    await _show_step(
        update, render("reminder_date_prompt", animal_name=animal["nickname"]), reply_markup=_home_keyboard(),
    )


async def _accept_reminder_animal_choice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    value: str,
) -> bool:
    if not context.user_data.get("awaiting_reminder_animal") or not update.effective_message:
        return False
    matches = _animal_name_matches(value)
    if len(matches) != 1:
        await _reply_step(update.effective_message,
            ui("ಪ್ರಾಣಿ ಹೆಸರನ್ನು ಸ್ಪಷ್ಟವಾಗಿ ಗುರುತಿಸಲಾಗಲಿಲ್ಲ. ಕೆಳಗಿನ ಬಟನ್ ಒತ್ತಿ ಅಥವಾ ನೋಂದಾಯಿತ ಹೆಸರನ್ನು ಧ್ವನಿಯಲ್ಲಿ ಹೇಳಿ.", "I couldn't match that name to one animal. Tap a name below or say the registered name."),
            reply_markup=_reminder_animal_keyboard(db.list_animals(_farmer_household())),
        )
        return True
    await _select_reminder_animal(update, context, matches[0], "spoken_or_typed_name")
    return True


async def _accept_reminder_spec(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    value: str,
) -> bool:
    animal_id = context.user_data.get("reminder_animal_id")
    message = update.effective_message
    if animal_id is None or not message:
        return False
    parts = value.strip().strip(".,!? ").split()
    kinds = {"vaccination": "vaccination", "breeding": "breeding", "ಲಸಿಕೆ": "vaccination", "ಸಂತಾನೋತ್ಪತ್ತಿ": "breeding"}
    if len(parts) != 2 or parts[1].casefold() not in kinds:
        await _reply_step(message, render("reminder_date_prompt", animal_name=ui("ಆಯ್ದ ಪ್ರಾಣಿ", "the selected animal")))
        return True
    try:
        due_date = datetime.strptime(parts[0].strip(".,"), "%Y-%m-%d").date()
        animal = db.get_animal(int(animal_id))
        if not animal or animal["household_id"] != _farmer_household():
            raise ValueError
        local_due = datetime.combine(due_date, time(hour=9), tzinfo=ZoneInfo("Asia/Kolkata"))
        due_at = local_due.astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        await _reply_step(message, render("reminder_date_prompt", animal_name=ui("ಆಯ್ದ ಪ್ರಾಣಿ", "the selected animal")))
        return True
    context.user_data.pop("reminder_animal_id", None)
    reminder_id = db.add_reminder(int(animal_id), update.effective_chat.id, kinds[parts[1].casefold()], due_at)
    await _reply_step(message,
        ui(f"ನೆನಪುಗಾರಿಕೆ #{reminder_id} ದಾಖಲಿಸಲಾಗಿದೆ.", f"Saved reminder #{reminder_id}."), reply_markup=_home_keyboard(),
    )
    return True


_farmer_chat: ContextVar[int | None] = ContextVar("farmer_chat", default=None)


def _farmer_household() -> int:
    chat_id = _farmer_chat.get()
    if chat_id is None or settings.allowed_chat_ids == (chat_id,):
        return db.ensure_demo_household()
    return db.telegram_household(chat_id)


def _allowed(update: Update) -> bool:
    chat = update.effective_chat
    return bool(
        chat
        and getattr(chat, "type", None) == "private"
        and not _is_reviewer_chat(chat.id)
        and (
            settings.allowed_chat_ids == (chat.id,)
            or getattr(settings, "open_farmer_registration", False)
        )
    )


def _with_chat_language(handler):
    @wraps(handler)
    async def localized(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _allowed(update):
            await handler(update, context)
            return
        chat_id = update.effective_chat.id
        token = _farmer_chat.set(chat_id)
        try:
            with use_language(db.chat_language(chat_id)):
                await handler(update, context)
        finally:
            _farmer_chat.reset(token)

    return localized


def _has_demo_data_consent() -> bool:
    household_id = _farmer_household()
    record = db.data_processing_consent(household_id)
    return bool(
        record
        and record.get("data_processing_consent")
        and record.get("data_processing_consent_version") == DATA_CONSENT_VERSION
    )


def _consent_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(ui("ಒಪ್ಪುತ್ತೇನೆ — ಮುಂದುವರಿಸಿ", "I agree"), callback_data="privacy:accept"),
                InlineKeyboardButton(ui("ಒಪ್ಪುವುದಿಲ್ಲ", "I decline"), callback_data="privacy:decline"),
            ],
            [_language_button()],
            [_emergency_contact_button()],
        ]
    )


def _data_consent_text() -> str:
    return ui(
        "ಇದು ಪರೀಕ್ಷಾ ಮೂಲಮಾದರಿ; ಪಶುವೈದ್ಯಕೀಯ ಸೇವೆಯಲ್ಲ. ಮುಂದುವರಿದರೆ ಈ ಖಾಸಗಿ ಡೆಮೋ ಖಾತೆಗೆ "
        "ನೀವು ಕಳುಹಿಸುವ ಪಠ್ಯ, ಪ್ರತಿಲಿಪಿ ಮತ್ತು ಫೋಟೋಗಳನ್ನು ಸ್ಥಳೀಯ ಡೇಟಾಬೇಸ್‌ನಲ್ಲಿ ಉಳಿಸಬಹುದು. "
        "ಕಳುಹಿಸಿದ ವರದಿಗಳನ್ನು ಡೆಮೋ ಪರಿಶೀಲಕರೊಂದಿಗೆ ಹಂಚಿಕೊಳ್ಳಲಾಗುತ್ತದೆ. "
        "ಸಾಮಾನ್ಯ ಫೋಟೋ ವರದಿಯನ್ನು ಸ್ಥಳೀಯ AI ಮಾದರಿ ವಿಶ್ಲೇಷಿಸಬಹುದು. ಅದರ ಪರಿಶೀಲಿಸದ ಫಲಿತಾಂಶಗಳನ್ನು ಪರಿಶೀಲಕರಿಗೆ ಮಾತ್ರ ತೋರಿಸಲಾಗುತ್ತದೆ. "
        "ಧ್ವನಿ ಫೈಲ್ ಸಂಸ್ಕರಣೆಯ ನಂತರ ತಾತ್ಕಾಲಿಕವಾಗಿ ಅಳಿಸಲಾಗುತ್ತದೆ. ಹೊಸ, ಕ್ಯಾಶ್ ಇಲ್ಲದ ಪ್ರತಿಲಿಪಿಯನ್ನು "
        "ಅಂಶಗಳ ಹೊರತೆಗೆಯುವಿಕೆಗೆ Lyzr ಗೆ ಕಳುಹಿಸಬಹುದು. Telegram ತನ್ನ ಚಾಟ್/ಮಾಧ್ಯಮದ ಪ್ರತಿಗಳನ್ನು "
        "ತನ್ನದೇ ನಿಯಮಗಳಂತೆ ಉಳಿಸಬಹುದು. ನಿಜವಾದ ವ್ಯಕ್ತಿ ಅಥವಾ ಪ್ರಾಣಿಯ ಮಾಹಿತಿಗೆ ಮಾಲೀಕರ ಮತ್ತು ಧ್ವನಿ "
        "ನೀಡುವವರ ಸ್ಪಷ್ಟ ಒಪ್ಪಿಗೆ ಇಲ್ಲದೆ ಬಳಸಬೇಡಿ. ಯಾವುದೇ ರೋಗನಿರ್ಣಯ, ಚಿಕಿತ್ಸೆ ಅಥವಾ ತುರ್ತು ವರ್ಗೀಕರಣ ಇಲ್ಲ.\n\n"
        "ಒಪ್ಪದಿದ್ದರೆ ಸಾಮಾನ್ಯ ವರದಿ ಪ್ರಕ್ರಿಯೆ ನಿಲ್ಲುತ್ತದೆ. ತುರ್ತು ಸಂಪರ್ಕವು ತಕ್ಷಣದ ಮಾನವ ಸಂಪರ್ಕದ ವಿನಂತಿಯನ್ನು ಮಾತ್ರ ಕಳುಹಿಸುತ್ತದೆ. "
        "/privacy ಮೂಲಕ ವಿವರಗಳು ಮತ್ತು ಅಳಿಸುವ ಆಯ್ಕೆಗಳನ್ನು ನೋಡಿ.",
        "This is a demo prototype. It does not provide veterinary care, diagnosis, treatment, or urgency ratings. "
        "If you continue, the text, transcripts, and photos you send in this private demo chat may be stored locally. "
        "Submitted reports are shared with configured demo reviewers. "
        "A local AI model may analyse standard photo reports and share its unverified findings with the reviewer. "
        "Temporary audio is deleted after processing. New transcripts may be sent to Lyzr to extract quotes. "
        "Telegram may retain messages and media under its own policies. Use demo data, or get explicit permission from "
        "the animal owner and the speaker before sharing their information.\n\n"
        "If you decline, the bot will stop processing standard reports. See /privacy for details and deletion options. "
        "Emergency Contact shares only a request for immediate human contact and works without standard report consent.",
    )


def _next_farmer_field(chat_id: int) -> str | None:
    if not getattr(settings, "farmer_profiles_enabled", False):
        return None
    profile = db.farmer_profile(chat_id)
    return next((field for field in ("name", "phone", "locality") if profile.get(field) is None), None)


async def _show_farmer_profile_prompt(update: Update, field: str) -> None:
    prompts = {
        "name": ui("ನಿಮ್ಮ ಹೆಸರು ಬರೆಯಿರಿ.", "Enter your name."),
        "phone": ui(
            "ನಿಮ್ಮ ಸಂಪರ್ಕ ಸಂಖ್ಯೆ ಬರೆಯಿರಿ. ವರದಿ ಸ್ವೀಕರಿಸಿದ ಪರಿಶೀಲಕರಿಗೆ ಮಾತ್ರ ಅದು ಕಾಣುತ್ತದೆ.",
            "Enter your contact number. Only the assigned reviewer can see it.",
        ),
        "locality": ui(
            "ಲಸಿಕೆ ಪ್ರಕಟಣೆಗಳಿಗಾಗಿ ನಿಮ್ಮ ಊರು ಅಥವಾ ಪ್ರದೇಶದ ಹೆಸರು ಬರೆಯಿರಿ. ಇದನ್ನು ಬಿಡಬಹುದು.",
            "Enter your village or area for vaccination announcements. You can skip this.",
        ),
    }
    buttons = [[_emergency_contact_button()], [_language_button()]]
    if field == "locality":
        buttons.insert(0, [InlineKeyboardButton(ui("ಬಿಡಿ", "Skip"), callback_data="profile:skip-locality")])
    await _show_step(update, prompts[field], reply_markup=InlineKeyboardMarkup(buttons))


async def _show_entry(update: Update) -> None:
    if _has_demo_data_consent():
        field = _next_farmer_field(update.effective_chat.id)
        if field:
            await _show_farmer_profile_prompt(update, field)
        else:
            await _show_home(update)
    else:
        await _show_step(update, _data_consent_text(), reply_markup=_consent_keyboard())


async def _require_demo_consent(update: Update) -> bool:
    if not _allowed(update):
        return False
    if _has_demo_data_consent():
        return True
    message = update.effective_message
    query = update.callback_query
    if message:
        await _reply_step(message, _data_consent_text(), reply_markup=_consent_keyboard())
    elif query:
        await query.answer(ui("ಮೊದಲು ಡೇಟಾ-ಬಳಕೆಯ ಒಪ್ಪಿಗೆ ನೀಡಿ /start ಬಳಸಿ.", "Use /start to review and accept the demo data notice."), show_alert=True)
    return False


def _is_reviewer_chat(chat_id: int | None) -> bool:
    regular, priority = stakeholders.reviewer_rosters(settings)
    return chat_id in (*regular, *priority)


def _is_escalation_actor(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type == "private" and _is_reviewer_chat(chat.id))


def _reviewer_dashboard_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(
        "🌐 Open reviewer dashboard / ಡ್ಯಾಶ್‌ಬೋರ್ಡ್",
        url=getattr(settings, "reviewer_dashboard_url", DEFAULT_REVIEWER_DASHBOARD_URL),
    )


def _review_fee_keyboard(case_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("₹ Send cash fee", callback_data=f"contact_fee:{case_id}")],
    ])


async def _record_contact_acknowledgement(application: Application, case_id: str, contact_chat_id: int) -> bool:
    case = db.get_case(case_id)
    actor = f"simulated_team_member:{contact_chat_id}"
    if not db.acknowledge_case(case_id, actor, assigned_only=True):
        return False
    if case and case.get("chat_id"):
        try:
            with use_language(db.chat_language(case["chat_id"])):
                await application.bot.send_message(chat_id=case["chat_id"], text=render("acknowledged"))
        except Exception as exc:
            db.log_event(
                "caretaker_acknowledgement_status_send_failed",
                case_id=case_id,
                actor="telegram",
                payload={"error_type": type(exc).__name__},
            )
    return True


@_with_chat_language
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or not update.message:
        return
    if chat.type != "private":
        await _reply_step(update.message, ui("ದಯವಿಟ್ಟು ಬೋಟಿಗೆ ಖಾಸಗಿ ಚಾಟ್‌ನಲ್ಲಿ /start ಕಳುಹಿಸಿ.", "Please send /start in a private chat with the bot."))
        return
    if len(settings.allowed_chat_ids) > 1 and not getattr(settings, "open_farmer_registration", False):
        await _reply_step(update.message,
            "ಈ ಪ್ರೋಟೋಟೈಪ್ ಒಂದೇ caretaker ಖಾಸಗಿ ಖಾತೆಯ single-household demo ಆಗಿದೆ. "
            "ALLOWED_TELEGRAM_CHAT_IDS ನಲ್ಲಿ ಒಂದೇ caretaker chat ID ಇರಲಿ; simulated contacts ಅನ್ನು ESCALATION_CHAT_IDS ನಲ್ಲಿ ಪ್ರತ್ಯೇಕವಾಗಿ ಇಡಿ."
        )
        return
    if _is_escalation_actor(update):
        text = (
            "Simulated reviewer / ಸಿಮ್ಯುಲೇಟೆಡ್ ಸಂಪರ್ಕ\n"
            f"Dashboard login ID / ಡ್ಯಾಶ್‌ಬೋರ್ಡ್ ಲಾಗಿನ್ ಐಡಿ: {chat.id}\n"
            "Enter this ID on the dashboard. The sign-in code will arrive in this chat."
        )
        rows = [[_reviewer_dashboard_button()]]
        text += "\nNew reports will appear here with an Acknowledge button."
        await _reply_step(update.message, text, reply_markup=InlineKeyboardMarkup(rows))
        return
    account = dashboard_account(str(chat.id))
    if account and account[:2] == (chat.id, "cooperative"):
        await _reply_step(
            update.message,
            ui(
                "ಇದು ನಿಮ್ಮ ಸಹಕಾರ ಸಂಘದ ಖಾತೆ. ಲಸಿಕೆ ವೇಳಾಪಟ್ಟಿ ನಿರ್ವಹಿಸಲು ಡ್ಯಾಶ್‌ಬೋರ್ಡ್ ತೆರೆಯಿರಿ.",
                "This is your cooperative account. Open the dashboard to manage vaccination schedules.",
            ),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    ui("ಸಹಕಾರ ಸಂಘದ ಡ್ಯಾಶ್‌ಬೋರ್ಡ್ ತೆರೆಯಿರಿ", "Open cooperative dashboard"),
                    url=getattr(settings, "reviewer_dashboard_url", DEFAULT_REVIEWER_DASHBOARD_URL),
                )
            ]]),
        )
        return
    if not _allowed(update):
        await _reply_step(update.message,
            f"Setup required. Your private chat ID is {chat.id}. Ask the operator to add this private chat to the test allowlist, then try /start again."
        )
        return
    _clear_setup_state(context)
    await _show_entry(update)


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update):
        await _show_language_menu(update)


@_with_chat_language
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _require_demo_consent(update):
        await _navigate("help", update, context)


@_with_chat_language
async def privacy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update) or not update.message:
        return
    await _reply_step(update.message,
        ui(
            "ಗೌಪ್ಯತೆ: ಮೂಲ ಧ್ವನಿ ಫೈಲ್ ಸಂಸ್ಕರಣೆಯ ನಂತರ ಅಳಿಸಲಾಗುತ್ತದೆ. ವರದಿ ಪ್ರತಿಲಿಪಿ/ಅಂಶಗಳು, "
            "ಪ್ರಾಣಿ ಪ್ರೊಫೈಲ್‌ಗಳು ಮತ್ತು ಫೋಟೋಗಳು ಸ್ಥಳೀಯ SQLite/uploads ನಲ್ಲಿ ಉಳಿಯಬಹುದು. ಕ್ಯಾಶ್ ಇಲ್ಲದ "
            "ಪ್ರತಿಲಿಪಿಯನ್ನು Lyzr ಗೆ ಕಳುಹಿಸಬಹುದು; Lyzr inference data retention ಕುರಿತು ಈ ಪ್ರೋಟೋಟೈಪ್ "
            "ಗೆ ನಿರ್ದಿಷ್ಟ ಅವಧಿ ದೃಢಪಟ್ಟಿಲ್ಲ. Telegram ಸಂದೇಶ ಅಥವಾ ಈಗಾಗಲೇ ಕಳುಹಿಸಿದ contact ನಕಲನ್ನು "
            "ಈ ಬಾಟ್ ಹಿಂತೆಗೆದುಕೊಳ್ಳಲಾರದು.\n\n"
            "/consent off — ಮುಂದಿನ ಬಳಕೆಯ ಒಪ್ಪಿಗೆ ಹಿಂಪಡೆಯಿರಿ.\n"
            "/deletecase CASE_ID — ಸ್ಥಳೀಯ ವರದಿ ಪಠ್ಯ, ಪ್ರತಿಲಿಪಿ, ಹೊರತೆಗೆದ ಅಂಶಗಳು ಮತ್ತು case photo ಅಳಿಸಿ; ಸ್ಥಿತಿ/audit ಉಳಿಯುತ್ತದೆ.\n"
            "/deletephotos — ಸ್ಥಳೀಯ herd reference ಫೋಟೋಗಳನ್ನು ಅಳಿಸಿ.\n"
            "/deleteprofile — ಹೆಸರು, ಸಂಪರ್ಕ ಸಂಖ್ಯೆ ಮತ್ತು ಪ್ರದೇಶವನ್ನು ಅಳಿಸಿ.\n"
            "ಆಡಿಯೋ ಸಂಸ್ಕರಣೆಯ ನಂತರ ಉಳಿಯುವುದಿಲ್ಲ; ಅನುಮಾನಾಸ್ಪದ ಉಳಿದ audio files ಅನ್ನು operator ಪರಿಶೀಲಿಸಬೇಕು.",
            "Privacy: audio files are temporary and are deleted after processing. Reports, transcripts, extracted quotes, "
            "animal profiles and photos may stay on the demo machine. New transcripts may be shared with Lyzr. "
            "This prototype has no confirmed retention period for Lyzr. The bot can't take back Telegram messages or copies already sent to contacts.\n\n"
            "/consent off — withdraw permission for future processing.\n"
            "/deletecase CASE_ID — delete the local report text, transcript, quotes and report photos. Status and audit history stay.\n"
            "/deletephotos — delete local reference photos for the herd.\n"
            "/deleteprofile — remove your saved name, phone number and service area.",
        )
    )


@_with_chat_language
async def delete_farmer_profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update) and update.message:
        db.delete_farmer_profile(update.effective_chat.id)
        await _reply_step(update.message, ui("ನಿಮ್ಮ ಸಂಪರ್ಕ ವಿವರಗಳನ್ನು ಅಳಿಸಲಾಗಿದೆ.", "Your farmer contact details were removed."))


@_with_chat_language
async def locality_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_demo_consent(update) or not getattr(settings, "farmer_profiles_enabled", False):
        return
    db.set_farmer_profile_field(update.effective_chat.id, _farmer_household(), "locality", None)
    await _show_entry(update)


@_with_chat_language
async def consent_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update) or not update.message or len(context.args) != 1:
        if update.message:
            await _reply_step(update.message, ui("ಬಳಕೆ: /consent on ಅಥವಾ /consent off", "Use /consent on or /consent off."))
        return
    choice = context.args[0].casefold()
    if choice not in {"on", "off"}:
        await _reply_step(update.message, ui("ಬಳಕೆ: /consent on ಅಥವಾ /consent off", "Use /consent on or /consent off."))
        return
    accepted = choice == "on"
    db.set_data_processing_consent(_farmer_household(), accepted, DATA_CONSENT_VERSION)
    if accepted:
        await _reply_step(update.message, ui("ಡೆಮೋ ಡೇಟಾ ಬಳಕೆಯ ಒಪ್ಪಿಗೆ ದಾಖಲಿಸಲಾಗಿದೆ. ವಿವರಗಳಿಗೆ /privacy ಬಳಸಿ.", "Your demo data consent was recorded. See /privacy for details."), reply_markup=_main_menu())
    else:
        _clear_setup_state(context)
        await _reply_step(update.message,
            ui("ಮುಂದಿನ ಡೇಟಾ ಸಂಸ್ಕರಣೆಗೆ ಒಪ್ಪಿಗೆ ಹಿಂಪಡೆಯಲಾಗಿದೆ. ಈಗಿರುವ ಸ್ಥಳೀಯ ದಾಖಲೆಗಳು ಸ್ವಯಂ ಅಳಿಯುವುದಿಲ್ಲ; /privacy ಯಲ್ಲಿ ಅಳಿಸುವ ಆಯ್ಕೆಗಳಿವೆ.", "You withdrew consent for future processing. Existing local records are kept until you use the deletion options in /privacy.")
        )


@_with_chat_language
async def delete_case_content_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update) or not update.message or len(context.args) != 1:
        if update.message:
            await _reply_step(update.message, ui("ಬಳಕೆ: /deletecase CASE_ID", "Use /deletecase CASE_ID."))
        return
    case_id = context.args[0].upper()
    deleted, photo_count, file_failures = db.delete_case_content(case_id, update.effective_chat.id)
    if not deleted:
        await _reply_step(update.message, ui("ಈ ಖಾಸಗಿ ಚಾಟ್‌ಗೆ ಸೇರಿದ ಪ್ರಕರಣ ಕಂಡುಬಂದಿಲ್ಲ.", "No report with that ID belongs to this chat."))
        return
    suffix = ui(" ಕೆಲವು ಸ್ಥಳೀಯ ಫೋಟೋ ಫೈಲ್‌ಗಳನ್ನು ಅಳಿಸಲಾಗಲಿಲ್ಲ; operator ಪರಿಶೀಲನೆ ಅಗತ್ಯ.", " Some local photos could not be deleted. Ask the operator to check.") if file_failures else ""
    await _reply_step(update.message,
        ui(
            f"{case_id}: ಸ್ಥಳೀಯ ವರದಿ ಪಠ್ಯ, ಪ್ರತಿಲಿಪಿ, ಅಂಶಗಳು ಮತ್ತು {photo_count} photo record ಅಳಿಸಲಾಗಿದೆ. "
            "ಪ್ರಕರಣದ ಸ್ಥಿತಿ/audit ಉಳಿದಿವೆ. Telegram/Lyzr/contact ನಕಲುಗಳನ್ನು ಈ ಬಾಟ್ ಅಳಿಸಲಾರದು.",
            f"{case_id}: Deleted the local report text, transcript, quotes and {photo_count} photo records. "
            "Status and audit history remain. The bot can't delete copies at Telegram, Lyzr or contacts.",
        ) + suffix
    )


@_with_chat_language
async def delete_reference_photos_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update) or not update.message:
        return
    removed, file_failures = db.delete_reference_photos(_farmer_household())
    suffix = " Some local photo files could not be removed; operator review is required." if file_failures else ""
    await _reply_step(update.message,
        ui(
            f"ಸ್ಥಳೀಯ herd book ನಿಂದ {removed} reference photo record(ಗಳು) ಅಳಿಸಲಾಗಿದೆ. Telegram/chat copy ಅಳಿಸಲಾಗುವುದಿಲ್ಲ.",
            f"Deleted {removed} local herd reference photo records. Telegram may retain chat copies.",
        ) + suffix
    )


@_with_chat_language
async def case_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not await _require_demo_consent(update):
        return
    if len(context.args) > 1:
        await _reply_step(update.message, ui("ಬಳಕೆ: /status ಅಥವಾ /status CASE_ID", "Use /status or /status CASE_ID."))
        return
    if not context.args:
        await _navigate("case_status", update, context)
        return
    case_id = context.args[0].upper()
    case = db.get_case_for_chat(case_id, update.effective_chat.id)
    if not case:
        await _reply_step(update.message, ui("ಈ ಚಾಟ್‌ಗೆ ಸೇರಿದ ಪ್ರಕರಣ ಕಂಡುಬಂದಿಲ್ಲ.", "No report with that ID belongs to this chat."))
        return
    status_text = _status_label(case["status"])
    acknowledgement = ui("ದಾಖಲಾಗಿದೆ", "Recorded") if case.get("acknowledged_by") else ui("ಇನ್ನೂ ದಾಖಲಾಗಿಲ್ಲ", "Not yet recorded")
    outcome_text = ui("\nಮಾನವ ಫಲಿತಾಂಶ: ", "\nHuman outcome: ") + case["outcome"] if case.get("outcome") else ""
    await _reply_step(update.message,
        render("case_status", case_id=case_id, status=status_text, acknowledgement=acknowledgement) + outcome_text,
        reply_markup=_main_menu(),
    )


@_with_chat_language
async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _require_demo_consent(update):
        await _navigate("report", update, context)


@_with_chat_language
async def animals(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not await _require_demo_consent(update):
        return
    await _navigate("herd", update, context)


@_with_chat_language
async def register_herd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not await _require_demo_consent(update):
        return
    _clear_setup_state(context)
    if len(context.args) != 1:
        context.user_data["awaiting_herd_count"] = True
        await _reply_step(update.message, ui("ಹಿಂಡಿನ ಅಂದಾಜು ಸಂಖ್ಯೆಯನ್ನು ಕಳುಹಿಸಿ. ಇದು ಒಟ್ಟು ಎಣಿಕೆ ಮಾತ್ರ; ಪ್ರತಿ ಪ್ರಾಣಿಯ ಗುರುತು ಅಲ್ಲ.", "Send the approximate total number of animals in your herd."), reply_markup=_cancel_setup_keyboard())
        return
    try:
        count = int(context.args[0])
        if not 0 <= count <= 10000:
            raise ValueError
    except ValueError:
        await _reply_step(update.message, ui("ಎಣಿಕೆ 0 ರಿಂದ 10000ರೊಳಗಿನ ಪೂರ್ಣ ಸಂಖ್ಯೆ ಆಗಿರಲಿ.", "Enter a whole number from 0 to 10,000."))
        return
    household_id = _farmer_household()
    db.set_herd_size(household_id, count)
    await _reply_step(update.message, render("herd_count_saved", count=str(count)))


async def _show_animal_saved(message, nickname: str) -> None:
    await _reply_step(
        message,
        ui(f"{nickname} ಉಳಿಸಲಾಗಿದೆ.", f"Saved {nickname}."),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(ui("ಮುಗಿದಿದೆ", "Done"), callback_data="menu:herd")],
        ]),
    )


@_with_chat_language
async def add_animal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not await _require_demo_consent(update):
        return
    _clear_setup_state(context)
    nickname = " ".join(context.args).strip()
    if not nickname or len(nickname) > 64:
        context.user_data["awaiting_animal_nickname"] = True
        await _reply_step(update.message, ui("ಪ್ರಾಣಿಗೆ 1 ರಿಂದ 64 ಅಕ್ಷರಗಳ ಸರಳ ಹೆಸರು ಕಳುಹಿಸಿ.", "Send the animal’s name in 1 to 64 characters."), reply_markup=_cancel_setup_keyboard())
        return
    household_id = _farmer_household()
    db.create_animal(household_id, nickname)
    await _show_animal_saved(update.message, nickname)


async def _save_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Path | None:
    message = update.message
    if not message or not message.photo:
        return None
    photo = message.photo[-1]
    file = await context.bot.get_file(photo.file_id)
    settings.uploads_path.mkdir(parents=True, exist_ok=True)
    destination = settings.uploads_path / f"telegram-{update.effective_chat.id}-{uuid.uuid4().hex}.jpg"
    await file.download_to_drive(custom_path=destination)
    return destination


@_with_chat_language
async def photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not await _require_demo_consent(update):
        return
    field = _next_farmer_field(update.effective_chat.id)
    if field:
        await _show_farmer_profile_prompt(update, field)
        return
    if update.message.photo[-1].file_size and update.message.photo[-1].file_size > MAX_TELEGRAM_FILE_BYTES:
        await _reply_step(update.message, ui("ಈ ಫೋಟೋ 20 MB ಮಿತಿಗಿಂತ ದೊಡ್ಡದಾಗಿದೆ. ಚಿಕ್ಕ ಫೋಟೋ ಕಳುಹಿಸಿ.", "This photo is over 20 MB. Please send a smaller photo."))
        return
    path = await _save_photo(update, context)
    if not path:
        return
    prior_photo = context.user_data.get("pending_report_photo")
    if prior_photo and Path(prior_photo).is_file():
        path.unlink(missing_ok=True)
        if context.user_data.get("report_animal_id"):
            await _submit_pending_photo_report(update, context)
        else:
            await _start_report_flow(update, context)
        return
    # Keep an intake photo pending until the caretaker selects its profile.
    context.user_data["pending_report_photo"] = str(path)
    if not context.user_data.get("report_animal_id"):
        await _start_report_flow(update, context)
        return
    await _submit_pending_photo_report(update, context)


async def _submit_pending_photo_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    photo_path = context.user_data.get("pending_report_photo")
    if not photo_path or not Path(photo_path).is_file():
        await _show_step(update, ui("ಫೋಟೋ ಲಭ್ಯವಿಲ್ಲ. ಮತ್ತೆ ಫೋಟೋ ಕಳುಹಿಸಿ ಅಥವಾ ಧ್ವನಿ ವರದಿ ನೀಡಿ.", "The photo is unavailable. Send it again or send a voice report."))
        return
    animal_id = context.user_data.get("report_animal_id")
    if animal_id is None:
        await _start_report_flow(update, context)
        return
    context.user_data.pop("report_animal_id", None)
    case_id = db.create_case(
        chat_id=update.effective_chat.id,
        animal_id=int(animal_id),
        source="telegram_photo",
        status="human_review_required",
        triage_status="human_review_required",
    )
    db.add_case_attachment(case_id, Path(photo_path))
    context.user_data.pop("pending_report_photo", None)
    context.user_data.pop("awaiting_report_animal", None)
    context.user_data.pop("report_flow_token", None)
    db.log_event("photo_only_report_created", case_id=case_id, actor="caretaker")
    await _reply_step(update.effective_message, ui(
        "<b>ವರದಿ ಸಿದ್ಧವಾಗುತ್ತಿದೆ</b>",
        "<b>Preparing your report</b>",
    ), parse_mode="HTML", reply_markup=_main_menu(report_id=case_id))
    routing = await queue_human_review(context.application, case_id)
    await _offer_case_location(context, update.effective_chat.id, case_id)
    if routing == "no_contacts":
        await context.bot.send_message(chat_id=update.effective_chat.id, text=render("human_contact_missing", emergency_contacts=emergency_contacts_text()))
    elif routing == "failed":
        await context.bot.send_message(chat_id=update.effective_chat.id, text=render("notification_failed"))



def _attach_pending_photo(context: ContextTypes.DEFAULT_TYPE, case_id: str) -> None:
    path_value = context.user_data.pop("pending_report_photo", None)
    if not path_value:
        return
    path = Path(path_value)
    if path.is_file():
        db.add_case_attachment(case_id, path)


async def _send_result(update: Update, context: ContextTypes.DEFAULT_TYPE, result: dict) -> None:
    message = update.effective_message
    if not message:
        return
    case_id = result["case_id"]
    case = db.get_case_for_chat(case_id, update.effective_chat.id)
    if not case or not case["transcript_revision"]:
        await _show_step(update, ui("ವರದಿಯ ಬರಹ ಲಭ್ಯವಿಲ್ಲ. ಹೊಸ ವರದಿ ಆರಂಭಿಸಿ.", "The report text is unavailable. Start a new report."), reply_markup=_main_menu())
        return
    revision = case["transcript_revision"]
    context.user_data["awaiting_fact_confirmation_case_id"] = case_id
    context.user_data["awaiting_fact_confirmation_revision"] = revision
    confirmation_hint = ui(
        "ಸರಿಯಾಗಿದ್ದರೆ ‘ದೃಢೀಕರಿಸಿ’ ಎಂದು ಹೇಳಿ ಅಥವಾ ಆ ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ. "
        "ತಪ್ಪಿದ್ದರೆ ತಿದ್ದುಪಡಿ ಮಾಡಿ ಅಥವಾ ‘ಕಳುಹಿಸಬೇಡಿ’ ಎಂದು ಹೇಳಿ.",
        "Say “Confirm” or tap it if this is correct. To make a change, choose “Correct the report” or say “Don't send” to reject it.",
    )
    report_number = ui(f"ಪ್ರಕರಣ ID: {case_id}", f"Report ID: {case_id}")
    if result.get("error"):
        source_label = ui("ನಿಮ್ಮ ಮೂಲ ಮಾತುಗಳು:", "Your original words:")
        source = result.get("transcript") or ui("ಧ್ವನಿ ಅರ್ಥವಾಗಲಿಲ್ಲ", "Transcript unavailable")
        text = f"{render('model_unavailable')}\n{report_number}\n\n{source_label}\n{source}\n\n{confirmation_hint}"
        await _reply_step(message, text, reply_markup=_report_review_keyboard(case_id, revision))
        return

    facts = result["facts"]
    reported = facts.get("reported_quotes", [])
    unclear = facts.get("unclear_quotes", [])
    transcript_label = ui("ನಾವು ಕೇಳಿದ ಮಾತುಗಳು:", "What we heard:")
    lines = [report_number, f"{transcript_label}\n{result['transcript']}"]
    if reported:
        lines.append(ui("ನೇರವಾಗಿ ಹೇಳಿದ ಅಂಶಗಳು:\n", "What you reported:\n") + "\n".join(f"• {quote}" for quote in reported))
    if unclear:
        lines.append(ui("ಸ್ಪಷ್ಟವಾಗದ ಪದಗಳು:\n", "Unclear words:\n") + "\n".join(f"• {quote}" for quote in unclear))
    if not reported and not unclear:
        lines.append(ui("ಯಾವುದೇ ಅಂಶವನ್ನು ಸುರಕ್ಷಿತವಾಗಿ ಹೊರತೆಗೆಯಲು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ.", "We couldn't extract any observations."))
    lines.append(ui("ದೃಢೀಕರಿಸಿದ ಮೇಲೆ ಮಾತ್ರ ವರದಿ ಮಾನವ ಪರಿಶೀಲನೆಗೆ ಹೋಗುತ್ತದೆ.\n", "Confirm to send the report for human review.\n") + confirmation_hint)
    await _reply_step(message, "\n\n".join(lines), reply_markup=_report_review_keyboard(case_id, revision))


def _report_review_keyboard(case_id: str, revision: int) -> InlineKeyboardMarkup:
    target = f"{case_id}:{revision}"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(ui("ದೃಢೀಕರಿಸಿ", "Confirm"), callback_data=f"confirm:{target}")],
        [InlineKeyboardButton(ui("ತಿದ್ದುಪಡಿ ಮಾಡಿ", "Correct the report"), callback_data=f"correct:{target}")],
        [InlineKeyboardButton(ui("ಕಳುಹಿಸಬೇಡಿ", "Don't send"), callback_data=f"reject:{target}")],
        [_home_button()],
    ])


def _case_actions(case_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(ui("ವರದಿಯ ಸ್ಥಿತಿ", "Report status"), callback_data=f"case-status:{case_id}")],
        [_home_button()],
    ])


async def _apply_fact_confirmation(
    application: Application,
    case: dict,
    accepted: bool,
) -> list[str]:
    case_id = case["id"]
    if case.get("status") != "awaiting_caretaker_confirmation":
        return [ui("ಈ ವರದಿ ಈಗ ದೃಢೀಕರಣಕ್ಕಾಗಿ ಕಾಯುತ್ತಿಲ್ಲ.", "This report is no longer waiting for confirmation.")]

    if not accepted:
        db.update_case(case_id, status="human_review_required", triage_status="human_review_required")
        db.log_event("caretaker_rejected_fact_summary", case_id=case_id, actor="caretaker", payload={"routed": False})
        return [ui("ಸಾರಾಂಶವನ್ನು ದೃಢೀಕರಿಸಲಿಲ್ಲ; ಮಾನವ ಸಂಪರ್ಕಕ್ಕೆ ಕಳುಹಿಸಿಲ್ಲ. ಸರಿಪಡಿಸಿದ ವರದಿಯನ್ನು ಹೊಸದಾಗಿ ಕಳುಹಿಸಿ.", "You rejected this summary. It wasn't sent to a contact. You can send a corrected report.")]

    confirmed, _ = confirm_facts(case_id)
    if not confirmed:
        return [ui("ಈ ವರದಿ ಈಗ ದೃಢೀಕರಣಕ್ಕಾಗಿ ಕಾಯುತ್ತಿಲ್ಲ.", "This report is no longer waiting for confirmation.")]
    result = evaluate(case["facts"])
    db.update_case(case_id, triage_status=result.status, rule_version=result.rule_version)
    db.log_event(
        "triage_result",
        case_id=case_id,
        actor="rules.json",
        payload={"status": result.status, "rule_version": result.rule_version},
    )
    if result.status == "not_urgent" and result.template_key and has_template(result.template_key):
        db.update_case(case_id, status="template_replied")
        db.log_event("fixed_template_reply", case_id=case_id, actor="templates.json", payload={"template_key": result.template_key})
        return [render(result.template_key)]

    routing = await queue_human_review(application, case_id, result.status)
    replies = [render("human_review_required")]
    if routing == "no_contacts":
        replies.append(render("human_contact_missing", emergency_contacts=emergency_contacts_text()))
    elif routing == "sent":
        replies.append(render("routing_started"))
    elif routing == "partial":
        replies.append(render("notification_partial"))
    elif routing == "failed":
        replies.append(render("notification_failed"))
    return replies


async def _handle_fact_confirmation(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    accepted: bool,
    case_id: str | None = None,
    revision: str | None = None,
) -> None:
    data = context.user_data
    if case_id is None:
        case_id = data.get("awaiting_fact_confirmation_case_id")
        revision = str(data.get("awaiting_fact_confirmation_revision", 1))
    if not case_id:
        await _show_step(update, ui("ವರದಿಯ ಕೆಳಗಿನ ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ.", "Tap an option below the report you want to review."), reply_markup=_home_keyboard())
        return
    chat_id = update.effective_chat.id
    case = db.get_case_for_chat(case_id, chat_id)
    if not case or str(case["transcript_revision"]) != revision:
        await _show_step(update, ui("ಈ ವರದಿಯ ಆಯ್ಕೆ ಹಳೆಯದು. ಇತ್ತೀಚಿನ ವರದಿಯ ಕೆಳಗಿನ ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ.", "This report button is out of date. Use the buttons below the latest version."), reply_markup=_home_keyboard())
        return
    if accepted and data.get("awaiting_transcript_correction_case_id") == case_id:
        await _show_step(update, ui("ಮೊದಲು ಸರಿಯಾದ ಮಾತುಗಳನ್ನು ಹೇಳಿ ಅಥವಾ ಬರೆಯಿರಿ.", "Say or type the corrected words first."), reply_markup=_home_keyboard())
        return
    if accepted and case["status"] == "awaiting_caretaker_confirmation" and case["animal_id"] is None:
        data["report_animal_for_draft"] = case_id
        await _start_report_flow(update, context)
        return
    replies = await _apply_fact_confirmation(context.application, case, accepted)
    if data.get("awaiting_fact_confirmation_case_id") == case_id:
        data.pop("awaiting_fact_confirmation_case_id", None)
        data.pop("awaiting_fact_confirmation_revision", None)
    if data.get("awaiting_transcript_correction_case_id") == case_id:
        data.pop("awaiting_transcript_correction_case_id", None)
    number = ui(f"ವರದಿ ಸಂಖ್ಯೆ: {case_id}", f"Report ID: {case_id}")
    await _show_step(update, f"{number}\n{replies[0]}", reply_markup=_case_actions(case_id), replace=True)
    for reply in replies[1:]:
        await context.bot.send_message(chat_id=chat_id, text=reply)
    if accepted and case["status"] == "awaiting_caretaker_confirmation":
        await _offer_case_location(context, chat_id, case_id)


async def _start_report_correction(
    update: Update, context: ContextTypes.DEFAULT_TYPE, case_id: str | None, revision: str,
) -> None:
    case = db.get_case_for_chat(case_id, update.effective_chat.id) if case_id else None
    if not case or case["status"] != "awaiting_caretaker_confirmation" or str(case["transcript_revision"]) != revision:
        await _show_step(update, ui("ತಿದ್ದಬೇಕಾದ ವರದಿಯ ಕೆಳಗಿನ ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ.", "Tap the option below the report you want to correct."), reply_markup=_home_keyboard())
        return
    _clear_setup_state(context)
    context.user_data["awaiting_transcript_correction_case_id"] = case_id
    await _show_step(
        update, ui("ಸರಿಯಾದ ಮಾತುಗಳನ್ನು ಬರೆಯಿರಿ ಅಥವಾ ಧ್ವನಿ ಸಂದೇಶದಲ್ಲಿ ಹೇಳಿ. ನಂತರ ವರದಿಯನ್ನು ಮತ್ತೆ ಪರಿಶೀಲಿಸಿ.", "Type the corrected words or say them in a voice note, then review the new summary."),
        reply_markup=_home_keyboard(), replace=True,
    )


async def _request_human_help(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    utterance: str,
    source: str,
) -> None:
    """Open a human-review case from an explicit caretaker request.

    This is an operational contact request, not an assessment of clinical
    urgency. It intentionally bypasses animal registration and the LLM.
    """
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return

    case_id = db.create_case(
        chat_id=chat.id,
        animal_id=None,
        source=source,
        source_text=utterance if source != "telegram_voice_help_request" else "",
        transcript=utterance,
        status="human_review_required",
        triage_status="human_review_required",
        contact_priority="priority",
    )
    if _has_demo_data_consent():
        _attach_pending_photo(context, case_id)
    db.log_event(
        "caretaker_requested_human_contact",
        case_id=case_id,
        actor="caretaker",
        payload={
            "clinical_urgency": "not_assessed",
            "animal_identity": "not_required",
            "contact_priority": "priority",
        },
    )
    await _show_step(update, render("help_request_recorded", case_id=case_id), reply_markup=_case_actions(case_id))
    await _reply_step(message, emergency_contacts_text())

    routing = await queue_human_review(context.application, case_id)
    await _offer_case_location(context, chat.id, case_id)
    if routing == "no_contacts":
        await _reply_step(message, render("human_contact_missing", emergency_contacts=emergency_contacts_text()))
    elif routing == "failed":
        await _reply_step(message, render("notification_failed"))
    elif routing == "partial":
        await _reply_step(message, render("notification_partial"))
    elif routing == "sent":
        await _reply_step(message, render("routing_started"))


async def _navigate(action: str, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open one of the same screens from an inline button, speech, or text."""
    _clear_setup_state(context)
    if action == "home":
        chat_id = update.effective_chat.id
        request = db.pending_case_location(chat_id)
        if request and request["state"] == "manual":
            db.update_case_location(request["case_id"], chat_id, "requested")
    if action == "home":
        await _show_home(update)
    elif action == "language":
        await _show_language_menu(update)
    elif action == "help":
        await _show_help(update)
    elif action == "herd":
        await _send_herd_summary(update)
    elif action == "report":
        field = _next_farmer_field(update.effective_chat.id)
        if field:
            await _show_farmer_profile_prompt(update, field)
        else:
            await _start_report_flow(update, context)
    elif action == "reminders":
        await _show_reminder_menu(update)
    elif action == "reminder":
        await _start_reminder_flow(update, context)
    elif action == "reminder_lookup":
        await _show_reminders(update)
    elif action == "history":
        await _show_history(update)
    elif action == "case_status":
        await _show_case_status_list(update)
    elif action == "herd_count":
        context.user_data["awaiting_herd_count"] = True
        await _show_step(
            update, ui("ಹಿಂಡಿನಲ್ಲಿ ಸುಮಾರು ಎಷ್ಟು ಪ್ರಾಣಿಗಳಿವೆ? ಸಂಖ್ಯೆಯನ್ನು ಹೇಳಿ ಅಥವಾ ಬರೆಯಿರಿ. ಉದಾಹರಣೆ: 12.", "About how many animals are in your herd? Say or type the number. For example, 12."),
            reply_markup=_cancel_setup_keyboard(),
        )
    elif action == "add_animal":
        context.user_data["awaiting_animal_nickname"] = True
        await _show_step(
            update, ui("ಪ್ರಾಣಿಗೆ ನೀವು ಇಟ್ಟ ಹೆಸರನ್ನು ಹೇಳಿ ಅಥವಾ ಬರೆಯಿರಿ.", "Say or type the name you use for the animal."), reply_markup=_cancel_setup_keyboard(),
        )


async def _handle_spoken_or_typed_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE, value: str, intent: str | None, *, voice: bool,
) -> bool:
    if intent is None:
        return False
    db.log_event(
        "voice_navigation_intent" if voice else "text_navigation_intent",
        actor="local_whisper" if voice else "caretaker",
        payload={"intent": intent},
    )
    if intent == "request_help":
        _clear_setup_state(context)
        source = "telegram_voice_help_request" if voice else "telegram_text_help_request"
        await _request_human_help(update, context, value, source)
    elif intent in {"confirm", "reject"}:
        await _handle_fact_confirmation(update, context, intent == "confirm")
    elif intent == "correct_report":
        await _start_report_correction(
            update, context, context.user_data.get("awaiting_fact_confirmation_case_id"),
            str(context.user_data.get("awaiting_fact_confirmation_revision", 1)),
        )
    else:
        await _navigate(intent, update, context)
    return True


async def _retry_with_choices(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, *, offer_human_help: bool = False,
) -> None:
    data = context.user_data
    if data.get("awaiting_fact_confirmation_case_id"):
        keyboard = _report_review_keyboard(data["awaiting_fact_confirmation_case_id"], data["awaiting_fact_confirmation_revision"])
    elif data.get("awaiting_report_animal"):
        keyboard = _report_animal_keyboard(data["report_flow_token"], db.list_animals(_farmer_household()))
    elif data.get("awaiting_reminder_animal"):
        keyboard = _reminder_animal_keyboard(db.list_animals(_farmer_household()))
    elif data.get("awaiting_herd_count") or data.get("awaiting_animal_nickname"):
        keyboard = _cancel_setup_keyboard()
    else:
        keyboard = _main_menu()
    if offer_human_help:
        keyboard = InlineKeyboardMarkup([*keyboard.inline_keyboard, [_human_help_button()]])
    await _show_step(update, text, reply_markup=keyboard)


@_with_chat_language
async def voice_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not await _require_demo_consent(update):
        return
    voice = update.message.voice
    if voice.file_size and voice.file_size > MAX_TELEGRAM_FILE_BYTES:
        await _reply_step(update.message, ui("ಆಡಿಯೋ 20 MB ಮಿತಿಗಿಂತ ದೊಡ್ಡದಾಗಿದೆ. ದಯವಿಟ್ಟು ಚಿಕ್ಕ ಧ್ವನಿ ಟಿಪ್ಪಣಿ ಕಳುಹಿಸಿ.", "This audio is over 20 MB. Please send a shorter voice note."))
        return
    # A new recording is an explicit retry of any previous low-confidence clip.
    context.user_data.pop("pending_uncertain_voice_transcript", None)
    context.user_data.pop("pending_uncertain_voice_token", None)
    context.user_data.pop("awaiting_uncertain_voice_correction", None)

    await _reply_step(update.message,
        ui("ನಿಮ್ಮ ಧ್ವನಿ ಸಂದೇಶ ಸಿಕ್ಕಿದೆ. ಅದನ್ನು ಬರಹಕ್ಕೆ ಬದಲಿಸುತ್ತಿದ್ದೇವೆ. ಮೊದಲ ಬಾರಿ ಸ್ವಲ್ಪ ಹೆಚ್ಚು ಸಮಯ ಬೇಕಾಗಬಹುದು.", "We received your voice note and are transcribing it. The first note can take longer.")
    )
    settings.uploads_path.mkdir(parents=True, exist_ok=True)
    audio_path = settings.uploads_path / f"voice-{uuid.uuid4().hex}.oga"
    try:
        try:
            telegram_file = await context.bot.get_file(voice.file_id)
            await telegram_file.download_to_drive(custom_path=audio_path)
        except (TelegramError, OSError) as exc:
            logger.warning("Voice download failed: %s", type(exc).__name__)
            await _retry_with_choices(
                update, context, ui("ನಿಮ್ಮ ಧ್ವನಿ ಸಂದೇಶವನ್ನು ಪಡೆಯಲಾಗಲಿಲ್ಲ. ಮತ್ತೆ ಕಳುಹಿಸಿ ಅಥವಾ ಬರಹದಲ್ಲಿ ಉತ್ತರಿಸಿ.", "We couldn't download your voice note. Send it again or type your reply."),
                offer_human_help=True,
            )
            return
        logger.info("Starting local Whisper transcription")
        transcribe = transcribe_english if current_language() == "en" else transcribe_kannada
        try:
            transcription = await asyncio.to_thread(
                transcribe, audio_path, allow_count=bool(context.user_data.get("awaiting_herd_count")),
            )
        except UnsupportedTranscriptionScriptError:
            db.log_event(
                "voice_transcription_rejected",
                actor="local_whisper",
                payload={"reason": "no_latin_letters" if current_language() == "en" else "no_kannada_letters"},
            )
            await _retry_with_choices(
                update, context, ui("ಕನ್ನಡದಲ್ಲಿ ನೀವು ಹೇಳಿದ್ದು ಸ್ಪಷ್ಟವಾಗಲಿಲ್ಲ. ಮತ್ತೆ ಹೇಳಿ, ಬರೆಯಿರಿ ಅಥವಾ ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ. ವರದಿ ಕಳುಹಿಸಿಲ್ಲ.", "We couldn't understand your English voice note. Try again, type, or tap an option. No report was sent."),
                offer_human_help=True,
            )
            return
        except Exception as exc:
            await asyncio.to_thread(
                transcription_failure,
                chat_id=update.effective_chat.id,
                animal_id=context.user_data.get("report_animal_id"),
                error=exc,
            )
            await _retry_with_choices(
                update, context, ui("ಧ್ವನಿ ಸಂದೇಶವನ್ನು ಓದಲು ಆಗಲಿಲ್ಲ. ಮತ್ತೆ ಹೇಳಿ ಅಥವಾ ಬರಹದಲ್ಲಿ ಉತ್ತರಿಸಿ. ವರದಿ ಕಳುಹಿಸಿಲ್ಲ.", "We couldn't transcribe the voice note. Try again or type your reply. No report was sent."),
                offer_human_help=True,
            )
            return

        transcript = transcription.text
        intent, unclear_navigation = classify_voice_query(transcript)
        if transcription.review_reasons:
            db.log_event(
                "voice_transcription_uncertain",
                actor="local_whisper",
                payload={"language": current_language(), "reasons": list(transcription.review_reasons)},
            )
            answering_a_step = any(context.user_data.get(key) for key in (
                "awaiting_report_animal", "awaiting_reminder_animal", "reminder_animal_id",
                "awaiting_herd_count", "awaiting_animal_nickname",
                "awaiting_fact_confirmation_case_id", "awaiting_transcript_correction_case_id",
            ))
            if intent or unclear_navigation or answering_a_step:
                await _retry_with_choices(
                    update, context, ui("ನೀವು ಹೇಳಿದ್ದು ಸ್ಪಷ್ಟವಾಗಲಿಲ್ಲ. ಮತ್ತೆ ಹೇಳಿ, ಬರೆಯಿರಿ ಅಥವಾ ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ.", "We couldn't tell what you said. Try again, type, or tap an option."),
                    offer_human_help=True,
                )
                return
            context.user_data["pending_uncertain_voice_transcript"] = transcript
            token = uuid.uuid4().hex[:10]
            context.user_data["pending_uncertain_voice_token"] = token
            before = ui(
                "ನಿಮ್ಮ ಮಾತುಗಳು ಸರಿಯಾಗಿ ಬರಹಕ್ಕೆ ಬಂದಿವೆಯೇ ಎಂದು ನೋಡಿ. ಇನ್ನೂ ವರದಿ ಕಳುಹಿಸಿಲ್ಲ, ಯಾರನ್ನೂ ಸಂಪರ್ಕಿಸಿಲ್ಲ.",
                "Check the words we heard. We haven't sent this report or contacted anyone.",
            )
            after = ui(
                "ಬರಹ ಸರಿಯಾಗಿದ್ದರೆ ಮುಂದುವರಿಸಿ. ನಂತರ ವರದಿಯ ಸಾರಾಂಶವನ್ನು ನೋಡಿ ದೃಢೀಕರಿಸಿ. "
                "ಬರಹ ತಪ್ಪಿದ್ದರೆ ತಿದ್ದಿ ಅಥವಾ ಮತ್ತೆ ಧ್ವನಿ ಸಂದೇಶ ಕಳುಹಿಸಿ.",
                "If the words are right, continue to review the report summary. Otherwise correct the words or record again.",
            )
            await _reply_step(update.message,
                f"{before}\n\n{transcript}\n\n{after}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(ui("ಈ ಮಾತುಗಳನ್ನು ಬಳಸಿ", "Use these words"), callback_data=f"voice-uncertain:{token}:use")],
                    [InlineKeyboardButton(ui("ಮಾತುಗಳನ್ನು ತಿದ್ದಿ", "Correct the words"), callback_data=f"voice-uncertain:{token}:correct")],
                    [InlineKeyboardButton(ui("ಮತ್ತೆ ಧ್ವನಿ ಕಳುಹಿಸಿ", "Record again"), callback_data=f"voice-uncertain:{token}:repeat")],
                    [_human_help_button()],
                    [_home_button()],
                ]),
            )
            return

        if await _handle_spoken_or_typed_choice(update, context, transcript, intent, voice=True):
            return
        field = _next_farmer_field(update.effective_chat.id)
        if field:
            await _show_farmer_profile_prompt(update, field)
            return
        if unclear_navigation:
            await _retry_with_choices(update, context, ui("ನಿಮಗೆ ಬೇಕಾದ ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ ಅಥವಾ ಅದರ ಹೆಸರನ್ನು ಮತ್ತೊಮ್ಮೆ ಹೇಳಿ.", "Tap the option you want or say its name again."))
            return

        correction_case_id = context.user_data.get("awaiting_transcript_correction_case_id")
        if correction_case_id:
            corrected = await asyncio.to_thread(
                revise_transcript,
                correction_case_id,
                transcript,
                chat_id=update.effective_chat.id,
            )
            context.user_data.pop("awaiting_transcript_correction_case_id", None)
            if corrected:
                await _send_result(update, context, corrected)
            else:
                await _reply_step(update.message, ui("ಈ ಪ್ರಕರಣ ತಿದ್ದುಪಡಿ ಕಾಯುತ್ತಿಲ್ಲ. /status ಬಳಸಿ ಸ್ಥಿತಿ ಪರಿಶೀಲಿಸಿ.", "This report isn't waiting for a correction. Check /status."))
            return

        if await _accept_report_animal_choice(update, context, transcript):
            return
        if await _accept_reminder_animal_choice(update, context, transcript):
            return
        if await _accept_herd_setup_reply(update, context, transcript, "caretaker_voice"):
            return
        if await _accept_reminder_spec(update, context, transcript):
            return

        context.user_data.pop("awaiting_report_animal", None)
        context.user_data.pop("report_flow_token", None)
        animal_id = context.user_data.pop("report_animal_id", None)
        result = await asyncio.to_thread(
            process_transcript,
            transcript,
            chat_id=update.effective_chat.id,
            animal_id=int(animal_id) if animal_id is not None else None,
            source="telegram_voice",
        )
        _attach_pending_photo(context, result["case_id"])
        db.log_event(
            "transcription_completed",
            case_id=result["case_id"],
            actor="local_whisper",
            payload={"language": current_language()},
        )
        await _send_result(update, context, result)
    finally:
        try:
            audio_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Transient voice cleanup failed: %s", type(exc).__name__)


_LOCATION_SHARE = ("ಈಗಿನ ಸ್ಥಳ ಹಂಚಿಕೊಳ್ಳಿ", "Share current location")
_LOCATION_TYPE = ("ಸ್ಥಳವನ್ನು ಬರೆಯಿರಿ", "Type a landmark")
_LOCATION_SKIP = ("ಸ್ಥಳವನ್ನು ಬಿಡಿ", "Skip location")


async def _offer_case_location(context: ContextTypes.DEFAULT_TYPE, chat_id: int, case_id: str) -> None:
    if not db.request_case_location(case_id, chat_id):
        return
    keyboard = ReplyKeyboardMarkup([
        [KeyboardButton(ui(*_LOCATION_SHARE), request_location=True)],
        [KeyboardButton(ui(*_LOCATION_TYPE)), KeyboardButton(ui(*_LOCATION_SKIP))],
    ], resize_keyboard=True, one_time_keyboard=True)
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=ui(
                "ಈ ವರದಿಗಾಗಿ ಸ್ಥಳ ಹಂಚಿಕೊಳ್ಳಬಹುದು. ಅದನ್ನು ವರದಿ ಸ್ವೀಕರಿಸಿದ ಪರಿಶೀಲಕರು ಮಾತ್ರ ನೋಡಬಹುದು.",
                "You can share your location for this report. Only the assigned reviewer can see it.",
            ),
            reply_markup=keyboard,
        )
    except TelegramError:
        logger.warning("Could not show the optional case location prompt")


async def _finish_case_location(update: Update, shared: bool) -> None:
    await update.message.reply_text(
        ui("ಸ್ಥಳ ಉಳಿಸಲಾಗಿದೆ.", "Location saved.") if shared else ui("ಸ್ಥಳವನ್ನು ಬಿಡಲಾಗಿದೆ.", "Location skipped."),
        reply_markup=ReplyKeyboardRemove(),
    )
    await _show_entry(update)


@_with_chat_language
async def location_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update) or not update.message or not update.message.location:
        return
    chat_id = update.effective_chat.id
    request = db.pending_case_location(chat_id)
    location = update.message.location
    if not request or location.live_period or not (-90 <= location.latitude <= 90 and -180 <= location.longitude <= 180):
        await update.message.reply_text(ui("ಸ್ಥಿರ ಸ್ಥಳದ ಆಯ್ಕೆಯನ್ನು ಬಳಸಿ.", "Use the report’s location button to share a single location."))
        return
    if db.update_case_location(request["case_id"], chat_id, "shared",
                               latitude=location.latitude, longitude=location.longitude):
        await _finish_case_location(update, shared=True)


@_with_chat_language
async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    value = update.message.text
    if _allowed(update):
        chat_id = update.effective_chat.id
        request = db.pending_case_location(chat_id)
        if request:
            case_id = request["case_id"]
            if value in _LOCATION_SKIP:
                if db.update_case_location(case_id, chat_id, "skipped"):
                    await _finish_case_location(update, shared=False)
                return
            if value in _LOCATION_TYPE:
                if db.update_case_location(case_id, chat_id, "manual"):
                    await update.message.reply_text(ui("ಊರು ಅಥವಾ ಹತ್ತಿರದ ಗುರುತನ್ನು ಬರೆಯಿರಿ.", "Type a village or nearby landmark."))
                return
            if (request["state"] == "manual" and classify_voice_query(value)[0] != "home"
                    and value.strip() and len(value.strip()) <= 160):
                if db.update_case_location(case_id, chat_id, "shared", landmark=value.strip()):
                    await _finish_case_location(update, shared=True)
                return
    pending = context.user_data.get("cash_fee_prompt")
    if pending and _is_escalation_actor(update):
        reply = update.message.reply_to_message
        if reply and reply.message_id == pending[0]:
            await _submit_cash_fee(update, pending[1], value.strip())
            return
    intent, unclear_navigation = classify_voice_query(value)
    if intent == "home":
        await start(update, context)
        return
    if intent == "language":
        await language_command(update, context)
        return
    if not await _require_demo_consent(update):
        return
    field = _next_farmer_field(update.effective_chat.id)
    if field and intent != "request_help":
        cleaned = " ".join(value.split())
        if field == "phone":
            cleaned = re.sub(r"[\s().-]", "", cleaned)
            if not re.fullmatch(r"\+?[0-9]{8,15}", cleaned):
                await _show_farmer_profile_prompt(update, field)
                return
        elif not cleaned or len(cleaned) > 80:
            await _show_farmer_profile_prompt(update, field)
            return
        db.set_farmer_profile_field(update.effective_chat.id, _farmer_household(), field, cleaned)
        await _show_entry(update)
        return
    if await _handle_spoken_or_typed_choice(update, context, value, intent, voice=False):
        return
    if unclear_navigation:
        await _retry_with_choices(update, context, ui("ನಿಮಗೆ ಬೇಕಾದ ಆಯ್ಕೆಯನ್ನು ಒತ್ತಿ ಅಥವಾ ಅದರ ಹೆಸರನ್ನು ಹೇಳಿ.", "Tap the option you want or say its name."))
        return
    if context.user_data.pop("awaiting_uncertain_voice_correction", False):
        transcript = update.message.text.strip()
        if not transcript or len(transcript) > 4000:
            await _reply_step(update.message, ui("ಸರಿಪಡಿಸಿದ ಮಾತುಗಳು ಖಾಲಿಯಾಗಿರಬಾರದು ಮತ್ತು 4000 ಅಕ್ಷರಗಳೊಳಗಿರಲಿ.", "Enter a correction of 1 to 4,000 characters."))
            context.user_data["awaiting_uncertain_voice_correction"] = True
            return
        context.user_data.pop("pending_uncertain_voice_transcript", None)
        context.user_data.pop("pending_uncertain_voice_token", None)
        db.log_event(
            "uncertain_voice_transcript_corrected_before_extraction",
            actor="caretaker",
            payload={"characters": len(transcript)},
        )
        result = await asyncio.to_thread(
            process_text,
            transcript,
            chat_id=update.effective_chat.id,
            animal_id=context.user_data.pop("report_animal_id", None),
        )
        _attach_pending_photo(context, result["case_id"])
        await _send_result(update, context, result)
        return
    correction_case_id = context.user_data.get("awaiting_transcript_correction_case_id")
    if correction_case_id:
        result = await asyncio.to_thread(
            revise_transcript,
            correction_case_id,
            update.message.text,
            chat_id=update.effective_chat.id,
        )
        context.user_data.pop("awaiting_transcript_correction_case_id", None)
        if result:
            await _send_result(update, context, result)
        else:
            await _reply_step(update.message, ui("ಈ ಪ್ರಕರಣ ತಿದ್ದುಪಡಿ ಕಾಯುತ್ತಿಲ್ಲ. /status ಬಳಸಿ ಸ್ಥಿತಿ ಪರಿಶೀಲಿಸಿ.", "This report isn't waiting for a correction. Check /status."))
        return
    if await _accept_report_animal_choice(update, context, update.message.text):
        return
    if await _accept_reminder_animal_choice(update, context, update.message.text):
        return
    if await _accept_herd_setup_reply(update, context, update.message.text, "caretaker"):
        return
    if await _accept_reminder_spec(update, context, update.message.text):
        return

    context.user_data.pop("awaiting_report_animal", None)
    context.user_data.pop("report_flow_token", None)
    animal_id = context.user_data.pop("report_animal_id", None)
    result = await asyncio.to_thread(
        process_text,
        update.message.text,
        chat_id=update.effective_chat.id,
        animal_id=int(animal_id) if animal_id is not None else None,
    )
    _attach_pending_photo(context, result["case_id"])
    await _send_result(update, context, result)


@_with_chat_language
async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not update.effective_chat:
        return
    data = query.data or ""
    if data.startswith("contact_fee:"):
        if not _is_escalation_actor(update):
            await query.answer("Reviewer access required.", show_alert=True)
            return
        case_id = data.split(":", 1)[1]
        case = db.get_case(case_id)
        if not case or case["status"] != "acknowledged" or case["acknowledged_by"] != f"simulated_team_member:{update.effective_chat.id}":
            await query.answer("Acknowledge the report first.", show_alert=True)
            return
        await query.answer()
        prompt = await query.message.reply_text(
            f"Reply with the cash fee for report {case_id} in whole rupees, for example 500.",
            reply_markup=ForceReply(input_field_placeholder="Amount in rupees"),
        )
        context.user_data["cash_fee_prompt"] = (prompt.message_id, case_id)
        return
    if data.startswith("contact_ack:"):
        if not _is_escalation_actor(update):
            await query.answer("ಹೊಂದಿಸಿದ ಪರೀಕ್ಷಾ ಸಂಪರ್ಕಕ್ಕೆ ಮಾತ್ರ ಸ್ವೀಕೃತಿ ಅನುಮತಿ ಇದೆ.", show_alert=True)
            return
        case_id = data.split(":", 1)[1].upper()
        if not await _record_contact_acknowledgement(context.application, case_id, update.effective_chat.id):
            await query.answer("ಪ್ರಕರಣ ಬಾಕಿಯಿಲ್ಲ ಅಥವಾ ಈಗಾಗಲೇ ಸ್ವೀಕರಿಸಲಾಗಿದೆ.", show_alert=True)
            return
        await query.answer("Receipt recorded.")
        try:
            await query.edit_message_reply_markup(reply_markup=_review_fee_keyboard(case_id))
        except TelegramError:
            await _reply_step(query.message, f"{case_id}: Receipt recorded.",
                              reply_markup=_review_fee_keyboard(case_id))
        return
    if data.startswith(("contact_review:", "contact_outcome:")):
        await query.answer("Record case outcomes on the reviewer dashboard.", show_alert=True)
        return
    if not _allowed(update):
        await query.answer(
            "ಈ ಡೆಮೋ ಒಂದೇ allowlisted private caretaker ಚಾಟ್‌ಗೆ ಮಾತ್ರ. ನಿರ್ವಾಹಕರನ್ನು ಸಂಪರ್ಕಿಸಿ.",
            show_alert=True,
        )
        return
    if data == "language:open":
        await query.answer()
        await _show_language_menu(update)
        return
    if data.startswith("language:"):
        language = data.split(":", 1)[1]
        if language not in SUPPORTED_LANGUAGES:
            await query.answer("Choose Kannada or English.", show_alert=True)
            return
        db.set_chat_language(update.effective_chat.id, language)
        _clear_setup_state(context)
        await query.answer()
        with use_language(language):
            await _show_entry(update)
        return
    if data in {"privacy:accept", "privacy:decline"}:
        accepted = data == "privacy:accept"
        db.set_data_processing_consent(_farmer_household(), accepted, DATA_CONSENT_VERSION)
        await query.answer()
        if accepted:
            await _show_entry(update)
        else:
            await _edit_step(query,
                ui("ಒಪ್ಪಿಗೆ ನೀಡಿಲ್ಲ. ವರದಿ, ಧ್ವನಿ ಅಥವಾ ಫೋಟೋ ಸಂಸ್ಕರಣೆ ನಡೆಯುವುದಿಲ್ಲ. ವಿವರಗಳಿಗೆ /privacy ಬಳಸಿ.", "You declined consent. The bot won't process reports, voice notes, or photos. See /privacy for details.")
            )
        return
    if data == "help:request":
        await query.answer()
        _clear_setup_state(context)
        await _request_human_help(update, context, ui(HUMAN_HELP_LABEL, "Get human help now"), "telegram_button_help_request")
        return
    if not _has_demo_data_consent():
        await query.answer(ui("ಮೊದಲು /start ನಲ್ಲಿ ಡೇಟಾ-ಬಳಕೆಯ ಒಪ್ಪಿಗೆ ನೀಡಿ.", "Use /start to review and accept the demo data notice."), show_alert=True)
        return
    await query.answer()
    if data == "vax:history":
        lines = []
        for animal in db.list_animals(_farmer_household()):
            rows = vaccination.animal_history(update.effective_chat.id, animal["id"])
            lines.extend(f"{animal['nickname']} · {row['vaccine']} · {datetime.fromisoformat(row['starts_at']):%d %b %Y} · "
                         + {"scheduled": ui("ನಿಗದಿಯಾಗಿದೆ", "Scheduled"), "completed": ui("ರೈತ ದೃಢಪಡಿಸಿದ್ದಾರೆ", "Farmer confirmed"),
                            "missed": ui("ತಪ್ಪಿದೆ", "Missed"), "unconfirmed": ui("ದೃಢವಾಗಿಲ್ಲ", "Unconfirmed")}[row["status"]]
                         for row in rows)
        await _show_step(update, "\n".join(lines[:15]) or ui("ಲಸಿಕೆ ದಾಖಲೆಗಳಿಲ್ಲ.", "No vaccination records yet."),
                         reply_markup=_home_keyboard())
        return
    if data.startswith("vax:"):
        parts = data.split(":")
        changed = len(parts) == 3 and parts[1].isdigit() and len(parts[1]) <= 18 and parts[2] in {"yes", "no"}
        if changed:
            changed = vaccination.confirm(int(parts[1]), update.effective_chat.id, parts[2] == "yes")
        await _show_step(update, ui("ಉತ್ತರ ಉಳಿಸಲಾಗಿದೆ.", "Response recorded.") if changed else
                         ui("ಈ ಆಯ್ಕೆ ಈಗ ಲಭ್ಯವಿಲ್ಲ.", "This confirmation is no longer available."),
                         reply_markup=_home_keyboard())
        return
    if data == "profile:skip-locality":
        if _next_farmer_field(update.effective_chat.id) == "locality":
            db.set_farmer_profile_field(update.effective_chat.id, _farmer_household(), "locality", "")
        await _show_entry(update)
        return
    if data == "cooperative:settings":
        await _show_step(update, ui(
            "ಸಹಕಾರ ಸಂಘವು ಪೂರ್ಣಗೊಂಡ ಸಮಾಲೋಚನೆಗಳ ಒಟ್ಟು ಸಂಖ್ಯೆಯನ್ನು ಮಾತ್ರ ನೋಡಬಹುದು.",
            "Allow the cooperative to count completed consultations in its totals? Report and contact details stay private.",
        ), reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(ui("ಅನುಮತಿಸಿ", "Allow"), callback_data="cooperative:on"),
             InlineKeyboardButton(ui("ಹಂಚಬೇಡಿ", "Do not share"), callback_data="cooperative:off")],
            [_home_button()],
        ]))
        return
    if data in {"cooperative:on", "cooperative:off"}:
        db.set_cooperative_sharing(_farmer_household(), data == "cooperative:on")
        await _show_step(update, ui("ಹಂಚಿಕೆ ಆಯ್ಕೆ ಉಳಿಸಲಾಗಿದೆ.", "Cooperative sharing preference saved."),
                         reply_markup=_herd_actions())
        return
    if data in MENU_CALLBACKS:
        await _navigate(MENU_CALLBACKS[data], update, context)
        return
    if data.startswith("voice-uncertain:"):
        parts = data.split(":")
        transcript = context.user_data.get("pending_uncertain_voice_transcript")
        if len(parts) != 3 or parts[1] != context.user_data.get("pending_uncertain_voice_token") or not transcript:
            await _show_step(update, ui("ಈ ಆಯ್ಕೆ ಹಳೆಯದು. ಇತ್ತೀಚಿನ ಧ್ವನಿ ಸಂದೇಶದ ಆಯ್ಕೆಗಳನ್ನು ಬಳಸಿ.", "This option is out of date. Use the options for the latest voice note."), reply_markup=_home_keyboard())
            return
        action = parts[2]
        if action == "repeat":
            context.user_data.pop("pending_uncertain_voice_transcript", None)
            context.user_data.pop("pending_uncertain_voice_token", None)
            await _show_step(update, ui("ಮತ್ತೆ ಧ್ವನಿ ಸಂದೇಶ ಕಳುಹಿಸಿ ಅಥವಾ ವರದಿಯನ್ನು ಬರೆಯಿರಿ.", "Send a new voice note or type the report."), reply_markup=_home_keyboard())
            return
        if action == "correct":
            context.user_data.pop("pending_uncertain_voice_transcript", None)
            context.user_data.pop("pending_uncertain_voice_token", None)
            context.user_data["awaiting_uncertain_voice_correction"] = True
            await _show_step(update, ui("ಸರಿಯಾದ ಮಾತುಗಳನ್ನು ಬರೆಯಿರಿ. ನಂತರ ವರದಿಯನ್ನು ಪರಿಶೀಲಿಸಿ.", "Type the corrected words, then review the report."), reply_markup=_home_keyboard())
            return
        if action == "use":
            context.user_data.pop("pending_uncertain_voice_transcript", None)
            context.user_data.pop("pending_uncertain_voice_token", None)
            animal_id = context.user_data.pop("report_animal_id", None)
            result = await asyncio.to_thread(
                process_transcript,
                transcript,
                chat_id=update.effective_chat.id,
                animal_id=int(animal_id) if animal_id is not None else None,
                source="telegram_voice",
            )
            _attach_pending_photo(context, result["case_id"])
            db.log_event(
                "transcription_completed_after_caretaker_confirmation",
                case_id=result["case_id"],
                actor="local_whisper",
                payload={"reviewed_by_caretaker": True},
            )
            await _show_step(update, ui("ನೀವು ಒಪ್ಪಿದ ಮಾತುಗಳಿಂದ ವರದಿ ಸಿದ್ಧವಾಗಿದೆ. ಕೆಳಗೆ ಅದನ್ನು ಪರಿಶೀಲಿಸಿ.", "Review the report below using the words you approved."))
            await _send_result(update, context, result)
            return
        await _edit_step(query, ui("ಈ ಆಯ್ಕೆ ಗುರುತಿಸಲಿಲ್ಲ. ಧ್ವನಿಯನ್ನು ಮತ್ತೆ ಕಳುಹಿಸಿ.", "We didn't recognize this option. Please record again."))
        return

    if data == "history-all":
        await _show_step(update, _history_text(update.effective_chat.id), reply_markup=_home_keyboard())
        return
    if data.startswith("history-animal:"):
        try:
            animal_id = int(data.split(":", 1)[1])
        except ValueError:
            await _edit_step(query, ui("ಪ್ರಾಣಿ ಆಯ್ಕೆ ಮಾನ್ಯವಲ್ಲ.", "This animal choice is invalid."))
            return
        animal = db.get_animal(animal_id)
        if not animal or animal["household_id"] != _farmer_household():
            await _edit_step(query, ui("ಪ್ರಾಣಿ ದಾಖಲೆ ಕಂಡುಬಂದಿಲ್ಲ.", "We couldn't find the animal."))
            return
        await _show_step(update, _history_text(update.effective_chat.id, animal_id), reply_markup=_home_keyboard())
        return
    if data.startswith(("case-status:", "fee-status:", "fee-home:")):
        case_id = data.split(":", 1)[1]
        case = db.get_case_for_chat(case_id, update.effective_chat.id)
        if not case:
            await _show_step(update, ui("ಈ ಖಾಸಗಿ ಚಾಟ್‌ಗೆ ಸೇರಿದ ಪ್ರಕರಣ ಕಂಡುಬಂದಿಲ್ಲ.", "No report with that ID belongs to this chat."), reply_markup=_home_keyboard())
            return
        if data.startswith("fee-home:"):
            await _navigate("home", update, context)
            return
        acknowledgement = ui("ದಾಖಲಾಗಿದೆ", "Recorded") if case.get("acknowledged_by") else ui("ಇನ್ನೂ ದಾಖಲಾಗಿಲ್ಲ", "Not yet recorded")
        outcome_text = ui("\nಮಾನವ ಫಲಿತಾಂಶ: ", "\nHuman outcome: ") + case["outcome"] if case.get("outcome") else ""
        await _show_step(
            update, render("case_status", case_id=case_id, status=_status_label(case["status"]), acknowledgement=acknowledgement) + outcome_text,
            reply_markup=_main_menu(),
        )
        return

    if data.startswith("correct:"):
        case_id, _, revision = data.split(":", 1)[1].partition(":")
        await _start_report_correction(update, context, case_id, revision or "1")
        return

    if data.startswith("report-animal:"):
        parts = data.split(":")
        if len(parts) != 3 or not context.user_data.get("awaiting_report_animal") or parts[1] != context.user_data.get("report_flow_token"):
            await _show_step(update, ui("ಈ ಆಯ್ಕೆ ಹಳೆಯದು. ಹೊಸ ವರದಿ ಆರಂಭಿಸಿ.", "This option is out of date. Start a new report."), reply_markup=_main_menu())
            return
        choice = parts[2]
        if choice == "add":
            context.user_data.pop("awaiting_report_animal", None)
            context.user_data["awaiting_animal_nickname"] = True
            context.user_data["registering_report_animal"] = True
            await _show_step(update, ui("ಪ್ರಾಣಿಯ ಹೆಸರನ್ನು ಹೇಳಿ ಅಥವಾ ಬರೆಯಿರಿ.", "Say or type the animal’s name."),
                             reply_markup=InlineKeyboardMarkup([[_human_help_button()], [_home_button()]])),
            return
        if choice == "none":
            await _start_report_flow(update, context)
            return
        try:
            animal_id = int(choice)
        except ValueError:
            await _edit_step(query, ui("ಆಯ್ಕೆ ಮಾನ್ಯವಲ್ಲ. ಮತ್ತೆ /report ಬಳಸಿ.", "This option is invalid. Use /report to start again."))
            return
        animal = db.get_animal(animal_id)
        if not animal or animal["household_id"] != _farmer_household():
            await _retry_with_choices(update, context, ui("ಈ ಪ್ರಾಣಿಯ ದಾಖಲೆ ಸಿಗಲಿಲ್ಲ. ಪಟ್ಟಿಯಲ್ಲಿ ಮತ್ತೊಂದು ಆಯ್ಕೆ ಮಾಡಿ.", "We couldn't find this animal. Choose another option below."))
            return
        await _select_report_animal(update, context, animal, "button")
        return


    if data.startswith("reminder-animal:"):
        if not context.user_data.get("awaiting_reminder_animal"):
            await _show_step(update, ui("ಈ ಆಯ್ಕೆ ಹಳೆಯದು. ಹೊಸ ನೆನಪುಗಾರಿಕೆ ಆರಂಭಿಸಿ.", "This option is out of date. Start a new reminder."), reply_markup=_main_menu())
            return
        try:
            animal_id = int(data.split(":", 1)[1])
        except ValueError:
            await _edit_step(query, ui("ಪ್ರಾಣಿ ಆಯ್ಕೆ ಮಾನ್ಯವಲ್ಲ.", "This animal choice is invalid."))
            return
        animal = db.get_animal(animal_id)
        if not animal or animal["household_id"] != _farmer_household():
            await _edit_step(query, ui("ಪ್ರಾಣಿ ದಾಖಲೆ ಕಂಡುಬಂದಿಲ್ಲ.", "We couldn't find the animal."))
            return
        await _select_reminder_animal(update, context, animal, "button")
        return

    if data.startswith(("confirm:", "reject:")):
        accepted = data.startswith("confirm:")
        case_id, _, revision = data.split(":", 1)[1].partition(":")
        await _handle_fact_confirmation(update, context, accepted, case_id, revision or "1")


@_with_chat_language
async def acknowledge(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_escalation_actor(update) or not update.message or not context.args:
        if update.message:
            await _reply_step(update.message, "ಹೊಂದಿಸಿದ ಪರೀಕ್ಷಾ ಮಾನವ ಸಂಪರ್ಕಕ್ಕೆ ಮಾತ್ರ /ack ಅನುಮತಿ ಇದೆ.")
        return
    case_id = context.args[0].upper()
    if not await _record_contact_acknowledgement(context.application, case_id, update.effective_chat.id):
        await _reply_step(update.message, "ಪ್ರಕರಣ ಬಾಕಿಯಿಲ್ಲ ಅಥವಾ ಈಗಾಗಲೇ ಸ್ವೀಕರಿಸಲಾಗಿದೆ.")
        return
    await _reply_step(update.message, f"{case_id}: Receipt recorded.",
                      reply_markup=_review_fee_keyboard(case_id))


async def outcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _is_escalation_actor(update) and update.message:
        await _reply_step(
            update.message,
            "Record case outcomes on the reviewer dashboard.",
            reply_markup=InlineKeyboardMarkup([[_reviewer_dashboard_button()]]),
        )


async def cash_fee(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_escalation_actor(update) or not update.message:
        return
    if len(context.args) != 2:
        await update.message.reply_text("Tap Send cash fee on the report, then reply with just the amount.")
        return
    case_id, amount = context.args
    await _submit_cash_fee(update, case_id, amount)


async def _submit_cash_fee(update: Update, case_id: str, amount: str) -> None:
    if not amount.isascii() or not amount.isdigit() or len(amount) > 7 or not 1 <= int(amount) <= 1000000:
        await update.message.reply_text("Reply to the fee prompt with a whole-rupee amount from 1 to 1000000.")
        return
    actor = f"simulated_team_member:{update.effective_chat.id}"
    if db.quote_cash_fee(case_id.upper(), actor, int(amount)):
        await update.message.reply_text("Demo cash fee queued for the farmer.")
    else:
        await update.message.reply_text("Acknowledge your assigned report first. Each report can have one fee.")


@_with_chat_language
async def add_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not await _require_demo_consent(update):
        return
    if not context.args:
        await _navigate("reminder", update, context)
        return
    if len(context.args) != 3:
        await _reply_step(update.message, ui("ಬಳಕೆ: /reminder ANIMAL_ID YYYY-MM-DD vaccination ಅಥವಾ breeding", "Use /reminder ANIMAL_ID YYYY-MM-DD vaccination or breeding."))
        return
    try:
        animal_id = int(context.args[0])
        due_date = datetime.strptime(context.args[1], "%Y-%m-%d").date()
        kind = context.args[2].lower()
        animal = db.get_animal(animal_id)
        if kind not in {"vaccination", "breeding"} or not animal or animal["household_id"] != _farmer_household():
            raise ValueError
        local_due = datetime.combine(due_date, time(hour=9), tzinfo=ZoneInfo("Asia/Kolkata"))
        due_at = local_due.astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        await _reply_step(update.message, ui("ಸರಿಯಾದ ಪ್ರಾಣಿ ID, ದಿನಾಂಕ ಮತ್ತು vaccination/breeding ಬಳಸಿ.", "Use a valid animal ID, date, and vaccination or breeding type."))
        return
    reminder_id = db.add_reminder(animal_id, update.effective_chat.id, kind, due_at)
    await _reply_step(update.message, ui(f"ನೆನಪುಗಾರಿಕೆ {reminder_id} ದಾಖಲಿಸಲಾಗಿದೆ.", f"Saved reminder #{reminder_id}."))


@_with_chat_language
async def complete_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not await _require_demo_consent(update) or len(context.args) != 1:
        if update.message:
            await _reply_step(update.message, ui("ಬಳಕೆ: /complete REMINDER_ID", "Use /complete REMINDER_ID."))
        return
    try:
        reminder_id = int(context.args[0])
    except ValueError:
        await _reply_step(update.message, ui("ನೆನಪುಗಾರಿಕೆ ID ಸಂಖ್ಯೆಯಾಗಿರಬೇಕು.", "The reminder ID must be a number."))
        return
    actor = f"caretaker:{update.effective_chat.id}"
    if db.mark_reminder_completed(reminder_id, actor, update.effective_chat.id):
        await _reply_step(update.message, ui("ನೆನಪುಗಾರಿಕೆ ಪೂರ್ಣಗೊಂಡಿದೆ ಎಂದು ದಾಖಲಿಸಲಾಗಿದೆ.", "The reminder was marked complete."))
    else:
        await _reply_step(update.message, ui("ಕಳುಹಿಸಿದ ನೆನಪುಗಾರಿಕೆ ಕಂಡುಬಂದಿಲ್ಲ ಅಥವಾ ಇದು ನಿಮ್ಮ ಖಾತೆಯದಲ್ಲ.", "No sent reminder with that ID belongs to this chat."))


async def _reply_after_update_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Error strings and request URLs may contain credentials or caretaker data.
    logger.error("Telegram update failed: %s", type(context.error).__name__)
    if not isinstance(update, Update) or not _allowed(update) or not update.effective_message:
        return
    token = _prompt_state.set(context.chat_data)
    try:
        with use_language(db.chat_language(update.effective_chat.id)):
            await _reply_step(update.effective_message,
                ui(
                    "ಈ ಕ್ರಿಯೆಯನ್ನು ಪೂರ್ಣಗೊಳಿಸುವಾಗ ತೊಂದರೆಯಾಯಿತು. ವರದಿ ಕಳುಹಿಸಿದ್ದರೆ /status ಮೂಲಕ ಸ್ಥಿತಿ ನೋಡಿ. "
                    "ಮುಖ್ಯ ಮೆನುಗೆ ಮರಳಬಹುದು.",
                    "We couldn't complete that action. If you sent a report, check /status or return to the main menu.",
                ),
                reply_markup=_home_keyboard(),
            )
    except Exception as exc:
        logger.warning("Could not send Telegram error reply: %s", type(exc).__name__)
    finally:
        _prompt_state.reset(token)


def build_application() -> Application:
    if not settings.telegram_token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN in the bot service environment before starting.")
    db.init_db()
    db.ensure_demo_household()
    cleanup_transient_audio_files()
    async def post_init(app: Application) -> None:
        app.bot_data["scheduler"] = start_scheduler(app)

    async def post_shutdown(app: Application) -> None:
        scheduler = app.bot_data.get("scheduler")
        if scheduler:
            scheduler.shutdown(wait=False)

    application = (
        Application.builder()
        .token(settings.telegram_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.add_handler(CommandHandler("start", _manage_prompts(start)))
    application.add_handler(CommandHandler("menu", _manage_prompts(start)))
    application.add_handler(CommandHandler("language", _manage_prompts(language_command)))
    application.add_handler(CommandHandler("help", _manage_prompts(help_command)))
    application.add_handler(CommandHandler("status", _manage_prompts(case_status)))
    application.add_handler(CommandHandler("privacy", _manage_prompts(privacy_command)))
    application.add_handler(CommandHandler("deleteprofile", _manage_prompts(delete_farmer_profile_command)))
    application.add_handler(CommandHandler("locality", _manage_prompts(locality_command)))
    application.add_handler(CommandHandler("consent", _manage_prompts(consent_command)))
    application.add_handler(CommandHandler("deletecase", _manage_prompts(delete_case_content_command)))
    application.add_handler(CommandHandler("deletephotos", _manage_prompts(delete_reference_photos_command)))
    application.add_handler(CommandHandler("animals", _manage_prompts(animals)))
    application.add_handler(CommandHandler("herd", _manage_prompts(animals)))
    application.add_handler(CommandHandler("addanimal", _manage_prompts(add_animal)))
    application.add_handler(CommandHandler("registerherd", _manage_prompts(register_herd)))
    application.add_handler(CommandHandler("report", _manage_prompts(report_command)))
    application.add_handler(CommandHandler("ack", _manage_prompts(acknowledge)))
    application.add_handler(CommandHandler("fee", cash_fee))
    application.add_handler(CommandHandler("outcome", _manage_prompts(outcome)))
    application.add_handler(CommandHandler("reminder", _manage_prompts(add_reminder)))
    application.add_handler(CommandHandler("complete", _manage_prompts(complete_reminder)))
    application.add_handler(CallbackQueryHandler(_manage_prompts(callback)))
    application.add_handler(MessageHandler(filters.VOICE, _manage_prompts(voice_message)))
    application.add_handler(MessageHandler(filters.PHOTO, _manage_prompts(photo_message)))
    application.add_handler(MessageHandler(filters.LOCATION & ~filters.UpdateType.EDITED_MESSAGE, _manage_prompts(location_message)))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _manage_prompts(text_message)))
    application.add_error_handler(_reply_after_update_error)
    return application


def main() -> None:
    if not settings.telegram_token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN in the bot service environment before running.")
    app = build_application()
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
