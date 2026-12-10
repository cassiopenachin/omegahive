"""The approval executor's decisions, apart from any network.

**Publication.** The mapped author seat's bot posts a publication request
(`request.py`) in its task's council thread. The executor accepts it only from that bot
user, in the thread the notifier recorded for that task, while the task is blocked on that
question with no answer recorded. It writes the proposal's exact text to a content file,
then posts its own reply, under its own Slack identity, showing the complete answer as
plain text with an Approve button. Seats cannot edit that reply; a changed answer is a new
request and a new reply, and the older reply's button stops approving anything.

**Approval.** A click arrives already acknowledged (the transport acknowledges first,
within Slack's three seconds). It approves only if the clicking user is the policy's
approver (and the team the policy's), the reply is in the mapped channel and has a bound
proposal by the mapped author, the proposal is the newest for its question, and the task's
worker and open question are the ones the proposal was made for. The button's own value is
checked for consistency, never trusted as authority. The operation ID is derived from the
reply and the approver, so repeated clicks and redelivered interactions are one operation.

**Outcome.** One immediate outcome is reported in the thread and on the reply, whose
answer text stays as it was: refused, with the reason; answer recorded, nudge confirmed;
answer recorded, nudge unconfirmed, after which the one recovery nudge runs; answer
recorded, nudge impossible; or unknown. A recorded answer reads "continuation not yet
observed" until the notifier relays the worker's correlated unblock.

**Custody.** Each approved operation is written to a pending file before it is sent to the
operation service and removed after its outcome is reported. On restart, pending
operations are sent again under the same ID; the service replays or reconciles them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from ..notifier.format import _mrkdwn_escape as _esc
from ..operations import NUDGE_NOTE
from .proposals import ProposalStore
from .request import TITLE, Request, RequestError, parse_request, read_draft

log = logging.getLogger("omegahive.executor")

ACTION_ID = "approve_answer"
_CHUNK = 2900          # under Block Kit's 3000-character text limit
# A draft this short is shown in the reply too; anything longer is read from the link.
SHORT_CHARS, SHORT_LINES = 280, 4


class Slack(Protocol):
    def post(self, channel: str, text: str, *, thread_ts: str | None = None,
             blocks: list[dict[str, Any]] | None = None) -> str: ...
    def update(self, channel: str, ts: str, text: str,
               blocks: list[dict[str, Any]]) -> None: ...


class Ops(Protocol):
    def answer_context(self, run: str, task: str) -> dict[str, Any]: ...
    def operate(self, operation: str, operation_id: str, params: Mapping[str, Any], *,
                surface: str = "cli", login: str | None = None,
                context: Mapping[str, Any] | None = None) -> dict[str, Any]: ...


class Refusal(Exception):
    pass


def _chunks(text: str) -> list[str]:
    out: list[str] = []
    rest = text
    while len(rest) > _CHUNK:
        cut = rest.rfind("\n", 0, _CHUNK)
        cut = _CHUNK if cut <= 0 else cut + 1
        out.append(rest[:cut])
        rest = rest[cut:]
    out.append(rest)
    return out


def operation_id(channel: str, reply_ts: str, approver: str) -> str:
    digest = hashlib.sha256(f"{channel}:{reply_ts}:{approver}".encode()).hexdigest()
    return f"slack-{digest[:32]}"


class Executor:
    def __init__(
        self,
        slack: Slack,
        ops: Ops,
        store: ProposalStore,
        council: Mapping[str, Mapping[str, str]],
        *,
        approver: str,
        team: str | None,
        threads: Callable[[], Mapping[str, Mapping[str, str]]],
        pending: Path,
        clone: Path,
        link_base: str | None = None,
    ) -> None:
        self._slack = slack
        self._ops = ops
        self._store = store
        self._council = dict(council)
        self._approver = approver
        self._team = team
        self._threads = threads
        self._pending = pending
        self._clone = clone
        self._link_base = link_base

    # --- publication -----------------------------------------------------------------------

    def on_message(self, event: Mapping[str, Any]) -> None:
        """A message event from a council channel. Only a new, unedited post that is a
        publication request is considered; everything else is ignored."""
        # A seat's post may arrive as a bot_message (a gateway that sets a per-seat name or
        # icon); any other subtype is an edit, a deletion or a system message.
        if event.get("type") != "message" or event.get("edited") \
                or event.get("subtype") not in (None, "bot_message"):
            return
        text = str(event.get("text") or "")
        if not text.startswith(TITLE):
            return
        channel, ts = str(event.get("channel")), str(event.get("ts"))
        thread_ts = event.get("thread_ts")
        try:
            request = parse_request(text)
            entry = self._entry(request.run, channel)
            if not event.get("user"):
                raise Refusal("cannot tell which Slack user posted this (a bot message with "
                              "no user); only the project's author seat may request "
                              "publication")
            if event.get("user") != entry["author"]:
                raise Refusal("only the project's author seat may request publication")
            self._check_thread(request, channel, thread_ts)
            try:
                context = self._ops.answer_context(request.run, request.task)
            except Exception as exc:  # noqa: BLE001 — unavailable, said, never silent
                raise Refusal(f"the operation service did not answer ({exc}); post the "
                              "request again") from None
            self._check_open(request, context)
            draft = read_draft(self._clone, request.draft)
        except (RequestError, Refusal) as exc:
            if thread_ts:
                self._say(channel, str(thread_ts), f"Publication request refused: {exc}")
            log.info("publication request %s/%s refused: %s", channel, ts, exc)
            return
        key = self._store.save(channel, ts, {
            "run": request.run, "task": request.task, "question_seq": request.question_seq,
            "owner": context["owner"], "author": entry["author"], "channel": channel,
            "thread_ts": thread_ts, "request_ts": ts, "answer": draft.answer,
            "draft": request.draft, "draft_digest": draft.digest,
            "created_at": time.time(),
        })
        if key is None:
            return          # this request was already handled (a redelivered event)
        reply_ts = self._slack.post(channel, self._fallback(request), thread_ts=str(thread_ts),
                                    blocks=self._blocks(request, draft.answer,
                                                        entry["author"], key))
        self._store.bind_reply(key, channel, reply_ts)

    def _entry(self, run: str, channel: str) -> Mapping[str, str]:
        entry = self._council.get(run)
        if entry is None or entry["channel"] != channel:
            raise Refusal(f"run '{run}' is not mapped to this channel")
        return entry

    def _check_thread(self, request: Request, channel: str, thread_ts: object) -> None:
        thread = self._threads().get(f"{request.run}/{request.task}")
        if not thread or thread.get("channel") != channel or thread.get("ts") != thread_ts:
            raise Refusal(f"this is not the council thread for {request.run}/{request.task}")

    @staticmethod
    def _check_open(request: Request, context: Mapping[str, Any]) -> None:
        if context.get("status") != "blocked":
            raise Refusal(f"the task is {context.get('status')}, not blocked on a question")
        if context.get("latest_question_seq") != request.question_seq:
            raise Refusal(f"question {request.question_seq} is not the task's latest "
                          f"({context.get('latest_question_seq')})")
        if context.get("answered"):
            raise Refusal(f"question {request.question_seq} already has a recorded answer")

    @staticmethod
    def _fallback(request: Request) -> str:
        return (f"Proposed answer for {request.run}/{request.task}, question "
                f"{request.question_seq}; approve with the button.")

    def _draft_link(self, draft: str) -> str:
        if self._link_base:
            href = f"{self._link_base.rstrip('/')}/{urllib.parse.quote(draft)}"
            return f"<{href}|{_esc(draft)}>"
        return f"`{_esc(draft)}`"

    def _header(self, draft: str) -> dict[str, Any]:
        # The request right above names the run, task and question; this adds only what
        # the click does.
        return {"type": "section", "text": {"type": "mrkdwn", "text": (
            f"{self._draft_link(draft)}: Approve commits this draft to the order and nudges "
            "the worker.")}}

    def _answer_blocks(self, answer: str) -> list[dict[str, Any]]:
        if len(answer) > SHORT_CHARS or answer.count("\n") >= SHORT_LINES:
            return []
        return [{"type": "section", "text": {"type": "plain_text", "text": chunk,
                                             "emoji": False}} for chunk in _chunks(answer)]

    def _blocks(self, request: Request, answer: str, author: str,
                key: str) -> list[dict[str, Any]]:
        return [self._header(request.draft), *self._answer_blocks(answer),
                {"type": "actions", "elements": [{
                    "type": "button", "action_id": ACTION_ID, "style": "primary",
                    "text": {"type": "plain_text", "text": "Approve"}, "value": key}]}]

    # --- approval --------------------------------------------------------------------------

    def on_block_action(self, payload: Mapping[str, Any]) -> None:
        """A button click, already acknowledged to Slack."""
        actions = payload.get("actions") or []
        if not actions or actions[0].get("action_id") != ACTION_ID:
            return
        action = actions[0]
        container = payload.get("container") or {}
        channel = str(container.get("channel_id") or (payload.get("channel") or {}).get("id"))
        reply_ts = str(container.get("message_ts") or "")
        user = str((payload.get("user") or {}).get("id") or "")
        proposal = self._store.by_reply(channel, reply_ts)
        try:
            if user != self._approver:
                raise Refusal("only the hive's approver may approve an answer")
            team = (payload.get("team") or {}).get("id")
            if self._team and team != self._team:
                raise Refusal("this approval came from another Slack workspace")
            held = self._pending / f"{operation_id(channel, reply_ts, user)}.json"
            if held.exists():
                # An approval whose outcome is not yet known (the service did not answer):
                # the re-click repeats that same operation, never the checks a changed
                # draft or task would now fail; the service replays or reconciles it.
                self._run(json.loads(held.read_text()))
                return
            if proposal is None:
                raise Refusal("this reply has no stored proposal; request publication again")
            entry = self._entry(proposal["run"], channel)
            if proposal.get("author") != entry["author"]:
                raise Refusal("the proposal was not requested by the project's author seat")
            if action.get("value") != proposal["key"]:
                raise Refusal("the button does not match its proposal")
            if self._store.latest_for(proposal["run"], proposal["task"],
                                      proposal["question_seq"]) != proposal["key"]:
                self._close(proposal, "superseded by a newer proposal; nothing recorded")
                raise Refusal("a newer proposal for this question supersedes this one")
            try:
                context = self._ops.answer_context(proposal["run"], proposal["task"])
            except Exception as exc:  # noqa: BLE001 — unavailable, said, never silent
                raise Refusal(f"the operation service did not answer ({exc}); click "
                              "Approve again") from None
            if context.get("owner") != proposal["owner"]:
                raise Refusal(f"the task's worker changed ({proposal['owner']} → "
                              f"{context.get('owner')}); request publication again")
            if context.get("latest_question_seq") != proposal["question_seq"]:
                self._close(proposal, "a newer question was asked; nothing recorded")
                raise Refusal("a newer question has been asked since this proposal")
            try:
                now = read_draft(self._clone, proposal["draft"]).digest
            except RequestError as exc:
                now = f"unreadable ({exc})"
            if now != proposal["draft_digest"]:
                self._close(proposal, "the draft changed after this request; nothing recorded")
                raise Refusal("the draft changed after this request; ask the seat to request "
                              "publication again")
        except Refusal as exc:
            where = proposal.get("thread_ts") if proposal else None
            if where:
                self._say(channel, str(where), f"Approval refused: {exc}")
            log.info("approval on %s/%s by %s refused: %s", channel, reply_ts, user, exc)
            return
        op = operation_id(channel, reply_ts, user)
        job = {"operation": "answer", "operation_id": op, "proposal": proposal,
               "approver": user, "context": {
                   "slack_channel": channel, "reply_ts": reply_ts,
                   "action_ts": action.get("action_ts"), "proposal": proposal["key"],
                   "request_ts": proposal["request_ts"], "author": proposal["author"],
                   "executor": "slack-approval-executor"}}
        self._hold(op, job)
        self._run(job)

    def recover(self) -> int:
        """Send every operation still held from before a restart again, under its ID."""
        count = 0
        for path in sorted(self._pending.glob("*.json")) if self._pending.exists() else []:
            try:
                job = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            log.info("resuming held operation %s", job.get("operation_id"))
            self._run(job)
            count += 1
        return count

    def _hold(self, op: str, job: Mapping[str, Any]) -> None:
        self._pending.mkdir(parents=True, exist_ok=True)
        tmp = self._pending / f".{op}.tmp"
        tmp.write_text(json.dumps(job))
        tmp.replace(self._pending / f"{op}.json")

    def _run(self, job: Mapping[str, Any]) -> None:
        proposal, op, user = job["proposal"], job["operation_id"], job["approver"]
        held = self._pending / f"{op}.json"
        params = {"run": proposal["run"], "task": proposal["task"],
                  "question_seq": proposal["question_seq"], "text": proposal["answer"],
                  "expected_owner": proposal["owner"]}
        try:
            receipt = self._ops.operate("answer", op, params, surface="slack", login=user,
                                        context=job["context"])
        except Exception as exc:  # noqa: BLE001 — said in the thread, never silent
            # Whether the service received it is unknown. It stays held: a second click,
            # or a restart, repeats the same operation id, which the service replays or
            # reconciles.
            self._say(proposal["channel"], str(proposal["thread_ts"]),
                      f"The operation service did not answer ({exc}). Whether the answer was "
                      "recorded is not known; click Approve again, which repeats the same "
                      "operation.")
            return
        outcome, recorded = self._outcome(receipt)
        if recorded and NUDGE_NOTE in (receipt.get("notes") or []):
            outcome += " " + self._recover_nudge(op, proposal, user, job["context"])
        if recorded:
            outcome += " Continuation not yet observed."
        held.unlink(missing_ok=True)      # the receipt holds the truth from here on
        self._close(proposal, f"Approved by <@{user}>. {outcome}")
        self._say(proposal["channel"], str(proposal["thread_ts"]), outcome)

    def _recover_nudge(self, op: str, proposal: Mapping[str, Any], user: str,
                       context: Mapping[str, Any]) -> str:
        try:
            again = self._ops.operate("answer_nudge", f"{op}.recovery",
                                      {"run": proposal["run"], "task": proposal["task"],
                                       "answer_operation": op},
                                      surface="slack", login=user, context=context)
        except Exception as exc:  # noqa: BLE001
            return f"The recovery nudge could not be requested: {exc}."
        sent = bool(again.get("commands"))
        if again.get("status") == "done" and sent \
                and NUDGE_NOTE not in (again.get("notes") or []):
            return "The one recovery nudge was sent and confirmed."
        if again.get("status") == "done" and not sent:
            return f"No recovery nudge was needed: {again.get('message', '')}."
        return (f"The one recovery nudge: {again.get('status')} — "
                f"{again.get('message', '')}.")

    @staticmethod
    def _outcome(receipt: Mapping[str, Any]) -> tuple[str, bool]:
        """What the receipt shows, from the service's own fields (status, answer_landed,
        reconciled), never from a command's printed words."""
        status, message = receipt.get("status"), str(receipt.get("message") or "")
        landed, sha = receipt.get("answer_landed"), receipt.get("answer_sha")
        commit = f" in commit {str(sha)[:12]}" if sha else ""
        if status == "done":
            if receipt.get("reconciled") == "recorded":
                return (f"Answer recorded{commit}; whether the worker was nudged is not "
                        "known.", True)
            if NUDGE_NOTE in (receipt.get("notes") or []):
                return f"Answer recorded{commit}, nudge unconfirmed.", True
            return f"Answer recorded{commit}, nudge confirmed.", True
        if status == "failed" and landed == "hub":
            return f"Answer recorded{commit}, nudge impossible: {message}", True
        if status == "failed" and landed == "local":
            return (f"The answer is in the operator workspace but not on the hub; settle it "
                    f"there before anything else: {message}", False)
        if status == "failed" and landed == "no":
            return f"Failed before recording; nothing recorded: {message}", False
        if status in ("failed", "unknown"):
            return f"Outcome unknown: {message}", False
        return f"Refused: {message}", False

    def _say(self, channel: str, thread_ts: str, text: str) -> None:
        """A thread post that cannot take the executor down; the receipt is the record."""
        try:
            self._slack.post(channel, text, thread_ts=thread_ts)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not post to %s/%s: %s", channel, thread_ts, exc)

    def _close(self, proposal: Mapping[str, Any], status: str) -> None:
        """Replace the reply's button with its outcome; the answer text stays as shown."""
        request = Request(proposal["run"], proposal["task"], proposal["question_seq"],
                          proposal["draft"])
        blocks = [self._header(proposal["draft"]), *self._answer_blocks(proposal["answer"]),
                  {"type": "context", "elements": [{"type": "mrkdwn", "text": status[:2900]}]}]
        try:
            self._slack.update(proposal["channel"], proposal["reply_ts"],
                               self._fallback(request), blocks)
        except Exception as exc:  # noqa: BLE001 — the server-side checks stay authoritative
            log.warning("could not update reply %s: %s", proposal.get("reply_ts"), exc)
