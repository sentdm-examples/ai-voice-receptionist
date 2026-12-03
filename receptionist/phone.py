from __future__ import annotations

import re

E164 = re.compile(r"^\+[1-9]\d{7,14}$")
NANP_PART = re.compile(r"^[2-9]\d{2}$")
SEPARATORS = re.compile(r"[\s().\-]")


def is_e164(value: str) -> bool:
    if not E164.match(value):
        return False
    if value.startswith("+1"):
        return len(value) == 12 and bool(NANP_PART.match(value[2:5])) and bool(NANP_PART.match(value[5:8]))
    return True


def normalize_phone(raw: str, default_country: str = "+1") -> str | None:
    """Returns an E.164 number, or None when the text is not one complete phone number."""
    text = SEPARATORS.sub("", raw.strip())
    if text.startswith("00"):
        text = "+" + text[2:]
    if not text:
        return None
    if text.startswith("+"):
        candidate = text
    elif not text.isdigit():
        return None
    elif default_country == "+1" and len(text) == 10:
        candidate = "+1" + text
    elif default_country == "+1" and len(text) == 11 and text.startswith("1"):
        candidate = "+" + text
    elif default_country != "+1" and len(text) <= 11:
        candidate = default_country + text.lstrip("0")
    else:
        candidate = "+" + text
    return candidate if is_e164(candidate) else None


def mask_phone(number: str | None) -> str:
    if not number:
        return "unknown number"
    digits = number.removeprefix("+")
    if len(digits) < 8:
        return "+*** ***"
    country = "1" if digits.startswith("1") and len(digits) == 11 else digits[:2]
    return f"+{country} *** *** {digits[-4:]}"


def last_four(number: str | None) -> str:
    return number[-4:] if number else ""


def speak_digits(number: str) -> str:
    """Spells a number one digit at a time, in groups, so a speech engine reads it slowly."""
    digits = number.removeprefix("+")
    if digits.startswith("1") and len(digits) == 11:
        groups = [digits[0], digits[1:4], digits[4:7], digits[7:]]
    else:
        groups = [digits[i : i + 3] for i in range(0, len(digits), 3)]
    return "plus " + ", ".join(" ".join(group) for group in groups)
