"""The signed handshake of a connection that Sent opens, and the address that Sent is told to dial."""

from __future__ import annotations

import time

import pytest

from receptionist.handshake import ReplayGuard, validate_websocket_url, verify_handshake

from .dialer import AGENT_ID, SIGNING_SECRET, handshake_headers, sign

NOW = 1_800_000_000.0


def check(headers: dict[str, str], guard: ReplayGuard | None = None, **overrides: object) -> str | None:
    arguments: dict[str, object] = {"secret": SIGNING_SECRET, "agent_id": AGENT_ID, "guard": guard or ReplayGuard()}
    arguments.update(overrides)
    refusal = verify_handshake({k.lower(): v for k, v in headers.items()}, now=NOW, **arguments)  # type: ignore[arg-type]
    return refusal.code if refusal else None


def signed(**overrides: object) -> dict[str, str]:
    return handshake_headers(timestamp=int(NOW), **overrides)  # type: ignore[arg-type]


def test_a_correctly_signed_handshake_passes() -> None:
    assert check(signed()) is None


def test_the_secret_works_without_its_prefix() -> None:
    assert check(signed(), secret=SIGNING_SECRET.removeprefix("whsec_")) is None


def test_the_signature_is_over_the_agent_id_and_the_timestamp_with_an_empty_payload() -> None:
    headers = signed()
    assert headers["X-Webhook-Signature"] == sign(AGENT_ID, str(int(NOW)))
    assert check({**headers, "X-Webhook-Timestamp": str(int(NOW) + 1)}) == "bad_signature"


def test_a_signature_list_passes_when_one_entry_matches() -> None:
    headers = signed()
    headers["X-Webhook-Signature"] = "v0,AAAA " + headers["X-Webhook-Signature"]
    assert check(headers) is None


@pytest.mark.parametrize("signature", ["", "v1,", "v1,AAAA", "v2," + "A" * 43 + "=", "plain", sign(AGENT_ID, "1")])
def test_a_wrong_signature_is_refused(signature: str) -> None:
    headers = signed()
    headers["X-Webhook-Signature"] = signature or "x"
    assert check(headers) in {"bad_signature"}


def test_a_signature_made_with_another_key_is_refused() -> None:
    assert check(signed(key=b"another-signing-key-0123456789ab")) == "bad_signature"


@pytest.mark.parametrize(("offset", "accepted"), [(-299, True), (299, True), (-301, False), (301, False)])
def test_the_timestamp_may_differ_from_the_clock_by_five_minutes_either_way(offset: int, accepted: bool) -> None:
    headers = handshake_headers(timestamp=int(NOW) + offset)
    assert (check(headers) is None) is accepted
    if not accepted:
        assert check(headers) == "timestamp_out_of_range"


@pytest.mark.parametrize("stamp", ["soon", "1.5", "", "0x10"])
def test_a_timestamp_that_is_not_an_integer_is_refused(stamp: str) -> None:
    headers = signed()
    headers["X-Webhook-Timestamp"] = stamp
    assert check(headers) in {"missing_headers", "invalid_timestamp"}


def test_a_signed_handshake_can_be_used_once() -> None:
    guard = ReplayGuard()
    assert check(signed(), guard) is None
    assert check(signed(), guard) == "replayed"
    assert check(handshake_headers(timestamp=int(NOW) + 1), guard) is None


def test_real_calls_in_the_same_second_share_a_signature_and_all_get_in() -> None:
    guard = ReplayGuard()
    headers = signed()
    assert [check(headers, guard, burst=3) for _ in range(4)] == [None, None, None, "replayed"]


def test_the_burst_window_closes_after_a_moment() -> None:
    clock = [0.0]
    guard = ReplayGuard(clock=lambda: clock[0])
    assert guard.claim("k", burst=3)
    assert guard.claim("k", burst=3)
    clock[0] = 5.0
    assert not guard.claim("k", burst=3)


def test_a_replay_with_another_or_no_event_id_header_is_refused() -> None:
    guard = ReplayGuard()
    assert check(signed(event_id="vs_1"), guard) is None
    assert check(signed(event_id="vs_2"), guard) == "replayed"
    assert check({k: v for k, v in signed().items() if k != "X-Webhook-Event-ID"}, guard) == "replayed"


