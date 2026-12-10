"""The approval executor's decisions: who may request, who may approve, what is recorded,
and what is reported (M3 disposition C1, C3, C4, C6)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from omegahive.executor.core import ACTION_ID, Executor, operation_id
from omegahive.executor.proposals import ProposalStore
from omegahive.executor.request import render_request
from omegahive.operations import NUDGE_NOTE

CHANNEL, AUTHOR, APPROVER, TEAM = "C0AGIMAZE1", "U0FABLE01", "U0CASSIO1", "T0HIVE001"
THREAD = "1800000000.000001"
COUNCIL = {"agimaze": {"channel": CHANNEL, "author": AUTHOR}}


class FakeSlack:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self._n = 0

    def post(self, channel, text, *, thread_ts=None, blocks=None):
        self._n += 1
        ts = f"1900000000.{self._n:06d}"
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts,
                           "blocks": blocks, "ts": ts})
        return ts

    def update(self, channel, ts, text, blocks):
        self.updates.append({"channel": channel, "ts": ts, "text": text, "blocks": blocks})


class FakeOps:
    def __init__(self) -> None:
        self.context = {"status": "blocked", "owner": "w-t1", "latest_question_seq": 7,
                        "answered": False}
        self.calls: list[dict[str, Any]] = []
        self.receipts: dict[str, dict[str, Any]] = {}
        self.answer_receipt: dict[str, Any] = {"status": "done", "notes": [],
                                               "answer_sha": "a" * 40, "answer_landed": "hub",
                                               "message": "done"}
        self.nudge_receipt: dict[str, Any] = {"status": "done", "notes": [], "message": "done",
                                              "commands": [{"exit_status": 0}]}

    def answer_context(self, run, task):
        return dict(self.context)

    def operate(self, operation, operation_id, params, *, surface="cli", login=None,
                context=None):
        self.calls.append({"operation": operation, "operation_id": operation_id,
                           "params": dict(params), "surface": surface, "login": login,
                           "context": dict(context or {})})
        if operation_id in self.receipts:
            return {**self.receipts[operation_id], "replayed": True}
        receipt = dict(self.answer_receipt if operation == "answer" else self.nudge_receipt)
        self.receipts[operation_id] = receipt
        return receipt


@pytest.fixture
def rig(tmp_path):
    slack, ops = FakeSlack(), FakeOps()
    store = ProposalStore(tmp_path / "proposals")
    threads = {"agimaze/t1": {"channel": CHANNEL, "ts": THREAD}}
    clone = tmp_path / "clone"
    (clone / DRAFTS).mkdir(parents=True)
    ex = Executor(slack, ops, store, COUNCIL, approver=APPROVER, team=TEAM,
                  threads=lambda: threads, pending=tmp_path / "pending", clone=clone)
    ex.clone = clone  # type: ignore[attr-defined]
    ex.slack, ex.ops, ex.store, ex.tmp = slack, ops, store, tmp_path  # type: ignore[attr-defined]
    return ex


def escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


DRAFTS = "projects/agi-maze-poc/council/drafts"


def request(rig, answer="Use event time.", *, ts="1850000000.000001", user=AUTHOR,
            seq=7, thread=THREAD, draft=None, **extra):
    draft = draft or f"{DRAFTS}/answer-{ts}.md"
    (rig.clone / draft).write_text(answer)
    event = {"type": "message", "channel": CHANNEL, "user": user, "ts": ts,
             "thread_ts": thread, "text": escape(render_request("agimaze", "t1", seq, draft)),
             **extra}
    rig.on_message(event)
    return rig.slack.posts[-1] if rig.slack.posts else None


def click(rig, reply, *, user=APPROVER, team=TEAM, value=None):
    rig.on_block_action({
        "type": "block_actions", "user": {"id": user}, "team": {"id": team},
        "container": {"channel_id": reply["channel"], "message_ts": reply["ts"]},
        "actions": [{"action_id": ACTION_ID, "action_ts": "1.5",
                     "value": value if value is not None
                     else reply["blocks"][-1]["elements"][0]["value"]}]})


def shown(reply) -> str:
    return "".join(b["text"]["text"] for b in reply["blocks"]
                   if b["type"] == "section" and b["text"]["type"] == "plain_text")


# --- publication -----------------------------------------------------------------------------

@pytest.mark.parametrize(("change", "why"), [
    ({"user": "U0SOMEONE"}, "author seat"),
    ({"thread": "1800000000.999999"}, "not the council thread"),
    ({"seq": 6}, "not the task's latest"),
])
def test_a_request_outside_its_bounds_is_refused_in_the_thread(rig, change, why):
    request(rig, **change)
    assert len(rig.slack.posts) == 1 and why in rig.slack.posts[0]["text"]
    assert rig.slack.posts[0]["blocks"] is None


def test_a_request_for_an_answered_question_is_refused(rig):
    rig.ops.context["answered"] = True
    request(rig)
    assert "already has a recorded answer" in rig.slack.posts[0]["text"]


@pytest.mark.parametrize("extra", [{"subtype": "message_changed"}, {"edited": {"ts": "1"}},
                                   {"text": "an ordinary reply"}])
def test_edits_and_ordinary_messages_are_ignored(rig, extra):
    request(rig, **extra)
    assert rig.slack.posts == []


def test_a_redelivered_request_gets_one_reply(rig):
    request(rig)
    request(rig)
    assert len(rig.slack.posts) == 1


# --- approval --------------------------------------------------------------------------------

def test_approval_records_the_proposal_text_through_the_slack_surface(rig):
    answer = "Exact &lt; text\n  indented"   # short: shown in full
    reply = request(rig, answer)
    click(rig, reply)
    ((call,),) = [rig.ops.calls]
    assert call["operation"] == "answer" and call["surface"] == "slack"
    assert call["login"] == APPROVER
    assert call["params"] == {"run": "agimaze", "task": "t1", "question_seq": 7,
                              "text": answer, "expected_owner": "w-t1"}
    assert call["operation_id"] == operation_id(CHANNEL, reply["ts"], APPROVER)
    assert call["context"]["reply_ts"] == reply["ts"]
    outcome = rig.slack.posts[-1]["text"]
    assert "Answer recorded in commit aaaaaaaaaaaa, nudge confirmed." in outcome
    assert "Continuation not yet observed." in outcome
    (update,) = rig.slack.updates
    assert update["ts"] == reply["ts"] and shown(update) == answer
    assert update["blocks"][-1]["type"] == "context"          # the button is gone


def test_a_second_click_is_the_same_operation(rig):
    reply = request(rig)
    click(rig, reply)
    click(rig, reply)
    assert {c["operation_id"] for c in rig.ops.calls} == {
        operation_id(CHANNEL, reply["ts"], APPROVER)}


@pytest.mark.parametrize(("kw", "why"), [
    ({"user": AUTHOR}, "approver"),
    ({"team": "T0OTHER01"}, "another Slack workspace"),
    ({"value": "C0AGIMAZE1-0.0"}, "does not match"),
])
def test_an_approval_outside_its_bounds_records_nothing(rig, kw, why):
    reply = request(rig)
    click(rig, reply, **kw)
    assert rig.ops.calls == [] and why in rig.slack.posts[-1]["text"]


def test_a_click_on_a_reply_without_a_proposal_is_refused(rig):
    reply = request(rig)
    (rig.tmp / "proposals" / "by-reply" / f"{CHANNEL}-{reply['ts']}").unlink()
    click(rig, reply)
    assert rig.ops.calls == []


def test_a_superseded_proposal_cannot_be_approved(rig):
    old = request(rig, "first draft", ts="1850000000.000001")
    new = request(rig, "second draft", ts="1850000000.000002")
    click(rig, old)
    assert rig.ops.calls == [] and "newer proposal" in rig.slack.posts[-1]["text"]
    click(rig, new)
    assert rig.ops.calls[-1]["params"]["text"] == "second draft"


@pytest.mark.parametrize(("context", "why"), [
    ({"owner": "w-new"}, "worker changed"),
    ({"latest_question_seq": 8}, "newer question"),
])
def test_a_changed_target_between_proposal_and_click_is_refused(rig, context, why):
    reply = request(rig)
    rig.ops.context.update(context)
    click(rig, reply)
    assert rig.ops.calls == [] and why in rig.slack.posts[-1]["text"]


# --- outcomes --------------------------------------------------------------------------------

def test_an_unconfirmed_nudge_gets_the_one_recovery(rig):
    rig.ops.answer_receipt = {"status": "done", "notes": [NUDGE_NOTE], "answer_landed": "hub",
                              "answer_sha": "b" * 40, "message": "done"}
    reply = request(rig)
    click(rig, reply)
    answer_call, nudge_call = rig.ops.calls
    assert nudge_call["operation"] == "answer_nudge"
    assert nudge_call["operation_id"] == answer_call["operation_id"] + ".recovery"
    assert nudge_call["params"]["answer_operation"] == answer_call["operation_id"]
    outcome = rig.slack.posts[-1]["text"]
    assert "nudge unconfirmed" in outcome and "recovery nudge was sent and confirmed" in outcome


@pytest.mark.parametrize(("receipt", "says", "recorded"), [
    ({"status": "refused", "message": "a newer question"}, "Refused: a newer question", False),
    ({"status": "failed", "message": "no window", "answer_sha": "c" * 40,
      "answer_landed": "hub"}, "nudge impossible", True),
    ({"status": "failed", "message": "push failed", "answer_landed": "no"},
     "nothing recorded", False),
    ({"status": "failed", "message": "rebase failed", "answer_landed": "local"},
     "not on the hub", False),
    ({"status": "failed", "message": "hub unreadable", "answer_landed": "unknown"},
     "Outcome unknown", False),
    ({"status": "unknown", "message": "check the hub"}, "Outcome unknown", False),
])
def test_each_outcome_is_reported_once(rig, receipt, says, recorded):
    rig.ops.answer_receipt = receipt
    reply = request(rig)
    click(rig, reply)
    outcome = rig.slack.posts[-1]["text"]
    assert says in outcome
    assert ("Continuation not yet observed" in outcome) is recorded


def test_a_held_operation_is_sent_again_after_a_restart(rig):
    """The executor died between holding the approval and reporting it."""
    reply = request(rig)
    real = rig._run
    rig._run = lambda job: None                           # dies right after holding
    click(rig, reply)
    rig._run = real
    assert len(list((rig.tmp / "pending").glob("*.json"))) == 1
    assert rig.ops.calls == []
    assert rig.recover() == 1
    assert rig.ops.calls[-1]["operation_id"] == operation_id(CHANNEL, reply["ts"], APPROVER)
    assert list((rig.tmp / "pending").glob("*.json")) == []


# --- review fixes ----------------------------------------------------------------------------

def test_the_answer_shown_is_the_answer_recorded(rig):
    reply = request(rig, "   one indented line   ")
    assert shown(reply) == "one indented line"
    saved = json.loads(next((rig.tmp / "proposals").glob("*.json")).read_text())
    assert saved["answer"] == "one indented line" and saved["owner"] == "w-t1"
    click(rig, reply)
    assert rig.ops.calls[0]["params"]["text"] == "one indented line"


def test_a_reconciled_answer_does_not_claim_its_nudge(rig):
    rig.ops.answer_receipt = {"status": "done", "notes": [NUDGE_NOTE], "answer_landed": "hub",
                              "answer_sha": "e" * 40, "reconciled": "recorded",
                              "replayed": True, "message": "recorded"}
    click(rig, request(rig))
    outcome = rig.slack.posts[-1]["text"]
    assert "nudge confirmed" not in outcome and "not known" in outcome
    assert rig.ops.calls[-1]["operation"] == "answer_nudge"


def test_a_skipped_recovery_is_reported_as_skipped(rig):
    rig.ops.answer_receipt = {"status": "done", "notes": [NUDGE_NOTE], "answer_landed": "hub",
                              "answer_sha": "b" * 40, "message": "done"}
    rig.ops.nudge_receipt = {"status": "done", "notes": [], "commands": [],
                             "message": "'t1' is already unblocked (in_progress); nothing sent"}
    click(rig, request(rig))
    outcome = rig.slack.posts[-1]["text"]
    assert "sent and confirmed" not in outcome and "already unblocked" in outcome


def test_an_unavailable_service_at_approval_is_said_and_stays_held(rig):
    reply = request(rig)

    def down(*a, **kw):
        raise RuntimeError("the operation service is not answering")
    rig.ops.operate = down  # type: ignore[assignment]
    click(rig, reply)
    assert "click Approve again" in rig.slack.posts[-1]["text"]
    assert len(list((rig.tmp / "pending").glob("*.json"))) == 1   # held for the re-click
    assert rig.slack.updates == []                        # the button stays


def test_an_unavailable_service_at_request_is_said(rig):
    def down(*a, **kw):
        raise RuntimeError("the operation service is not answering")
    rig.ops.answer_context = down  # type: ignore[assignment]
    request(rig)
    assert "post the request again" in rig.slack.posts[-1]["text"]


def test_a_failed_outcome_post_still_releases_the_held_operation(rig):
    reply = request(rig)
    post = rig.slack.post

    def flaky(channel, text, **kw):
        if text.startswith("Answer recorded"):
            raise RuntimeError("ratelimited")
        return post(channel, text, **kw)
    rig.slack.post = flaky  # type: ignore[method-assign]
    click(rig, reply)
    assert list((rig.tmp / "pending").glob("*.json")) == []


def test_a_bot_message_from_the_author_is_a_request(rig):
    reply = request(rig, subtype="bot_message", bot_id="B0FABLE01")
    assert reply is not None and reply["blocks"] is not None


def test_a_bot_message_without_a_user_is_refused_visibly(rig):
    (rig.clone / DRAFTS / "x.md").write_text("x")
    event = {"type": "message", "subtype": "bot_message", "bot_id": "B0FABLE01",
             "channel": CHANNEL, "ts": "1850000000.000009", "thread_ts": THREAD,
             "text": escape(render_request("agimaze", "t1", 7, f"{DRAFTS}/x.md"))}
    rig.on_message(event)
    assert "cannot tell which Slack user" in rig.slack.posts[-1]["text"]


# --- the draft --------------------------------------------------------------------------------

def test_the_reply_links_the_draft_and_repeats_nothing_the_request_said(rig):
    reply = request(rig, "Use event time.")
    head = reply["blocks"][0]["text"]["text"]
    assert f"{DRAFTS}/answer-1850000000.000001.md" in head
    assert "handoff" not in head and "question" not in head.lower() and "<@" not in head


def test_only_a_really_short_draft_is_shown_in_the_reply(rig):
    assert shown(request(rig, "Use event time.")) == "Use event time."
    long = "\n".join(f"line {i}" for i in range(20))
    assert shown(request(rig, long, ts="1850000000.000002")) == ""


def test_a_draft_edited_after_the_request_is_not_recorded(rig):
    reply = request(rig, "first version")
    (rig.clone / DRAFTS / "answer-1850000000.000001.md").write_text("edited later")
    click(rig, reply)
    assert rig.ops.calls == [] and "draft changed" in rig.slack.posts[-1]["text"]


def test_a_draft_outside_the_drafts_directory_is_refused_in_the_thread(rig):
    (rig.clone / "notes.md").write_text("x")
    event = {"type": "message", "channel": CHANNEL, "user": AUTHOR, "ts": "1850000000.000003",
             "thread_ts": THREAD, "text": render_request("agimaze", "t1", 7, "notes.md")}
    rig.on_message(event)
    assert "drafts" in rig.slack.posts[-1]["text"] and rig.slack.posts[-1]["blocks"] is None


def test_the_draft_link_is_encoded(rig):
    rig._link_base = "cursor://file/x"
    reply = request(rig, "y", draft=f"{DRAFTS}/my answer|ok.md")
    head = reply["blocks"][0]["text"]["text"]
    assert "my%20answer%7Cok.md|" in head


def test_a_reclick_after_the_service_did_not_answer_replays_the_held_operation(rig):
    reply = request(rig, "first")
    real = rig.ops.operate

    def down(*a, **kw):
        raise RuntimeError("timed out")
    rig.ops.operate = down  # type: ignore[assignment]
    click(rig, reply)
    assert len(list((rig.tmp / "pending").glob("*.json"))) == 1     # still held
    (rig.clone / DRAFTS / "answer-1850000000.000001.md").write_text("edited meanwhile")
    rig.ops.operate = real  # type: ignore[assignment]
    click(rig, reply)
    assert rig.ops.calls and rig.ops.calls[0]["params"]["text"] == "first"
    assert list((rig.tmp / "pending").glob("*.json")) == []
