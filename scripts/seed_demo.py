"""Builds a throwaway demo database for Cedar Court Apartments, a fictional property company, or serves the app on it.

    python scripts/seed_demo.py --db /tmp/demo.db
    python scripts/seed_demo.py --db /tmp/demo.db --serve

The calls go through the real call manager, engine, tools, work order rules and text service. The model, the
speech connection and the Sent text gateway are the scripted stand-ins from the tests, and call and message events
are posted to the real /webhooks/sent route with a valid signature. Nothing is sent to Sent and no key is needed.
The demo clock stands at Wednesday, December 2, 2026 at 3:40 PM in New York.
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
from receptionist.config import Settings  # noqa: E402
from receptionist.main import build_state, create_app  # noqa: E402
from receptionist.models import WorkOrder  # noqa: E402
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
GOODBYE = "Thank you for calling Cedar Court Apartments. Goodbye."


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
    day: int = 2
    transfer_ok: bool = True


def local(hour: int, minute: int, second: int = 0, day: int = 2) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=NEW_YORK).astimezone(UTC)


def provider_error() -> sent_dm.APIStatusError:
    request = httpx.Request("POST", "https://api.sent.dm/v3/messages")
    body = {"error": {"code": "DELIVERY_004", "message": "Sending to this destination is not allowed."}}
    response = httpx.Response(403, request=request, json=body)
    return sent_dm.PermissionDeniedError("forbidden", response=response, body=body)


SAFE = {"gas_smell": False, "carbon_monoxide_alarm": False, "water_near_outlets": False, "fire_or_smoke": False}
DELIVERY_STEPS = {
    "3C": [("sent", 22)],
    "1D": [("sent", 18), ("delivered", 41), ("read", 240)],
}
SAFETY_CHECK = (
    "Before anything else, a quick safety check. Do you smell gas, hear an alarm, see water near outlets or see fire?"
)
URGENT_LOGGED = "Your request is logged as urgent and the on-call team has been alerted."


def issue(name: str, unit: str, category: str, description: str, **answers: bool) -> dict[str, Any]:
    return {
        "tenant_name": name,
        "unit": unit,
        "category": category,
        "description": description,
        **SAFE,
        **answers,
    }


def routine_call(
    call_id: str,
    caller: str,
    at: tuple[int, int],
    name: str,
    unit: str,
    category: str,
    problem: str,
    description: str,
    *,
    day: int = 2,
    text_fails: bool = False,
    acknowledged: str = "Your request is logged. The office will follow up on the next business day.",
) -> Scene:
    """A tenant who reports a problem that is not dangerous: the safety questions, one ticket, a text, a goodbye."""
    return Scene(
        call_id,
        caller,
        at,
        [problem, f"No to all of those. I am {name} in {unit}, and you can use this number.", "No, that is all."],
        [
            say(SAFETY_CHECK),
            call("report_issue", issue(name, unit, category, description)),
            say(f"{acknowledged} Is there anything else?"),
            call("end_call", text=GOODBYE),
        ],
        "agent_hung_up",
        110,
        text_fails=text_fails,
        day=day,
    )


def scenes() -> list[Scene]:
    """The calls of one night and one morning at Cedar Court Apartments, in the order they happened."""
    return [
        Scene(
            "call_c0a10001",
            "+14155550183",
            (20, 15),
            ["There is a gas smell in my kitchen.", "Only the gas. I am Grace Nguyen in 4A."],
            [
                say("I am sorry to hear that. Is there fire, smoke, an alarm or water near an outlet as well?"),
                call(
                    "report_issue",
                    issue(
                        "Grace Nguyen",
                        "4A",
                        "Gas smell or carbon monoxide alarm",
                        "Gas smell in the kitchen",
                        gas_smell=True,
                    ),
                ),
            ],
            "transferred",
            48,
            day=1,
        ),
        Scene(
            "call_c0a10002",
            "+14155550133",
            (21, 10),
            ["Hi, I have a question about my rent.", "Owen Park, call me back at 415 555 0133.", "Thanks."],
            [
                call("transfer_to_front_desk"),
                say("The office is closed right now. May I take your name and what it is about?"),
                call(
                    "leave_message",
                    {
                        "name": "Owen Park",
                        "topic": "rent",
                        "message": "Question about the rent charge for December. Please call me back.",
                        "callback_phone": "+14155550133",
                    },
                ),
                say("Thank you, Owen. I saved your message and the office reads it on the next business day."),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            71,
            day=1,
        ),
        routine_call(
            "call_c0a10003",
            "+14155550142",
            (22, 40),
            "Dana Whitfield",
            "2A",
            "No heat",
            "The heat has been out in my apartment since dinner.",
            "The heat has been out since dinner",
            day=1,
            acknowledged=URGENT_LOGGED,
        ),
        Scene(
            "call_c0a10004",
            "+14155550142",
            (23, 5),
            ["Hi, it is Dana again. The heat is still out and it is getting colder.", "No to all of those.", "Thanks."],
            [
                say(SAFETY_CHECK),
                call("report_issue", issue("Dana Whitfield", "2A", "No heat", "Heat still out and getting colder")),
                say("I added that to your open request. The on-call team has it. Is there anything else?"),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            84,
            day=1,
        ),
        routine_call(
            "call_c0a10005",
            "+14155550168",
            (23, 50),
            "Elena Ruiz",
            "1D",
            "Lockout",
            "I am locked out of my apartment.",
            "Locked out of the apartment, keys inside",
            day=1,
            acknowledged=URGENT_LOGGED,
        ),
        Scene(
            "call_c0a10006",
            "+14155550175",
            (2, 30),
            [
                "Water is pouring from my bathroom ceiling.",
                "Yes, it is near the light. Hannah Cole in 6C.",
                "Okay, I am leaving.",
            ],
            [
                say("Is there water near an outlet or the breaker box, or any fire, smoke or gas?"),
                call(
                    "report_issue",
                    issue(
                        "Hannah Cole",
                        "6C",
                        "Active flooding",
                        "Water pouring from the bathroom ceiling",
                        water_near_outlets=True,
                    ),
                ),
                say(
                    "I could not reach the on-call team, but the office has been told. "
                    "Leave the unit and call 911 if anyone is in danger."
                ),
                call("end_call", text="Stay safe."),
            ],
            "agent_hung_up",
            93,
            transfer_ok=False,
        ),
        routine_call(
            "call_c0a10007",
            "+14155550157",
            (7, 10),
            "Marcus Hill",
            "3C",
            "Appliance or fixture",
            "My dishwasher is not draining.",
            "Dishwasher is not draining",
        ),
        Scene(
            "call_c0a1000c",
            "+14155550151",
            (7, 45),
            [
                "Hello, I would like to ask about a lease for a two bedroom.",
                "Priya Shah. Please ask someone to call me about the two bedroom units.",
                "No, thank you.",
            ],
            [
                call("transfer_to_front_desk"),
                say("The office is closed right now. May I take your name and what it is about?"),
                call(
                    "leave_message",
                    {
                        "name": "Priya Shah",
                        "topic": "leasing",
                        "message": "Interested in a two bedroom lease. Please call back about available units and "
                        "move in dates.",
                    },
                ),
                say("Thank you, Priya. I saved your message and the office reads it on the next business day."),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            67,
        ),
        routine_call(
            "call_c0a10008",
            "+14155550164",
            (8, 5),
            "Tom Becker",
            "5B",
            "Clogged sink or toilet",
            "The toilet in my bathroom is clogged.",
            "Toilet is clogged",
        ),
        routine_call(
            "call_c0a10009",
            "+14155550191",
            (9, 20),
            "Liam Walker",
            "2B",
            "Pests",
            "I keep seeing ants in the kitchen.",
            "Ants in the kitchen",
            text_fails=True,
            acknowledged="Your request is logged, but the text with the ticket number did not go through. "
            "The office can confirm it.",
        ),
        Scene(
            "call_c0a1000a",
            "+14155550157",
            (11, 30),
            ["Hi, I called this morning about my dishwasher. What is happening with it?", "Great, thank you."],
            [
                call("check_my_request"),
                say("Your request for unit 3C is logged and still open. The office will follow up. Anything else?"),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            52,
        ),
        Scene(
            "call_c0a1000b",
            "+14155550144",
            (13, 5),
            ["I would like to ask about renewing my lease."],
            [call("transfer_to_front_desk", text="That is a question for the office. One moment.")],
            "transferred",
            36,
        ),
        Scene(
            "call_c0a1000d",
            "+14155550126",
            (14, 20),
            [
                "I need to complain about the noise from the unit above mine.",
                "Yes, please leave a message. I am Samuel Okoye in 3A.",
                "No, that is all.",
            ],
            [
                call("transfer_to_front_desk", text="That is a question for the office. One moment."),
                say("I am sorry, nobody at the office picked up. I can leave a message for them. What is your name?"),
                call(
                    "leave_message",
                    {
                        "name": "Samuel Okoye",
                        "topic": "complaint",
                        "message": "Loud music and stomping from the unit above 3A most nights after 11 PM. "
                        "Please speak to the neighbor.",
                    },
                ),
                say("I saved your message for the office. They read messages on the next business day. Anything else?"),
                call("end_call", text=GOODBYE),
            ],
            "agent_hung_up",
            88,
            transfer_ok=False,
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
        port = FakePort(transfer_ok=scene.transfer_ok)
        info = SessionInfo(scene.call_id, session_id, scene.caller, NUMBER, moment + timedelta(seconds=5))
        self.clock.set(moment + timedelta(seconds=5))
        await self.state.manager.start(port, info)
        return port, session_id

    async def close(self, scene: Scene, session_id: str, moment: datetime, reason: str, seconds: int) -> None:
        self.clock.set(moment + timedelta(seconds=seconds))
        await self.state.manager.end(session_id, reason, seconds * 1000)
        self.event("call.completed", scene.call_id, moment + timedelta(seconds=seconds), duration_seconds=seconds)

    async def run(self, scene: Scene) -> None:
        moment = local(*scene.at, day=scene.day)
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

    def deliver_tickets(self) -> None:
        """Posts signed delivery events for the ticket texts, with the message ids that the database holds."""
        with self.state.db.session() as session:
            texts = [
                (order.unit, order.sms_message_id, order.sms_status_at or order.created_at)
                for order in session.scalars(select(WorkOrder).where(WorkOrder.sms_message_id.is_not(None)))
            ]
        for unit, message_id, at in texts:
            assert message_id is not None
            for status, seconds in DELIVERY_STEPS.get(unit, [("sent", 20), ("delivered", 45)]):
                self.text_event(message_id, status, at + timedelta(seconds=seconds))


async def seed(path: Path) -> None:
    state, env, sms, llm, clock = open_world(path)
    demo = Demo(state, env, clock, sms, llm)
    for scene in scenes():
        if scene.text_fails:
            sms.errors.append(provider_error())
        await demo.run(scene)
    update_tickets(state, clock)
    update_messages(state, clock)
    demo.deliver_tickets()
    clock.set(DEMO_NOW)
    env.client.__exit__(None, None, None)


def ticket_of(state: AppState, unit: str) -> str:
    with state.db.session() as session:
        order = session.scalars(select(WorkOrder).where(WorkOrder.unit == unit)).one()
        return order.ticket


def update_tickets(state: AppState, clock: FakeClock) -> None:
    """The office works through some tickets after the morning calls, and each change sends its status text."""
    changes = [(11, 45, "4A", "resolved"), (11, 50, "3C", "in_progress"), (11, 55, "2A", "scheduled")]
    for hour, minute, unit, status in changes:
        clock.set(local(hour, minute))
        ticket = ticket_of(state, unit)
        state.work_orders.update_status(ticket, status)
        state.work_order_sms.send(ticket)


def update_messages(state: AppState, clock: FakeClock) -> None:
    """The office reads the overnight message about rent and marks it handled. The other two stay open."""
    clock.set(local(11, 40))
    state.office_messages.update_status("MSG-2001", "handled")


def open_world(path: Path, **overrides: Any) -> tuple[AppState, Env, FakeSms, ScriptedLLM, FakeClock]:
    settings = make_settings(
        f"sqlite:///{path}",
        **{"admin_password": PASSWORD, "max_concurrent_calls": 5, "front_desk_number": FRONT_DESK, **overrides},
    )
    clock = FakeClock(local(8, 0))
    sms, llm = FakeSms(), ScriptedLLM()
    state = build_state(settings, gateway=sms, admin=healthy_admin(), llm=llm, clock=clock)
    client = TestClient(create_app(settings, state=state), raise_server_exceptions=False)
    client.__enter__()
    return state, Env(state, settings, clock, sms, healthy_admin(), llm, client), sms, llm, clock


def served_state(path: Path) -> tuple[Settings, AppState]:
    """The app state of the demo server. The Sent stand-ins describe a healthy account, so readiness is all OK."""
    settings = make_settings(f"sqlite:///{path}", admin_password=PASSWORD, front_desk_number=FRONT_DESK)
    status = AgentStatus()
    status.set("connected", "Connected to Sent. Protocol 1, up to 5 calls.")
    state = build_state(
        settings, gateway=ServedSms(), admin=healthy_admin(), llm=AlwaysOk(), clock=DemoClock(DEMO_NOW), status=status
    )
    return settings, state


def serve(path: Path, port: int) -> None:
    settings, state = served_state(path)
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
