from __future__ import annotations

import json

from app.config import settings
from app.language import current_language, ui


def _message_templates() -> dict[str, str]:
    config = json.loads(settings.templates_path.read_text(encoding="utf-8"))
    key = "english_templates" if current_language() == "en" else "templates"
    return config.get(key, {})


def render(name: str, **values: str) -> str:
    try:
        template = _message_templates().get(name)
        if template:
            return template.format(**values)
    except (OSError, json.JSONDecodeError, KeyError, ValueError):
        pass
    return ui("ಈ ಸಂದೇಶ ಈಗ ಲಭ್ಯವಿಲ್ಲ. ಮತ್ತೆ ಪ್ರಯತ್ನಿಸಿ.", "This message is unavailable. Please try again.")


def has_template(name: str) -> bool:
    try:
        return isinstance(_message_templates().get(name), str)
    except (OSError, json.JSONDecodeError):
        return False
