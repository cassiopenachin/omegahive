"""The executor's Slack connection: Web API calls under its own bot token, and the Socket
Mode loop that delivers council-channel messages and button clicks.

Two tokens, read from the environment of the executor's unit (never argv, never logged):
`SLACK_EXECUTOR_BOT_TOKEN` (xoxb-, posts and updates the executor's own replies) and
`SLACK_EXECUTOR_APP_TOKEN` (xapp-, opens the Socket Mode connection). Every error text is
scrubbed of both.

Socket Mode: `apps.connections.open` returns a websocket URL; each envelope is
acknowledged by its `envelope_id` before anything else is done with it (Slack expects the
acknowledgement within three seconds), then handed to one worker thread, so a running
operation never delays an acknowledgement. Events are handled one at a time, in order. An
event acknowledged but not yet handled when the process stops is not replayed: a
publication request is then posted again by the seat, a click clicked again; approved
operations themselves are held on disk by the core.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

log = logging.getLogger("omegahive.executor")

API = "https://slack.com/api"


class SlackApiError(RuntimeError):
    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class WebApi:
    def __init__(self, token: str, *, secrets: tuple[str, ...] = (), timeout: float = 15.0,
                 urlopen: Callable[..., Any] = urllib.request.urlopen) -> None:
        if not token:
            raise ValueError("slack token is empty")
        self._token = token
        self._secrets = tuple(s for s in (token, *secrets) if s)
        self._timeout = timeout
        self._urlopen = urlopen

    def _scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def call(self, method: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{API}/{method}", data=json.dumps(dict(body or {})).encode(), method="POST",
            headers={"Authorization": f"Bearer {self._token}",
                     "Content-Type": "application/json; charset=utf-8"})
        try:
            with self._urlopen(req, timeout=self._timeout) as resp:
                reply = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise SlackApiError(f"slack {method} returned HTTP {exc.code}") from None
        except Exception as exc:  # noqa: BLE001 — never let a raw error escape unscrubbed
            raise SlackApiError(self._scrub(f"slack {method} failed: {exc!r}")) from None
        if not isinstance(reply, dict) or not reply.get("ok"):
            code = str(reply.get("error") if isinstance(reply, dict) else "not_an_object")
            raise SlackApiError(self._scrub(f"slack {method}: {code}"), code)
        return reply


class ExecutorSlack:
    """The two calls the core makes, under the executor's bot token."""

    def __init__(self, api: WebApi) -> None:
        self._api = api

    def post(self, channel: str, text: str, *, thread_ts: str | None = None,
             blocks: list[dict[str, Any]] | None = None) -> str:
        body: dict[str, Any] = {"channel": channel, "text": text, "unfurl_links": False,
                                "unfurl_media": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
        if blocks is not None:
            body["blocks"] = blocks
        ts = self._api.call("chat.postMessage", body).get("ts")
        if not isinstance(ts, str):
            raise SlackApiError("slack chat.postMessage answered ok without a ts")
        return ts

    def update(self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]) -> None:
        self._api.call("chat.update", {"channel": channel, "ts": ts, "text": text,
                                       "blocks": blocks})


Handler = Callable[[str, dict[str, Any]], None]


def dispatch(envelope: Mapping[str, Any], channels: frozenset[str],
             on_message: Callable[[dict[str, Any]], None],
             on_action: Callable[[dict[str, Any]], None]) -> None:
    """Route one acknowledged envelope: messages from a mapped council channel, and
    block actions. Everything else is ignored."""
    payload = envelope.get("payload") or {}
    if envelope.get("type") == "events_api":
        event = payload.get("event") or {}
        if event.get("type") == "message" and event.get("channel") in channels:
            on_message(dict(event))
    elif envelope.get("type") == "interactive" and payload.get("type") == "block_actions":
        on_action(dict(payload))


class SocketMode:
    def __init__(self, app_api: WebApi, handle: Callable[[dict[str, Any]], None],
                 connect: Callable[..., Any] | None = None) -> None:
        self._app_api = app_api
        self._handle = handle
        self._connect = connect
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def _work(self) -> None:
        while (envelope := self._queue.get()) is not None:
            try:
                self._handle(envelope)
            except Exception:  # noqa: BLE001 — one bad event must not stop the executor
                log.exception("executor: handling a %s envelope failed", envelope.get("type"))

    def run_once(self) -> None:
        """One connection, until Slack asks to reconnect or it drops."""
        connect: Callable[..., Any]
        if self._connect is not None:
            connect = self._connect
        else:
            from websockets.sync.client import connect
        url = self._app_api.call("apps.connections.open")["url"]
        with connect(url, open_timeout=15, close_timeout=5) as ws:
            for raw in ws:
                message = json.loads(raw)
                if message.get("envelope_id"):
                    ws.send(json.dumps({"envelope_id": message["envelope_id"]}))
                kind = message.get("type")
                if kind == "hello":
                    log.info("executor: socket mode connected")
                elif kind == "disconnect":
                    log.info("executor: slack asked to reconnect (%s)", message.get("reason"))
                    return
                elif message.get("envelope_id"):
                    self._queue.put(message)

    def run_forever(self, stop: threading.Event) -> None:
        worker = threading.Thread(target=self._work, daemon=True)
        worker.start()
        delay = 1.0
        while not stop.is_set():
            try:
                self.run_once()
                delay = 1.0
            except Exception as exc:  # noqa: BLE001 — reconnect with backoff
                log.warning("executor: socket mode connection ended: %s", exc)
                stop.wait(delay)
                delay = min(delay * 2, 60.0)
        self._queue.put(None)
        worker.join(timeout=30)
