"""The executor's Slack transport: acknowledge first, hand off, route, scrub tokens."""

from __future__ import annotations

import json
import threading

import pytest

from omegahive.executor.slack import SlackApiError, SocketMode, WebApi, dispatch


class FakeResponse:
    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_errors_never_carry_a_token():
    def boom(req, timeout):
        raise OSError("bad thing near xoxb-SECRET and xapp-OTHER")
    api = WebApi("xoxb-SECRET", secrets=("xapp-OTHER",), urlopen=boom)
    with pytest.raises(SlackApiError) as exc:
        api.call("chat.postMessage", {})
    assert "SECRET" not in str(exc.value) and "OTHER" not in str(exc.value)


def test_a_slack_error_keeps_its_code():
    api = WebApi("xoxb-t", urlopen=lambda req, timeout: FakeResponse({"ok": False,
                                                                      "error": "not_in_channel"}))
    with pytest.raises(SlackApiError) as exc:
        api.call("chat.postMessage", {})
    assert exc.value.code == "not_in_channel"


class FakeSocket:
    def __init__(self, messages):
        self.messages = [json.dumps(m) for m in messages]
        self.sent: list[dict] = []

    def __iter__(self):
        return iter(self.messages)

    def send(self, raw):
        self.sent.append(json.loads(raw))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_every_envelope_is_acknowledged_before_it_is_handled():
    order: list[str] = []
    sock = FakeSocket([{"type": "hello"},
                       {"type": "events_api", "envelope_id": "e1", "payload": {}},
                       {"type": "interactive", "envelope_id": "e2", "payload": {}},
                       {"type": "disconnect", "reason": "refresh_requested"}])
    original = sock.send
    sock.send = lambda raw: (order.append("ack " + json.loads(raw)["envelope_id"]),  # type: ignore[method-assign]
                             original(raw))
    app = WebApi("xapp-t", urlopen=lambda req, timeout: FakeResponse({"ok": True,
                                                                      "url": "wss://x"}))
    mode = SocketMode(app, lambda env: order.append("handle " + env["envelope_id"]),
                      connect=lambda url, **kw: sock)
    mode.run_once()
    assert sock.sent == [{"envelope_id": "e1"}, {"envelope_id": "e2"}]
    assert order == ["ack e1", "ack e2"]                 # nothing handled on the socket thread
    stop = threading.Event()
    stop.set()
    mode.run_forever(stop)                               # drains the queue, then exits
    assert order[2:] == ["handle e1", "handle e2"]


def test_dispatch_routes_only_mapped_channel_messages_and_block_actions():
    got: list[tuple[str, dict]] = []
    msg = lambda e: got.append(("message", e))           # noqa: E731
    act = lambda p: got.append(("action", p))            # noqa: E731
    mapped = frozenset({"C0AGIMAZE1"})
    dispatch({"type": "events_api", "payload": {"event": {"type": "message",
                                                          "channel": "C0AGIMAZE1"}}},
             mapped, msg, act)
    dispatch({"type": "events_api", "payload": {"event": {"type": "message",
                                                          "channel": "C0ELSEWHR"}}},
             mapped, msg, act)
    dispatch({"type": "interactive", "payload": {"type": "block_actions"}}, mapped, msg, act)
    dispatch({"type": "interactive", "payload": {"type": "view_submission"}}, mapped, msg, act)
    assert [k for k, _ in got] == ["message", "action"]
