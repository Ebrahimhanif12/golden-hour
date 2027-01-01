"""Removes phone numbers and secrets from everything that is logged."""
import logging
import re
from typing import Any

_D = "[0-9০-৯]"
# Bangladeshi mobile numbers, in Latin or Bangla digits, with or without +88, spaces and dashes.
_PHONE = re.compile(rf"(?<![\w-])(?:\+?[8৮][8৮][\s-]?)?[0০][1১][\s-]?(?:{_D}[\s-]?){{8}}{_D}(?!{_D})")
# The city writes phones partly hidden, as 01XXX-110234. They still identify a person.
_CITY_PHONE = re.compile(r"(?<![\w-])01[0-9Xx]{3}[\s-]?\d{6}(?!\d)")
_SECRET_FIELDS = {"token", "code"}


def mask_phones(text: str) -> str:
    return _CITY_PHONE.sub("[phone hidden]", _PHONE.sub("[phone hidden]", text))


def scrub(value: Any) -> Any:
    """A copy of a JSON value that is safe to log."""
    if isinstance(value, dict):
        return {k: _scrub_field(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return mask_phones(value) if isinstance(value, str) else value


def _scrub_field(name: str, value: Any) -> Any:
    if value is None:
        return None
    if name in _SECRET_FIELDS:
        return "[hidden]"
    if name == "phone":
        return "[phone hidden]"
    return scrub(value)


class PhoneMaskingFormatter(logging.Formatter):
    """Masks the finished line, tracebacks included."""

    def format(self, record: logging.LogRecord) -> str:
        return mask_phones(super().format(record))
