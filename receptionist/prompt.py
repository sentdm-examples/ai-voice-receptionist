from __future__ import annotations

from datetime import datetime
from importlib import resources
from string import Template

from .phone import last_four
from .schedule import Schedule, TriageRule, format_date_spoken, format_time


def load_template() -> Template:
    return Template(resources.files("receptionist").joinpath("prompt.txt").read_text(encoding="utf-8"))


def render_prompt(
    *,
    business_name: str,
    schedule: Schedule,
    now: datetime,
    caller: str | None,
    rules: tuple[TriageRule, ...],
    has_front_desk: bool,
    has_on_call: bool,
) -> str:
    local = schedule.local(now)
    if caller:
        caller_line = (
            f"The caller's number is shown on your phone and ends in {last_four(caller)}. "
            "You do not need to read it out in full."
        )
    else:
        caller_line = (
            "The caller's number is hidden. You can still log a new request, but no text can be sent, so read the "
            "ticket number aloud. You cannot look up existing requests. A dangerous call is still put through."
        )
    on_call_line = (
        "An on-call number is set up. report_issue puts a dangerous call through to it by itself."
        if has_on_call
        else "No on-call number is set up. report_issue still logs a dangerous call and flags the office, but it "
        "cannot put the call through, so tell the caller to call 911 if anyone is in danger."
    )
    if has_front_desk:
        front_desk_line = (
            "An office number is set up. During office hours you can transfer the call with transfer_to_front_desk. "
            "When the office is closed that tool refuses."
        )
        message_line = (
            "While the office is open, transfer the call with transfer_to_front_desk. When it is closed, or nobody "
            "picks up, call leave_message: ask for the caller's name and what it is about, read it back, and say the "
            "office reads it on the next business day. If the number is hidden, ask for a number to call back."
        )
    else:
        front_desk_line = "No office number is set up, so you cannot transfer a call to the office."
        message_line = (
            "Call leave_message: ask for the caller's name and what it is about, read it back, and say the office "
            "reads it on the next business day. If the number is hidden, ask for a number to call back."
        )
    return load_template().safe_substitute(
        business_name=business_name,
        today=f"{format_date_spoken(local.date())}, {local.year}",
        now=format_time(local),
        timezone=schedule.tz.key,
        hours=schedule.hours_summary(),
        office_line="The office is open right now." if schedule.is_open(now) else "The office is closed right now.",
        on_call_line=on_call_line,
        front_desk_line=front_desk_line,
        caller_line=caller_line,
        categories="; ".join(rule.category for rule in rules),
        message_line=message_line,
    )
