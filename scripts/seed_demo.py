"""Builds a throwaway demo database for Maple Street Dental, or serves the app on it.

    python scripts/seed_demo.py --db /tmp/demo.db
    python scripts/seed_demo.py --db /tmp/demo.db --serve

The calls run through the real call manager, conversation engine, tools, appointment rules and text service. The
language model, the speech connection and the Sent text gateway are the scripted stand-ins that the tests use, and
the call and message events are posted to the real /webhooks/sent route with a valid signature. Nothing is sent to
Sent and no key is needed. The demo clock stands at Wednesday, December 2, 2026 at 3:40 PM in New York.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import sent_dm
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import select

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from receptionist.calls import SessionInfo  # noqa: E402
from receptionist.llm import LLMError  # noqa: E402
from receptionist.main import build_state, create_app  # noqa: E402
from receptionist.models import Appointment, Call  # noqa: E402
from receptionist.state import AppState  # noqa: E402
from receptionist.voice import AgentStatus  # noqa: E402
from tests.conftest import (  # noqa: E402
    FRONT_DESK,
    Env,
    FakeClock,
    FakePort,
    FakeSms,
    ScriptedLLM,
    call,
    healthy_admin,
    make_settings,
    say,
)

NEW_YORK = ZoneInfo("America/New_York")
DEMO_NOW = datetime(2026, 12, 2, 15, 40, tzinfo=NEW_YORK).astimezone(UTC)
NUMBER = "+14155550123"
PASSWORD = "preview-only"  # noqa: S105
CHECKUP, FILLING, WHITENING, EMERGENCY = "Checkup and cleaning", "Filling", "Whitening", "Emergency visit"
GOODBYE = "Thank you for calling Maple Street Dental. Goodbye."


class DemoClock(FakeClock):
    """Stands at the demo time and keeps running from there."""

    def __init__(self, start: datetime) -> None:
        super().__init__(start)
        self._origin = datetime.now(UTC)

    def now(self) -> datetime:
        return self._now + (datetime.now(UTC) - self._origin)


class ServedSms(FakeSms):
    """Accepts every text and numbers its ids apart from the seeded ones."""

    def send(self, request: Any) -> str:
        return "live-" + super().send(request)


class AlwaysOk:
    async def complete(self, system: str, messages: Any, tools: Any) -> Any:
        return say("ok")

    async def aclose(self) -> None:
        return None


@dataclass
class Scene:
    call_id: str
    caller: str | None
    at: tuple[int, int]
    said: list[str]
    steps: list[Any]
    reason: str
    seconds: int
    text_fails: bool = False


def local(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 2, hour, minute, second, tzinfo=NEW_YORK).astimezone(UTC)


def booking(service: str, day: str, time: str, name: str) -> dict[str, str]:
    return {"service": service, "date": day, "time": time, "customer_name": name}


def provider_error() -> sent_dm.APIStatusError:
    request = httpx.Request("POST", "https://api.sent.dm/v3/messages")
    body = {"error": {"code": "DELIVERY_004", "message": "Sending to this destination is not allowed."}}
    response = httpx.Response(403, request=request, json=body)
    return sent_dm.PermissionDeniedError("forbidden", response=response, body=body)


def scenes() -> list[Scene]:
    return [
        Scene(
            "call_8f3a1c01",
            "+14155550142",
            (8, 12),
            [
                "Hi, I would like to book a cleaning.",
                "Thursday morning at ten would be great. It is Emily Carter.",
                "No, that is all. Thank you.",
            ],
            [
                call(
                    "find_slots",
                    {"service": CHECKUP, "date": "2026-12-03", "before": "12:00"},
                    text="Let me look at Thursday.",
                ),
                say("I have Thursday at 9:00, 10:00 or 11:00 in the morning. Which one works best?"),
                call("book_appointment", booking(CHECKUP, "2026-12-03", "10:00", "Emily Carter")),
                say(
                    "You are booked for a checkup and cleaning on Thursday, December 3 at 10:00 AM, "
                    "Emily. I have texted the details to this number. Is there anything else?"
                ),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            134,
        ),
        Scene(
            "call_8f3a1c02",
            "+14155550157",
            (9, 3),
            [
                "Hello, I have a toothache and need a filling.",
                "Friday afternoon, two o'clock. Hannah Cole.",
                "That is everything, thank you.",
            ],
            [
                call("find_slots", {"service": FILLING, "date": "2026-12-04", "after": "13:00"}),
                say("Friday has openings at 1:00, 2:00 and 3:00 in the afternoon. Which would you like?"),
                call("book_appointment", booking(FILLING, "2026-12-04", "14:00", "Hannah Cole")),
                say(
                    "Done, Hannah. Your filling is on Friday, December 4 at 2:00 PM, and a text is on its "
                    "way. Anything else?"
                ),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            118,
        ),
        Scene(
            "call_8f3a1c03",
            "+14155550168",
            (10, 25),
            ["I want to get my teeth whitened.", "Thursday at three. Marcus Lee.", "No, thanks."],
            [
                call("find_slots", {"service": WHITENING, "date": "2026-12-03", "after": "14:00"}),
                say("Thursday I can do 2:00, 3:00 or 4:00 in the afternoon. What suits you?"),
                call("book_appointment", booking(WHITENING, "2026-12-03", "15:00", "Marcus Lee")),
                say(
                    "Marcus, you are booked for whitening on Thursday, December 3 at 3:00 PM. The details "
                    "are on their way by text. Anything else?"
                ),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            127,
        ),
        Scene(
            "call_8f3a1c04",
            None,
            (11, 10),
            ["I would like an appointment next week.", "Yes, please put me through."],
            [
                call("book_appointment", booking(CHECKUP, "2026-12-08", "10:00", "Alex Murray")),
                say(
                    "I am sorry, your number is hidden, so I cannot book or change an appointment on this "
                    "call. I can put you through to the front desk. Would you like that?"
                ),
                call("transfer_to_front_desk", text="Of course. One moment."),
            ],
            "transferred",
            58,
        ),
        Scene(
            "call_8f3a1c0b",
            "+14155550164",
            (11, 30),
            ["My front tooth chipped last night.", "Friday at nine would be perfect. Tom Becker.", "No, thank you."],
            [
                call("find_slots", {"service": EMERGENCY, "date": "2026-12-04", "before": "11:00"}),
                say("Friday I can see you at 9:00, 9:30 or 10:00. Which would you like?"),
                call("book_appointment", booking(EMERGENCY, "2026-12-04", "09:00", "Tom Becker")),
                say(
                    "You are booked for an emergency visit on Friday, December 4 at 9:00 AM, Tom. A text "
                    "with the details is on its way. Anything else?"
                ),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            96,
        ),
        Scene(
            "call_8f3a1c05",
            "+14155550175",
            (11, 48),
            ["Hi, my crown came loose and I need to be seen today."],
            [LLMError("timeout", "The language model did not answer within 12 seconds.")],
            "transferred",
            31,
        ),
        Scene(
            "call_8f3a1c06",
            "+14155550183",
            (12, 30),
            ["I need a checkup.", "Saturday at nine thirty. Grace Nguyen.", "No, that is everything."],
            [
                call("find_slots", {"service": CHECKUP, "date": "2026-12-05"}),
                say("Saturday has 9:00, 9:30 and 10:00. Which one would you like?"),
                call("book_appointment", booking(CHECKUP, "2026-12-05", "09:30", "Grace Nguyen")),
                say(
                    "You are booked for Saturday, December 5 at 9:30 AM, Grace. The text with the details "
                    "did not go through, so please expect a call from the front desk to confirm. Anything else?"
                ),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            146,
            text_fails=True,
        ),
        Scene(
            "call_8f3a1c07",
            "+14155550157",
            (13, 20),
            [
                "Hi, it is Hannah again. I need to move my appointment.",
                "Monday morning would be best.",
                "Eleven is perfect.",
                "No, that is all.",
            ],
            [
                call("find_my_appointment"),
                say("I see your filling on Friday, December 4 at 2:00 PM. What day would you prefer instead?"),
                call("find_slots", {"service": FILLING, "date": "2026-12-07", "before": "13:00"}),
                say("Monday has 10:00, 11:00 and 11:30 in the morning. Which one would you like?"),
                call("reschedule_appointment", {"date": "2026-12-07", "time": "11:00"}),
                say(
                    "Your filling is now Monday, December 7 at 11:00 AM, and I have sent you a new text. Anything else?"
                ),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            102,
        ),
        Scene(
            "call_8f3a1c08",
            "+14155550168",
            (14, 5),
            ["I have to cancel my whitening, something came up.", "Yes, cancel it please.", "No, thanks."],
            [
                call("find_my_appointment"),
                say("I found your whitening on Thursday, December 3 at 3:00 PM. Would you like me to cancel it?"),
                call("cancel_appointment"),
                say("It is cancelled, Marcus. Call us any time to book another visit. Anything else?"),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            64,
        ),
    ]


class Demo:
    def __init__(self, state: AppState, env: Env, clock: FakeClock, sms: FakeSms, llm: ScriptedLLM) -> None:
        self.state, self.env, self.clock, self.sms, self.llm = state, env, clock, sms, llm
        self.sessions = 0

    def stamp(self, moment: datetime) -> str:
        return moment.isoformat()

    def event(self, kind: str, call_id: str, moment: datetime, **payload: Any) -> None:
        reply = self.env.call_event(kind, call_id, updated_at=self.stamp(moment), **payload)
        assert reply.status_code == 200, reply.text

    def text_event(self, message_id: str, status: str, moment: datetime) -> None:
        reply = self.env.message_event(message_id, status, channel="sms", updated_at=self.stamp(moment))
        assert reply.status_code == 200, reply.text

    async def idle(self, session_id: str) -> None:
        entry = self.state.manager._calls.get(session_id)
        if entry is not None and entry[0] is not None:
            await asyncio.wait_for(entry[0].wait_idle(), 10)

    async def open(self, scene: Scene, moment: datetime) -> tuple[FakePort, str]:
        self.sessions += 1
        session_id = f"vs_{self.sessions}"
        self.clock.set(moment)
        self.event("call.initiated", scene.call_id, moment)
        self.event("call.answered", scene.call_id, moment + timedelta(seconds=4))
        self.event("call.agent_connected", scene.call_id, moment + timedelta(seconds=5))
        port = FakePort()
        info = SessionInfo(scene.call_id, session_id, scene.caller, NUMBER, moment + timedelta(seconds=5))
        self.clock.set(moment + timedelta(seconds=5))
        await self.state.manager.start(port, info)
        return port, session_id

    async def close(self, scene: Scene, session_id: str, moment: datetime, reason: str, seconds: int) -> None:
        self.clock.set(moment + timedelta(seconds=seconds))
        await self.state.manager.end(session_id, reason, seconds * 1000)
        self.event("call.completed", scene.call_id, moment + timedelta(seconds=seconds), duration_seconds=seconds)

    async def run(self, scene: Scene) -> None:
        moment = local(*scene.at)
        self.llm.push(*scene.steps)
        port, session_id = await self.open(scene, moment)
        gap = max(6, (scene.seconds - 12) // (len(scene.said) + 1))
        for index, line in enumerate(scene.said, 1):
            self.clock.set(moment + timedelta(seconds=5 + index * gap))
            await self.state.manager.hear(session_id, line, False)
            await self.idle(session_id)
        reason = scene.reason
        if reason == "agent_hung_up" and "hangup" not in port.kinds():
            reason = "caller_hung_up"
        await self.close(scene, session_id, moment, reason, scene.seconds)

    async def hung_up_and_refused(self) -> None:
        held = Scene("call_8f3a1c09", "+14155550191", (14, 50), [], [], "caller_hung_up", 138)
        refused = Scene("call_8f3a1c0a", "+14155550192", (14, 52), [], [], "transferred", 16)
        moment = local(*held.at)
        self.llm.push(
            call("find_slots", {"service": FILLING, "date": "2026-12-04", "after": "15:00"}),
            say("Friday has 3:00, 3:30 and 4:00 in the afternoon. Which would you like?"),
            say("Three thirty is open. May I have your name for the booking?"),
        )
        port, session_id = await self.open(held, moment)
        for index, line in enumerate(["I need a filling on Friday, after three.", "Three thirty is good."], 1):
            self.clock.set(moment + timedelta(seconds=20 * index))
            await self.state.manager.hear(session_id, line, False)
            await self.idle(session_id)
        busy, busy_session = await self.open(refused, local(*refused.at))
        assert busy.kinds() == ["say", "transfer"], busy.kinds()
        await self.close(refused, busy_session, local(*refused.at), "transferred", refused.seconds)
        port.close()
        await self.close(held, session_id, moment, "caller_hung_up", held.seconds)

    def deliver(self) -> None:
        texts = [
            ("msg-1", [("sent", 20), ("delivered", 41)], (8, 12)),
            ("msg-2", [("sent", 18), ("delivered", 37), ("read", 300)], (9, 3)),
            ("msg-3", [("sent", 25), ("delivered", 52)], (10, 25)),
            ("msg-4", [("sent", 19), ("delivered", 44)], (11, 30)),
            ("msg-5", [("sent", 22)], (13, 20)),
        ]
        for message_id, steps, at in texts:
            for status, seconds in steps:
                self.text_event(message_id, status, local(*at) + timedelta(seconds=seconds + 100))

    def align_times(self) -> None:
        with self.state.db.session() as session:
            for appointment in session.scalars(select(Appointment)):
                started = session.get(Call, appointment.call_id) if appointment.call_id else None
                if started is not None:
                    appointment.created_at = started.started_at + timedelta(seconds=90)
                    appointment.updated_at = appointment.created_at
                    if appointment.sms_status == "failed":
                        appointment.sms_status_at = appointment.created_at
            session.commit()


async def seed(path: Path) -> None:
    state, env, sms, llm, clock = open_world(path)
    demo = Demo(state, env, clock, sms, llm)
    for scene in scenes():
        if scene.text_fails:
            sms.errors.append(provider_error())
        await demo.run(scene)
    await demo.hung_up_and_refused()
    demo.deliver()
    demo.align_times()
    clock.set(DEMO_NOW)
    env.client.__exit__(None, None, None)


def open_world(path: Path) -> tuple[AppState, Env, FakeSms, ScriptedLLM, FakeClock]:
    settings = make_settings(
        f"sqlite:///{path}", admin_password=PASSWORD, max_concurrent_calls=1, front_desk_number=FRONT_DESK
    )
    clock = FakeClock(local(8, 0))
    sms, llm = FakeSms(), ScriptedLLM()
    state = build_state(settings, gateway=sms, admin=healthy_admin(), llm=llm, clock=clock)
    client = TestClient(create_app(settings, state=state), raise_server_exceptions=False)
    client.__enter__()
    return state, Env(state, settings, clock, sms, healthy_admin(), llm, client), sms, llm, clock


def serve(path: Path, port: int) -> None:
    settings = make_settings(f"sqlite:///{path}", admin_password=PASSWORD, front_desk_number=FRONT_DESK)
    status = AgentStatus()
    status.set("connected", "Connected to Sent. Protocol 1, up to 5 calls.")
    state = build_state(
        settings, gateway=ServedSms(), admin=healthy_admin(), llm=AlwaysOk(), clock=DemoClock(DEMO_NOW), status=status
    )
    print(f"Serving the demo on http://127.0.0.1:{port}. The admin password is in the README.")
    uvicorn.run(create_app(settings, state=state), host="127.0.0.1", port=port, log_level="warning")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, type=Path, help="SQLite file for the demo data")
    parser.add_argument("--serve", action="store_true", help="start the app on an existing demo database")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if args.serve:
        if not args.db.exists():
            parser.error(f"{args.db} does not exist. Run the script without --serve first.")
        serve(args.db, args.port)
        return 0
    if args.db.exists():
        parser.error(f"{args.db} already exists. Choose a new file so the demo data stays consistent.")
    asyncio.run(seed(args.db))
    print(f"Seeded {args.db}. Start the app on it with: python scripts/seed_demo.py --db {args.db} --serve")
    return 0


if __name__ == "__main__":
    sys.exit(main())