def test_a_replay_with_an_extra_entry_in_the_signature_header_is_refused() -> None:
    guard = ReplayGuard()
    assert check(signed(), guard) is None
    padded = signed()
    padded["X-Webhook-Signature"] = "v1,AAAA " + padded["X-Webhook-Signature"]
    assert check(padded, guard) == "replayed"


def test_a_handshake_that_fails_does_not_use_up_its_signature() -> None:
    guard = ReplayGuard()
    assert check(signed(key=b"another-signing-key-0123456789ab"), guard) == "bad_signature"
    assert check(signed(agent_id="agent_other"), guard) == "wrong_agent"
    assert check(signed(), guard) is None


def test_a_handshake_signed_for_another_agent_is_refused() -> None:
    assert check(signed(agent_id="agent_00000000-0000-4000-8000-000000000002")) == "wrong_agent"


@pytest.mark.parametrize("missing", ["X-Webhook-ID", "X-Webhook-Timestamp", "X-Webhook-Signature"])
def test_every_signed_header_is_required(missing: str) -> None:
    headers = signed()
    del headers[missing]
    assert check(headers) == "missing_headers"


def test_the_unsigned_event_id_header_is_not_needed() -> None:
    assert check({k: v for k, v in signed().items() if k != "X-Webhook-Event-ID"}) is None


def test_the_webhook_header_family_of_a_post_is_not_a_handshake() -> None:
    headers = {
        "webhook-id": AGENT_ID,
        "webhook-timestamp": str(int(NOW)),
        "webhook-signature": sign(AGENT_ID, str(int(NOW))),
    }
    assert check(headers) == "missing_headers"


def test_the_replay_guard_forgets_old_ids_and_stays_bounded() -> None:
    clock = [0.0]
    guard = ReplayGuard(size=3, keep_seconds=100, clock=lambda: clock[0])
    assert all(guard.claim(f"vs_{n}") for n in range(3))
    assert not guard.claim("vs_2")
    assert guard.claim("vs_3")
    assert len(guard._seen) == 3
    assert guard.claim("vs_0")
    clock[0] = 500.0
    assert guard.claim("vs_3")
    assert len(guard._seen) == 1


def test_the_default_guard_uses_the_wall_clock_window() -> None:
    guard = ReplayGuard()
    assert guard.keep == 600
    assert guard.claim("vs_1")
    assert not guard.claim("vs_1")
    assert verify_handshake({}, secret=SIGNING_SECRET, agent_id=AGENT_ID, guard=guard, now=time.time()) is not None


@pytest.mark.parametrize(
    "url",
    [
        "wss://harbor.vercel.app/voice/ws",
        "wss://calls.example.com:8443/voice/ws",
        "wss://calls.example.com",
        "  wss://calls.example.com/voice/ws  ",
        "wss://8.8.8.8/voice/ws",
    ],
)
def test_a_public_wss_address_is_accepted(url: str) -> None:
    assert validate_websocket_url(url) == url.strip()


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("", "empty"),
        ("ws://calls.example.com/voice/ws", "wss://"),
        ("https://calls.example.com/voice/ws", "wss://"),
        ("calls.example.com/voice/ws", "wss://"),
        ("wss:///voice/ws", "host"),
        ("wss://user:pass@calls.example.com/voice/ws", "user name or password"),
        ("wss://token@calls.example.com/voice/ws", "user name or password"),
        ("wss://calls.example.com/voice/ws?key=abc", "query"),
        ("wss://calls.example.com/voice/ws#frag", "query or a fragment"),
        ("wss://calls.example.com:99999/voice/ws", "valid URL"),
        ("wss://localhost/voice/ws", "public hosts"),
        ("wss://printer.local/voice/ws", "public hosts"),
        ("wss://127.0.0.1/voice/ws", "public addresses"),
        ("wss://10.1.2.3/voice/ws", "public addresses"),
        ("wss://192.168.0.5/voice/ws", "public addresses"),
        ("wss://169.254.169.254/voice/ws", "public addresses"),
        ("wss://[::1]/voice/ws", "public addresses"),
        ("wss://calls.example.com/" + "a" * 2100, "longer than"),
    ],
)
def test_an_address_that_sent_would_not_dial_is_refused_with_the_reason(url: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_websocket_url(url)
