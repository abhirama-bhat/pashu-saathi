from __future__ import annotations

import unicodedata


# Small, deterministic navigation vocabulary. Keep this independent of any LLM.
_INTENTS: dict[str, tuple[str, ...]] = {
    "language": (
        "ಭಾಷೆ", "ಭಾಷೆ ಬದಲಿಸಿ", "ಕನ್ನಡ", "ಕನ್ನಡ english", "ಕನ್ನಡ ಇಂಗ್ಲಿಷ್",
        "language", "change language", "kannada english", "english",
    ),
    "home": (
        "ಮುಖ್ಯ ಮೆನು",
        "ಮೆನು",
        "ಮೆನು ತೋರಿಸು",
        "ನಮಸ್ಕಾರ",
        "menu",
        "main menu",
        "hi",
        "hello",
    ),
    "request_help": (
        "ತುರ್ತು ಸಹಾಯ", "ತುರ್ತು ಸಂಪರ್ಕ", "emergency contact",
        "ಈಗ ಸಹಾಯ ಬೇಕು",
        "ತಕ್ಷಣ ಸಹಾಯ ಬೇಕು",
        "ನನಗೆ ಈಗ ಸಹಾಯ ಬೇಕು",
        "ನನಗೆ ಈಗ ಮಾನವ ಸಹಾಯ ಬೇಕು",
        "ನನಗೆ ಮಾನವ ಸಹಾಯ ಬೇಕು",
        "ಈಗ ಮಾನವ ಸಹಾಯ ಬೇಕು",
        "ಈಗ ಸಹಾಯ ಮಾಡಿ",
        "ಮಾನವನ ಜೊತೆ ಮಾತನಾಡಬೇಕು",
        "send this to a human now",
        "need help now",
        "emergency help",
        "human help now",
        "get human help now",
        "talk to a human",
        "speak to a person",
        "connect me to a human",
    ),
    "herd_count": (
        "ಹಿಂಡಿನ ಅಂದಾಜು ದಾಖಲಿಸಿ",
        "ಹಿಂಡಿನ ಎಣಿಕೆ ದಾಖಲಿಸಿ",
        "ಹಿಂಡಿನ ಸಂಖ್ಯೆ ದಾಖಲಿಸಿ",
        "record herd count",
        "set herd count",
        "herd count",
    ),
    "add_animal": (
        "ಒಂದು ಪ್ರಾಣಿ ಸೇರಿಸಿ",
        "ಹೊಸ ಪ್ರಾಣಿ ಸೇರಿಸಿ",
        "ಪ್ರಾಣಿ ಸೇರಿಸಿ",
        "ಪ್ರಾಣಿಯನ್ನು ಸೇರಿಸು",
        "ಪ್ರಾಣಿಯನ್ನು ನೋಂದಾಯಿಸಿ",
        "ಪ್ರಾಣಿ ನೋಂದಣಿ",
        "ಹಸು ನೋಂದಣಿ",
        "ಹಸು ಸೇರಿಸಿ",
        "add an animal",
        "add animal",
        "register an animal",
        "register a cow",
    ),
    "confirm": (
        "ದೃಢೀಕರಿಸಿ",
        "ಹೌದು",
        "ಸರಿಯಾಗಿದೆ",
        "ಹೌದು ದೃಢೀಕರಿಸಿ",
        "ಹೌದು ಕಳುಹಿಸಿ",
        "ಹೌದು ಕಳಿಸಿ",
        "ದೃಢೀಕರಿಸಿ ಮತ್ತು ಮಾನವ ವಿಮರ್ಶೆಗೆ ಕಳುಹಿಸಿ",
        "ಈ ವರದಿಯನ್ನು ಮಾನವ ವಿಮರ್ಶೆಗೆ ಕಳುಹಿಸಿ",
        "confirm",
        "yes",
        "correct",
    ),
    "correct_report": (
        "ಮಾತುಗಳನ್ನು ತಿದ್ದುಪಡಿ ಮಾಡಿ",
        "ತಿದ್ದುಪಡಿ ಮಾಡಿ",
        "ವರದಿ ತಿದ್ದಿ",
        "edit report",
        "correct the report",
    ),
    "reject": (
        "ದೃಢೀಕರಿಸಬೇಡಿ",
        "ತಪ್ಪಾಗಿದೆ",
        "ತಪ್ಪಾಗಿದೆ ಕಳುಹಿಸಬೇಡಿ",
        "ಕಳುಹಿಸಬೇಡಿ",
        "ಬೇಡ",
        "ಇಲ್ಲ",
        "reject",
        "don't send",
        "do not send",
        "no",
        "wrong",
    ),
    "report": (
        "ಪ್ರಾಣಿ ವರದಿ ಕಳುಹಿಸಿ",
        "ವರದಿ ಕಳುಹಿಸಿ",
        "ವರದಿ ಕಳಿಸಿ",
        "ವರದಿ ಕಳುಹಿಸು",
        "ಪ್ರಾಣಿ ವರದಿ",
        "ಲಕ್ಷಣ ವರದಿ",
        "ಪ್ರಾಣಿ ಆರೋಗ್ಯ ವರದಿ",
        "ಸಮಸ್ಯೆ ವರದಿ",
        "ವರದಿ",
        "send report", "send request", "ವಿನಂತಿ ಕಳುಹಿಸಿ",
        "send a report",
        "report an animal",
        "report animal symptoms",
        "report",
        "report a problem",
    ),
    "herd": (
        "ನನ್ನ ಹಿಂಡು",
        "ನನ್ನ ಹಿಂಡನ್ನು ತೋರಿಸಿ",
        "ಹಸುಗಳ ಪಟ್ಟಿ",
        "ಪ್ರಾಣಿಗಳ ಪಟ್ಟಿ",
        "ಪ್ರಾಣಿಗಳನ್ನು ತೋರಿಸು",
        "ನನ್ನ ಪ್ರಾಣಿಗಳ ಪಟ್ಟಿ",
        "ನನ್ನ ಹಸುಗಳ ಪಟ್ಟಿ",
        "herd book", "ಹಿಂಡು ಪುಸ್ತಕ",
        "my herd",
        "show animals",
        "animals",
    ),
    "reminders": (
        "ನೆನಪುಗಾರಿಕೆ",
        "ನೆನಪುಗಳು",
        "ಜ್ಞಾಪನೆ",
        "reminder",
        "reminders",
    ),
    "reminder": (
        "ಹೊಸ ನೆನಪುಗಾರಿಕೆ",
        "ನೆನಪುಗಾರಿಕೆ ಸೇರಿಸಿ",
        "ನೆನಪಿಸು",
        "ನೆನಪುಗಾರಿಕೆ ಬೇಕು",
        "ಜ್ಞಾಪನೆ ಬೇಕು",
        "ನನಗೆ ನೆನಪಿಸು",
        "set reminder",
        "new reminder",
        "reminder please",
        "vaccination reminder",
    ),
    "reminder_lookup": (
        "ನನ್ನ ನೆನಪುಗಾರಿಕೆಗಳು",
        "ನೆನಪುಗಾರಿಕೆಗಳನ್ನು ತೋರಿಸು",
        "ನನ್ನ ನೆನಪುಗಾರಿಕೆ ತೋರಿಸು",
        "ನನ್ನ ನೆನಪುಗಾರಿಕೆಗಳನ್ನು ತೋರಿಸು",
        "ನೆನಪುಗಾರಿಕೆ ನೋಡಿ",
        "ನನ್ನ ಜ್ಞಾಪನೆಗಳನ್ನು ತೋರಿಸು",
        "show my reminders",
        "my reminders",
        "list reminders",
        "reminder status",
    ),
    "history": (
        "ಪ್ರಾಣಿ ಇತಿಹಾಸ",
        "ಪ್ರಾಣಿಯ ಇತಿಹಾಸ",
        "ಹಿಂದಿನ ವರದಿಗಳು",
        "ಪ್ರಾಣಿ ವರದಿ ಇತಿಹಾಸ",
        "ಪ್ರಾಣಿಯ ವರದಿ ಇತಿಹಾಸ",
        "ನನ್ನ ಪ್ರಾಣಿಗಳ ಇತಿಹಾಸ",
        "ಪ್ರಕರಣ ಇತಿಹಾಸ",
        "animal history",
        "case history",
        "show history",
        "report history",
    ),
    "case_status": (
        "ಸ್ಥಿತಿ",
        "ವರದಿಯ ಸ್ಥಿತಿ",
        "ವರದಿ ಸ್ಥಿತಿ",
        "ಪ್ರಕರಣ ಸ್ಥಿತಿ",
        "ನನ್ನ ಪ್ರಕರಣದ ಸ್ಥಿತಿ",
        "ಪ್ರಕರಣದ ಸ್ಥಿತಿ ತೋರಿಸು",
        "case status",
        "report status",
        "check case status",
        "track request",
    ),
    "help": (
        "ಸಹಾಯ",
        "ಸಹಾಯ ಬೇಕು",
        "ಏನು ಮಾಡಬಹುದು",
        "ಸಹಾಯ ಮಾಡಿ",
        "help menu",
        "help",
    ),
}

