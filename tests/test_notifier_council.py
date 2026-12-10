"""Council routing: worker attention reaches the project's council channel, one thread per
task, mentioning the author seat (M3 council-worker handoff brief, section 1).

The router reads the spine with its own cursors, posts through a fake `urlopen`, and keeps
its state under the notifier state file's `council` key. Nothing here touches the private
notifications path except the fault posts the brief sends there.
"""

from __future__ import annotations

import io
import json
import logging
from uuid import uuid4

import pytest

from omegahive.events.envelope import Actor, Event
from omegahive.notifier import CursorStore, RunCursor, SlackClient, SlackError
from omegahive.notifier.council import CouncilRouter
from omegahive.port import PortView

TOKEN = "xoxb-000000000000-SECRET-token-value"
NOTIFY = "C0NOTIFY01"
BASE = "https://beastie.example.ts.net:8444/omegahive"
COUNCIL = {
    "agimaze": {"channel": "C0AGIMAZE1", "author": "U0FABLE001"},
    "omegahive": {"channel": "C0OMEGA001", "author": "U0ASTRA001"},
}
SHA1 = "a1" * 20
SHA2 = "b2" * 20


def _ev(seq, event_type, payload, task="t1", run="agimaze", actor="sess-t1-1209",
        role="worker") -> Event:
    return Event(event_id=uuid4(), run_id=run, logical_ts=seq,
                 actor=Actor(role=role, id=actor), event_type=event_type,
                 task_id=task, payload=payload, seq=seq)


def question(seq, text="Which maze size?", **kw):
    return _ev(seq, "question.asked", {"text": text}, **kw)


def blocked(seq, reason="needs a decision", **kw):
    return _ev(seq, "task.blocked", {"reason": reason, "needs": "decision"}, **kw)


def answered(seq, question_seq, **kw):
    return _ev(seq, "task.reported", {"kind": "answer", "ref": "o.md@x",
                                      "question_seq": question_seq},
               role="human", actor="operator", **kw)


def result(seq, ref=f"projects/agi-maze-poc/reports/r.md@{SHA1}", **kw):
    return _ev(seq, "task.result_posted",
               {"artifact_refs": [{"ref": ref, "quality": "ok"}]}, **kw)


class FakeSlack:
    def __init__(self, replies=None):
        self.requests: list[dict] = []
        self.replies = list(replies or [])
        self.n = 0

    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        self.requests.append(body)
        reply = self.replies.pop(0) if self.replies else None
        if reply is None:
            self.n += 1
            reply = {"ok": True, "ts": f"1800000000.{self.n:06d}"}
        return io.BytesIO(json.dumps(reply).encode())

    def to(self, channel):
        return [b for b in self.requests if b["channel"] == channel]


class Spine:
    """(cursor, head] per run, like the port."""

    def __init__(self, events=()):
        self.events: list[Event] = list(events)

    def add(self, *events):
        self.events.extend(events)

    def read(self, run_id, cursor=None, generation=None):
        mine = sorted((e for e in self.events if e.run_id == run_id), key=lambda e: e.seq)
        head = mine[-1].seq if mine else 0
        delta = [e for e in mine if cursor is None or e.seq > cursor]
        return PortView(cursor=max(head, cursor or 0), generation=1, events=delta, board=None,
                        changed=bool(delta))


def router(spine, slack, tmp_path, council=COUNCIL, armed=True):
    store = CursorStore(tmp_path / "cursor.json")
    r = CouncilRouter(spine, SlackClient(TOKEN, NOTIFY, urlopen=slack), store, council,
                      notifications_channel=NOTIFY, ui_base_url=BASE)
    if armed:
        r.poll_once()   # first sight arms every mapped run at its head
    return r, store


# --- threads -----------------------------------------------------------------------------

