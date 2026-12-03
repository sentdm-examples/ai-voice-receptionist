from __future__ import annotations

from datetime import datetime, timedelta
from importlib import resources
from string import Template

from .phone import last_four
from .schedule import Schedule, format_date_spoken, format_time


def load_template() -> Template:
    return Template(resources.files("receptionist").joinpath("prompt.txt").read_text(encoding="utf-8"))


def _notice(minutes: int) -> str:
    if minutes and minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hour" if hours == 1 else f"{hours} hours"
    return f"{minutes} minutes"


def render_prompt(
    *,
    business_name: str,
    schedule: Schedule,
    now: datetime,
    caller: str | None,
    has_front_desk: bool,
) -> str:
    local = schedule.local(now)
    if caller:
        caller_line = (
            f"The caller's number is shown on your phone and ends in {last_four(caller)}. "
            "You do not need to ask for it, and you never need to read it out in full."
        )
    else:
        caller_line = (
            "The caller's number is hidden. The tools need it to book, find, move or cancel an appointment, "
            "so you cannot do any of those. Explain that politely and offer the front desk."
        )
    front_desk_line = (
        "A front desk number is set up, so you can transfer the call with transfer_to_front_desk."
        if has_front_desk
        else "No front desk number is set up, so you cannot transfer calls. If you cannot help, end the call."
    )
    return load_template().safe_substitute(
        business_name=business_name,
        today=f"{format_date_spoken(local.date())}, {local.year} ({local.date().isoformat()})",
        now=format_time(local),
        calendar="\n".join(
            f"{format_date_spoken(day)} ({day.isoformat()})"
            for day in (local.date() + timedelta(days=offset) for offset in range(14))
        ),
        timezone=schedule.tz.key,
        hours=schedule.hours_summary(),
        services=", ".join(f"{service.name} ({service.minutes} minutes)" for service in schedule.services),
        notice=_notice(int(schedule.min_notice.total_seconds() // 60)),
        horizon=schedule.max_booking_days,
        front_desk_line=front_desk_line,
        caller_line=caller_line,
    )