_NAVIGATION_CUES = (
    "ತೆರೆ", "ತೋರಿಸು", "ಹೋಗು", "ಹೇಗೆ", "ಎಲ್ಲಿ", "ಯಾವುದು", "ಏನು", "ಯಾವಾಗ",
    "ತೆರೆಯಿರಿ", "ತೋರಿಸಿ", "ತೆರೆಯುವುದು", "ಬಳಸುವುದು", "ನೋಂದಾಯಿಸುವುದು", "ಮಾಡುವುದು", "ಬೇಕೆ", "ಹೌದಾ",
    "open", "show", "menu", "feature", "how", "where", "what", "which", "can you",
)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text.casefold())
    words = "".join(" " if unicodedata.category(char).startswith("P") else char for char in text)
    return " ".join(words.split())


_EXACT_INTENTS = {_normalize(phrase): intent for intent, phrases in _INTENTS.items() for phrase in phrases}


def classify_voice_query(text: str) -> tuple[str | None, bool]:
    """Return (fixed_intent, looks_like_unclear_navigation).

    Explicit feature questions stay out of report intake. An unclassified
    statement may be a caretaker report; it still requires confirmation before
    any contact attempt.
    """
    has_question_mark = "?" in text or "？" in text
    normalized = _normalize(text)
    if not normalized:
        return None, True

    intent = _EXACT_INTENTS.get(normalized)
    if has_question_mark and intent in {"request_help", "confirm", "reject"}:
        return None, True
    if intent:
        return intent, False

    padded = f" {normalized} "
    return None, has_question_mark or any(f" {cue} " in padded for cue in _NAVIGATION_CUES)