def test_the_first_attention_opens_one_council_thread_and_mentions_the_author(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    r.poll_once()
    root, reply = slack.to("C0AGIMAZE1")
    assert "thread_ts" not in root
    assert "t1" in root["text"] and f"{BASE}/run/agimaze/task/t1" in root["text"]
    assert reply["thread_ts"] == "1800000000.000001"
    assert reply["text"].startswith("<@U0FABLE001>")
    assert "Which maze size?" in reply["text"] and "1" in reply["text"]


def test_later_events_reuse_the_thread_across_a_restart(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    r.poll_once()
    r2, _ = router(spine, slack, tmp_path, armed=False)
    spine.add(answered(2, 1), _ev(3, "task.unblocked", {}), question(4, "Next one?"))
    r2.poll_once()
    roots = [b for b in slack.to("C0AGIMAZE1") if "thread_ts" not in b]
    assert len(roots) == 1
    assert slack.to("C0AGIMAZE1")[-1]["thread_ts"] == "1800000000.000001"


def test_a_task_whose_first_event_is_a_result_gets_a_thread(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(result(1))
    r.poll_once()
    root, reply = slack.to("C0AGIMAZE1")
    assert "thread_ts" not in root
    assert reply["text"].startswith("<@U0FABLE001>")
    assert "ready for council review" in reply["text"]
    assert "r.md" in reply["text"]


def test_each_project_routes_to_its_own_channel_and_author(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1), question(2, run="omegahive", task="m3"))
    r.poll_once()
    assert slack.to("C0AGIMAZE1")[-1]["text"].startswith("<@U0FABLE001>")
    assert slack.to("C0OMEGA001")[-1]["text"].startswith("<@U0ASTRA001>")
    assert not any("U0ASTRA001" in b["text"] for b in slack.to("C0AGIMAZE1"))


def test_first_sight_arms_at_head_and_pages_no_backlog(tmp_path):
    spine, slack = Spine([question(1), blocked(2)]), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    assert slack.requests == []


def test_a_routine_event_is_not_sent_to_the_council(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(_ev(1, "task.accepted", {}), _ev(2, "task.unblocked", {}))
    r.poll_once()
    assert slack.requests == []


# --- questions and blocks ------------------------------------------------------------------

def test_a_block_behind_an_unanswered_question_posts_without_a_mention(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    r.poll_once()
    spine.add(blocked(2))
    r.poll_once()
    block = slack.to("C0AGIMAZE1")[-1]
    assert "needs a decision" in block["text"]
    assert "<@" not in block["text"]


def test_a_standalone_block_wakes_the_author(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1), answered(2, 1), _ev(3, "task.unblocked", {}), blocked(4))
    r.poll_once()
    assert slack.to("C0AGIMAZE1")[-1]["text"].startswith("<@U0FABLE001>")


def test_a_question_and_its_block_in_one_pass_wake_the_author_once(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1), blocked(2))
    r.poll_once()
    assert sum("<@U0FABLE001>" in b["text"] for b in slack.to("C0AGIMAZE1")) == 1


def test_question_text_is_escaped_for_slack(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1, "Use <b> & x>y? <!channel>"))
    r.poll_once()
    text = slack.to("C0AGIMAZE1")[-1]["text"]
    assert "&lt;b&gt; &amp; x&gt;y? &lt;!channel&gt;" in text
    assert "<!channel>" not in text


# --- results -----------------------------------------------------------------------------

def test_a_replayed_or_abbreviated_result_is_not_a_new_submission(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(result(1))
    r.poll_once()
    before = len(slack.requests)
    spine.add(result(2), result(3, ref=f"projects/agi-maze-poc/reports/r.md@{SHA1[:7]}"))
    r.poll_once()
    assert len(slack.requests) == before


def test_a_revised_result_wakes_the_author_again(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(result(1))
    r.poll_once()
    spine.add(result(2, ref=f"projects/agi-maze-poc/reports/r.md@{SHA2}"))
    r.poll_once()
    assert slack.to("C0AGIMAZE1")[-1]["text"].startswith("<@U0FABLE001>")
    assert len([b for b in slack.to("C0AGIMAZE1") if "thread_ts" not in b]) == 1


# --- failures ----------------------------------------------------------------------------

def test_a_transient_failure_holds_the_cursor_and_the_retry_reuses_the_thread(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    slack.replies = [None, {"ok": False, "error": "ratelimited"}]
    with pytest.raises(SlackError):      # the loop catches it and retries next tick
        r.poll_once()
    r.poll_once()
    sent = slack.to("C0AGIMAZE1")
    assert [b.get("thread_ts") for b in sent] == [None, "1800000000.000001",
                                                  "1800000000.000001"]
    assert slack.to(NOTIFY) == []


def test_a_permanent_channel_failure_is_reported_in_the_notifications_channel(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    slack.replies = [{"ok": False, "error": "not_in_channel"}]
    r.poll_once()
    (fault,) = slack.to(NOTIFY)
    assert "not_in_channel" in fault["text"] and "agimaze" in fault["text"]
    assert "t1" in fault["text"]
    spine.add(question(2, "again"))
    r.poll_once()   # the cursor moved on: the next event is tried, the first is not resent
    assert sum("Which maze size?" in b["text"] for b in slack.requests
               if b["channel"] == "C0AGIMAZE1") == 0


def test_a_fault_that_cannot_be_posted_is_logged(tmp_path, caplog):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    slack.replies = [{"ok": False, "error": "not_in_channel"},
                     {"ok": False, "error": "channel_not_found"}]
    with caplog.at_level(logging.ERROR, logger="omegahive.notifier.council"):
        r.poll_once()
    assert "not_in_channel" in caplog.text and "channel_not_found" in caplog.text
    assert TOKEN not in caplog.text


def test_an_unmapped_run_is_reported_once(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path, council={**COUNCIL})
    r.watch_unmapped(["plnbench"])
    spine.add(question(1, run="plnbench"))
    r.poll_once()
    spine.add(question(2, run="plnbench"))
    r.poll_once()
    (fault,) = slack.to(NOTIFY)
    assert "plnbench" in fault["text"] and "no council mapping" in fault["text"]


def test_a_lost_thread_is_replaced_once_and_the_replacement_is_reused(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    r.poll_once()
    spine.add(blocked(2))
    slack.replies = [{"ok": False, "error": "thread_not_found"}]
    r.poll_once()
    spine.add(question(3, "Later?"))
    r.poll_once()
    roots = [b for b in slack.to("C0AGIMAZE1") if "thread_ts" not in b]
    assert len(roots) == 2
    assert "replaces a lost task thread" in roots[1]["text"]
    assert "p1800000000000001" in roots[1]["text"]           # links its predecessor
    # root 1, reply 2, the failed reply, replacement root 3, the block again 4, then 5
    assert [b.get("thread_ts") for b in slack.to("C0AGIMAZE1")[-2:]] == [
        "1800000000.000003", "1800000000.000003"]


def test_a_failed_replacement_is_a_fault(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    r.poll_once()
    spine.add(blocked(2))
    slack.replies = [{"ok": False, "error": "thread_not_found"},
                     {"ok": False, "error": "not_in_channel"}]
    r.poll_once()
    (fault,) = slack.to(NOTIFY)
    assert "not_in_channel" in fault["text"]


# --- state -------------------------------------------------------------------------------

def test_council_state_survives_the_notifiers_own_saves(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, store = router(spine, slack, tmp_path)
    spine.add(question(1))
    r.poll_once()
    store.save({"agimaze": RunCursor(5, 1)})
    store.save_threads({"agimaze/t1": "1700000000.000001"})
    blob = json.loads((tmp_path / "cursor.json").read_text())
    assert blob["council"]["threads"]["agimaze/t1"]["ts"] == "1800000000.000001"
    assert blob["threads"] == {"agimaze/t1": "1700000000.000001"}


def test_the_council_notice_links_the_private_notification_thread(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, store = router(spine, slack, tmp_path)
    store.save_threads({"agimaze/t1": "1700000000.000042"})
    spine.add(question(1))
    r.poll_once()
    root = slack.to("C0AGIMAZE1")[0]
    assert f"archives/{NOTIFY}/p1700000000000042" in root["text"]


def test_a_result_whose_post_failed_transiently_is_still_posted_on_retry(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(result(1))
    slack.replies = [None, {"ok": False, "error": "ratelimited"}]
    with pytest.raises(SlackError):
        r.poll_once()
    r.poll_once()
    assert "ready for council review" in slack.to("C0AGIMAZE1")[-1]["text"]
    assert slack.to("C0AGIMAZE1")[-1] is not slack.requests[1]


# --- the notifier loop -----------------------------------------------------------------------

class _Router:
    def __init__(self, fail=False):
        self.calls, self.watched, self.fail = 0, None, fail

    def watch_unmapped(self, runs):
        self.watched = list(runs)

    def poll_once(self):
        self.calls += 1
        if self.fail:
            raise SlackError("slack chat.postMessage: ratelimited")
        return 0


class _OneRun(Spine):
    def run_ids(self):
        return ["agimaze", "plnbench"]


def _service(tmp_path, council):
    from omegahive.notifier import NotifierService, SlackTransport
    store = CursorStore(tmp_path / "cursor.json")
    client = SlackClient(TOKEN, NOTIFY, urlopen=FakeSlack())
    return NotifierService(_OneRun(), SlackTransport(client, store), store, council=council)


def test_each_tick_routes_to_the_council_after_the_private_notices(tmp_path):
    council = _Router()
    ticks = iter([False, True])
    _service(tmp_path, council).run(0, stop=lambda: next(ticks))
    assert council.calls == 1
    assert council.watched == ["agimaze", "plnbench"]


def test_a_council_failure_does_not_stop_the_loop(tmp_path, caplog):
    council = _Router(fail=True)
    ticks = iter([False, False, False, True])   # two ticks: stop is asked twice per tick
    with caplog.at_level(logging.WARNING):
        _service(tmp_path, council).run(0, stop=lambda: next(ticks))
    assert council.calls == 2
    assert "council routing deferred" in caplog.text


# --- review fixes ----------------------------------------------------------------------------

def test_a_channel_fault_is_reported_once_until_the_channel_works_again(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    err = {"ok": False, "error": "not_in_channel"}
    spine.add(question(1), blocked(2))
    slack.replies = [err, None, err]     # root fails, the fault posts, the next root fails
    r.poll_once()
    assert len(slack.to(NOTIFY)) == 1 and slack.replies == []
    spine.add(question(3, "fixed now?"))
    r.poll_once()                        # the bot was invited: posts go through again
    spine.add(question(4, task="t2"))
    slack.replies = [err, None]
    r.poll_once()
    assert len(slack.to(NOTIFY)) == 2


def test_an_answer_without_its_question_seq_still_answers_the_question_before_it(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    no_seq = _ev(2, "task.reported", {"kind": "answer", "ref": "o.md@x"},
                 role="human", actor="operator")
    spine.add(question(1), no_seq, _ev(3, "task.unblocked", {}), blocked(4))
    r.poll_once()
    assert slack.to("C0AGIMAZE1")[-1]["text"].startswith("<@U0FABLE001>")


def test_a_result_with_no_report_reference_is_still_a_submission(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(_ev(1, "task.result_posted", {"artifact_refs": []}))
    r.poll_once()
    text = slack.to("C0AGIMAZE1")[-1]["text"]
    assert text.startswith("<@U0FABLE001>") and "no report reference" in text


# --- continuation evidence: a correlated task.unblocked (disposition C2) ---------------------

def unblocked(seq, payload=None, actor="sess-t1-1209", **kw):
    return _ev(seq, "task.unblocked", payload if payload is not None else {}, actor=actor, **kw)


def test_the_unblock_payload_keeps_its_question():
    from omegahive.events.types import PAYLOADS
    model = PAYLOADS["task.unblocked"]
    assert model(question_seq=7).model_dump(mode="json") == {"question_seq": 7}
    assert model().model_dump(mode="json") == {"question_seq": None}


def _answered_question(r, spine):
    spine.add(question(1))
    r.poll_once()
    spine.add(answered(2, 1))
    r.poll_once()


def test_an_unblock_naming_the_answered_question_is_relayed_as_continuation(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    _answered_question(r, spine)
    spine.add(unblocked(3, {"question_seq": 1}))
    r.poll_once()
    last = slack.to("C0AGIMAZE1")[-1]
    assert "continued" in last["text"] and "question 1" in last["text"]
    assert "not that the task is done" not in last["text"]
    assert last["thread_ts"] == "1800000000.000001" and "<@" not in last["text"]


@pytest.mark.parametrize("unblock", [
    unblocked(3),                                            # no question named
    unblocked(3, {"question_seq": 9}),                       # another question
    unblocked(3, {"question_seq": 1}, actor="sess-t1-new"),  # another worker
])
def test_an_uncorrelated_unblock_is_not_credited(tmp_path, unblock):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    _answered_question(r, spine)
    before = len(slack.requests)
    spine.add(unblock)
    r.poll_once()
    assert len(slack.requests) == before


def test_an_unblock_before_any_answer_is_not_credited(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1))
    r.poll_once()
    before = len(slack.requests)
    spine.add(unblocked(2, {"question_seq": 1}))
    r.poll_once()
    assert len(slack.requests) == before


def test_an_unblock_is_not_worker_attention_for_an_unmapped_run(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    r.watch_unmapped(["plnbench"])
    r.poll_once()
    spine.add(unblocked(1, {"question_seq": 1}, run="plnbench"))
    r.poll_once()
    assert slack.to(NOTIFY) == []


# --- review fixes: run isolation, current channel, checkpoint after a continuation ---------

def test_a_relayed_continuation_is_not_posted_again_after_a_later_failure(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    _answered_question(r, spine)
    spine.add(unblocked(3, {"question_seq": 1}))
    spine.add(question(4))
    # the continuation posts; the question after it fails, transiently
    slack.replies = [None, {"ok": False, "error": "ratelimited"}]
    with pytest.raises(SlackError):
        r.poll_once()
    continued = [m for m in slack.to("C0AGIMAZE1") if "continued" in m["text"]]
    r.poll_once()
    assert [m for m in slack.to("C0AGIMAZE1") if "continued" in m["text"]] == continued


def test_a_continuation_goes_only_to_the_runs_current_channel(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    _answered_question(r, spine)
    r._council["agimaze"] = {**r._council["agimaze"], "channel": "C0MOVEDTO1"}
    before = len(slack.requests)
    spine.add(unblocked(3, {"question_seq": 1}))
    r.poll_once()
    assert len(slack.requests) == before


def test_one_runs_transient_failure_does_not_hold_up_another(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(question(1), question(2, run="omegahive"))
    slack.replies = [{"ok": False, "error": "ratelimited"}]     # agimaze's post, first
    with pytest.raises(SlackError):
        r.poll_once()
    assert slack.to("C0OMEGA001")                               # omegahive still delivered
    r.poll_once()
    assert slack.to("C0AGIMAZE1")                               # and agimaze retried


def test_a_result_notice_carries_no_caveat(tmp_path):
    spine, slack = Spine(), FakeSlack()
    r, _ = router(spine, slack, tmp_path)
    spine.add(result(1))
    r.poll_once()
    text = slack.to("C0AGIMAZE1")[-1]["text"]
    assert "ready for council review" in text and "acceptance" not in text
