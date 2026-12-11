from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator


DEFAULT_LANGUAGE = "kn"
SUPPORTED_LANGUAGES = ("kn", "en")
_language = ContextVar("caretaker_language", default=DEFAULT_LANGUAGE)


def current_language() -> str:
    return _language.get()


@contextmanager
def use_language(language: str) -> Iterator[None]:
    token = _language.set(language)
    try:
        yield
    finally:
        _language.reset(token)


def ui(kannada: str, english: str) -> str:
    return english if current_language() == "en" else kannada
