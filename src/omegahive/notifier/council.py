"""Council routing: worker attention reaches the project's council channel.

A worker's question, a block that needs the council, and a submitted result report go to
the project's council channel in Slack, mentioning the project's author seat, so the seat
wakes without the operator relaying it. Which channel and which seat comes from the
deployment policy's `council` map (run ID -> channel ID and author's Slack user ID), never
from display names. This is delivery, not a record: the spine stays the only record of
what happened, and the private notifications channel keeps every notice it had before.

**One council thread per task.** The first attention event for a task opens a thread whose
root names the task and links its page and its private notification thread. Every later
notice for that task replies in it, and each new question, standalone block and new result
mentions the author seat again. The thread's `ts` is kept in the notifier state file under
`council.threads`, separate from the private thread map, and saved as soon as the root
exists, so a reply that fails and retries lands in the same thread.

**Questions and blocks.** `task.blocked` names the question's file, not the `question.asked`
event, so the two cannot be paired by reference. A block posted while the task has a
question with no recorded answer (no `task.reported{kind: answer}` for its sequence) is a
notice without a mention: the question already woke the seat. A block with no such
question wakes the seat itself. There is no timer waiting for a companion event.

**Results.** A submission means "ready for council review", never accepted. A ref already
seen for the task (the same path at the same commit, a short sha matching a full one) is a
replay and posts nothing; the same path at a different commit is a revision and wakes the
seat again.

**Cursors.** The router follows each mapped run with its own cursor under
`council.runs`, so a council failure neither re-sends nor holds a private notification.
First sight arms at head: history is never paged. A transient Slack failure raises out of
`poll_once`, holding the cursor at the last delivered event; the retry re-sends from there.
A permanent one (`not_in_channel`, `channel_not_found`, `invalid_auth`, ...) is posted as a
fault in the notifications channel, logged if that post fails too, and the cursor moves on.
Slack delivery is at-least-once here: a root or reply that Slack accepted but whose answer
was lost in transit is sent again.

**A lost thread.** When Slack says a thread's root is gone (`thread_not_found`,
`message_not_found`), one replacement thread is opened in the same channel, saying it
replaces a lost thread and linking the old one, and recorded for later events. A transient
failure never counts as a loss. If the replacement cannot be posted, that is a fault.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from ..events.envelope import Event
from ..port.wire import PortView
from .cursor import CursorStore
from .format import _mrkdwn_escape, _task_page_href
from .slack import SlackClient, SlackError

log = logging.getLogger("omegahive.notifier.council")

# Slack's words for "the thread root is not there any more".
_LOST_THREAD = frozenset({"thread_not_found", "message_not_found"})

# A question is quoted in full up to this many characters; the rest is on the task page.
_QUESTION_CHARS = 3000

TRIGGERS = frozenset({"question.asked", "task.reported", "task.blocked", "task.result_posted"})


class Reader(Protocol):
    def read(self, run_id: str, cursor: int | None, generation: int | None) -> PortView: ...


def _permalink(channel: str, ts: str) -> str:
    return f"https://slack.com/archives/{channel}/p{ts.replace('.', '')}"


def _same_commit(a: str, b: str) -> bool:
    """Two refs name the same report version: same path, and one sha is a prefix of the
    other (workers post short and full shas)."""
    path_a, _, sha_a = a.rpartition("@")
    path_b, _, sha_b = b.rpartition("@")
    if path_a != path_b or not sha_a or not sha_b:
        return a == b
    return sha_a.startswith(sha_b) or sha_b.startswith(sha_a)


class CouncilRouter:
    def __init__(
        self,
        reader: Reader,
        client: SlackClient,
        store: CursorStore,
        council: Mapping[str, Mapping[str, str]],
        *,
        notifications_channel: str,
        ui_base_url: str | None = None,
    ) -> None:
        self._reader = reader
        self._client = client
        self._store = store
        self._council = dict(council)
        self._notify = notifications_channel
        self._base = ui_base_url or None
        self._unmapped: set[str] = set()
        state = store.load_council()
        self._runs: dict[str, dict[str, Any]] = dict(state.get("runs") or {})
        self._threads: dict[str, dict[str, str]] = dict(state.get("threads") or {})
        self._results: dict[str, list[str]] = dict(state.get("results") or {})
        self._reported_unmapped: set[str] = set(state.get("unmapped") or [])
        self._faulted: dict[str, str] = dict(state.get("faulted") or {})

    # --- the loop ------------------------------------------------------------------------

    def watch_unmapped(self, runs: Iterable[str]) -> None:
        """Runs the notifier follows that have no council mapping: an attention event on
        one is reported once in the notifications channel, never routed elsewhere."""
        self._unmapped = {r for r in runs if r not in self._council}

    def poll_once(self) -> int:
        """Route every mapped run's new attention events. Returns how many were handled.
        A transient failure on one run leaves that run's cursor at the last event handled
        and does not hold up the others; the first such failure is raised after every run
        has had its turn, so the service logs it and the next tick retries."""
        handled = 0
        failure: Exception | None = None
        for run_id in sorted(self._council):
            try:
                handled += self._follow(run_id)
            except Exception as exc:  # noqa: BLE001 — re-raised below, after the other runs
                log.warning("council: run %s deferred: %s", run_id, exc)
                failure = failure or exc
        for run_id in sorted(self._unmapped - self._reported_unmapped):
            self._check_unmapped(run_id)
        if failure is not None:
            raise failure
        return handled

    def _follow(self, run_id: str) -> int:
        rc = self._runs.get(run_id)
        if rc is None:
            view = self._reader.read(run_id, None, None)
            self._runs[run_id] = {"cursor": view.cursor, "generation": view.generation}
            self._save()
            log.info("council: run %s armed at head %s", run_id, view.cursor)
            return 0
        view = self._reader.read(run_id, rc.get("cursor"), rc.get("generation"))
        if view.generation_mismatch:
            snap = self._reader.read(run_id, None, None)
            self._runs[run_id] = {"cursor": snap.cursor, "generation": snap.generation}
            self._save()
            return 0
        if not view.changed:
            return 0
        history: list[Event] | None = None
        handled = 0
        for event in sorted(view.events, key=lambda e: e.seq or 0):
            if event.event_type == "task.unblocked" and event.task_id:
                if history is None:
                    history = list(self._reader.read(run_id, None, None).events)
                self._relay_unblock(run_id, event, history)
                # Checkpointed like a trigger: a later failure in this poll must not post
                # the continuation again.
                self._runs[run_id] = {"cursor": event.seq, "generation": view.generation}
                self._save()
            elif self._is_trigger(event):
                if history is None:
                    history = list(self._reader.read(run_id, None, None).events)
                self._deliver(run_id, event, history)
                handled += 1
                # Saved per delivered trigger: a transient failure on the next one retries
                # from here, never re-sending this one.
                self._runs[run_id] = {"cursor": event.seq, "generation": view.generation}
                self._save()
        self._runs[run_id] = {"cursor": view.cursor, "generation": view.generation}
        self._save()
        return handled

    def _check_unmapped(self, run_id: str) -> None:
        rc = self._runs.get(f"unmapped:{run_id}")
        if rc is None:
            view = self._reader.read(run_id, None, None)
            self._runs[f"unmapped:{run_id}"] = {"cursor": view.cursor,
                                                "generation": view.generation}
            self._save()
            return
        view = self._reader.read(run_id, rc.get("cursor"), rc.get("generation"))
        if view.generation_mismatch:
            view = self._reader.read(run_id, None, None)
            self._runs[f"unmapped:{run_id}"] = {"cursor": view.cursor,
                                                "generation": view.generation}
            self._save()
            return
        if any(self._is_trigger(e) for e in view.events):
            self._fault(f"run `{_mrkdwn_escape(run_id)}` has worker attention but no council "
                        "mapping in deployment.json, so no council seat was told. Its "
                        "private notifications are unaffected.")
            self._reported_unmapped.add(run_id)
        self._runs[f"unmapped:{run_id}"] = {"cursor": view.cursor,
                                            "generation": view.generation}
        self._save()

    @staticmethod
    def _is_trigger(e: Event) -> bool:
        if e.event_type not in TRIGGERS or not e.task_id:
            return False
        if e.event_type == "task.reported":
            return e.payload.get("kind") == "question"
        return True

    # --- one event -----------------------------------------------------------------------

    def _deliver(self, run_id: str, e: Event, history: list[Event]) -> None:
        self._pending_results: tuple[str, list[str]] | None = None
        text, wake = self._notice(run_id, e, history)
        if text is None:
            return
        entry = self._council[run_id]
        if wake:
            text = f"<@{entry['author']}> {text}"
        try:
            self._reply(run_id, e.task_id or "", text)
            if self._faulted.pop(run_id, None) is not None:
                self._save()
        except SlackError as exc:
            if not exc.permanent:
                raise
            code = exc.code or "error"
            if self._faulted.get(run_id) == code:
                log.warning("council: %s/%s event %s not posted (%s, already reported)",
                            run_id, e.task_id, e.seq, code)
            else:
                self._faulted[run_id] = code
                self._save()
                self._fault(f"could not post to the council channel for `{_mrkdwn_escape(run_id)}`"
                        f" · `{_mrkdwn_escape(e.task_id or '')}` (event {e.seq}): "
                        f"{_mrkdwn_escape(str(exc))}. The seat was not told; the private "
                        "notification stands. Further failures of this kind for this run "
                        "are logged, not posted, until a council post succeeds again.")
        # Delivered, or permanently undeliverable and reported: either way the ref is
        # handled. A transient failure raised above, so the retry still sees it as new.
        if self._pending_results is not None:
            key, refs = self._pending_results
            self._results[key] = refs
            self._save()

    def _notice(self, run_id: str, e: Event, history: list[Event]) -> tuple[str | None, bool]:
        esc = _mrkdwn_escape
        who = esc(e.actor.id)
        if e.event_type in ("question.asked", "task.reported"):
            body = str(e.payload.get("text") or e.payload.get("ref") or "")
            if len(body) > _QUESTION_CHARS:
                body = body[:_QUESTION_CHARS] + " … (the rest is on the task page)"
            quoted = "\n".join(f"> {esc(line)}" for line in body.splitlines()) or "> (no text)"
            return f"❓ *Question* from {who} (event {e.seq}):\n{quoted}", True
        if e.event_type == "task.blocked":
            reason = esc(str(e.payload.get("reason") or "no reason given"))
            ref = e.payload.get("ref_report")
            tail = f" · `{esc(str(ref))}`" if ref else ""
            waiting = self._unanswered_question(e, history)
            if waiting is not None:
                return (f"⛔ Blocked, waiting on question {waiting}: {reason}{tail}", False)
            return f"⛔ *Blocked* (no open question): {reason}{tail}", True
        refs = [str(r.get("ref")) for r in (e.payload.get("artifact_refs") or [])
                if isinstance(r, dict) and r.get("ref")]
        if not refs:
            return (f"📄 *Result submitted* by {who} with no report reference (event "
                    f"{e.seq}), ready for council review. This is a submission, not an "
                    "acceptance.", True)
        key = f"{run_id}/{e.task_id}"
        seen = self._results.get(key, [])
        new = [r for r in refs if not any(_same_commit(r, s) for s in seen)]
        if not new:
            return None, False
        self._pending_results = (key, [*seen, *new])
        listed = ", ".join(f"`{esc(r)}`" for r in new)
        revised = " (revised)" if seen else ""
        return (f"📄 *Result submitted{revised}*, ready for council review: {listed}. "
                "This is a submission, not an acceptance.", True)

    def _relay_unblock(self, run_id: str, e: Event, history: list[Event]) -> None:
        """Continuation evidence, posted only when it is tied to an answered question: the
        unblock names the question, that question has a recorded answer, and the worker
        that unblocked is the worker that asked (worker IDs are never reused, so this is
        the same execution). Anything else is not credited and posts nothing; the thread
        then still reads "continuation not yet observed"."""
        seq = e.payload.get("question_seq")
        thread = self._threads.get(f"{run_id}/{e.task_id}")
        entry = self._council.get(run_id)
        # Only into the run's current council: a thread recorded in a channel the run no
        # longer maps to is not followed.
        if not isinstance(seq, int) or thread is None or entry is None \
                or thread.get("channel") != entry["channel"]:
            return
        before = [h for h in history if h.task_id == e.task_id and (h.seq or 0) < (e.seq or 0)]
        asked = next((h for h in before if h.seq == seq and h.event_type == "question.asked"),
                     None)
        answer = any(h.event_type == "task.reported" and h.payload.get("kind") == "answer"
                     and h.payload.get("question_seq") == seq for h in before)
        if asked is None or not answer or asked.actor.id != e.actor.id:
            return
        text = (f"▶ {_mrkdwn_escape(e.actor.id)} took up the answer to question {seq} and "
                f"continued (event {e.seq}). This shows the handoff worked, not that the "
                "task is done.")
        try:
            self._client.post(text, thread_ts=thread["ts"], channel=thread["channel"])
        except SlackError as exc:
            if not exc.permanent:
                raise
            log.warning("council: continuation for %s/%s not posted: %s",
                        run_id, e.task_id, exc)

    @staticmethod
    def _unanswered_question(block: Event, history: list[Event]) -> int | None:
        before = [h for h in history if h.task_id == block.task_id
                  and (h.seq or 0) < (block.seq or 0)]
        asked = [h.seq or 0 for h in before if h.event_type == "question.asked"]
        if not asked:
            return None
        latest = max(asked)
        for h in before:
            if h.event_type != "task.reported" or h.payload.get("kind") != "answer":
                continue
            named = h.payload.get("question_seq")
            # An answer recorded without its question (hive-answer could not read the
            # spine) answers the newest question asked before it.
            if named == latest or (named is None and (h.seq or 0) > latest):
                return None
        return latest

    # --- threads -------------------------------------------------------------------------

    def _reply(self, run_id: str, task_id: str, text: str) -> None:
        channel = self._council[run_id]["channel"]
        thread = self._thread(run_id, task_id)
        try:
            self._client.post(text, thread_ts=thread, channel=channel)
        except SlackError as exc:
            if exc.code not in _LOST_THREAD:
                raise
            log.warning("council: thread %s for %s/%s is gone; opening one replacement",
                        thread, run_id, task_id)
            thread = self._thread(run_id, task_id, replacing=thread)
            self._client.post(text, thread_ts=thread, channel=channel)

    def _thread(self, run_id: str, task_id: str, replacing: str | None = None) -> str:
        key = f"{run_id}/{task_id}"
        entry = self._council[run_id]
        known = self._threads.get(key)
        if known and known.get("channel") == entry["channel"] and replacing is None:
            return known["ts"]
        root = self._root_text(run_id, task_id, entry["channel"], replacing)
        ts = self._client.post(root, channel=entry["channel"])
        self._threads[key] = {"channel": entry["channel"], "ts": ts}
        self._save()
        return ts

    def _root_text(self, run_id: str, task_id: str, channel: str, replacing: str | None) -> str:
        esc = _mrkdwn_escape
        task = (f"<{esc(_task_page_href(self._base, run_id, task_id))}|{esc(task_id)}>"
                if self._base else f"`{esc(task_id)}`")
        lines = [f"🧵 *Council task thread* · {task} · run `{esc(run_id)}`"]
        if replacing:
            lines.append(f"This replaces a lost task thread: {_permalink(channel, replacing)}")
        private = self._store.load_threads().get(f"{run_id}/{task_id}")
        if private:
            lines.append(f"Notifications: {_permalink(self._notify, private)}")
        lines.append("Questions, blocks and result reports for this task land here.")
        return "\n".join(lines)

    # --- faults and state ----------------------------------------------------------------

    def _fault(self, text: str) -> None:
        try:
            self._client.post(f"⚠ council routing: {text}", channel=self._notify)
        except SlackError as exc:
            log.error("council routing fault could not be posted (%s): %s", exc, text)

    def _save(self) -> None:
        self._store.save_council({
            "runs": self._runs, "threads": self._threads, "results": self._results,
            "unmapped": sorted(self._reported_unmapped), "faulted": self._faulted,
        })


def router_from_policy(
    reader: Reader,
    client: SlackClient,
    store: CursorStore,
    policy: Mapping[str, Any],
    *,
    notifications_channel: str,
    ui_base_url: str | None,
) -> CouncilRouter | None:
    """A router when the policy maps at least one run; None means no council routing."""
    council = policy.get("council") or {}
    if not council:
        return None
    return CouncilRouter(reader, client, store, council,
                         notifications_channel=notifications_channel, ui_base_url=ui_base_url)

