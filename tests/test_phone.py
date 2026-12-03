from __future__ import annotations

import pytest

from receptionist.phone import is_e164, last_four, mask_phone, normalize_phone, speak_digits


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+14155550100", "+14155550100"),
        ("415 555 0100", "+14155550100"),
        ("(415) 555-0100", "+14155550100"),
        ("415.555.0100", "+14155550100"),
        ("1 415 555 0100", "+14155550100"),
        ("0014155550100", "+14155550100"),
        ("+44 20 7946 0958", "+442079460958"),
        ("  +1 415 555 0100  ", "+14155550100"),
    ],
)
def test_normalize_accepts_common_spellings(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "555 0100", "call me", "+1415555010", "+141555501000", "+0155501000", "4155550100x", "+1 115 555 0100"],
)
def test_normalize_rejects_incomplete_or_invalid_numbers(raw: str) -> None:
    assert normalize_phone(raw) is None


def test_a_us_number_needs_a_valid_area_code_and_exchange() -> None:
    assert is_e164("+14155550100")
    assert not is_e164("+10155550100")
    assert not is_e164("+14150550100")


def test_a_number_without_a_plus_uses_the_default_country() -> None:
    assert normalize_phone("20 7946 0958", "+44") == "+442079460958"


@pytest.mark.parametrize(
    ("number", "masked"),
    [
        ("+14155550100", "+1 *** *** 0100"),
        ("+442079460958", "+44 *** *** 0958"),
        (None, "unknown number"),
        ("", "unknown number"),
        ("+123", "+*** ***"),
    ],
)
def test_mask_phone_hides_all_but_the_last_four_digits(number: str | None, masked: str) -> None:
    assert mask_phone(number) == masked


def test_last_four_returns_the_end_of_the_number() -> None:
    assert last_four("+14155550100") == "0100"
    assert last_four(None) == ""


def test_speak_digits_reads_a_us_number_in_groups() -> None:
    assert speak_digits("+14155550100") == "plus 1, 4 1 5, 5 5 5, 0 1 0 0"


def test_speak_digits_groups_other_numbers_by_three() -> None:
    assert speak_digits("+442079460958") == "plus 4 4 2, 0 7 9, 4 6 0, 9 5 8"
