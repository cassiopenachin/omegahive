"""The operation service (S3 part B): preconditions, replay, the launch cap, the wrapper's
environment and the receipt, against a fake port, a fake wrapper that records its argv and
environment, a fake seat registry and real git fixtures for the hub and the workspace."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest

from omegahive.board import fold
from omegahive.events.envelope import Actor, Event
from omegahive.operations import (
    EXECUTED_BY,
    NUDGE_NOTE,
    UNCONFIRMED_NOTE,
    Operations,
    Refused,
)
from omegahive.port import PortView

RUN = "prun"
NOW = datetime(2026, 10, 7, tzinfo=UTC)
WORKER = Actor(role="worker", id="w1")
HUMAN = Actor(role="human", id="operator")
REPO = "cassiopenachin/code"
HEAD = "c" * 40


def ev(seq: int, event_type: str, payload: dict, task: str = "t1",
       actor: Actor = WORKER) -> Event:
    return Event(event_id=uuid5(NAMESPACE_URL, f"ops-test:{seq}:{task}"), run_id=RUN,
                 logical_ts=seq, wall_ts=NOW, actor=actor, event_type=event_type,
                 task_id=task, payload=payload, seq=seq)


def created(task: str, seq: int) -> list[Event]:
    return [ev(seq, "task.created", {"title": task, "task_type": "task"}, task, HUMAN),
            ev(seq + 1, "worker.registered", {"worker_id": f"w-{task}"}, None, HUMAN),  # type: ignore[arg-type]
            ev(seq + 2, "task.assigned", {"worker": f"w-{task}"}, task,
               Actor(role="coordinator", id="operator"))]


class ListPort:
    def __init__(self, events: list[Event]) -> None:
        self.events = events

    def read(self, cursor: int | None = None) -> PortView:
        return PortView(cursor=len(self.events), generation=1, events=self.events,
                        board=fold(self.events), changed=True)


class FakeSeats:
    def __init__(self) -> None:
        self.live: set[str] = set()
        self.windows: dict[str, str] = {}   # task -> "dead" | "live"
        self.cleared: list[str] = []

    def live_workers(self, tasks):
        return sorted(t for t in self.live if t in set(tasks))

    def clear_dead_seat(self, task):
        state = self.windows.get(task)
        if state is None:
            return "none"
        if state == "live":
            return "occupied"
        self.cleared.append(task)
        del self.windows[task]
        return "cleared"

    def tail(self, task):
        return ["last line"] if task in self.live else None


@pytest.fixture
def rig(tmp_path):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    hub, seed = tmp_path / "hub.git", tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(hub)], check=True)
    (seed / "projects" / "p" / "orders").mkdir(parents=True)
    (seed / "projects" / "p" / "reports").mkdir()
    (seed / "projects" / "p" / "project.conf").write_text(
        f'RUN_ID={RUN}\nCODE_REPO="git@github.com:{REPO}.git"\n')
    (seed / "projects" / "p" / "orders" / "2026-10-01-t1.md").write_text("# Order: t1\n")
    (seed / "projects" / "p" / "orders" / "2026-10-02-new.md").write_text(
        "# Order: new\n\n**Project:** p · **Harness / model:** codex-sol / GPT-6 Sol\n")
    (seed / "projects" / "p" / "orders" / "2026-10-03-other.md").write_text("# Order: other\n")
    (seed / "projects" / "p" / "reports" / "t1-result.md").write_text(
        f"PR: https://github.com/{REPO}/pull/12 (and old https://github.com/{REPO}/pull/3)\n"
        "Not ours: https://github.com/someone/else/pull/99\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    subprocess.run([*git, "-C", str(seed), "add", "-A"], check=True)
    subprocess.run([*git, "-C", str(seed), "commit", "-qm", "seed"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", str(hub), "main"], check=True,
                   capture_output=True)
    sha = subprocess.run(["git", "-C", str(seed), "rev-parse", "HEAD"], capture_output=True,
                         text=True, check=True).stdout.strip()
    result = f"projects/p/reports/t1-result.md@{sha}"

    events: list[Event] = [*created("t1", 1),
                           ev(10, "task.accepted", {}),
                           ev(11, "question.asked", {"text": "which?"}),
                           ev(12, "task.blocked", {"reason": "needs answer"})]
    env_file = tmp_path / "launch.env"
    env_file.write_text('# credentials\nexport OPENROUTER_API_KEY="k-123"\nOTHER=x\n')
    deployment = {
        "scripts_root": "/opt/hive/scripts", "workspace_hub": str(hub),
        "operator_workspace": str(seed), "tmux_session": "hive",
        "receipts_dir": str(tmp_path / "receipts"), "env_file": str(env_file),
        "route_catalog": str(tmp_path / "routes.json"), "operator_actor": "operator",
        "authority": {"web_login": "me@example.com"},
        "bounds": {"operation_timeout_s": 60, "max_concurrent": None},
    }
    calls: list[tuple[list[str], dict[str, str]]] = []
    gh = {"state": "OPEN", "headRefOid": HEAD, "number": 12, "url": "u",
          "statusCheckRollup": [{"conclusion": "SUCCESS"}, {"state": "SUCCESS"}]}
    seats = FakeSeats()

    lands = {"merge": True}     # whether GitHub reports the PR merged after `gh pr merge`

    def runner(argv, env, timeout):
        calls.append((argv, dict(env)))
        if argv[:3] == ["gh", "pr", "merge"] and lands["merge"]:
            gh["state"] = "MERGED"
        if argv[:3] == ["gh", "pr", "view"]:
            return {"argv": argv, "exit_status": 0, "timed_out": False,
                    "stdout": json.dumps(gh), "stderr": ""}
        if "hive-launch" in " ".join(argv):
            time.sleep(0.2)
            seats.live.add(Path(argv[-1] if "--route" not in argv else argv[-3]).stem[11:])
        return {"argv": argv, "exit_status": 0, "timed_out": False, "stdout": "ok", "stderr": ""}

    environ = {"PATH": "/usr/bin", "HOME": "/home/x", "OMEGAHIVE_DATABASE_URL": "secret-dsn",
               "HIVE_CLI_CMD": "nope", "XDG_RUNTIME_DIR": "/run/user/1000"}
    ops = Operations(deployment, lambda run, gen: ListPort(events), runner=runner,
                     seats=seats, environ=environ)  # type: ignore[arg-type]

    class Rig:
        pass

    r = Rig()
    r.ops, r.events, r.calls, r.gh, r.seats, r.result, r.deployment, r.lands = (
        ops, events, calls, gh, seats, result, deployment, lands)
    return r


def post_result(rig) -> None:
    rig.events += [ev(13, "task.unblocked", {}),
                   ev(14, "task.result_posted",
                      {"artifact_refs": [{"ref": rig.result, "quality": "ok"}]})]


def argvs(rig) -> list[list[str]]:
    return [argv for argv, _ in rig.calls]


# --- answer ---------------------------------------------------------------------------

def test_an_answer_to_a_stale_question_is_refused(rig):
    receipt = rig.ops.execute("answer", "op-a1", "cli",
                              {"run": RUN, "task": "t1", "question_seq": 4, "text": "x"})
    assert receipt["status"] == "refused"
    assert "latest question is 11" in receipt["message"]
    assert rig.calls == []


def test_an_answer_to_the_latest_question_runs_the_script(rig):
    receipt = rig.ops.execute("answer", "op-a2", "cli",
                              {"run": RUN, "task": "t1", "question_seq": 11, "text": "use X"})
    assert receipt["status"] == "done", receipt
    assert argvs(rig) == [["/opt/hive/scripts/hive-answer", "t1", "use X"]]


def test_an_answer_whose_nudge_is_unconfirmed_is_done_with_the_warning_as_a_note(rig):
    runner = rig.ops.runner

    def unconfirmed(argv, env, timeout):
        result = runner(argv, env, timeout)
        if argv[0].endswith("hive-answer"):
            return {**result, "exit_status": 3, "stderr": "could not confirm the nudge\n"}
        return result

    rig.ops.runner = unconfirmed
    receipt = rig.ops.execute("answer", "op-a4", "cli",
                              {"run": RUN, "task": "t1", "question_seq": 11, "text": "use X"})
    assert receipt["status"] == "done", receipt
    assert receipt["notes"] == [NUDGE_NOTE]


# --- one recorded answer per question ----------------------------------------------------
# The task stays blocked, and the question stays the latest, until the worker emits
# task.unblocked, and indefinitely after an unconfirmed nudge. Those two checks alone let a
# second answer to the same question through under a new operation id. (ANSWER is below.)

def test_a_question_answered_on_the_spine_takes_no_second_answer(rig):
    rig.events.append(ev(13, "task.reported",
                         {"kind": "answer", "ref": "o.md@abc", "question_seq": 11}, actor=HUMAN))
    receipt = rig.ops.execute("answer", "op-second", "cli", ANSWER)
    assert receipt["status"] == "refused", receipt
    assert "already has a recorded answer" in receipt["message"]
    assert rig.calls == []


def test_an_answer_to_an_earlier_question_does_not_block_the_latest(rig):
    rig.events.append(ev(13, "task.reported",
                         {"kind": "answer", "ref": "o.md@abc", "question_seq": 4}, actor=HUMAN))
    assert rig.ops.execute("answer", "op-latest", "cli", ANSWER)["status"] == "done"


@pytest.mark.parametrize("exit_status", [0, 3, 1])
def test_a_second_operation_cannot_answer_the_same_question(rig, exit_status):
    """Before task.unblocked the spine may not show the answer yet (its emit is non-fatal),
    and exit 1 can follow a recorded answer, so any earlier answer operation that ran
    blocks a second one, whatever its exit."""
    runner = rig.ops.runner
    landed = "hive-answer: appended to projects/p/orders/2026-10-01-t1.md and pushed (abc)\n"
    rig.ops.runner = lambda argv, env, timeout: {**runner(argv, env, timeout),
                                                 "exit_status": exit_status, "stdout": landed}
    rig.ops.execute("answer", "op-first", "cli", ANSWER)
    rig.ops.runner = runner
    receipt = rig.ops.execute("answer", "op-other", "web",
                              {**ANSWER, "text": "use Y"}, login="me@example.com")
    assert receipt["status"] == "refused", receipt
    assert "op-first" in receipt["message"]
    assert [a for a in argvs(rig) if a[0].endswith("hive-answer")] == [
        ["/opt/hive/scripts/hive-answer", "t1", "use X"]]


def test_the_answer_script_is_told_which_question_was_validated(rig):
    rig.ops.execute("answer", "op-q", "cli", ANSWER)
    ((argv, env),) = rig.calls
    assert env["HIVE_QUESTION_SEQ"] == "11"


def test_only_an_answer_names_a_question(rig):
    rig.seats.live.add("t1")
    rig.ops.execute("resume", "op-r", "cli", {"run": RUN, "task": "t1", "reason": "poke"})
    ((argv, env),) = rig.calls
    assert "HIVE_QUESTION_SEQ" not in env


@pytest.mark.parametrize("stderr", [
    "hive: this answer was checked against question 11, but the task's latest question is "
    "unknown; nothing was written\n",
    "hive: git commit failed for projects/p/orders/2026-10-01-t1.md\n",
])
def test_a_failed_answer_that_wrote_nothing_leaves_the_question_open(rig, stderr):
    runner = rig.ops.runner
    rig.ops.runner = lambda argv, env, timeout: {**runner(argv, env, timeout),
                                                 "exit_status": 1, "stdout": "",
                                                 "stderr": stderr}
    assert rig.ops.execute("answer", "op-nowrite", "cli", ANSWER)["status"] == "failed"
    rig.ops.runner = runner
    assert rig.ops.execute("answer", "op-retry", "cli", ANSWER)["status"] == "done"


def test_an_answer_that_timed_out_blocks_a_second_only_if_it_left_a_commit(rig):
    """Killed mid-run, it may have committed before the kill: the commit decides."""
    runner = rig.ops.runner
    rig.ops.runner = lambda argv, env, timeout: {**runner(argv, env, timeout),
                                                 "exit_status": -9, "timed_out": True,
                                                 "stdout": "", "stderr": ""}
    rig.ops.execute("answer", "op-slow", "cli", ANSWER)
    rig.ops.runner = runner
    _commit_answer(rig, "op-slow")
    assert rig.ops.execute("answer", "op-again", "cli", ANSWER)["status"] == "refused"


def test_an_answer_that_timed_out_without_a_trace_does_not_block(rig):
    runner = rig.ops.runner
    rig.ops.runner = lambda argv, env, timeout: {**runner(argv, env, timeout),
                                                 "exit_status": -9, "timed_out": True,
                                                 "stdout": "", "stderr": ""}
    rig.ops.execute("answer", "op-slow", "cli", ANSWER)
    rig.ops.runner = runner
    assert rig.ops.execute("answer", "op-again", "cli", ANSWER)["status"] == "done"


def test_an_answer_committed_but_not_pushed_still_blocks_a_second(rig):
    runner = rig.ops.runner
    rig.ops.runner = lambda argv, env, timeout: {
        **runner(argv, env, timeout), "exit_status": 1, "stdout": "",
        "stderr": "hive: push failed for /ws; answer committed locally but not on the hub\n"}
    rig.ops.execute("answer", "op-local", "cli", ANSWER)
    rig.ops.runner = runner
    assert rig.ops.execute("answer", "op-again", "cli", ANSWER)["status"] == "refused"


# --- reconciling an answer whose outcome the receipt cannot tell (disposition, correction) --
# Under the task lock, a receipt left "running" belongs to a process that died. Whether its
# answer landed is decided by the answer commit (Operation: trailer) on the hub, then by the
# operator workspace, never by the absence of the spine event alone.

ORDER = "projects/p/orders/2026-10-01-t1.md"


def _stale(rig, op_id, status="running", stdout=""):
    receipts = Path(rig.deployment["receipts_dir"])
    receipts.mkdir(parents=True, exist_ok=True)
    request = {"operation": "answer", "surface": "cli",
               "params": {k: ANSWER[k] for k in sorted(ANSWER)}}
    commands = [] if status == "running" else [
        {"argv": ["hive-answer"], "exit_status": 1, "timed_out": False, "stdout": stdout,
         "stderr": "hive: something failed\n"}]
    (receipts / f"{op_id}.json").write_text(json.dumps(
        {"operation_id": op_id, "request": request, "run": RUN, "task": "t1",
         "status": status, "commands": commands, "notes": []}))


def _commit_answer(rig, op_id, push=True):
    ws = Path(rig.deployment["operator_workspace"])
    with open(ws / ORDER, "a") as handle:
        handle.write("\n## Answers\n- 2026-12-09 — use X\n")
    git = ["git", "-C", str(ws), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "commit", "-qam",
                    f"answer: t1\n\nOperation: {op_id}\nQuestion: 11"], check=True)
    if push:
        subprocess.run([*git, "push", "-q", rig.deployment["workspace_hub"], "main"],
                       check=True, capture_output=True)


def hive_answers(rig):
    return [a for a in argvs(rig) if a[0].endswith("hive-answer")]


def test_a_crashed_answer_whose_commit_is_on_the_hub_is_recorded(rig):
    _stale(rig, "op-crash")
    _commit_answer(rig, "op-crash")
    receipt = rig.ops.execute("answer", "op-crash", "cli", ANSWER)
    assert receipt["status"] == "done", receipt
    assert receipt["reconciled"] == "recorded"
    assert any("answer event" in note for note in receipt["notes"])   # emission missing
    assert hive_answers(rig) == []
    other = rig.ops.execute("answer", "op-other", "cli", ANSWER)
    assert other["status"] == "refused"


def test_a_crashed_answer_that_wrote_nothing_runs_again_under_its_own_id(rig):
    _stale(rig, "op-crash")
    receipt = rig.ops.execute("answer", "op-crash", "cli", ANSWER)
    assert receipt["status"] == "done", receipt
    assert hive_answers(rig) == [["/opt/hive/scripts/hive-answer", "t1", "use X"]]


def test_a_local_commit_not_on_the_hub_is_unknown_and_holds_the_guard(rig):
    _stale(rig, "op-crash")
    _commit_answer(rig, "op-crash", push=False)
    receipt = rig.ops.execute("answer", "op-crash", "cli", ANSWER)
    assert receipt["status"] == "unknown", receipt
    assert "not on the hub" in receipt["message"]
    assert rig.ops.execute("answer", "op-other", "cli", ANSWER)["status"] == "refused"
    assert hive_answers(rig) == []


def test_an_uncommitted_edit_to_the_order_is_unknown(rig):
    _stale(rig, "op-crash")
    ws = Path(rig.deployment["operator_workspace"])
    with open(ws / ORDER, "a") as handle:
        handle.write("\n## Answers\n- 2026-12-09 — half written\n")
    receipt = rig.ops.execute("answer", "op-crash", "cli", ANSWER)
    assert receipt["status"] == "unknown" and "uncommitted" in receipt["message"]
    assert hive_answers(rig) == []


def test_a_failed_answer_with_no_trace_may_run_again_under_its_own_id(rig):
    _stale(rig, "op-fail", status="failed")
    receipt = rig.ops.execute("answer", "op-fail", "cli", ANSWER)
    assert receipt["status"] == "done", receipt
    assert len(hive_answers(rig)) == 1


def test_another_operations_stale_receipt_with_no_trace_does_not_block(rig):
    _stale(rig, "op-dead")
    assert rig.ops.execute("answer", "op-new", "cli", ANSWER)["status"] == "done"


def test_a_done_answer_replays_its_receipt_without_reconciling(rig):
    first = rig.ops.execute("answer", "op-ok", "cli", ANSWER)
    again = rig.ops.execute("answer", "op-ok", "cli", ANSWER)
    assert again["replayed"] is True and again["status"] == first["status"] == "done"
    assert len(hive_answers(rig)) == 1


def test_a_refused_answer_leaves_the_question_open(rig):
    rig.ops.execute("answer", "op-stale", "cli", {**ANSWER, "question_seq": 4})
    assert rig.ops.execute("answer", "op-good", "cli", ANSWER)["status"] == "done"


def test_replaying_the_first_answer_still_returns_its_receipt(rig):
    first = rig.ops.execute("answer", "op-first", "cli", ANSWER)
    again = rig.ops.execute("answer", "op-first", "cli", ANSWER)
    assert again["replayed"] is True and again["status"] == first["status"] == "done"


def test_concurrent_answers_to_one_question_record_one(rig):
    runner = rig.ops.runner

    def slow(argv, env, timeout):
        time.sleep(0.2)
        return runner(argv, env, timeout)

    rig.ops.runner = slow
    results: dict[str, dict] = {}

    def go(op_id, text):
        results[op_id] = rig.ops.execute("answer", op_id, "cli", {**ANSWER, "text": text})

    threads = [threading.Thread(target=go, args=(f"op-c{i}", f"answer {i}")) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r["status"] for r in results.values()) == ["done", "refused", "refused"]
    assert len([a for a in argvs(rig) if a[0].endswith("hive-answer")]) == 1


def test_exit_3_from_any_other_script_is_still_a_failure(rig):
    post_result(rig)
    runner = rig.ops.runner
    rig.ops.runner = lambda argv, env, timeout: {**runner(argv, env, timeout),
                                                 "exit_status": 3, "stderr": "boom"}
    receipt = rig.ops.execute("close", "op-c9", "cli",
                              {"run": RUN, "task": "t1", "result_ref": rig.result,
                               "verdict": "clean"})
    assert receipt["status"] == "failed", receipt


def test_a_multiline_answer_goes_through_a_file_exactly(rig, tmp_path):
    text = "  Use X.\n\n```\na < b && c\n```\n"
    receipt = rig.ops.execute("answer", "op-a3", "cli",
                              {"run": RUN, "task": "t1", "question_seq": 11, "text": text})
    assert receipt["status"] == "done", receipt
    ((argv, _),) = rig.calls
    assert argv[:3] == ["/opt/hive/scripts/hive-answer", "t1", "--text-file"]
    assert Path(argv[3]).read_text() == text.rstrip("\n")   # trailing newlines are not part of it
    assert Path(argv[3]).parent == tmp_path / "receipts" / "answers"


def test_an_oversized_answer_is_refused_before_anything_runs(rig):
    from omegahive.answer_block import MAX_CHARS
    receipt = rig.ops.execute("answer", "op-a5", "cli",
                              {"run": RUN, "task": "t1", "question_seq": 11,
                               "text": "a\n" + "x" * MAX_CHARS})
    assert receipt["status"] == "refused" and str(MAX_CHARS) in receipt["message"]
    assert rig.calls == []


def test_a_one_line_answer_keeps_the_argument_form(rig):
    rig.ops.execute("answer", "op-a6", "cli", ANSWER)
    assert argvs(rig) == [["/opt/hive/scripts/hive-answer", "t1", "use X"]]


# --- resume ---------------------------------------------------------------------------

def resume(rig, op_id: str, reason: str = "your login was refreshed; continue"):
    return rig.ops.execute("resume", op_id, "cli", {"run": RUN, "task": "t1", "reason": reason})


def test_a_resume_of_a_live_worker_nudges_it_with_the_reason(rig):
    rig.seats.live.add("t1")
    receipt = resume(rig, "op-r1")
    assert receipt["status"] == "done", receipt
    assert argvs(rig) == [["/opt/hive/scripts/hive-answer", "t1", "--resume-only",
                           "your login was refreshed; continue"]]


def test_a_resume_with_no_live_worker_is_refused(rig):
    receipt = resume(rig, "op-r2")
    assert receipt["status"] == "refused" and "no live worker" in receipt["message"]
    assert rig.calls == []


def test_a_resume_of_a_task_in_review_is_refused(rig):
    rig.seats.live.add("t1")
    post_result(rig)
    receipt = resume(rig, "op-r3")
    assert receipt["status"] == "refused" and "in_review" in receipt["message"]
    assert rig.calls == []


def test_a_resume_reason_is_one_line(rig):
    rig.seats.live.add("t1")
    receipt = resume(rig, "op-r4", "a\nb")
    assert receipt["status"] == "refused" and "one line" in receipt["message"]


def test_a_resume_whose_nudge_is_unconfirmed_is_done_with_the_note(rig):
    rig.seats.live.add("t1")
    runner = rig.ops.runner
    rig.ops.runner = lambda argv, env, timeout: {**runner(argv, env, timeout),
                                                 "exit_status": 3, "stderr": "unconfirmed"}
    receipt = resume(rig, "op-r5")
    assert receipt["status"] == "done", receipt
    assert receipt["notes"] == [UNCONFIRMED_NOTE]


# --- close ----------------------------------------------------------------------------

def test_a_close_of_a_result_that_is_not_the_latest_is_refused(rig):
    post_result(rig)
    rig.events.append(ev(15, "task.result_posted",
                         {"artifact_refs": [{"ref": "newer.md@" + "d" * 40, "quality": "ok"}]}))
    receipt = rig.ops.execute("close", "op-c1", "cli", {
        "run": RUN, "task": "t1", "result_ref": rig.result, "verdict": "clean", "reason": ""})
    assert receipt["status"] == "refused"
    assert "newer.md@" in receipt["message"]


def test_a_close_of_the_latest_result_runs_the_scored_close(rig):
    post_result(rig)
    receipt = rig.ops.execute("close", "op-c2", "cli", {
        "run": RUN, "task": "t1", "result_ref": rig.result, "verdict": "minor rework",
        "reason": "fine"})
    assert receipt["status"] == "done", receipt
    assert argvs(rig) == [["/opt/hive/scripts/hive-close", "t1", "--review", "minor rework",
                           "--reason", "fine"]]


def test_a_close_with_no_score_runs_the_unscored_close_with_its_reason(rig):
    post_result(rig)
    receipt = rig.ops.execute("close", "op-c3", "cli", {
        "run": RUN, "task": "t1", "result_ref": rig.result, "verdict": "no score",
        "reason": "smoke order"})
    assert receipt["status"] == "done", receipt
    assert argvs(rig) == [["/opt/hive/scripts/hive-close", "t1", "--no-score",
                           "--reason", "smoke order"]]


def test_a_close_with_no_score_needs_a_reason(rig):
    post_result(rig)
    receipt = rig.ops.execute("close", "op-c4", "cli", {
        "run": RUN, "task": "t1", "result_ref": rig.result, "verdict": "no score",
        "reason": ""})
    assert receipt["status"] == "refused" and "reason" in receipt["message"], receipt
    assert argvs(rig) == []


# --- merge ----------------------------------------------------------------------------

def merge(rig, op_id: str, pr: int = 12, head: str = HEAD):
    return rig.ops.execute("merge", op_id, "cli",
                           {"run": RUN, "task": "t1", "pr": pr, "head_sha": head})


def test_a_merge_whose_head_moved_is_refused(rig):
    post_result(rig)
    rig.gh["headRefOid"] = "e" * 40
    receipt = merge(rig, "op-m1")
    assert receipt["status"] == "refused"
    assert "head moved" in receipt["message"]
    assert not any(a[:3] == ["gh", "pr", "merge"] for a in argvs(rig))


def test_a_merge_of_a_pr_the_report_does_not_name_is_refused(rig):
    post_result(rig)
    assert merge(rig, "op-m2", pr=99)["status"] == "refused"


def test_a_merge_with_red_checks_is_refused(rig):
    post_result(rig)
    rig.gh["statusCheckRollup"] = [{"conclusion": "FAILURE"}]
    receipt = merge(rig, "op-m3")
    assert receipt["status"] == "refused" and "red" in receipt["message"]


def test_a_merge_of_the_named_green_unmoved_pr_runs_and_records_the_outcome(rig):
    post_result(rig)
    receipt = merge(rig, "op-m4")
    assert receipt["status"] == "done", receipt
    merges = [a for a in argvs(rig) if a[:3] == ["gh", "pr", "merge"]]
    assert merges == [["gh", "pr", "merge", "12", "--repo", REPO, "--squash",
                       "--match-head-commit", HEAD]]
    assert argvs(rig)[-1][:3] == ["gh", "pr", "view"]   # what GitHub says afterwards
    assert receipt["merged"] is True


def test_a_merge_that_github_does_not_report_merged_is_a_failure(rig):
    # gh's exit status is not the outcome: a PR GitHub still calls OPEN was not merged.
    post_result(rig)
    rig.lands["merge"] = False
    receipt = merge(rig, "op-m5")
    assert receipt["status"] == "failed", receipt
    assert receipt["merged"] is False
    assert "OPEN" in receipt["message"]


def test_merge_candidates_are_the_repos_prs_the_report_names(rig):
    post_result(rig)
    candidates = rig.ops.merge_candidates(RUN, "t1")
    assert [c["number"] for c in candidates] == [3, 12]
    assert candidates[0]["head"] == HEAD and candidates[0]["checks"] == "green"


# --- abandon --------------------------------------------------------------------------

def test_an_abandon_of_a_task_that_is_not_abandonable_is_refused(rig):
    post_result(rig)
    rig.events += [ev(15, "review.passed", {"ref_result": rig.result}, actor=HUMAN),
                   ev(16, "task.status_override", {"status": "done"}, actor=HUMAN)]
    receipt = rig.ops.execute("abandon", "op-x1", "cli", {"run": RUN, "task": "t1",
                                                          "reason": "r"})
    assert receipt["status"] == "refused"


def test_an_abandon_with_a_live_worker_is_refused(rig):
    rig.seats.windows["t1"] = "live"
    receipt = rig.ops.execute("abandon", "op-x2", "cli", {"run": RUN, "task": "t1",
                                                          "reason": "r"})
    assert receipt["status"] == "refused" and "running worker" in receipt["message"]


def test_an_abandon_of_a_dead_worker_clears_its_seat_then_abandons(rig):
    rig.seats.windows["t1"] = "dead"
    receipt = rig.ops.execute("abandon", "op-x3", "cli", {"run": RUN, "task": "t1",
                                                          "reason": "died"})
    assert receipt["status"] == "done", receipt
    assert rig.seats.cleared == ["t1"]
    assert "seat cleared" in receipt["notes"][0]
    assert argvs(rig) == [["/opt/hive/scripts/hive-abandon", "t1", "--reason", "died",
                           "--project", "p"]]


# --- launch ---------------------------------------------------------------------------

def launch(rig, op_id: str, order: str = "projects/p/orders/2026-10-02-new.md",
           route: str = ""):
    return rig.ops.execute("launch", op_id, "cli", {"order_path": order, "route": route})


def test_a_launch_of_an_order_whose_task_exists_is_refused(rig):
    receipt = launch(rig, "op-l1", "projects/p/orders/2026-10-01-t1.md")
    assert receipt["status"] == "refused" and "already exists" in receipt["message"]


def test_a_launch_of_an_unpublished_order_is_refused(rig):
    receipt = launch(rig, "op-l2", "projects/p/orders/2026-10-09-draft.md")
    assert receipt["status"] == "refused" and "not published" in receipt["message"]


def test_a_launch_takes_the_orders_route_and_runs_in_its_own_scope(rig):
    receipt = launch(rig, "op-l3")
    assert receipt["status"] == "done", receipt
    assert argvs(rig)[-1] == ["systemd-run", "--user", "--scope", "--quiet", "--",
                              "/opt/hive/scripts/hive-launch",
                              "projects/p/orders/2026-10-02-new.md", "--route", "codex-sol"]


def test_a_route_named_in_the_request_wins(rig):
    launch(rig, "op-l4", route="claude-opus")
    assert argvs(rig)[-1][-2:] == ["--route", "claude-opus"]


def test_two_launches_under_a_cap_of_one_yield_one_launch_and_one_refusal(rig):
    rig.deployment["bounds"]["max_concurrent"] = 1
    results: dict[str, dict] = {}

    def go(op_id: str, order: str) -> None:
        results[op_id] = launch(rig, op_id, order)

    threads = [threading.Thread(target=go, args=("op-p1", "projects/p/orders/2026-10-02-new.md")),
               threading.Thread(target=go, args=("op-p2", "projects/p/orders/2026-10-03-other.md"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    statuses = sorted(r["status"] for r in results.values())
    assert statuses == ["done", "refused"]
    refused = next(r for r in results.values() if r["status"] == "refused")
    assert "allows 1 at once" in refused["message"]


# --- replay, environment, receipt, identity --------------------------------------------

ANSWER = {"run": RUN, "task": "t1", "question_seq": 11, "text": "use X"}


def test_a_repeated_id_with_identical_content_returns_the_first_receipt_and_runs_nothing(rig):
    first = rig.ops.execute("answer", "op-r1", "cli", ANSWER)
    calls = len(rig.calls)
    again = rig.ops.execute("answer", "op-r1", "cli", ANSWER)
    assert len(rig.calls) == calls
    assert again["replayed"] is True
    assert {k: v for k, v in again.items() if k != "replayed"} == first


def test_a_reused_id_with_different_content_is_refused(rig):
    rig.ops.execute("answer", "op-r2", "cli", ANSWER)
    calls = len(rig.calls)
    with pytest.raises(Refused, match="different request"):
        rig.ops.execute("answer", "op-r2", "cli", {**ANSWER, "text": "use Y"})
    assert len(rig.calls) == calls


def test_the_wrapper_sees_the_decision_and_only_the_allow_listed_environment(rig):
    rig.ops.execute("answer", "op-e1", "cli", ANSWER)
    (_, env), = rig.calls
    assert env["HIVE_ACTOR"] == "operator"
    assert env["HIVE_EXECUTED_BY"] == EXECUTED_BY
    assert env["HIVE_DECISION_REF"] == "op-e1"
    assert env["OPENROUTER_API_KEY"] == "k-123"            # the policy's env_file
    assert set(env) == {"PATH", "HOME", "XDG_RUNTIME_DIR", "OPENROUTER_API_KEY", "OTHER",
                        "HIVE_ACTOR", "HIVE_EXECUTED_BY", "HIVE_DECISION_REF",
                        "HIVE_QUESTION_SEQ"}


def test_the_receipt_holds_what_was_run_and_the_status_either_side(rig, tmp_path):
    rig.ops.execute("answer", "op-e2", "cli", ANSWER)
    receipt = json.loads((tmp_path / "receipts" / "op-e2.json").read_text())
    (command,) = receipt["commands"]
    assert set(command) >= {"argv", "exit_status", "stdout", "stderr"}
    assert receipt["status_before"] == "blocked"
    assert "status_after" in receipt and receipt["status"] == "done"


def test_a_failing_wrapper_is_reported_with_its_own_words(rig):
    def failing(argv, env, timeout):
        return {"argv": argv, "exit_status": 1, "timed_out": False, "stdout": "",
                "stderr": "hive: refusing to launch 'new' — 3 task(s) awaiting review\n"}
    rig.ops.runner = failing
    receipt = launch(rig, "op-f1")
    assert receipt["status"] == "failed"
    assert receipt["message"].startswith("hive: refusing to launch")


@pytest.mark.parametrize("login", [None, "someone@else.com"])
def test_a_web_request_needs_the_policys_login(rig, login):
    with pytest.raises(Refused, match="web_login"):
        rig.ops.execute("answer", "op-w1", "web", ANSWER, login=login)
    assert rig.calls == []


# --- the Slack surface: the approval executor, on behalf of the approving Slack user --------

APPROVER = "U0APPROVER1"


def _slack(rig, user=APPROVER):
    rig.deployment["authority"]["slack"] = {"team": None, "channel": None, "user": user}


def test_the_policys_slack_user_may_answer_through_the_executor(rig):
    _slack(rig)
    receipt = rig.ops.execute("answer", "op-sl1", "slack", ANSWER, login=APPROVER)
    assert receipt["status"] == "done", receipt


@pytest.mark.parametrize("login", [None, "U0SOMEONE99"])
def test_a_slack_request_needs_the_policys_slack_user(rig, login):
    _slack(rig)
    with pytest.raises(Refused, match="slack.user"):
        rig.ops.execute("answer", "op-sl2", "slack", ANSWER, login=login)
    assert rig.calls == []


def test_the_receipt_keeps_the_approving_slack_user(rig, tmp_path):
    _slack(rig)
    rig.ops.execute("answer", "op-sl5", "slack", ANSWER, login=APPROVER)
    receipt = json.loads((tmp_path / "receipts" / "op-sl5.json").read_text())
    assert receipt["login"] == APPROVER


def test_no_slack_user_in_the_policy_means_no_slack_surface(rig):
    _slack(rig, user=None)
    with pytest.raises(Refused, match="slack.user"):
        rig.ops.execute("answer", "op-sl3", "slack", ANSWER, login=None)


@pytest.mark.parametrize("operation", ["launch", "close", "merge", "abandon", "resume"])
def test_the_slack_surface_may_only_answer(rig, operation):
    """The executor's authority is the answer and its one recovery nudge. Nothing else
    passes, whatever the parameters; the general resume in particular is not its to ask."""
    _slack(rig)
    with pytest.raises(Refused, match="slack surface"):
        rig.ops.execute(operation, "op-sl4", "slack",
                        {"run": RUN, "task": "t1", "reason": "x"}, login=APPROVER)
    assert rig.calls == []


# --- the one recovery nudge after an unconfirmed answer nudge (disposition C4) ------------

SHA = "d" * 40
LANDED = f"hive-answer: appended to projects/p/orders/2026-10-01-t1.md and pushed ({SHA})\n"


def _answered_unconfirmed(rig, op_id="op-ans"):
    runner = rig.ops.runner
    rig.ops.runner = lambda argv, env, timeout: {**runner(argv, env, timeout),
                                                 "exit_status": 3, "stdout": LANDED,
                                                 "stderr": "could not confirm\n"}
    receipt = rig.ops.execute("answer", op_id, "cli", ANSWER)
    rig.ops.runner = runner
    rig.calls.clear()
    return receipt


def _renudge(rig, op_id="op-ans.recovery", answer="op-ans", surface="cli", login=None):
    return rig.ops.execute("answer_nudge", op_id, surface,
                           {"run": RUN, "task": "t1", "answer_operation": answer},
                           login=login)


def test_the_answer_receipt_keeps_its_commit_and_its_worker(rig):
    receipt = _answered_unconfirmed(rig)
    assert receipt["answer_sha"] == SHA
    assert receipt["owner_before"] == "w-t1"


def test_after_an_unconfirmed_nudge_one_recovery_resends_the_answer_nudge(rig):
    _answered_unconfirmed(rig)
    rig.seats.live.add("t1")
    receipt = _renudge(rig)
    assert receipt["status"] == "done", receipt
    ((argv, env),) = rig.calls
    assert argv == ["/opt/hive/scripts/hive-answer", "t1", "--renudge", SHA]
    assert env["HIVE_QUESTION_SEQ"] == "11" and env["HIVE_EXPECTED_OWNER"] == "w-t1"


def test_the_recovery_replays_rather_than_nudging_twice(rig):
    _answered_unconfirmed(rig)
    rig.seats.live.add("t1")
    _renudge(rig)
    again = _renudge(rig)
    assert again["replayed"] is True and len(rig.calls) == 1


def test_the_recovery_has_one_id_derived_from_the_answer(rig):
    _answered_unconfirmed(rig)
    rig.seats.live.add("t1")
    receipt = _renudge(rig, op_id="op-another")
    assert receipt["status"] == "refused" and "op-ans.recovery" in receipt["message"]
    assert rig.calls == []


def test_no_recovery_after_a_confirmed_nudge(rig):
    rig.ops.execute("answer", "op-ans", "cli", ANSWER)
    rig.seats.live.add("t1")
    rig.calls.clear()
    receipt = _renudge(rig)
    assert receipt["status"] == "refused" and "unconfirmed" in receipt["message"]
    assert rig.calls == []


def test_a_worker_that_already_unblocked_is_not_nudged(rig):
    _answered_unconfirmed(rig)
    rig.seats.live.add("t1")
    rig.events.append(ev(13, "task.unblocked", {"question_seq": 11}))
    receipt = _renudge(rig)
    assert receipt["status"] == "done" and "already unblocked" in receipt["message"]
    assert rig.calls == []


@pytest.mark.parametrize("change", ["newer question", "replaced worker", "dead window"])
def test_the_recovery_refuses_a_changed_target(rig, change):
    _answered_unconfirmed(rig)
    rig.seats.live.add("t1")
    if change == "newer question":
        rig.events.append(ev(13, "question.asked", {"text": "and now?"}))
    elif change == "replaced worker":
        rig.events.extend([ev(13, "worker.registered", {"worker_id": "w-new"}, None, HUMAN),  # type: ignore[arg-type]
                           ev(14, "task.reassigned", {"from": "w-t1", "to": "w-new"}, "t1",
                              Actor(role="coordinator", id="operator"))])
    else:
        rig.seats.live.clear()
    receipt = _renudge(rig)
    assert receipt["status"] == "refused", receipt
    assert rig.calls == []


def test_the_executor_may_request_the_recovery(rig):
    _slack(rig)
    _answered_unconfirmed(rig)
    rig.seats.live.add("t1")
    assert _renudge(rig, surface="slack", login=APPROVER)["status"] == "done"


def test_the_policys_login_may_operate_from_the_web(rig):
    receipt = rig.ops.execute("answer", "op-w2", "web", ANSWER, login="me@example.com")
    assert receipt["status"] == "done"


def test_the_tail_of_an_unknown_task_is_no_window(rig):
    assert rig.ops.tail("nope") is None


# --- the socket -------------------------------------------------------------------------

@pytest.fixture
def served(rig, tmp_path):
    import uvicorn

    from omegahive.ops_service import OpsClient, build_app, listen

    socket = tmp_path / "ops.sock"
    bound = listen(socket)                    # as serve() does: bound here, not by uvicorn
    server = uvicorn.Server(uvicorn.Config(build_app(rig.ops), fd=bound.fileno(),
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    yield OpsClient(str(socket))
    server.should_exit = True
    thread.join(timeout=10)
    bound.close()


def test_the_socket_stays_0600_while_the_service_serves(served, tmp_path):
    import stat

    assert served.operate("answer", "op-s0", ANSWER)["status"] == "done"
    assert stat.S_IMODE((tmp_path / "ops.sock").stat().st_mode) == 0o600


def test_an_operation_over_the_socket_returns_its_receipt(served, rig):
    receipt = served.operate("answer", "op-s1", ANSWER)
    assert receipt["status"] == "done"
    assert receipt["actor"] == "operator"


def test_a_refusal_over_the_socket_is_its_message(served):
    body = served.operate("answer", "op-s2", ANSWER, surface="web", login="intruder@x")
    assert body == {"status": "forbidden",
                    "message": "this web identity may not operate the hive (policy web_login)"}


def test_the_tail_over_the_socket(served, rig):
    rig.seats.live.add("t1")
    assert served.tail("t1") == ["last line"]
    assert served.tail("nope") is None


def test_an_absent_service_is_named(tmp_path):
    from omegahive.ops_service import OpsClient, OpsUnavailable

    with pytest.raises(OpsUnavailable, match="not answering"):
        OpsClient(str(tmp_path / "absent.sock")).tail("t1")


# --- what the approval executor needs from the service --------------------------------------

def test_a_request_context_is_kept_but_is_not_part_of_the_replay_identity(rig, tmp_path):
    """Two clicks on one proposal are one operation; each click's interaction reference is
    evidence, not identity. The first is kept."""
    first = rig.ops.execute("answer", "op-ctx", "cli", ANSWER, context={"action_ts": "1.1"})
    again = rig.ops.execute("answer", "op-ctx", "cli", ANSWER, context={"action_ts": "2.2"})
    assert again["replayed"] is True and first["status"] == "done"
    receipt = json.loads((tmp_path / "receipts" / "op-ctx.json").read_text())
    assert receipt["context"] == {"action_ts": "1.1"}
    assert len(hive_answers(rig)) == 1


def test_the_answer_context_reads_status_owner_and_the_open_question(rig):
    assert rig.ops.answer_context(RUN, "t1") == {
        "status": "blocked", "owner": "w-t1", "latest_question_seq": 11, "answered": False}
    rig.events.append(ev(13, "task.reported", {"kind": "answer", "ref": "o@x",
                                               "question_seq": 11}, actor=HUMAN))
    assert rig.ops.answer_context(RUN, "t1")["answered"] is True


def test_the_answer_context_and_context_travel_over_the_socket(served):
    assert served.answer_context(RUN, "t1")["latest_question_seq"] == 11
    receipt = served.operate("answer", "op-sx", ANSWER, context={"action_ts": "3.3"})
    assert receipt["context"] == {"action_ts": "3.3"}


# --- review fixes: failed answers, unknown retries, reconciled nudges, the approved worker ---

def test_any_failed_answer_that_left_a_local_commit_blocks_a_second(rig):
    """A failure whose words match no marker ('push failed and rebase failed') can still
    follow a commit: the evidence decides, not the wording."""
    runner = rig.ops.runner

    def commit_then_fail(argv, env, timeout):
        _commit_answer(rig, "op-rebase", push=False)
        return {**runner(argv, env, timeout), "exit_status": 1, "stdout": "",
                "stderr": "hive: push failed and rebase failed; resolve /ws by hand\n"}
    rig.ops.runner = commit_then_fail
    first = rig.ops.execute("answer", "op-rebase", "cli", ANSWER)
    assert first["status"] == "failed" and first["answer_landed"] == "local"
    rig.ops.runner = runner
    assert rig.ops.execute("answer", "op-again", "cli", ANSWER)["status"] == "refused"


def test_the_receipt_says_where_the_answer_landed(rig):
    assert rig.ops.execute("answer", "op-ok", "cli", ANSWER)["answer_landed"] == "hub"
    runner = rig.ops.runner
    rig.ops.runner = lambda argv, env, timeout: {**runner(argv, env, timeout),
                                                 "exit_status": 1, "stdout": "",
                                                 "stderr": "hive: a refusal\n"}
    rig.events.append(ev(13, "question.asked", {"text": "again?"}))
    q = {**ANSWER, "question_seq": 13}
    assert rig.ops.execute("answer", "op-no", "cli", q)["answer_landed"] == "no"


def test_an_unknown_answer_is_reconciled_again_when_asked_again(rig):
    _stale(rig, "op-unk", status="unknown")
    _commit_answer(rig, "op-unk")
    receipt = rig.ops.execute("answer", "op-unk", "cli", ANSWER)
    assert receipt["status"] == "done" and receipt["reconciled"] == "recorded"
    assert hive_answers(rig) == []


def test_a_reconciled_answer_does_not_claim_its_nudge_and_allows_the_recovery(rig):
    _stale(rig, "op-crash")
    _commit_answer(rig, "op-crash")
    receipt = rig.ops.execute("answer", "op-crash", "cli", ANSWER)
    assert NUDGE_NOTE in receipt["notes"] and receipt["answer_landed"] == "hub"
    # the dead run never recorded its worker; the recovery refuses rather than guess
    rig.seats.live.add("t1")
    nudge = _renudge(rig, op_id="op-crash.recovery", answer="op-crash")
    assert nudge["status"] == "refused" and "worker" in nudge["message"]


def test_an_answer_approved_for_one_worker_is_refused_for_another(rig):
    receipt = rig.ops.execute("answer", "op-w", "cli", {**ANSWER, "expected_owner": "w-old"})
    assert receipt["status"] == "refused" and "w-old" in receipt["message"]
    assert hive_answers(rig) == []
    ok = rig.ops.execute("answer", "op-w2", "cli", {**ANSWER, "expected_owner": "w-t1"})
    assert ok["status"] == "done"


def test_the_service_normalizes_an_answer_as_the_executor_shows_it(rig):
    from omegahive.answer_block import normalize
    assert normalize("  one line  ") == "one line"
    assert normalize("\nfirst\n  second\n\n") == "\nfirst\n  second"


def test_a_crashed_answer_names_its_worker_from_the_approval(rig):
    """A run that died before recording owner_before still names the worker it was
    approved for, so the one recovery nudge can follow."""
    _stale(rig, "op-crash2")
    receipts = Path(rig.deployment["receipts_dir"])
    stale = json.loads((receipts / "op-crash2.json").read_text())
    stale["request"]["params"]["expected_owner"] = "w-t1"
    (receipts / "op-crash2.json").write_text(json.dumps(stale))
    _commit_answer(rig, "op-crash2")
    params = {**ANSWER, "expected_owner": "w-t1"}
    assert rig.ops.execute("answer", "op-crash2", "cli", params)["status"] == "done"
    rig.seats.live.add("t1")
    rig.calls.clear()
    nudge = _renudge(rig, op_id="op-crash2.recovery", answer="op-crash2")
    assert nudge["status"] == "done", nudge
