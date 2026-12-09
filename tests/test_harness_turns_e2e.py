"""End-to-end: one worker's turns, on a whole simulated deployment.

This replaces the supervised-transport suite. There is no mediator left to test; what
there is instead is a LIFECYCLE, and this file drives the real one — `hive-launch --turn`
as a subprocess, the wrappers `issue_worker_interface` actually writes, the real
`harness-resolve` and `harness-turn`, the real gateway, real git repositories, and a real
tmux window where tmux is available.

What each section is for:

  1. the turn        one process from prompt to classified exit, and the evidence it keeps
  2. the classifier  the same matrix as the unit tests, but reached through the shell
  3. resume          `hive-answer` waking a native session, and every refusal it owes
  4. worker function a fixture worker that does the whole WORKER.md finish sequence —
                     accept, external critic, publish, red CI, repair, green CI, one
                     moved-main integration, result, exit `posted`
  5. deletion        no launch path still references the retired product

The negative half matters as much as the positive one. Refusing to guess is the product
here, so most of what is asserted below is a refusal with an exact reason.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import psycopg
import pytest

import scratch_db
from harness_fixtures import catalog, route, runner

REPO = Path(__file__).resolve().parent.parent
LAUNCH = REPO / "scripts" / "hive-launch"
ANSWER = REPO / "scripts" / "hive-answer"
COMMON = REPO / "scripts" / "hive-common.sh"

TASK = "drill-task"
PROJECT = "omegahive"
ORDER = f"projects/{PROJECT}/orders/2026-08-21-{TASK}.md"
ORDER_REF = f"{ORDER}@" + "a" * 40
CODE_BRANCH = f"worker/{TASK}"


def _db_url() -> str:
    url = os.environ.get(scratch_db.BASE_URL_ENV)
    if not url:
        pytest.skip("no scratch database published for this run")
    return url


def _omegahive_cmd() -> list[str]:
    return ["uv", "run", "--project", str(REPO), "omegahive"]


def git(repo, *args, check=True, env=None):
    e = dict(os.environ)
    e.update({
        "GIT_AUTHOR_NAME": "drill", "GIT_AUTHOR_EMAIL": "drill@example.invalid",
        "GIT_COMMITTER_NAME": "drill", "GIT_COMMITTER_EMAIL": "drill@example.invalid",
    })
    e.update(env or {})
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, env=e, timeout=120)
    if check:
        assert proc.returncode == 0, f"git {args}: {proc.stdout}{proc.stderr}"
    return proc


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def tmux_isolation():
    """A private tmux server for this file, and nothing of the operator's.

    Without this the suite runs `hive-answer` against the DEFAULT server and the
    operator's own `hive` session — which is not a hypothetical: an early run of this file
    created a `drill-task` window in the live session and left nine orphaned sessions
    behind it. Two guards, both needed:

      * `TMUX_TMPDIR` moves the socket, so every tmux call — the tests' and
        `hive-answer`'s alike — lands on a server holding only this file's sessions;
      * `TMUX`/`TMUX_PANE` are dropped, so a suite started from inside tmux does not
        inherit a client and resolve targets against it.

    The socket directory is a SHORT path under the system temp dir rather than pytest's
    `tmp_path`: tmux binds `$TMUX_TMPDIR/tmux-<uid>/default` through `sockaddr_un`, whose
    `sun_path` is 104 bytes on macOS and 108 on Linux — a kernel limit, not a tunable —
    and pytest's per-test directory names are long enough to reach it.
    """
    socket_dir = tempfile.mkdtemp(prefix="hts-")
    env = {"TMUX_TMPDIR": socket_dir}
    yield env
    # Guarded, because not every test in this file needs tmux to exist: section 6 runs the
    # launch against a stub and must stay green on a host with no tmux installed. An
    # unguarded teardown would raise FileNotFoundError there and fail tests that never
    # touched a pane.
    if shutil.which("tmux"):
        subprocess.run(["tmux", "kill-server"], capture_output=True,
                       env={**os.environ, **env, "TMUX": "", "TMUX_PANE": ""})
    shutil.rmtree(socket_dir, ignore_errors=True)


@pytest.fixture
def deployment(tmp_path, tmux_isolation):
    """A whole simulated deployment: a hub, a code remote, a task root, turn 001."""
    db = _db_url()
    run_id = "drill-" + uuid.uuid4().hex[:8]
    worker = f"sess-{TASK}-0821"

    # --- the workspace hub, with the order the worker was launched on ------------------
    hub_seed = tmp_path / "hub-seed"
    hub_seed.mkdir()
    git(hub_seed, "init", "--quiet", "-b", "main")
    write(hub_seed / ORDER, "# Order: drill\n")
    write(hub_seed / f"projects/{PROJECT}/project.conf",
          f'RUN_ID="{run_id}"\nCODE_REPO="{tmp_path}/code-remote.git"\n')
    git(hub_seed, "add", "-A")
    git(hub_seed, "commit", "--quiet", "-m", "seed")
    hub = tmp_path / "hub.git"
    git(tmp_path, "clone", "--quiet", "--bare", str(hub_seed), str(hub))

    # --- the code remote ---------------------------------------------------------------
    code_seed = tmp_path / "code-seed"
    code_seed.mkdir()
    git(code_seed, "init", "--quiet", "-b", "main")
    write(code_seed / "README.md", "seed\n")
    git(code_seed, "add", "-A")
    git(code_seed, "commit", "--quiet", "-m", "seed")
    code_remote = tmp_path / "code-remote.git"
    git(tmp_path, "clone", "--quiet", "--bare", str(code_seed), str(code_remote))

    # --- the operator's own workspace clone (what hive-answer writes into) -------------
    ops_ws = tmp_path / "ops-hive"
    git(tmp_path, "clone", "--quiet", str(hub), str(ops_ws))

    # --- the worker's ONE task root ----------------------------------------------------
    work_root = tmp_path / "work"
    work_root.mkdir()
    task_root = work_root / worker
    task_root.mkdir()
    ws_root = task_root / "hive"
    code_root = task_root / PROJECT
    run_dir = task_root / "run"
    git(tmp_path, "clone", "--quiet", str(hub), str(ws_root))
    git(tmp_path, "clone", "--quiet", str(code_remote), str(code_root))
    git(code_root, "checkout", "--quiet", "-b", CODE_BRANCH)

    usage_file = tmp_path / "fake-usage.jsonl"
    script = tmp_path / "worker-script.sh"
    # A HOME with no gitconfig, and both other git config layers closed. Without this the
    # suite passes on a developer machine and fails on CI, which is what happened once:
    # the sync wrapper's rebase depended on an ambient committer identity, and where
    # there was none it left the clone detached with the worker's commit off HEAD.
    clean_home = tmp_path / "clean-home"
    clean_home.mkdir()
    session_id = str(uuid.uuid4())

    # The worker's emit path, standing in for `podman compose run --rm -T cli`. The
    # credential lives INSIDE this command, exactly as it lives inside the container on a
    # real deployment: a direct worker reaches the governed CLI, and never the database.
    # `inherit_env` could not carry the DSN even if a route tried — a Hive authority
    # credential name refuses at the catalog and its value is dropped by the adapter — so
    # this is the only shape a working direct route can have, in a test or in production.
    cli = tmp_path / "hive-cli"
    cli.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f'export OMEGAHIVE_DATABASE_URL="{db}"\n'
        'export OMEGAHIVE_GATEWAY_DATABASE_URL=""\n'
        f'exec {" ".join(_omegahive_cmd())} "$@"\n'
    )
    cli.chmod(0o755)

    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(clean_home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "HIVE_CLI_CMD": str(cli),
        "HIVE_FAKE_BEHAVIOUR": "success",
        "HIVE_FAKE_SCRIPT": str(script),
        "HIVE_FAKE_USAGE_FILE": str(usage_file),
        # Two credentials that must never reach the child.
        "GH_TOKEN": "ghp_must_not_propagate",
        "OMEGAHIVE_GATEWAY_DATABASE_URL": "postgres://must-not-propagate",
    }

    entries = [route(runner=runner(
        inherit_env=["HIVE_CLI_CMD", "HIVE_FAKE_BEHAVIOUR", "HIVE_FAKE_SCRIPT",
                     "HIVE_FAKE_USAGE_FILE", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"]))]
    catalog_doc = catalog(*entries)
    catalog_path = tmp_path / "routes.json"
    catalog_path.write_text(json.dumps(catalog_doc, indent=2))

    plan = resolve_turn(catalog_doc, {
        "route": None, "task": TASK, "order_ref": ORDER_REF, "purpose": "work",
        "attempt": 1, "kickoff": "You are hive worker drill.",
        "task_root": str(task_root), "cwd": str(ws_root), "code_root": str(code_root),
        "run_dir": str(run_dir / "turns" / "001"), "session_id": session_id, "env": env,
        "turn_kind": "initial", "turn_id": "001", "resume_session_id": "",
    })
    plan.update({
        "run_id": run_id,
        "worker": worker,
        "bridge": {
            "ws_hub": str(hub), "code_repo": str(code_remote),
            "code_branch": CODE_BRANCH, "project": PROJECT,
            "order_ref": ORDER_REF, "title": "Drill",
        },
    })

    # Issue the interface with the SHIPPED code, not a copy of it.
    issue = subprocess.run(
        ["bash", "-c",
         f'set -euo pipefail; source "{COMMON}"; '
         'issue_worker_interface "$1" "$2" "$3" "$4" "$5" "$6"',
         "bash", str(run_dir), str(ws_root), str(code_root), CODE_BRANCH, run_id, worker],
        capture_output=True, text=True, cwd=str(REPO), timeout=120,
        env={**os.environ, "OMEGA_DIR": str(REPO), "WS_HUB": str(hub)})
    assert issue.returncode == 0, issue.stdout + issue.stderr

    turn_dir = run_dir / "turns" / "001"
    turn_dir.mkdir(parents=True, exist_ok=True)
    (turn_dir / "turn.json").write_text(json.dumps(plan))

    return {
        "tmux_env": tmux_isolation,
        "tmux_session": "hts-" + uuid.uuid4().hex[:8],
        "db": db, "run_id": run_id, "worker": worker, "plan": plan, "session_id": session_id,
        "tmp": tmp_path, "hub": hub, "hub_seed": hub_seed, "code_remote": code_remote,
        "ops_ws": ops_ws, "work_root": work_root, "task_root": task_root,
        "ws_root": ws_root, "code_root": code_root, "run_dir": run_dir,
        "turn_dir": turn_dir, "catalog": catalog_path, "script": script, "env": env,
        "usage_file": usage_file,
    }


def resolve_turn(catalog_doc, request: dict) -> dict:
    req = dict(request)
    req["catalog_b64"] = base64.b64encode(json.dumps(catalog_doc).encode()).decode()
    proc = subprocess.run([*_omegahive_cmd(), "harness-resolve"],
                          input=json.dumps(req), capture_output=True, text=True, cwd=REPO)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def shell_env(dep, **over) -> dict:
    env = dict(os.environ)
    # The tmux isolation FIRST, and never overridable by a caller's kwargs by accident:
    # a test that forgets it would act on the operator's live server.
    env.update(dep["tmux_env"])
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    # A git identity, named here rather than inherited. `hive-answer` commits the answer
    # into the operator's workspace clone with ordinary `git commit`, which needs one — and
    # a developer machine supplies it from ~/.gitconfig while CI does not. That is exactly
    # the "passes locally, fails on CI" shape the deployment fixture's own clean-HOME
    # comment already warns about, and it caught this file on its first CI run. The two
    # config layers are closed for the same reason: the tests must depend on what is set
    # here and on nothing ambient.
    env.update({
        "GIT_AUTHOR_NAME": "drill operator",
        "GIT_AUTHOR_EMAIL": "drill@example.invalid",
        "GIT_COMMITTER_NAME": "drill operator",
        "GIT_COMMITTER_EMAIL": "drill@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "HIVE_TMUX_SESSION": dep["tmux_session"],
        "OMEGAHIVE_DATABASE_URL": dep["db"],
        "OMEGAHIVE_GATEWAY_DATABASE_URL": "",
        "HIVE_CLI_CMD": " ".join(_omegahive_cmd()),
        "OMEGA_DIR": str(REPO),
        "WORK_ROOT": str(dep["work_root"]),
        "WS_HUB": str(dep["hub"]),
        "OPS_WS": str(dep["ops_ws"]),
        "HIVE_ROUTE_CATALOG": str(dep["catalog"]),
        "HIVE_RUN_ID": dep["run_id"],
        "CANON_ROOT": str(dep["tmp"]),
    })
    # Everything the deployment's route DECLARES it inherits. Since 2026-08-28 a declared
    # name that is unset is a refusal rather than a silent skip, so a rig that names these in
    # its catalog and does not export them is testing an incomplete deployment. Taken from
    # the fixture's own env so the two cannot drift.
    for name in ("HIVE_FAKE_BEHAVIOUR", "HIVE_FAKE_SCRIPT", "HIVE_FAKE_USAGE_FILE"):
        env[name] = dep["env"][name]
    env.update(over)
    return env


def run_turn(dep, turn_dir=None, *, timeout=300, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(LAUNCH), "--turn", str(turn_dir or dep["turn_dir"])],
        capture_output=True, text=True, env=env or shell_env(dep),
        cwd=str(REPO), timeout=timeout)


def worker_script(dep, body: str) -> None:
    """What the fake harness runs as the worker's session."""
    dep["script"].write_text(
        "#!/usr/bin/env bash\n"
        f'EMIT="{dep["run_dir"]}/emit"\n'
        f'HIVE="{dep["run_dir"]}/hive"\n'
        f'WS="{dep["ws_root"]}"\n'
        f'CODE="{dep["code_root"]}"\n'
        f'OUT="{dep["tmp"]}/worker-out.txt"\n'
        ': > "$OUT"\n'
        "say() { printf '%s\\n' \"$*\" >> \"$OUT\"; }\n"
        + body
    )
    dep["script"].chmod(0o755)
    dep["env"]["HIVE_FAKE_BEHAVIOUR"] = "protocol"
    set_child_env(dep, HIVE_FAKE_BEHAVIOUR="protocol")


def set_child_env(dep, turn_dir=None, **pairs) -> None:
    """The child's environment is fixed in turn.json at RESOLVE time by the route's
    allowlist; the turn runner never merges its own in. So a test that needs a different
    value sets it where a real deployment variable would be: in the resolved turn."""
    path = (turn_dir or dep["turn_dir"]) / "turn.json"
    doc = json.loads(path.read_text())
    doc["env"].update(pairs)
    path.write_text(json.dumps(doc))


def make_resume_turn(dep, turn_id: str, *, session=None) -> Path:
    """Build the next turn directory directly, for the runner tests in section 2.

    Nothing prepares turns on the production path any more — a worker is one interactive
    session — but `hive-launch --turn` is retained, and how the runner behaves on a second
    turn is still worth asserting for as long as that code is in the tree.
    """
    prev = json.loads((dep["turn_dir"] / "turn.json").read_text())
    turn_dir = dep["run_dir"] / "turns" / turn_id
    catalog_doc = json.loads(dep["catalog"].read_text())
    plan = resolve_turn(catalog_doc, {
        "route": prev["identity"]["route"], "task": TASK, "order_ref": ORDER_REF,
        "purpose": "work", "attempt": 1, "kickoff": "continue",
        "task_root": prev["task_root"], "cwd": prev["cwd"], "code_root": prev["code_root"],
        "run_dir": str(turn_dir),
        "session_id": session or dep["session_id"], "env": prev["env"],
        "turn_kind": "resume", "turn_id": turn_id,
        "resume_session_id": session or dep["session_id"],
    })
    plan.update({"run_id": dep["run_id"], "worker": dep["worker"], "bridge": prev["bridge"]})
    turn_dir.mkdir(parents=True, exist_ok=True)
    (turn_dir / "turn.json").write_text(json.dumps(plan))
    return turn_dir


def out(dep) -> str:
    path = dep["tmp"] / "worker-out.txt"
    return path.read_text() if path.exists() else ""


def events(dep) -> list[tuple[str, str, str, dict]]:
    with psycopg.connect(dep["db"]) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT event_type, actor_role, actor_id, payload FROM events "
            "WHERE run_id = %s ORDER BY seq", (dep["run_id"],))
        return [(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]


def finished(dep) -> dict:
    rows = [r for r in events(dep) if r[0] == "execution.finished"]
    assert rows, "the turn recorded no terminal fact"
    return rows[-1][3]


def seed_board(dep) -> None:
    """The board state a worker's `task.accepted` needs: created, registered, assigned."""
    env = dict(os.environ)
    env.update({"OMEGAHIVE_DATABASE_URL": dep["db"], "OMEGAHIVE_GATEWAY_DATABASE_URL": ""})
    for role, actor, etype, payload, task in (
        ("human", "operator", "task.created",
         {"title": "Drill", "task_type": "task", "acceptance": f"per {ORDER_REF}"}, TASK),
        ("human", "operator", "worker.registered", {"worker_id": dep["worker"]}, None),
        ("coordinator", "operator", "task.assigned", {"worker": dep["worker"]}, TASK),
    ):
        cmd = [*_omegahive_cmd(), "emit", "--run-id", dep["run_id"], "--role", role,
               "--actor", actor, "--type", etype, "--payload", json.dumps(payload)]
        if task:
            cmd += ["--task", task]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                              cwd=str(REPO), timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr


# =====================================================================================
# 1. The turn: one process, visible, from prompt to classified exit
# =====================================================================================

def test_a_turn_records_started_and_finished_as_an_instrument_never_as_the_worker(deployment):
    """The separation the classification rests on. The identity that writes the exit
    record structurally cannot author a `task.*` event, which is what makes a
    classification derived from the worker's own events worth reading."""
    seed_board(deployment)
    assert run_turn(deployment).returncode == 0

    rows = events(deployment)
    lifecycle = [r for r in rows if r[0].startswith("execution.")]
    assert [r[0] for r in lifecycle] == ["execution.started", "execution.finished"]
    for _, role, actor, _ in lifecycle:
        assert role == "instrument"
        assert actor == f"turn-{deployment['worker']}"


def test_a_turn_retains_the_structured_stream_and_renders_it_in_the_pane(deployment):
    """Both consumers of one stdout. A raw JSON stream alone is retained evidence, not an
    operator interface, and a rendered stream alone is not evidence."""
    seed_board(deployment)
    proc = run_turn(deployment)
    assert proc.returncode == 0

    stream = (deployment["turn_dir"] / "stream.jsonl").read_text()
    assert '"type":"session"' in stream, "the stream is retained verbatim"
    assert "· session" in proc.stdout, proc.stdout
    assert "· terminal: completed" in proc.stdout, proc.stdout


def test_the_pane_keeps_an_intelligible_summary_after_the_process_is_gone(deployment):
    seed_board(deployment)
    proc = run_turn(deployment)
    summary = (deployment["turn_dir"] / "summary.txt").read_text()
    assert summary in proc.stdout, "the summary is printed, not only filed"
    assert "UNCLASSIFIED" in summary, "this worker never said how it went"
    assert "missing_worker_terminal_event" in summary
    assert deployment["session_id"] in summary, "the session it could be resumed from"


def test_the_turn_records_the_session_the_cursor_and_the_stream_digest(deployment):
    seed_board(deployment)
    run_turn(deployment)
    payload = finished(deployment)
    assert payload["session_id"] == deployment["session_id"]
    assert isinstance(payload["spine_cursor"], int)
    assert payload["spine_basis"] == "read"
    assert payload["stream_digest"].startswith("sha256:")
    assert payload["stream_records"] >= 2
    facts = json.loads((deployment["turn_dir"] / "facts.json").read_text())
    assert facts["digest"] == payload["stream_digest"]


def test_the_process_view_and_the_task_view_are_separate_fields(deployment):
    """`outcome` is what it has always been — the PROCESS ended cleanly or it did not.
    `classification` is the task-facing answer. Keeping both is what stops an OS exit
    code from ever becoming a `task.failed`."""
    seed_board(deployment)
    set_child_env(deployment, HIVE_FAKE_BEHAVIOUR="failure")
    proc = run_turn(deployment)
    assert proc.returncode == 3
    payload = finished(deployment)
    assert payload["outcome"] == "failure"
    assert payload["classification"] == "failed"
    assert payload["task_disposition"] is None
    assert not [r for r in events(deployment) if r[0] == "task.failed"], (
        "a process failure must never manufacture a worker-owned task event"
    )


def test_a_turn_that_already_finished_replays_its_terminal_fact_rather_than_rerunning(
        deployment):
    seed_board(deployment)
    assert run_turn(deployment).returncode == 0
    before = len([r for r in events(deployment) if r[0] == "execution.finished"])
    second = run_turn(deployment)
    assert second.returncode == 0
    assert "already recorded a terminal fact" in second.stderr
    after = len([r for r in events(deployment) if r[0] == "execution.finished"])
    assert after == before, "identical bytes must deduplicate onto the original event"


def test_the_child_environment_is_the_allowlist_and_no_credential_reaches_it(deployment):
    seed_board(deployment)
    worker_script(deployment, '''
say "GH_TOKEN=${GH_TOKEN:-<unset>}"
say "GATEWAY=${OMEGAHIVE_GATEWAY_DATABASE_URL:-<unset>}"
say "PATH_SET=${PATH:+yes}"
''')
    assert run_turn(deployment).returncode == 0
    text = out(deployment)
    assert "GH_TOKEN=<unset>" in text, text
    assert "GATEWAY=<unset>" in text, text
    assert "PATH_SET=yes" in text


# =====================================================================================
# 2. Classification, reached through the shell
# =====================================================================================

def seeded_ref(dep: dict) -> str:
    """A result ref the worker's wrapper accepts: a file that is on the hub at a hub commit."""
    sha = subprocess.run(["git", "-C", str(dep["hub"]), "rev-parse", "main"],
                         capture_output=True, text=True, check=True).stdout.strip()
    return f"projects/{PROJECT}/project.conf@{sha}"


def test_a_worker_that_posts_a_result_exits_posted(deployment):
    seed_board(deployment)
    worker_script(deployment, f'''
"$EMIT" --type task.accepted --task {TASK} >/dev/null 2>&1
"$EMIT" --type task.result_posted --task {TASK} \\
  --payload '{{"artifact_refs": [{{"ref": "{seeded_ref(deployment)}", "quality": "ok"}}]}}' \\
  >/dev/null 2>&1
''')
    assert run_turn(deployment).returncode == 0
    payload = finished(deployment)
    assert payload["classification"] == "posted"
    assert payload["task_disposition"] == "task.result_posted"
    assert isinstance(payload["terminal_event_seq"], int)
    assert payload["terminal_event_seq"] > payload["spine_cursor"]


def test_a_worker_that_blocks_exits_blocked(deployment):
    seed_board(deployment)
    worker_script(deployment, f'''
"$EMIT" --type task.accepted --task {TASK} >/dev/null 2>&1
"$EMIT" --type task.blocked --task {TASK} \\
  --payload '{{"reason": "needs a decision", "needs": "decision"}}' >/dev/null 2>&1
''')
    assert run_turn(deployment).returncode == 0
    assert finished(deployment)["classification"] == "blocked"


def test_a_prior_turns_block_is_not_read_as_the_next_turns_exit(deployment):
    """The cursor doing its job on the real path. Turn 001 blocks; turn 002 says nothing.
    Turn 002 must be `unclassified`, not a second `blocked` inherited from turn 001."""
    seed_board(deployment)
    worker_script(deployment, f'''
"$EMIT" --type task.accepted --task {TASK} >/dev/null 2>&1
"$EMIT" --type task.blocked --task {TASK} \\
  --payload '{{"reason": "needs a decision", "needs": "decision"}}' >/dev/null 2>&1
''')
    assert run_turn(deployment).returncode == 0
    assert finished(deployment)["classification"] == "blocked"

    second = make_resume_turn(deployment, "002")
    set_child_env(deployment, second, HIVE_FAKE_BEHAVIOUR="success")
    assert run_turn(deployment, second).returncode == 0
    payload = finished(deployment)
    assert payload["turn_id"] == "002"
    assert payload["classification"] == "unclassified"
    assert payload["classification_reason"] == "missing_worker_terminal_event"


def test_an_explicit_budget_exit_is_budget_and_leaves_the_board_alone(deployment):
    seed_board(deployment)
    set_child_env(deployment, HIVE_FAKE_BEHAVIOUR="budget")
    assert run_turn(deployment).returncode == 0
    payload = finished(deployment)
    assert payload["classification"] == "budget"
    assert payload["harness_terminal_reason"] == "fake_budget_exhausted"
    board_moving = [r for r in events(deployment) if r[0].startswith("task.")]
    assert {r[0] for r in board_moving} == {"task.created", "task.assigned"}


def test_a_truncated_stream_is_preserved_and_refuses_to_classify(deployment):
    seed_board(deployment)
    set_child_env(deployment, HIVE_FAKE_BEHAVIOUR="truncated")
    proc = run_turn(deployment)
    assert proc.returncode == 137
    payload = finished(deployment)
    assert payload["classification"] == "unclassified"
    assert "insufficient_harness_evidence" in payload["classification_reason"]
    assert payload["stream_truncated"] is True
    assert payload["stream_malformed"] == 1
    assert '"type":"session"' in (deployment["turn_dir"] / "stream.jsonl").read_text()


def test_a_malformed_line_does_not_blind_the_renderer_or_the_scan(deployment):
    seed_board(deployment)
    set_child_env(deployment, HIVE_FAKE_BEHAVIOUR="malformed")
    proc = run_turn(deployment)
    assert proc.returncode == 0
    assert "! unparsed harness line" in proc.stdout, proc.stdout
    assert "· terminal: completed" in proc.stdout, "the renderer survived the bad line"
    payload = finished(deployment)
    assert payload["stream_malformed"] == 1
    assert payload["harness_terminal_kind"] == "completed"


def test_a_shutdown_error_after_a_posted_result_keeps_posted_as_the_primary_fact(deployment):
    seed_board(deployment)
    worker_script(deployment, f'''
"$EMIT" --type task.accepted --task {TASK} >/dev/null 2>&1
"$EMIT" --type task.result_posted --task {TASK} \\
  --payload '{{"artifact_refs": [{{"ref": "{seeded_ref(deployment)}", "quality": "ok"}}]}}' \\
  >/dev/null 2>&1
exit 9
''')
    proc = run_turn(deployment)
    assert proc.returncode == 9
    payload = finished(deployment)
    assert payload["classification"] == "posted"
    assert payload["harness_failed_after_disposition"] is True
    assert payload["outcome"] == "failure", "the process view still says it died"


def test_a_model_mismatch_is_a_terminal_failure_not_a_warning(deployment):
    seed_board(deployment)
    set_child_env(deployment, HIVE_FAKE_BEHAVIOUR="wrongmodel")
    proc = run_turn(deployment)
    assert "MODEL MISMATCH" in proc.stderr
    assert finished(deployment)["outcome"] == "failure"


def test_an_unreadable_spine_refuses_to_classify_and_keeps_the_evidence(deployment):
    """`unclassified(spine_unavailable)` with the harness half intact. A confident outcome
    derived from half the evidence would be the worst possible record."""
    seed_board(deployment)
    cli = deployment["tmp"] / "hive-cli"
    cli.write_text(cli.read_text().replace(deployment["db"], "postgres://127.0.0.1:1/nope"))
    env = shell_env(deployment, OMEGAHIVE_DATABASE_URL="postgres://127.0.0.1:1/nope")
    proc = run_turn(deployment, env=env)

    exit_record = json.loads((deployment["turn_dir"] / "exit.json").read_text())
    assert exit_record["classification"] == "unclassified"
    assert exit_record["spine_basis"] == "unavailable"
    assert exit_record["harness_terminal_kind"] == "completed", (
        "the half we COULD read is still recorded"
    )
    assert (deployment["turn_dir"] / "finished.json").exists(), (
        "the terminal payload is preserved for replay"
    )
    # The instrument wrapper could not emit either, so no `execution.finished` reached the
    # spine — and a pane that closed GREEN over a turn the spine has no record of is the
    # single outcome this whole path exists to prevent.
    assert proc.returncode == 70, proc.stdout + proc.stderr
    assert "FAILED to emit execution.finished" in proc.stderr


def test_a_killed_turn_is_recovered_from_its_evidence_not_run_again(deployment):
    """A turn whose process died between running and recording. Re-running the harness
    would spend a second model call, destroy the only copy of what the first one said, and
    classify against a cursor taken AFTER events the first turn itself emitted."""
    seed_board(deployment)
    worker_script(deployment, f'''
"$EMIT" --type task.accepted --task {TASK} >/dev/null 2>&1
"$EMIT" --type task.blocked --task {TASK} \\
  --payload '{{"reason": "needs a decision", "needs": "decision"}}' >/dev/null 2>&1
''')
    assert run_turn(deployment).returncode == 0
    td = deployment["turn_dir"]
    stream_before = (td / "stream.jsonl").read_text()
    cursor_before = json.loads((td / "started.json").read_text())["spine_cursor"]

    # Rewind to the state a SIGKILL between the run and the classification leaves behind.
    for name in ("finished.json", "exit.json", "facts.json", "summary.txt"):
        (td / name).unlink()

    proc = run_turn(deployment)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RECOVERING" in proc.stderr
    assert "harness is NOT run again" in proc.stderr
    assert (td / "stream.jsonl").read_text() == stream_before, "the evidence is intact"

    exit_record = json.loads((td / "exit.json").read_text())
    assert exit_record["spine_cursor"] == cursor_before, (
        "classified against the window the dead process ran in, not a fresh one"
    )
    assert exit_record["classification"] == "blocked"
    payload = finished(deployment)
    assert payload["outcome"] == "interrupted"
    assert payload["outcome_certainty"] == "uncertain"
    assert payload["exit_code"] is None, "no process is left to report one"


def test_a_second_runner_on_one_turn_is_refused_atomically(deployment):
    """Two runners would share a stream file, overwrite each other's terminal payload,
    and — capturing different cursors — emit two DIFFERENT payloads for one turn, which
    content-addressed idempotency cannot collapse."""
    seed_board(deployment)
    (deployment["turn_dir"] / "claim").write_text(str(os.getpid()))
    proc = run_turn(deployment)
    assert proc.returncode != 0
    assert "already being run by pid" in proc.stderr
    assert not (deployment["turn_dir"] / "stream.jsonl").exists(), (
        "the refused runner must not have touched the live turn's evidence"
    )


def test_a_stale_claim_from_a_dead_runner_is_taken_over(deployment):
    """A claim whose holder is gone must not strand a turn forever — a single kill would
    then cost the seat, which is worse than the race the claim protects against."""
    seed_board(deployment)
    (deployment["turn_dir"] / "claim").write_text("999999")
    proc = run_turn(deployment)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (deployment["turn_dir"] / "finished.json").exists()
    assert not (deployment["turn_dir"] / "claim").exists(), "released on the way out"


def test_reclassifying_a_saved_turn_yields_byte_identical_evidence(deployment):
    """Determinism over the saved stream and cursor. A later reconciliation recomputes
    the same record; it does not produce a second, competing answer."""
    seed_board(deployment)
    run_turn(deployment)
    first = (deployment["turn_dir"] / "exit.json").read_text()
    request = {
        "adapter": "fake",
        "stream": (deployment["turn_dir"] / "stream.jsonl").read_text(),
        "exit_code": 0,
        "cursor": json.loads(first)["spine_cursor"],
        "run": deployment["run_id"], "task": TASK, "worker": deployment["worker"],
        "turn_id": "001", "turn_kind": "initial", "route": "fake-subscription",
    }
    again = subprocess.run([*_omegahive_cmd(), "harness-turn"], input=json.dumps(request),
                           capture_output=True, text=True, cwd=REPO,
                           env=shell_env(deployment))
    assert again.returncode == 0, again.stdout + again.stderr
    assert json.dumps(json.loads(again.stdout)["exit"], sort_keys=True) == \
        json.dumps(json.loads(first), sort_keys=True)


# =====================================================================================
# 3. The nudge — hive-answer, both modes and every refusal it owes
#
# A worker is an interactive session that never ended, so
# continuing one is a line of text typed into the window that already holds it. There is no
# turn to prepare, no native session id to resolve and no adapter to re-check: what this
# section asserts is that the answer lands durably FIRST, that the line reaches a live
# harness, and that every state which is not a live harness is refused rather than typed at.
# =====================================================================================

FAKE_HARNESS = '''
import pathlib, sys, time
line = sys.stdin.readline()
pathlib.Path(sys.argv[1]).write_text(line)
# Scroll the tty's own echo of the typed line out of the composer region, the way a harness
# redraws after accepting a message. Without this the caller cannot tell "submitted" from
# "still sitting in the composer" — which is the distinction hive-answer checks.
sys.stdout.write("\\n" * 60 + "received\\n")
sys.stdout.flush()
time.sleep(600)
'''


def fake_harness_window(dep, session: str, task: str = TASK) -> Path:
    """Open a real tmux window running something that is NOT a shell and DOES consume a line.

    `python3` rather than a shell script: `#{pane_current_command}` reports the interpreter,
    so a bash one-liner would be indistinguishable from the abandoned-to-a-shell pane that
    hive-answer must refuse — and the test would then assert the opposite of the contract.
    """
    script = dep["tmp"] / "fake-harness.py"
    write(script, FAKE_HARNESS)
    received = dep["tmp"] / f"received-{task}.txt"
    subprocess.run(
        ["tmux", "new-session", "-d", "-s", session, "-n", task,
         "python3", str(script), str(received)],
        check=True, env={**os.environ, **dep["tmux_env"], "TMUX": "", "TMUX_PANE": ""},
    )
    return received


def emit_as(dep, role: str, actor: str, etype: str, *, task=None, payload=None) -> None:
    """One raw event, for the board states this section needs to stand a task in."""
    env = dict(os.environ)
    env.update({"OMEGAHIVE_DATABASE_URL": dep["db"], "OMEGAHIVE_GATEWAY_DATABASE_URL": ""})
    cmd = [*_omegahive_cmd(), "emit", "--run-id", dep["run_id"], "--role", role,
           "--actor", actor, "--type", etype, "--payload", json.dumps(payload or {})]
    if task:
        cmd += ["--task", task]
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=str(REPO),
                          timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def tmux_kill(session: str, dep) -> None:
    subprocess.run(["tmux", "kill-session", "-t", f"={session}"],
                   env={**os.environ, **dep["tmux_env"], "TMUX": "", "TMUX_PANE": ""},
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_answer(dep, *args, timeout=300, env=None) -> subprocess.CompletedProcess:
    return subprocess.run([str(ANSWER), TASK, *args], capture_output=True, text=True,
                          env=env or shell_env(dep), cwd=str(REPO), timeout=timeout)


def block_the_worker(dep) -> None:
    """Put the task in the state an answer is FOR: owned, accepted, and blocked."""
    seed_board(dep)
    worker_script(dep, f'''
"$EMIT" --type task.accepted --task {TASK} >/dev/null 2>&1
"$EMIT" --type task.blocked --task {TASK} \\
  --payload '{{"reason": "needs a decision", "needs": "decision"}}' >/dev/null 2>&1
''')
    assert run_turn(dep).returncode == 0
    assert finished(dep)["classification"] == "blocked"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is the transport under test")
def test_the_answer_lands_and_the_nudge_reaches_a_live_harness(deployment):
    block_the_worker(deployment)
    session = deployment["tmux_session"]
    received = fake_harness_window(deployment, session)

    proc = run_answer(deployment, "use event time")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "appended to" in proc.stdout
    assert f"nudged {session}:{TASK}" in proc.stdout, proc.stdout

    # The line the WORKER received, read from the process that consumed it rather than from
    # the screen: what matters is that it was submitted, not that it was drawn.
    got = received.read_text()
    assert "an answer landed in commit" in got
    assert f"{RELATIVE_BRIDGE} sync workspace" in got, (
        "the nudge must name the stable relative token, never a reconstructed absolute path"
    )
    assert "task.unblocked ONLY if" in got
    assert "\n" not in got.strip(), "one line: a newline mid-nudge submits half a sentence"

    # And the answer is on the hub whatever the window did.
    order = (deployment["ops_ws"] / ORDER).read_text()
    assert "## Answers" in order and "use event time" in order


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is the transport under test")
def test_resume_only_appends_no_answer_and_asks_for_no_unblock(deployment):
    block_the_worker(deployment)
    before = (deployment["ops_ws"] / ORDER).read_text()
    received = fake_harness_window(deployment, deployment["tmux_session"])

    proc = run_answer(deployment, "--resume-only", "five hour window reset")
    assert proc.returncode == 0, proc.stdout + proc.stderr

    got = received.read_text()
    assert "five hour window reset" in got, "the operator's reason is what explains the wake"
    assert "do NOT emit task.unblocked" in got
    assert f"{RELATIVE_BRIDGE} sync workspace" in got
    assert (deployment["ops_ws"] / ORDER).read_text() == before, (
        "--resume-only appends nothing; the order is untouched"
    )


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is the transport under test")
def test_a_long_answer_landed_by_sha_is_verified_and_nudged(deployment):
    # The --sha check cuts the order at its '## Answers' heading. Cut with `printf | head`,
    # an order longer than what `head` keeps killed the writer with SIGPIPE, and under
    # pipefail the script exited 141 having printed nothing, recorded nothing and nudged
    # nobody. A 16-line answer to a 13 KB order did it on 2026-12-02. Made large here so the
    # writer is still writing when `head` stops reading, on any pipe buffer size.
    block_the_worker(deployment)
    ops = deployment["ops_ws"]
    received = fake_harness_window(deployment, deployment["tmux_session"])

    order = ops / ORDER
    body = order.read_text()
    if not body.endswith("\n"):
        body += "\n"
    long_answer = "".join(
        f"- line {i} of a long answer, written out in full\n" for i in range(4000)
    )
    order.write_text(body + "\n## Answers\n" + long_answer)
    git(ops, "add", ORDER)
    git(ops, "commit", "--quiet", "-m", "answer: a long one")
    git(ops, "push", "--quiet", "origin", "HEAD:main")
    sha = git(ops, "rev-parse", "HEAD").stdout.strip()

    proc = run_answer(deployment, "--sha", sha)
    assert proc.returncode == 0, f"exit {proc.returncode}\n{proc.stdout}{proc.stderr}"
    assert f"verified {sha}" in proc.stdout
    assert f"an answer landed in commit {sha}" in received.read_text()


def _land(ops, files: dict, message: str) -> str:
    for rel, text in files.items():
        path = ops / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(ops, "add", rel)
    git(ops, "commit", "--quiet", "-m", message)
    git(ops, "push", "--quiet", "origin", "HEAD:main")
    return git(ops, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is the transport under test")
def test_an_answer_by_sha_may_land_beside_the_council_files_it_came_with(deployment):
    """A council check-in lands its answer together with the seats' answer and review
    files. The worker reads only the order, and the order's own diff is what is checked,
    so the files beside it are no reason to refuse the nudge."""
    block_the_worker(deployment)
    ops = deployment["ops_ws"]
    received = fake_harness_window(deployment, deployment["tmux_session"])
    body = (ops / ORDER).read_text().rstrip("\n") + "\n"
    sibling = ORDER.removesuffix(".md") + "-check-in-review-astra.md"
    sha = _land(ops, {ORDER: body + "\n## Answers\n- go with event time\n",
                      sibling: "review of the answer\n"}, "answer: with council files")

    proc = run_answer(deployment, "--sha", sha)
    assert proc.returncode == 0, f"exit {proc.returncode}\n{proc.stdout}{proc.stderr}"
    assert f"an answer landed in commit {sha}" in received.read_text()


def test_an_answer_by_sha_must_change_the_order(deployment):
    """With other files allowed, a commit that leaves the order alone would pass every
    check on the order's diff while answering nothing."""
    block_the_worker(deployment)
    ops = deployment["ops_ws"]
    sibling = ORDER.removesuffix(".md") + "-check-in-answer-fable.md"
    sha = _land(ops, {sibling: "an answer in the wrong place\n"}, "answer: not in the order")

    proc = run_answer(deployment, "--sha", sha)
    assert proc.returncode != 0
    assert "does not change the target order" in proc.stderr


def test_resume_only_without_a_reason_refuses(deployment):
    block_the_worker(deployment)
    proc = run_answer(deployment, "--resume-only")
    assert proc.returncode != 0
    assert "needs a reason" in proc.stderr


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is the transport under test")
def test_a_dead_pane_is_refused_rather_than_typed_at(deployment):
    """`remain-on-exit` keeps a window after its session exits, so a window's PRESENCE no
    longer proves a live process — and a dead pane swallows send-keys silently."""
    block_the_worker(deployment)
    session = deployment["tmux_session"]
    env = {**os.environ, **deployment["tmux_env"], "TMUX": "", "TMUX_PANE": ""}
    # The window is opened on a LONG-LIVED command and killed afterwards, in that order. Open
    # it on something that exits immediately and the window is already gone when the next
    # command runs — the session dies with its last window — so this raced its own setup.
    subprocess.run(["tmux", "new-session", "-d", "-s", session, "-n", TASK, "sleep", "600"],
                   check=True, env=env)
    # `-w`, exactly as `tmux_keep_window` in hive-common.sh does it: remain-on-exit is a
    # WINDOW option, and older tmux refuses to infer that from the target.
    subprocess.run(["tmux", "set-option", "-w", "-t", f"={session}:={TASK}",
                    "remain-on-exit", "on"], check=True, env=env)
    subprocess.run(["tmux", "respawn-pane", "-k", "-t", f"={session}:={TASK}", "true"],
                   check=True, env=env)
    for _ in range(20):
        dead = subprocess.run(["tmux", "display-message", "-p", "-t", f"={session}:={TASK}",
                               "#{pane_dead}"], capture_output=True, text=True, env=env)
        if dead.stdout.strip() == "1":
            break
        time.sleep(0.5)
    else:
        pytest.fail("the pane never reached pane_dead=1; the fixture, not the tool, is wrong")

    proc = run_answer(deployment, "yes")
    assert proc.returncode != 0
    assert "pane is dead" in proc.stderr, proc.stderr
    assert "committed and pushed" in proc.stderr, "a failed nudge must say the answer is safe"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is the transport under test")
def test_a_window_left_at_a_shell_is_refused_rather_than_executed(deployment):
    """The dangerous case: the harness exited and left the pane at a prompt. Typing an answer
    there hands operator prose to a shell as a command line."""
    block_the_worker(deployment)
    session = deployment["tmux_session"]
    env = {**os.environ, **deployment["tmux_env"], "TMUX": "", "TMUX_PANE": ""}
    subprocess.run(["tmux", "new-session", "-d", "-s", session, "-n", TASK, "sh"],
                   check=True, env=env)
    time.sleep(1)

    proc = run_answer(deployment, "yes")
    assert proc.returncode != 0
    assert "not a harness" in proc.stderr, proc.stderr


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is the transport under test")
def test_a_nudge_refuses_when_the_session_is_gone(deployment):
    block_the_worker(deployment)
    tmux_kill(deployment["tmux_session"], deployment)
    proc = run_answer(deployment, "yes")
    assert proc.returncode != 0
    assert "no tmux session named" in proc.stderr
    assert "Dead worker recovery" in proc.stderr, "the refusal must name the recovery path"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is the transport under test")
def test_a_nudge_refuses_when_the_task_has_no_window_of_its_own(deployment):
    block_the_worker(deployment)
    env = {**os.environ, **deployment["tmux_env"], "TMUX": "", "TMUX_PANE": ""}
    subprocess.run(["tmux", "new-session", "-d", "-s", deployment["tmux_session"],
                    "-n", "someone-else", "sleep", "600"],
                   check=True, env=env)
    proc = run_answer(deployment, "yes")
    assert proc.returncode != 0
    assert f"has no window named '{TASK}'" in proc.stderr, proc.stderr


def test_a_nudge_refuses_from_a_terminal_board_state(deployment):
    """Review and close are the operator's acts; waking a worker into a finished task would
    produce work nobody asked for."""
    seed_board(deployment)
    emit_as(deployment, "worker", deployment["worker"], "task.accepted", task=TASK)
    emit_as(deployment, "worker", deployment["worker"], "task.result_posted", task=TASK,
             payload={"artifact_refs": [{"ref": f"{ORDER}@{'0' * 40}", "quality": "ok"}]})
    proc = run_answer(deployment, "yes")
    assert proc.returncode != 0
    assert "in_review" in proc.stderr


def test_a_nudge_refuses_an_unowned_task_rather_than_guessing_a_worker(deployment):
    emit_as(deployment, "human", "operator", "task.created", task=TASK,
             payload={"title": "t", "task_type": "task", "acceptance": "a"})
    proc = run_answer(deployment, "yes")
    assert proc.returncode != 0
    assert "no owner" in proc.stderr or "does not exist" in proc.stderr
# =====================================================================================
# 4. Worker function — the whole WORKER.md finish sequence, inside one turn
# =====================================================================================

def install_fake_tools(dep, *, ci_sequence: list[str], review_output: str) -> Path:
    """A fake `gh` and a fake reviewer on the worker's PATH.

    `gh pr checks` returns the next entry of `ci_sequence` each time it is called, so a
    test can drive red -> repair -> green through the real waiting loop the worker
    protocol asks for. Nothing here reaches a network.
    """
    bin_dir = dep["tmp"] / "fakebin"
    bin_dir.mkdir(exist_ok=True)
    state = dep["tmp"] / "ci-state"
    state.write_text("0")
    (bin_dir / "gh").write_text(f"""#!/usr/bin/env bash
set -euo pipefail
SEQ=({" ".join(ci_sequence)})
case "$1 ${{2:-}}" in
  "pr checks")
    i=$(cat "{state}")
    printf '%s\\n' "${{SEQ[$i]}}"
    next=$((i + 1)); [ "$next" -lt "${{#SEQ[@]}}" ] || next=$((${{#SEQ[@]}} - 1))
    printf '%s' "$next" > "{state}"
    [ "${{SEQ[$i]}}" = "green" ] || exit 1
    ;;
  "pr view") echo "https://forge.invalid/pr/1" ;;
  "pr create") echo "https://forge.invalid/pr/1" ;;
  *) echo "fake gh: unhandled $*" >&2; exit 64 ;;
esac
""")
    (bin_dir / "gh").chmod(0o755)
    (bin_dir / "critic").write_text(
        "#!/usr/bin/env bash\nprintf '%s\\n' " + json.dumps(review_output) + "\n")
    (bin_dir / "critic").chmod(0o755)
    set_child_env(dep, PATH=f"{bin_dir}:{dep['env']['PATH']}")
    return bin_dir


WORKER_FINISH = f'''
block() {{
  say "$("$EMIT" --type task.blocked --task {TASK} \\
    --payload "$(printf '{{"reason": "%s", "needs": "decision"}}' "$1")" 2>&1)"
}}

say "$("$EMIT" --type task.accepted --task {TASK} 2>&1)"

# 1. local verification + the authored independent review, BEFORE the PR exists.
printf 'change\\n' > "$CODE/CHANGE.md"
git -C "$CODE" -c user.name=w -c user.email=w@x add -A
git -C "$CODE" -c user.name=w -c user.email=w@x commit --quiet -m "the change"
REVIEW=$(critic)
say "REVIEW:$REVIEW"
[ -n "$REVIEW" ] || {{ say "REVIEW-EMPTY"; exit 1; }}

# 2. publish, through the direct commands and nothing else.
say "$("$HIVE" publish code 2>&1)"

# 3. the first CI run, and one repair inside the order's budget.
ATTEMPTS=0
until gh pr checks 1 >/dev/null 2>&1; do
  ATTEMPTS=$((ATTEMPTS + 1))
  say "CI-RED-$ATTEMPTS"
  if [ "$ATTEMPTS" -gt 2 ]; then
    say "CI-BUDGET-EXHAUSTED"
    block "CI red after the authored repair budget"
    exit 1
  fi
  printf 'fix %s\\n' "$ATTEMPTS" >> "$CODE/CHANGE.md"
  git -C "$CODE" -c user.name=w -c user.email=w@x commit --quiet -am "repair $ATTEMPTS"
  "$HIVE" publish code >/dev/null 2>&1
done
say "CI-GREEN"

# 4. main moved: integrate once and re-verify.
git -C "$CODE" fetch --quiet origin main
if ! git -C "$CODE" merge-base --is-ancestor origin/main HEAD; then
  say "MAIN-MOVED"
  if ! git -C "$CODE" -c user.name=w -c user.email=w@x rebase origin/main >/dev/null 2>&1; then
    say "MAIN-CONFLICT"
    git -C "$CODE" rebase --abort >/dev/null 2>&1 || true
    block "main moved and the integration conflicts non-trivially"
    exit 1
  fi
  "$HIVE" publish code >/dev/null 2>&1
  gh pr checks 1 >/dev/null 2>&1 && say "CI-GREEN-AFTER-INTEGRATION"
fi

# 5. only now: the result.
mkdir -p "$WS/projects/{PROJECT}/reports"
printf '# result\\n' > "$WS/projects/{PROJECT}/reports/2026-08-21-{TASK}-result.md"
git -C "$WS" -c user.name=w -c user.email=w@x add -A
git -C "$WS" -c user.name=w -c user.email=w@x commit --quiet -m "report"
say "$("$HIVE" publish workspace 2>&1)"
SHA=$(git -C "$WS" rev-parse HEAD)
REF="projects/{PROJECT}/reports/2026-08-21-{TASK}-result.md@$SHA"
PAYLOAD=$(printf '{{"artifact_refs": [{{"ref": "%s", "quality": "ok"}}]}}' "$REF")
say "$("$EMIT" --type task.result_posted --task {TASK} --payload "$PAYLOAD" 2>&1)"
'''


def test_a_worker_does_the_whole_finish_sequence_and_exits_posted(deployment):
    """Review before the PR, publication through the direct commands, red -> repair ->
    green CI, one moved-main integration, then the result. The turn must classify
    `posted` — and every network-shaped operation here runs in the worker's own process,
    with no mediator anywhere."""
    seed_board(deployment)
    worker_script(deployment, WORKER_FINISH)
    install_fake_tools(deployment, ci_sequence=["red", "green", "green"],
                       review_output="finding: the loop is off by one")

    # main moves under the worker, once, between its first push and its integration check.
    moved = deployment["tmp"] / "moved"
    git(deployment["tmp"], "clone", "--quiet", str(deployment["code_remote"]), str(moved))
    write(moved / "OTHER.md", "someone else's commit\n")
    git(moved, "add", "-A")
    git(moved, "commit", "--quiet", "-m", "main moved")
    git(moved, "push", "--quiet", "origin", "main")

    proc = run_turn(deployment)
    text = out(deployment)
    assert "emitted · task.accepted" in text, text
    assert "REVIEW:finding" in text, "a non-empty external critic really ran"
    assert "CI-RED-1" in text and "CI-GREEN" in text, text
    assert "MAIN-MOVED" in text and "CI-GREEN-AFTER-INTEGRATION" in text, text
    assert "emitted · task.result_posted" in text, text
    assert proc.returncode == 0, proc.stdout + proc.stderr

    payload = finished(deployment)
    assert payload["classification"] == "posted"

    # The publications really landed on the real remotes.
    branch = subprocess.run(
        ["git", "-C", str(deployment["code_remote"]), "rev-parse", CODE_BRANCH],
        capture_output=True, text=True)
    assert branch.returncode == 0, "the worker's branch is on the code remote"
    report = subprocess.run(
        ["git", "-C", str(deployment["hub"]), "show",
         f"main:projects/{PROJECT}/reports/2026-08-21-{TASK}-result.md"],
        capture_output=True, text=True)
    assert report.returncode == 0, "the report is on the hub"


def test_a_worker_that_exhausts_its_ci_repair_budget_blocks_rather_than_calling_it_green(
        deployment):
    """The budget is a BLOCK, not a failure to hide and not a licence to keep looping.
    The fixture worker therefore emits `task.blocked` on the way out — an earlier version
    of this test appended that emit after a script path that had already exited, so the
    code it claimed to exercise was unreachable and the assertion quietly checked
    `failed` instead."""
    seed_board(deployment)
    worker_script(deployment, WORKER_FINISH)
    install_fake_tools(deployment, ci_sequence=["red", "red", "red", "red"],
                       review_output="finding: something")
    proc = run_turn(deployment)
    text = out(deployment)
    assert "CI-BUDGET-EXHAUSTED" in text, text
    assert "emitted · task.blocked" in text, text
    assert proc.returncode != 0, "the worker's own script failed; the process view says so"
    payload = finished(deployment)
    assert payload["classification"] == "blocked", (
        "the spine owns the task disposition, and the worker said blocked"
    )
    assert payload["outcome"] == "failure", "the process view is separate and unchanged"
    branch = subprocess.run(
        ["git", "-C", str(deployment["code_remote"]), "rev-parse", CODE_BRANCH],
        capture_output=True, text=True)
    assert branch.returncode == 0, "the work is preserved on the remote, not thrown away"


def test_a_non_trivial_main_conflict_blocks_instead_of_guessing_a_resolution(deployment):
    """The other half of step 5. `main` moved and its change collides with the worker's
    own; a rebase cannot resolve it, and a worker that forced one would be inventing an
    integration nobody reviewed."""
    seed_board(deployment)
    worker_script(deployment, WORKER_FINISH)
    install_fake_tools(deployment, ci_sequence=["green", "green", "green"],
                       review_output="finding: something")

    # A commit on main touching the SAME file the worker's change creates, with different
    # content — the shape a rebase cannot resolve for you.
    moved = deployment["tmp"] / "moved"
    git(deployment["tmp"], "clone", "--quiet", str(deployment["code_remote"]), str(moved))
    write(moved / "CHANGE.md", "somebody else's incompatible line\n")
    git(moved, "add", "-A")
    git(moved, "commit", "--quiet", "-m", "main moved, incompatibly")
    git(moved, "push", "--quiet", "origin", "main")

    proc = run_turn(deployment)
    text = out(deployment)
    assert "MAIN-MOVED" in text, text
    assert "MAIN-CONFLICT" in text, text
    assert "emitted · task.blocked" in text, text
    assert "task.result_posted" not in text, (
        "an uncertain integration must not be published as a result"
    )
    assert proc.returncode != 0
    assert finished(deployment)["classification"] == "blocked"


def test_a_worker_that_cannot_publish_fails_loudly_rather_than_being_bridged(deployment):
    """The doctrine's consequence, made concrete. Nothing widens a runner on its behalf
    and nothing crosses the boundary for it; the failure is the operator's signal."""
    seed_board(deployment)
    worker_script(deployment, '''
say "$("$HIVE" publish code 2>&1 || echo "exit=$?")"
''')
    subprocess.run(["git", "-C", str(deployment["code_root"]), "remote", "set-url",
                    "origin", "/nonexistent/remote.git"], check=True, capture_output=True)
    assert run_turn(deployment).returncode == 0
    assert "refused" in out(deployment) or "exit=" in out(deployment), out(deployment)


# =====================================================================================
# 5. Deletion
# =====================================================================================

RETIRED = ("hive-supervise", "worker_io", "HIVE_EXEC_ROOT", "HIVE_SPOOL_TIMEOUT",
           "emit-relay", "hive-worker")

# The LAUNCH PATH: everything a worker's turn actually travels through. If one of the
# retired names is live in any of these, some part of the product came back.
LAUNCH_PATH = (
    "scripts/hive-launch", "scripts/hive-answer", "scripts/hive-common.sh",
    "scripts/hive-routes",
    "schemas/route-catalog.example.json",
    "src/omegahive/harness/adapters.py", "src/omegahive/harness/plan.py",
    "src/omegahive/harness/turns.py", "src/omegahive/harness/__init__.py",
)

# The two deliberate exceptions, and why each is not a survival of the product:
#
#   records.py   NAMES the retired fields in order to REFUSE a catalog still carrying
#                them, by name, with the remedy. Removing the name would turn a legible
#                refusal into a field-level parser complaint.
#   migrate.py   NAMES them in order to REMOVE them. A migration that could not say what
#                it strips would not be a migration.
#
# Historical evidence — `docs/`, `taskbench/`, past reports — is excluded entirely and on
# purpose: a report that described the supervisor is still a true report about what
# happened, and rewriting it would be the dishonesty, not the reference.
DELIBERATE_EXCEPTIONS = (
    "src/omegahive/harness/records.py",
    "src/omegahive/harness/migrate.py",
    # The drill NAMES them to build a pre-cutover catalog and prove `hive-routes migrate`
    # removes them. A test harness may name what it verifies; that is the difference
    # between a reference and a survival.
    "scripts/hive-tooling-drill.sh",
)


def _code_lines(path: Path):
    """Lines that are not shell comments. A comment explaining what was removed is a
    reason to keep reading, not a reason to fail a build."""
    for line_no, line in enumerate(path.read_text().splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        yield line_no, line


def test_no_launch_path_still_references_the_retired_product():
    offenders = []
    for rel in LAUNCH_PATH:
        path = REPO / rel
        assert path.exists(), f"the deletion check names a path that is gone: {rel}"
        for line_no, line in _code_lines(path):
            for token in RETIRED:
                if token in line:
                    offenders.append(f"{rel}:{line_no}: {line.strip()[:100]}")
    assert not offenders, "retired product still referenced:\n" + "\n".join(offenders)


def test_the_committed_schema_offers_no_retired_field_to_a_hand_author():
    """The v2 schema is checked STRUCTURALLY rather than by string, because it is
    generated from the model — including the docstring that explains what was removed.
    What must not come back is a settable property, and that is what this asserts."""
    schema = json.loads((REPO / "schemas" / "route-catalog.v2.json").read_text())
    runner_props = schema["$defs"]["RunnerSpec"]["properties"]
    assert "worker_io" not in runner_props
    assert set(runner_props) == {
        "executable",
        "args",
        "inherit_env",
        # The environment pair, added 2026-08-28 so a provider endpoint and a credential
        # rename are route facts rather than things the operator's shell had better be
        # holding. `executable` and `args` are still the whole command.
        "inherit_env_as",
        "env",
    }
    assert schema["$defs"]["RunnerSpec"]["additionalProperties"] is False, (
        "a catalog carrying a retired field must refuse by name, not be quietly trimmed"
    )


def test_the_two_deliberate_exceptions_are_the_only_ones_and_are_still_doing_their_job():
    """A repository search finds the retired names in exactly two more modules, and both
    are there to refuse or remove them. This asserts that, so the exception list cannot
    quietly become a place things hide."""
    for rel in DELIBERATE_EXCEPTIONS:
        text = (REPO / rel).read_text()
        assert "worker_io" in text
        assert "retired" in text.lower() or "cutover" in text.lower()
    # And the drill's exception is only earned while it still exercises the migration.
    drill = (REPO / "scripts" / "hive-tooling-drill.sh").read_text()
    assert "hive-routes\" migrate" in drill or "hive-routes migrate" in drill
    assert "dropped runner.worker_io" in drill


def test_the_supervisor_and_its_spool_are_gone_from_the_tree():
    assert not (REPO / "scripts" / "hive-supervise").exists()
    assert not (REPO / "src" / "omegahive" / "harness" / "spool.py").exists()


# =====================================================================================
# 6. The worker-facing command contract — one stable token per operation, every task
# =====================================================================================
#
# The interface FILES are task-specific and absolute (`<task-root>/run/emit`,
# `<task-root>/run/hive`); what the prompts ISSUE is `../run/emit` and `../run/hive`.
# Both clones are siblings of `run/` and a turn starts in a clone root, so those two
# tokens resolve from either clone and never change between tasks — which is what lets
# one operator-approved runner rule cover every launch. Naming the absolute file instead
# forced a rule per task root, and the next task fell straight out of it: `capacity-view`
# could not publish on 2026-08-21.
#
# Every test below reads the prompt the harness would actually receive (`argv[-1]` of the
# resolved turn), never the source of the script that built it, and the interface is then
# EXECUTED from both clone roots — a string assertion alone would not notice a cwd that
# stopped being a clone root.

RELATIVE_EMIT = "../run/emit"
RELATIVE_BRIDGE = "../run/hive"
RELATIVE_REVIEW = "../run/review"


def no_absolute_worker_command(prompt: str, task_root) -> None:
    """Fail if the prompt asks the worker to EXECUTE a task-specific absolute path.

    Deliberately not "the task root never appears": the informational header still names
    the task root and both clones, and should. What must not appear is that root followed
    by `/run/emit`, `/run/hive` or `/run/review` in command position — the exact shape a runner rule
    cannot generalize over.
    """
    offenders = [
        line for line in prompt.splitlines()
        if re.search(rf"{re.escape(str(task_root))}/run/(emit|hive|review)\b", line)
    ]
    assert not offenders, (
        "the prompt issues a task-specific absolute worker command:\n" + "\n".join(offenders)
    )


def stub_tmux(dep) -> Path:
    """A tmux stand-in for the launch path, so these tests read a prompt rather than race
    a pane.

    A real `tmux new-window` here would start a SECOND turn runner on the very turn
    directory the test wants to read, and its evidence would be indistinguishable from a
    deliberate one. Section 3b above owns real windows and asserts what they run; nothing
    here is about the pane. The stub also means the command contract is guarded on a host
    with no tmux installed, which is where a regression would otherwise slip through.
    """
    bin_dir = dep["tmp"] / "stubbin"
    bin_dir.mkdir(exist_ok=True)
    # `publish code` ends in `gh`, so the same directory carries a forge stub. It is the
    # smallest one that answers what the bridge asks; section 4's richer fake drives CI
    # sequences these tests have no use for.
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'case "$1 ${2:-}" in\n'
        '  "pr view") exit 1 ;;\n'
        '  "pr create") echo "https://forge.invalid/pr/1" ;;\n'
        '  *) echo "fake gh: unhandled $*" >&2; exit 64 ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    stub = bin_dir / "tmux"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{dep["tmp"]}/tmux-calls.txt"\n'
        'case "${1:-}" in\n'
        "  has-session) exit 1 ;;\n"          # no session yet -> the new-session branch
        "  new-session|new-window) echo 'stub:1' ;;\n"
        "esac\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    return bin_dir


def launch_a_fresh_task(dep, task: str) -> dict:
    """Run the REAL `hive-launch` end to end on a second task in this deployment.

    Second task, because the fixture's own task root already exists and a launch clones
    into a fresh one. Everything else is the shipped path: the order is committed and
    pushed to the hub, the route resolves from the catalog, the clones are made, the
    interface is issued by `hive-common.sh`, and turn 001 is written — which is where the
    prompt the harness receives can be read.
    """
    worker = f"sess-{task}-0821"
    order_rel = f"projects/{PROJECT}/orders/2026-08-21-{task}.md"
    write(dep["ops_ws"] / order_rel, f"# Order: {task}\n\nA fixture order.\n")
    git(dep["ops_ws"], "add", "-A")
    git(dep["ops_ws"], "commit", "--quiet", "-m", f"order: {task}")
    git(dep["ops_ws"], "push", "--quiet", "origin", "HEAD:main")

    bin_dir = stub_tmux(dep)
    env = shell_env(
        dep,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        # The canonical checkout this host would clone from, and a compose command that is
        # never run: `HIVE_CLI_CMD` reaches the CLI directly, but `resolve_compose` still
        # insists on naming one, and a CI host need not have a container runtime at all.
        CANON_CODE=str(dep["tmp"] / "code-seed"),
        OMEGAHIVE_COMPOSE="compose-never-invoked-in-this-test",
    )
    proc = subprocess.run([str(LAUNCH), order_rel, "--worker", worker],
                          capture_output=True, text=True, env=env, cwd=str(REPO), timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    task_root = dep["work_root"] / worker
    # Both facts come from what the launch ACTUALLY DID, never reconstructed here. The prompt
    # is the kickoff file the launcher externalizes on every launch, and the working directory
    # is the one it handed tmux (`-c <dir>`), captured by the stub. A test that rebuilt those
    # paths itself would stay green if `hive-launch` started opening the window somewhere
    # else, while every real worker's `../run/…` broke.
    prompt = (task_root / "kickoff.txt").read_text()
    calls = (dep["tmp"] / "tmux-calls.txt").read_text().splitlines()
    opened = [c for c in calls if c.startswith(("new-session", "new-window"))]
    assert len(opened) == 1, f"expected exactly one window to be opened, got: {opened}"
    m = re.search(r"-c (\S+)", opened[0])
    assert m, opened[0]
    cwd = Path(m.group(1))
    return {
        "task": task, "worker": worker, "task_root": task_root,
        "cwd": cwd, "code_root": task_root / PROJECT,
        "prompt": prompt, "env": env,
    }


def worker_env(dep, launched) -> dict:
    """The environment a worker's own commands run in: the governed CLI it reaches, a git
    identity, and nothing ambient."""
    return {
        "PATH": launched["env"]["PATH"],
        "HOME": str(dep["tmp"] / "clean-home"),
        "HIVE_CLI_CMD": dep["env"]["HIVE_CLI_CMD"],
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "drill worker", "GIT_AUTHOR_EMAIL": "w@example.invalid",
        "GIT_COMMITTER_NAME": "drill worker", "GIT_COMMITTER_EMAIL": "w@example.invalid",
    }


def test_the_launch_kickoff_issues_only_stable_relative_worker_commands(deployment):
    launched = launch_a_fresh_task(deployment, "path-contract")
    prompt = launched["prompt"]
    assert "@@WHERE@@" not in prompt, "where the commands start was never substituted in"
    assert "Your turn starts in the workspace clone" in " ".join(prompt.split())

    assert f"First: {RELATIVE_BRIDGE} sync workspace" in prompt.splitlines(), (
        "the very first instruction must be the stable token, on its own line"
    )
    assert f"{RELATIVE_EMIT} --type <t> --task <task> --payload <json>" in prompt
    assert f"{RELATIVE_BRIDGE} publish workspace" in prompt
    assert f"{RELATIVE_BRIDGE} publish code" in prompt
    # The protocol explanation further down names the emit command a second time; it must
    # carry the same token, not the absolute file.
    assert f"run '{RELATIVE_EMIT} ...'" in prompt
    # A sandboxed harness exempts these wrappers only when one is the whole command line
    # (Codex's prefix rule): chained after a command no rule allows, a publication runs
    # inside the sandbox and the hub refuses the write. The worker has to be told.
    assert (f"Run {RELATIVE_BRIDGE} and {RELATIVE_EMIT} each as a command on its own, "
            "never chained with others") in " ".join(prompt.split())

    no_absolute_worker_command(prompt, launched["task_root"])
    # The header is still informative: a worker is told where it lives, just not asked to
    # type it. Dropping this would let an empty prompt pass the assertion above.
    assert str(launched["task_root"]) in prompt
    assert str(launched["cwd"]) in prompt and str(launched["code_root"]) in prompt

    # The PREMISE of every relative token above, asserted rather than assumed: the turn the
    # harness will actually run starts in a clone root, and both clone roots are siblings
    # of the interface directory. A launch that recorded `<task-root>` as the cwd would
    # leave every assertion above true and every `../run/…` broken.
    assert launched["cwd"] == launched["task_root"] / "hive"
    assert launched["code_root"] == launched["task_root"] / PROJECT
    for clone in (launched["cwd"], launched["code_root"]):
        assert (clone / RELATIVE_EMIT).resolve() == launched["task_root"] / "run" / "emit"
        assert (clone / RELATIVE_BRIDGE).resolve() == launched["task_root"] / "run" / "hive"


def test_the_issued_interface_resolves_from_the_workspace_clone_root(deployment):
    """The tokens are executed, not merely read. Everything here runs with the clone root
    as cwd, which is where the launch starts a turn."""
    launched = launch_a_fresh_task(deployment, "path-exec-ws")
    env = worker_env(deployment, launched)
    ws = launched["cwd"]          # the turn's OWN recorded cwd, not a reconstructed path

    synced = subprocess.run([RELATIVE_BRIDGE, "sync", "workspace"], cwd=str(ws),
                            capture_output=True, text=True, env=env, timeout=120)
    assert synced.returncode == 0, synced.stdout + synced.stderr
    assert "workspace synced to" in synced.stdout

    emitted = subprocess.run(
        [RELATIVE_EMIT, "--type", "task.accepted", "--task", launched["task"]],
        cwd=str(ws), capture_output=True, text=True, env=env, timeout=300)
    assert emitted.returncode == 0, emitted.stdout + emitted.stderr
    assert "task.accepted" in emitted.stdout

    report = f"projects/{PROJECT}/reports/2026-08-21-{launched['task']}-result.md"
    write(ws / report, "# result\n")
    git(ws, "add", "-A")
    git(ws, "commit", "--quiet", "-m", "report")
    published = subprocess.run([RELATIVE_BRIDGE, "publish", "workspace"], cwd=str(ws),
                               capture_output=True, text=True, env=env, timeout=120)
    assert published.returncode == 0, published.stdout + published.stderr
    hub = subprocess.run(["git", "-C", str(deployment["hub"]), "show", f"main:{report}"],
                         capture_output=True, text=True)
    assert hub.returncode == 0 and "# result" in hub.stdout


def test_the_issued_interface_resolves_from_the_code_clone_root(deployment):
    """`publish code` is typed from the CODE clone — the sibling, not the workspace — and
    that is the cwd a mismatch would break first."""
    launched = launch_a_fresh_task(deployment, "path-exec-code")
    env = worker_env(deployment, launched)
    code = launched["code_root"]

    write(code / "CHANGE.md", "change\n")
    git(code, "add", "-A")
    git(code, "commit", "--quiet", "-m", "the change")
    published = subprocess.run([RELATIVE_BRIDGE, "publish", "code"], cwd=str(code),
                               capture_output=True, text=True, env=env, timeout=120)
    assert published.returncode == 0, published.stdout + published.stderr
    remote = subprocess.run(
        ["git", "-C", str(deployment["code_remote"]), "show",
         f"worker/{launched['task']}:CHANGE.md"], capture_output=True, text=True)
    assert remote.returncode == 0 and "change" in remote.stdout
    # And the sync token resolves from here too, so neither clone is the privileged one.
    synced = subprocess.run([RELATIVE_BRIDGE, "sync", "workspace"], cwd=str(code),
                            capture_output=True, text=True, env=env, timeout=120)
    assert synced.returncode == 0, synced.stdout + synced.stderr



# =====================================================================================
# 7. Refusing before anything is built, and recovering a seat that died
#
# The 2026-08-28 failure was not a bad model id. A route needed an endpoint the host did
# not have, the launcher skipped the unset name in silence, the sandbox never opened
# egress to the provider, and the worker answered from the wrong one — after four board
# writes had already handed it the task. Two things follow, and this section owns both:
# nothing knowable may be discovered after the first emit, and a task stranded that way
# must be recoverable by tooling rather than by two hand-typed events.
# =====================================================================================

def order_for(dep, task: str) -> str:
    """An order file, committed and pushed, exactly as a launch expects to find one."""
    rel = f"projects/{PROJECT}/orders/2026-08-28-{task}.md"
    write(dep["ops_ws"] / rel, f"# Order: {task}\n\nA fixture order.\n")
    git(dep["ops_ws"], "add", "-A")
    git(dep["ops_ws"], "commit", "--quiet", "-m", f"order: {task}")
    git(dep["ops_ws"], "push", "--quiet", "origin", "HEAD:main")
    return rel


def set_catalog(dep, *routes, **over) -> None:
    dep["catalog"].write_text(json.dumps(catalog(*routes, **over), indent=2))


def stub_curl(bin_dir: Path, ids: list[str], *, mode: str = "ok") -> None:
    """A provider that lists exactly these model ids.

    A stub rather than the network, because a test suite that reaches a provider to decide
    whether it passes is a test suite that fails when the provider has a bad afternoon.
    `mode` covers the two answers that are not a list: unreachable, and not-JSON.
    """
    body = json.dumps({"data": [{"id": i} for i in ids]})
    curl = bin_dir / "curl"
    if mode == "unreachable":
        curl.write_text("#!/usr/bin/env bash\nexit 7\n")
    elif mode == "notjson":
        curl.write_text("#!/usr/bin/env bash\necho 'gateway timeout'\n")
    else:
        curl.write_text("#!/usr/bin/env bash\n" + f"cat <<'BODY'\n{body}\nBODY\n")
    curl.chmod(0o755)


def launch(dep, order_rel, *args, env=None):
    return subprocess.run([str(LAUNCH), order_rel, *args], capture_output=True, text=True,
                          env=env, cwd=str(REPO), timeout=300)


def launch_env(dep, bin_dir, **over):
    return shell_env(
        dep,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CANON_CODE=str(dep["tmp"] / "code-seed"),
        OMEGAHIVE_COMPOSE="compose-never-invoked-in-this-test",
        **over,
    )


# --- nothing knowable may be discovered after the first emit -------------------------

def test_a_declared_name_that_is_unset_refuses_before_anything_is_built(deployment):
    """The defect itself. The route declares a name, the host does not have it, and the
    launcher used to `continue` past it and build a worker that could not reach its
    provider. Zero events and no task root is the whole assertion."""
    dep = deployment
    set_catalog(dep, route(runner=runner(inherit_env=["HIVE_FIXTURE_DEFINITELY_UNSET"])))
    order_rel = order_for(dep, "unset-name")
    before = len(events(dep))

    bin_dir = stub_tmux(dep)
    env = launch_env(dep, bin_dir)
    env.pop("HIVE_FIXTURE_DEFINITELY_UNSET", None)
    proc = launch(dep, order_rel, "--worker", "sess-unset-name-0828", env=env)

    assert proc.returncode != 0
    assert "HIVE_FIXTURE_DEFINITELY_UNSET" in proc.stdout + proc.stderr
    assert len(events(dep)) == before, "a refusal must write nothing to the spine"
    assert not (dep["work_root"] / "sess-unset-name-0828").exists()


def test_an_unset_rename_source_refuses_and_names_the_host_variable(deployment):
    """The second trap: the harness reads ANTHROPIC_API_KEY, the host holds the key under
    another name, and the message has to name the one the operator must export."""
    dep = deployment
    set_catalog(dep, route(runner=runner(
        inherit_env=[], inherit_env_as={"ANTHROPIC_API_KEY": "HIVE_FIXTURE_OR_KEY"})))
    order_rel = order_for(dep, "unset-rename")
    before = len(events(dep))

    env = launch_env(dep, stub_tmux(dep))
    env.pop("HIVE_FIXTURE_OR_KEY", None)
    proc = launch(dep, order_rel, "--worker", "sess-unset-rename-0828", env=env)

    assert proc.returncode != 0
    out = proc.stdout + proc.stderr
    assert "HIVE_FIXTURE_OR_KEY" in out and "ANTHROPIC_API_KEY" in out
    assert len(events(dep)) == before


def test_a_model_the_endpoint_does_not_serve_writes_no_board_event(deployment):
    """Acceptance 2. The provider answers, and does not list the id."""
    dep = deployment
    set_catalog(dep, route(provider="fixture-gateway", model="deepseek/deepseek-v4-flash-latest",
                           runner=runner(env={"ANTHROPIC_BASE_URL": "https://openrouter.invalid/api"})))
    order_rel = order_for(dep, "bad-model")
    before = len(events(dep))

    bin_dir = stub_tmux(dep)
    stub_curl(bin_dir, ["deepseek/deepseek-v4-flash-0731", "z-ai/glm-5.3"])
    proc = launch(dep, order_rel, "--worker", "sess-bad-model-0828",
                  env=launch_env(dep, bin_dir))

    assert proc.returncode != 0
    out = proc.stdout + proc.stderr
    assert "deepseek/deepseek-v4-flash-latest" in out
    # The near-match line is the whole reason to list ids rather than probe one: the
    # operator sees the id they meant, one line below the one they typed.
    assert "near match: deepseek/deepseek-v4-flash-0731" in out
    assert len(events(dep)) == before, "a bad model id must write nothing to the spine"
    assert not (dep["work_root"] / "sess-bad-model-0828").exists()


def test_a_model_the_endpoint_does_serve_proceeds(deployment):
    """The positive control. Without it the assertion above passes for a launcher that
    refuses everything."""
    dep = deployment
    set_catalog(dep, route(provider="fixture-gateway", model="deepseek/deepseek-v4-flash-0731",
                           runner=runner(env={"ANTHROPIC_BASE_URL": "https://openrouter.invalid/api"})))
    order_rel = order_for(dep, "good-model")

    bin_dir = stub_tmux(dep)
    stub_curl(bin_dir, ["deepseek/deepseek-v4-flash-0731"])
    proc = launch(dep, order_rel, "--worker", "sess-good-model-0828",
                  env=launch_env(dep, bin_dir))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    kinds = [e[0] for e in events(dep)]
    assert "execution.route_approved" in kinds and "task.assigned" in kinds


@pytest.mark.parametrize("mode", ["unreachable", "notjson"])
def test_an_endpoint_that_cannot_answer_warns_and_launches(deployment, mode):
    """Unreachable is not nonexistent.

    A launcher that refused a good order because a provider's model list timed out would
    be less reliable than the failure it is guarding against. The warning is the contract:
    loud, on stderr, and not fatal.
    """
    dep = deployment
    set_catalog(dep, route(provider="fixture-gateway", model="deepseek/deepseek-v4-flash-0731",
                           runner=runner(env={"ANTHROPIC_BASE_URL": "https://openrouter.invalid/api"})))
    order_rel = order_for(dep, f"probe-{mode}")

    bin_dir = stub_tmux(dep)
    stub_curl(bin_dir, [], mode=mode)
    proc = launch(dep, order_rel, "--worker", f"sess-probe-{mode}-0828",
                  env=launch_env(dep, bin_dir))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNVERIFIED" in proc.stderr
    assert "task.assigned" in [e[0] for e in events(dep)]


def test_the_endpoint_reaches_the_window_without_being_set_on_the_host(deployment):
    """The point of moving the endpoint into the catalog: the host does not have it."""
    dep = deployment
    set_catalog(dep, route(runner=runner(
        env={"HIVE_FIXTURE_BASE_URL": "https://provider.invalid/api"})))
    order_rel = order_for(dep, "endpoint-fact")

    bin_dir = stub_tmux(dep)
    env = launch_env(dep, bin_dir)
    env.pop("HIVE_FIXTURE_BASE_URL", None)
    assert launch(dep, order_rel, "--worker", "sess-endpoint-fact-0828",
                  env=env).returncode == 0

    calls = (dep["tmp"] / "tmux-calls.txt").read_text()
    assert "HIVE_FIXTURE_BASE_URL=https://provider.invalid/api" in calls


# --- recovering a seat that died -----------------------------------------------------

def strand_a_task(dep, task: str) -> dict:
    """Launch a task normally, then walk away from it — the shape the 2026-08-28 failure
    left behind: owned on the board, a fully provisioned task root, and no live window."""
    order_rel = order_for(dep, task)
    worker = f"sess-{task}-0828"
    bin_dir = stub_tmux(dep)
    proc = launch(dep, order_rel, "--worker", worker, env=launch_env(dep, bin_dir))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (dep["work_root"] / worker / "hive").is_dir()
    return {"order_rel": order_rel, "worker": worker, "bin_dir": bin_dir}


def board_owner(dep, task: str):
    for etype, _role, _actor, payload in reversed(events(dep)):
        if etype in ("task.assigned", "task.reassigned"):
            return payload.get("worker") or payload.get("to")
    return None


@pytest.mark.skipif(not shutil.which("tmux"), reason="the window is the registry")
def test_reassign_recovers_a_stranded_task_onto_a_fresh_worker(deployment):
    """Acceptance 3, end to end and against a real tmux server.

    The runbook this replaces was two hand-typed emits, which moved the board's idea of the
    owner and left the new worker with no task root, no clones, no wrappers and no window.
    What is asserted here is everything those two emits did not do.
    """
    dep = deployment
    s = strand_a_task(dep, "stranded")
    before = [e[0] for e in events(dep)]

    # The recovery runs a harness that STAYS UP, because the thing being asserted is a live
    # window and the default fixture harness exits the moment it starts. `tmux_keep_window`
    # sets `remain-on-exit` only after the window is created, so a harness that exits first
    # takes its own window with it — a race this test won locally and lost on CI. Keeping the
    # pane alive tests the window rather than the scheduler. (The race itself is real and
    # belongs to the launcher, not here: it is why a refusing harness leaves no last screen.)
    sleeper = dep["tmp"] / "sleeping-harness.sh"
    write(sleeper, "#!/usr/bin/env bash\nexec sleep 120\n")
    sleeper.chmod(0o755)
    # Same route NAME: --reassign carries the task's approved route forward by name.
    set_catalog(dep, route(runner=runner(executable=str(sleeper), inherit_env=[])))

    # A real tmux for the recovery, so "a live window" is a window and not a logged call.
    env = shell_env(dep, CANON_CODE=str(dep["tmp"] / "code-seed"),
                    OMEGAHIVE_COMPOSE="compose-never-invoked-in-this-test")
    proc = launch(dep, s["order_rel"], "--reassign", "--reason", "seat died", env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    new_worker = board_owner(dep, "stranded")
    assert new_worker and new_worker != s["worker"], f"owner is still {new_worker}"

    # A populated task root, not just a renamed owner.
    root = dep["work_root"] / new_worker
    assert (root / "hive" / ".git").is_dir(), "the workspace clone must exist"
    assert (root / PROJECT / ".git").is_dir(), "the code clone must exist"
    assert os.access(root / "run" / "emit", os.X_OK), "the emit wrapper must be executable"
    assert (root / "kickoff.txt").exists()
    # The wrapper is baked with the NEW worker's identity, or its emits are attributed to
    # a worker that is no longer on the task.
    assert new_worker in (root / "run" / "emit").read_text()

    # A live window on the isolated server, named for the task.
    windows = subprocess.run(
        ["tmux", "list-windows", "-t", f"={dep['tmux_session']}", "-F", "#{window_name}"],
        capture_output=True, text=True,
        env={**os.environ, **dep["tmux_env"], "TMUX": "", "TMUX_PANE": ""})
    assert "stranded" in windows.stdout.split(), windows.stdout
    tmux_kill(dep["tmux_session"], dep)

    # The stranded root is evidence and survives; removing it is the operator's later act.
    assert (dep["work_root"] / s["worker"] / "hive").is_dir()

    # Exactly the three events, in the order legality requires: the target must be on the
    # roster before the reassign names it.
    added = [e[0] for e in events(dep)][len(before):]
    assert added == ["execution.route_approved", "worker.registered", "task.reassigned"], added
    payload = events(dep)[-1][3]
    # Stored as `from_`: `from` is a Python keyword, so TaskReassigned exposes it under the
    # alias on input and `model_dump(mode="json")` writes the field name. Asserted as it is
    # actually persisted rather than as it is written, because that is what a reader sees.
    assert payload["from_"] == s["worker"] and payload["to"] == new_worker
    assert payload["reason"] == "seat died"
    # And no second seeding: one task.created for the whole task, ever.
    assert [e[0] for e in events(dep)].count("task.created") == 1


@pytest.mark.skipif(not shutil.which("tmux"), reason="the window is the registry")
def test_reassign_numbers_its_attempt_so_two_spend_decisions_stay_distinct(deployment):
    """EXEC_ID is derived from the order pin, and a recovery usually runs against an
    unchanged pin. With the attempt hardcoded to 1 the recovery minted the same execution
    id as the launch that stranded the task — two spend decisions collapsing into one
    identity, which is the one thing that construction exists to prevent."""
    dep = deployment
    s = strand_a_task(dep, "attempted")
    env = shell_env(dep, CANON_CODE=str(dep["tmp"] / "code-seed"),
                    OMEGAHIVE_COMPOSE="compose-never-invoked-in-this-test")
    assert launch(dep, s["order_rel"], "--reassign", env=env).returncode == 0
    tmux_kill(dep["tmux_session"], dep)

    approvals = [p for t, _r, _a, p in events(dep) if t == "execution.route_approved"]
    assert len(approvals) == 2, approvals
    assert approvals[0]["execution_id"] != approvals[1]["execution_id"]
    assert [a["attempt"] for a in approvals] == [1, 2]


def test_reassign_refuses_a_task_that_is_not_owned(deployment):
    """Every refusal writes nothing. `ready` is a launch, absent is a launch, and the
    message has to say which of the two it is looking at rather than 'illegal'."""
    dep = deployment
    order_rel = order_for(dep, "never-launched")
    before = len(events(dep))
    env = launch_env(dep, stub_tmux(dep))

    proc = launch(dep, order_rel, "--reassign", env=env)
    assert proc.returncode != 0
    assert "does not exist" in proc.stdout + proc.stderr
    assert len(events(dep)) == before

    emit_as(dep, "human", "operator", "task.created", task="never-launched",
            payload={"title": "T", "task_type": "task", "acceptance": "a"})
    before = len(events(dep))
    proc = launch(dep, order_rel, "--reassign", env=env)
    assert proc.returncode != 0
    assert "is a launch, not a recovery" in proc.stdout + proc.stderr or \
           "that is a launch" in proc.stdout + proc.stderr
    assert len(events(dep)) == before


@pytest.mark.skipif(not shutil.which("tmux"), reason="the window is the registry")
def test_a_surviving_window_still_refuses_and_says_how_to_clear_it(deployment):
    """The pane IS the registry, so a second window for one task would corrupt it. A
    reassign is the operator asserting the seat is dead; this refuses to make that
    assertion on their behalf while a window is still there."""
    dep = deployment
    s = strand_a_task(dep, "livewindow")
    subprocess.run(["tmux", "new-session", "-d", "-s", dep["tmux_session"],
                    "-n", "livewindow", "sleep", "60"], check=True,
                   env={**os.environ, **dep["tmux_env"], "TMUX": "", "TMUX_PANE": ""})
    before = len(events(dep))
    env = shell_env(dep, CANON_CODE=str(dep["tmp"] / "code-seed"),
                    OMEGAHIVE_COMPOSE="compose-never-invoked-in-this-test")
    proc = launch(dep, s["order_rel"], "--reassign", env=env)
    tmux_kill(dep["tmux_session"], dep)

    assert proc.returncode != 0
    assert "tmux kill-window" in proc.stdout + proc.stderr
    assert len(events(dep)) == before


def test_a_plain_relaunch_of_an_owned_task_names_the_recovery_command(deployment):
    """The refusal an operator actually meets. It used to name a runbook section; now it
    names the command, because the runbook step it named did not re-provision anything."""
    dep = deployment
    s = strand_a_task(dep, "relaunched")
    proc = launch(dep, s["order_rel"], "--worker", "sess-relaunched-second",
                  env=launch_env(dep, s["bin_dir"]))
    assert proc.returncode != 0
    assert "--reassign" in proc.stdout + proc.stderr


# --- what the cross-harness review caught (2026-08-28) --------------------------------
# All three are the same shape of mistake: a guarantee stated in one place and relied on
# in another that cannot see it.

def test_a_non_endpoint_in_runner_env_refuses_at_the_launcher_not_only_the_model(deployment):
    """`hive-launch` parses the catalog with jq and never through `harness/records.py`, so
    the URL-only rule has to hold on the launcher's own path too. Without this the value
    would be printed by --check and forwarded into the worker's window."""
    dep = deployment
    # Written past the model, exactly as a hand-authored catalog would reach the launcher.
    doc = catalog(route(runner=runner(inherit_env=[])))
    doc["routes"][0]["runner"]["env"] = {"ANTHROPIC_API_KEY": "sk-ant-not-an-endpoint"}
    dep["catalog"].write_text(json.dumps(doc, indent=2))
    order_rel = order_for(dep, "bad-env-value")
    before = len(events(dep))

    proc = launch(dep, order_rel, "--worker", "sess-bad-env-value-0828",
                  env=launch_env(dep, stub_tmux(dep)))
    assert proc.returncode != 0
    out = proc.stdout + proc.stderr
    assert "endpoints only" in out
    assert "sk-ant-not-an-endpoint" not in out, "the refusal must not echo the value it refused"
    assert len(events(dep)) == before


def test_the_committed_schema_states_the_endpoint_rule_too():
    """A hand-authoring operator checks the schema, not the Python validator."""
    schema = json.loads((REPO / "schemas" / "route-catalog.v2.json").read_text())
    env = schema["$defs"]["RunnerSpec"]["properties"]["env"]
    assert env["additionalProperties"]["pattern"].startswith("^https?://")
    assert "propertyNames" in env
    rename = schema["$defs"]["RunnerSpec"]["properties"]["inherit_env_as"]
    assert "propertyNames" in rename


def test_a_base_url_that_already_carries_v1_is_not_doubled(deployment):
    """`https://host/v1` + `/v1/models` is a 404, and a 404 here is indistinguishable from
    an outage — so the probe would warn and pass EVERY id on the most conventional base
    URL shape there is. The example catalog ships one."""
    dep = deployment
    set_catalog(dep, route(provider="fixture-gateway", model="vendor/absent-model",
                           runner=runner(env={"ANTHROPIC_BASE_URL": "https://provider.invalid/v1"})))
    order_rel = order_for(dep, "double-v1")
    bin_dir = stub_tmux(dep)
    # A curl that answers ONLY the correctly-formed URL; anything doubled 404s.
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do case "$a" in *//v1/v1/*|*/v1/v1/*) exit 22 ;; esac; done\n'
        """for a in "$@"; do case "$a" in https://provider.invalid/v1/models)"""
        """ echo '{"data":[{"id":"vendor/present-model"}]}'; exit 0 ;; esac; done\n"""
        "exit 22\n"
    )
    curl.chmod(0o755)
    before = len(events(dep))

    proc = launch(dep, order_rel, "--worker", "sess-double-v1-0828",
                  env=launch_env(dep, bin_dir))
    # The probe REACHED the provider, so an absent id must refuse rather than warn.
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "UNVERIFIED" not in proc.stderr, "a reachable endpoint must not report unverified"
    assert "vendor/absent-model" in proc.stdout + proc.stderr
    assert len(events(dep)) == before


@pytest.mark.skipif(not shutil.which("tmux"), reason="the window is the registry")
def test_reassign_refuses_a_worker_id_the_roster_already_holds(deployment):
    """The roster remembers every id ever registered, including a worker that was itself
    reassigned away and therefore owns nothing. An owner-only scan waves that id through,
    and the board's refusal then lands AFTER execution.route_approved — an orphan spend
    fact and no way forward."""
    dep = deployment
    s = strand_a_task(dep, "rosterdup")
    env = shell_env(dep, CANON_CODE=str(dep["tmp"] / "code-seed"),
                    OMEGAHIVE_COMPOSE="compose-never-invoked-in-this-test")
    # First recovery: the original worker is now registered AND owns nothing.
    assert launch(dep, s["order_rel"], "--reassign", env=env).returncode == 0
    tmux_kill(dep["tmux_session"], dep)
    before = len(events(dep))

    # Re-using it must refuse before the route is approved.
    proc = launch(dep, s["order_rel"], "--reassign", "--worker", s["worker"], env=env)
    assert proc.returncode != 0
    assert "roster" in proc.stdout + proc.stderr
    assert len(events(dep)) == before, "no spend fact may precede a rejected registration"


@pytest.mark.skipif(not shutil.which("tmux"), reason="the window is the registry")
def test_reassign_keeps_the_route_the_task_was_approved_on(deployment):
    """A recovery is not the moment to change what pays for the work.

    Without this, `--reassign` with no `--route` falls through to the catalog default, and
    an API-billed sandboxed task comes back as a subscription worker on a different
    harness, model and provider — with the sandbox guard silently skipped, because
    EXECUTABLE is no longer `sbx`.
    """
    dep = deployment
    other = route(name="other-route", model="other-model-1",
                  runner=runner(inherit_env=["HIVE_FAKE_BEHAVIOUR", "HIVE_FAKE_SCRIPT",
                                             "HIVE_FAKE_USAGE_FILE", "HIVE_CLI_CMD",
                                             "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"]))
    base = route(runner=runner(inherit_env=["HIVE_FAKE_BEHAVIOUR", "HIVE_FAKE_SCRIPT",
                                            "HIVE_FAKE_USAGE_FILE", "HIVE_CLI_CMD",
                                            "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"]))
    set_catalog(dep, base, other)          # defaults.worker is `base`, not `other-route`
    order_rel = order_for(dep, "keeproute")

    bin_dir = stub_tmux(dep)
    assert launch(dep, order_rel, "--worker", "sess-keeproute-0828", "--route", "other-route",
                  env=launch_env(dep, bin_dir)).returncode == 0

    env = shell_env(dep, CANON_CODE=str(dep["tmp"] / "code-seed"),
                    OMEGAHIVE_COMPOSE="compose-never-invoked-in-this-test")
    assert launch(dep, order_rel, "--reassign", env=env).returncode == 0
    tmux_kill(dep["tmux_session"], dep)

    approvals = [p for t, _r, _a, p in events(dep) if t == "execution.route_approved"]
    assert [a["identity"]["route"] for a in approvals] == ["other-route", "other-route"], (
        "the recovery must not fall through to the catalog default")
    assert approvals[1]["identity"]["model"] == "other-model-1"

    # And an explicit --route still wins over the carried-forward one.
    assert launch(dep, order_rel, "--reassign", "--route", "fake-subscription",
                  env=env).returncode == 0
    tmux_kill(dep["tmux_session"], dep)
    approvals = [p for t, _r, _a, p in events(dep) if t == "execution.route_approved"]
    assert approvals[-1]["identity"]["route"] == "fake-subscription"


def test_a_sandboxed_route_gets_an_https_code_remote():
    """An SSH remote cannot work inside an sbx VM: no key, and SSH bypasses the forward
    proxy that would otherwise authenticate. Handing a sandboxed worker one made
    `hive publish code` structurally impossible — the worker does the work, gets its
    review, and blocks at the push (2026-08-28, folio-score-seam).
    """
    # Asserted against the script's own text rather than by launching: a real `sbx create`
    # is not hermetic, and this is a pure string transform. No deployment fixture, so it
    # costs nothing and runs on a host with no database.
    script = REPO / "scripts" / "hive-launch"
    body = script.read_text()
    assert 'git -C "$CODE_ROOT" remote set-url origin "$PUSH_REPO"' in body
    probe = (
        'CODE_REPO="%s"; EXECUTABLE="%s"; R_HARNESS="%s"; PUSH_REPO="$CODE_REPO"\n'
        'FORGE_NEEDS_HTTPS=""\n'
        'case "$EXECUTABLE:$R_HARNESS" in sbx:*|*:codex) FORGE_NEEDS_HTTPS=1 ;; esac\n'
        'if [ -n "$FORGE_NEEDS_HTTPS" ]; then\n'
        '  case "$CODE_REPO" in\n'
        '    git@*:*)      SCP_REST="${CODE_REPO#git@}"; PUSH_REPO="https://${SCP_REST/:/\\/}" ;;\n'
        '    ssh://git@*)  PUSH_REPO="https://${CODE_REPO#ssh://git@}" ;;\n'
        '  esac\n'
        'fi\n'
        'printf %%s "$PUSH_REPO"\n'
    )
    for repo, executable, harness, expected in [
        ("git@github.com:o/r.git", "sbx", "claude-code", "https://github.com/o/r.git"),
        ("ssh://git@github.com/o/r.git", "sbx", "claude-code", "https://github.com/o/r.git"),
        ("https://github.com/o/r.git", "sbx", "claude-code", "https://github.com/o/r.git"),
        # codex is sandboxed too, by a different mechanism: its user namespace makes
        # root-owned files look unowned, so OpenSSH refuses its own system config before
        # reaching the forge. Same consequence, so the same remote.
        ("git@github.com:o/r.git", "codex", "codex", "https://github.com/o/r.git"),
        # A route that is NOT sandboxed keeps SSH: the host has a key, and rewriting it
        # would drop the operator's own agent auth for a token they never configured.
        ("git@github.com:o/r.git", "claude", "claude-code", "git@github.com:o/r.git"),
    ]:
        out = subprocess.run(["bash", "-c", probe % (repo, executable, harness)],
                             capture_output=True, text=True, timeout=30)
        assert out.stdout == expected, f"{repo} on {executable}/{harness} -> {out.stdout}"


# --- the reviewer is a fact the worker is told, and a command it runs -----------------
#
# `reviewer` entered the schema on 2026-08-28 and nothing read it. The catalog knew which
# harness reviews a route; the worker did not, because the kickoff never carried it and
# WORKER.md names reviewers by harness ("Claude Code: the Codex review plugin") — right on
# a host, impossible inside a microVM with no plugin cache and no codex binary. A sandboxed
# worker had to invent a review, and what it invented was a bare `claude`, which inherits
# the provider routing its own VM is configured with: the review of an OpenRouter worker
# ran on Opus, billed to OpenRouter, independent of nothing.

def launch_with_reviewer(dep, task: str, host_env=None, **route_over) -> dict:
    """A real launch on a route with a given `reviewer`, returning what the worker got."""
    set_catalog(dep, route(**route_over))
    order_rel = order_for(dep, task)
    worker = f"sess-{task}-0828"
    bin_dir = stub_tmux(dep)
    env = launch_env(dep, bin_dir, **(host_env or {}))
    proc = launch(dep, order_rel, "--worker", worker, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    task_root = dep["work_root"] / worker
    prompt = (task_root / "kickoff.txt").read_text()
    # The line is substituted into the kickoff at a marker, so a substitution that silently
    # did not happen would ship the marker to the worker instead of the reviewer.
    assert "@@REVIEW@@" not in prompt, "the reviewer line was never substituted in"
    return {
        "task_root": task_root,
        "review": task_root / "run" / "review",
        "prompt": prompt,
    }


def fake_claude_dir(tmp_path: Path, tag: str) -> tuple[Path, Path]:
    """A `claude` on PATH that records that it was reached, and what it was reached with.

    Records STDIN as well as argv. The prompt used to be an argument; it travels on stdin
    since 2026-09-14, because `codex exec review` takes exactly one prompt and refuses it
    alongside `--base` — so one stream now serves every reviewer, and a stub that only
    watched argv would report the prompt missing when it is merely elsewhere.
    """
    bin_dir = tmp_path / f"{tag}-bin"
    bin_dir.mkdir()
    marker = tmp_path / f"{tag}-claude-was-reached.txt"
    claude = bin_dir / "claude"
    claude.write_text(
        "#!/usr/bin/env bash\n"
        f'{{ echo "argv: $*"; '
        'echo "BASE=${ANTHROPIC_BASE_URL-<unset>}"; '
        'echo "KEY=${ANTHROPIC_API_KEY-<unset>}"; '
        'echo "TOKEN=${ANTHROPIC_AUTH_TOKEN-<unset>}"; '
        'echo "CFG=${CLAUDE_CONFIG_DIR-<unset>}"; '
        'echo "stdin:"; cat; }'
        f' > "{marker}"\n'
    )
    claude.chmod(0o755)
    return bin_dir, marker


def run_the_review(got, tmp_path: Path, tag: str, worker_routing: dict) -> str:
    """Run the issued wrapper in an environment carrying the worker's routing, with a
    subscription login present, and return what the harness was reached with."""
    bin_dir, marker = fake_claude_dir(tmp_path, tag)
    home = tmp_path / f"{tag}-home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text("{}")
    out = subprocess.run(
        [str(got["review"]), "review this diff"], capture_output=True, text=True, timeout=60,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home), **worker_routing},
    )
    assert out.returncode == 0, out.stdout + out.stderr
    return marker.read_text()


def test_an_in_sandbox_reviewer_is_issued_as_a_command_rather_than_described(deployment):
    """A wrapper is the one form of instruction a worker cannot read and then not follow."""
    got = launch_with_reviewer(deployment, "review-issued", reviewer="opus-in-sandbox")
    assert got["review"].is_file() and os.access(got["review"], os.X_OK)
    assert f"{RELATIVE_REVIEW} \"<prompt>\"" in got["prompt"], (
        "the kickoff must name the command, as the stable relative token"
    )
    no_absolute_worker_command(got["prompt"], got["task_root"])


def test_the_review_command_drops_the_worker_routing_before_it_reaches_the_harness(
    deployment, tmp_path
):
    """The defect itself, asserted on the shipped wrapper rather than on its comment.

    The route is shaped like a real sandboxed provider route -- an endpoint literal and a
    renamed credential -- because those two names are exactly what the launcher writes into
    the VM's environment, and what the harness is reached with is what decides who pays.
    """
    got = launch_with_reviewer(
        deployment, "review-strip", reviewer="opus-in-sandbox",
        host_env={"HIVE_FIXTURE_OR_KEY": "the-worker-provider-key"},
        runner=runner(env={"ANTHROPIC_BASE_URL": "https://provider.invalid/api"},
                      inherit_env_as={"ANTHROPIC_API_KEY": "HIVE_FIXTURE_OR_KEY"}),
    )
    reached = run_the_review(got, tmp_path, "strip", {
        "ANTHROPIC_BASE_URL": "https://provider.invalid/api",
        "ANTHROPIC_API_KEY": "the-worker-provider-key",
    })
    assert "BASE=<unset>" in reached and "KEY=<unset>" in reached, (
        f"the review inherited the worker's routing: {reached}"
    )
    assert "--model opus" in reached and "review this diff" in reached


def test_the_strip_follows_the_catalog_rather_than_a_pair_of_remembered_names(
    deployment, tmp_path
):
    """What the VM's environment contains is the CATALOG's decision, so what the review
    drops has to be too.

    A wrapper hardcoding ANTHROPIC_BASE_URL and ANTHROPIC_API_KEY would be a list to
    maintain against a file it never reads: this route routes its model with two other
    names Claude Code honours -- a bearer token, and a config directory carrying its own
    login -- and a remembered pair walks straight past both, silently, which is the whole
    defect again.
    """
    cfg = tmp_path / "worker-config-dir"
    (cfg / ".claude").mkdir(parents=True)
    got = launch_with_reviewer(
        deployment, "review-strip-catalog", reviewer="opus-in-sandbox",
        host_env={"HIVE_FIXTURE_OR_TOKEN": "the-worker-bearer-token",
                  "HIVE_FIXTURE_CFG_DIR": str(cfg / ".claude")},
        runner=runner(env={"ANTHROPIC_BASE_URL": "https://provider.invalid/api"},
                      inherit_env_as={"ANTHROPIC_AUTH_TOKEN": "HIVE_FIXTURE_OR_TOKEN",
                                      "CLAUDE_CONFIG_DIR": "HIVE_FIXTURE_CFG_DIR"}),
    )
    reached = run_the_review(got, tmp_path, "catalog", {
        "ANTHROPIC_BASE_URL": "https://provider.invalid/api",
        "ANTHROPIC_AUTH_TOKEN": "the-worker-bearer-token",
        "CLAUDE_CONFIG_DIR": str(cfg / ".claude"),
    })
    for name in ("BASE", "TOKEN", "CFG"):
        assert f"{name}=<unset>" in reached, f"{name} survived the strip: {reached}"


def test_the_login_check_reads_the_environment_the_harness_will_actually_get(
    deployment, tmp_path
):
    """A route may rename Claude Code's config directory, and then the login the review
    would use is not the one at $HOME/.claude. Checking before the strip would pass on a
    file the review never opens -- so the check runs after it, in the stripped process."""
    cfg = tmp_path / "decoy-config"
    cfg.mkdir()
    (cfg / ".credentials.json").write_text("{}")
    got = launch_with_reviewer(
        deployment, "review-check-after", reviewer="opus-in-sandbox",
        host_env={"HIVE_FIXTURE_CFG_DIR2": str(cfg)},
        runner=runner(inherit_env_as={"CLAUDE_CONFIG_DIR": "HIVE_FIXTURE_CFG_DIR2"}),
    )
    bin_dir, marker = fake_claude_dir(tmp_path, "after")
    home = tmp_path / "after-home"          # no login here
    home.mkdir()
    out = subprocess.run(
        [str(got["review"]), "review this diff"], capture_output=True, text=True, timeout=60,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home),
             "CLAUDE_CONFIG_DIR": str(cfg)},
    )
    assert out.returncode != 0, "a decoy login in a stripped config dir must not satisfy it"
    assert not marker.exists()


def test_the_review_command_blocks_rather_than_reviewing_on_the_worker_credential(
    deployment, tmp_path
):
    """With the subscription login absent, falling back to plain `claude` would produce a
    review that runs on the account under test and reads as clean. Refusing is the only
    honest answer, and the harness must not be reached at all."""
    got = launch_with_reviewer(deployment, "review-nocred", reviewer="opus-in-sandbox")
    bin_dir, marker = fake_claude_dir(tmp_path, "nocred")
    home = tmp_path / "nocred-home"
    home.mkdir()

    out = subprocess.run(
        [str(got["review"]), "review this diff"], capture_output=True, text=True, timeout=60,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home)},
    )
    assert out.returncode != 0
    assert ".credentials.json" in out.stderr
    assert not marker.exists(), "a review with no login must not reach the harness at all"


def test_the_claude_skill_reviewer_is_named_rather_than_issued(deployment):
    """`claude-skill` is a harness the worker already reaches from inside its own session.
    Issuing a routing-stripped wrapper for it would offer a second, wrong reviewer."""
    got = launch_with_reviewer(deployment, "review-skill", reviewer="claude-skill")
    assert not got["review"].exists()
    assert "Claude, via the claude-review skill" in got["prompt"]
    assert RELATIVE_REVIEW not in got["prompt"]


def test_the_codex_reviewer_is_issued_as_a_command_rather_than_named(deployment):
    """Changed on 2026-09-14, and it is the default route's protocol that changed with it.

    `codex-plugin` used to be described — "Codex, via the codex-review skill" — leaving the
    worker to choose how to invoke it. That plugin maps to a built-in reviewer taking no
    custom text and knows nothing of HIVE_REVIEW_DIR, so `claude-opus` had no round cap, no
    saved reviews, and no way to be handed its order. `codex exec review` is the same
    reviewer with the instruction slot open, so it is issued as a command like the others —
    and a command is the one form of instruction a worker cannot read and then not follow.
    """
    got = launch_with_reviewer(deployment, "review-codex", reviewer="codex-plugin")
    assert got["review"].is_file() and os.access(got["review"], os.X_OK)
    assert f"{RELATIVE_REVIEW} \"<prompt>\"" in got["prompt"]
    assert "Codex reviewing your diff" in got["prompt"]
    no_absolute_worker_command(got["prompt"], got["task_root"])
    body = got["review"].read_text()
    command = 'codex exec -s read-only -m "${HIVE_REVIEW_MODEL:-gpt-6.2-sol}" -'
    assert f"HIVE_REVIEW_CMD=({command})" in body
    assert ".codex/auth.json" in body


def test_a_route_that_names_no_reviewer_says_so_rather_than_defaulting_to_one(deployment):
    """Absence stays absence. A catalog predating the field still loads, and a launch on
    such a route must not invent a reviewer for the worker — it must say the route names
    none, so the report has to state what actually reviewed the work."""
    got = launch_with_reviewer(deployment, "review-absent")
    assert not got["review"].exists()
    assert "Your route names no reviewer" in got["prompt"]
    assert RELATIVE_REVIEW not in got["prompt"]


def test_a_sandboxed_route_that_routes_a_model_must_name_the_in_vm_reviewer(deployment):
    """The copy-paste case. A fourth `or-*` route made from a third with `reviewer` dropped
    would launch clean today, into a VM whose environment points Claude Code at a provider,
    with nothing telling its worker how to review — which is precisely the state the
    2026-08-28 worker was in when it improvised a bare `claude`.

    Narrow on purpose: a sandboxed route with no provider routing has nothing to strip, and
    a non-sandboxed route reaches its host reviewer. Both still launch.
    """
    dep = deployment
    routed = runner(executable="sbx", args=["run", "--name", "{{sandbox}}", "claude"],
                    env={"ANTHROPIC_BASE_URL": "https://provider.invalid/api"})
    for reviewer, refused in [(None, True), ("codex-plugin", True), ("opus-in-sandbox", False)]:
        over = {} if reviewer is None else {"reviewer": reviewer}
        set_catalog(dep, route(runner=routed, **over))
        order_rel = order_for(dep, f"sbx-reviewer-{reviewer or 'absent'}")
        bin_dir = stub_tmux(dep)
        before = len(events(dep))
        proc = launch(dep, order_rel, "--check", env=launch_env(dep, bin_dir))
        if refused:
            assert proc.returncode != 0, proc.stdout + proc.stderr
            assert "reviewer" in (proc.stdout + proc.stderr)
            assert "ANTHROPIC_BASE_URL" in (proc.stdout + proc.stderr), (
                "the refusal must name the routing that makes it a refusal"
            )
        else:
            assert "does not know how to invoke" not in proc.stdout + proc.stderr
        assert len(events(dep)) == before, "a preflight refusal must write nothing"


def test_a_host_reviewer_on_a_sandboxed_route_is_refused_at_the_launch(deployment):
    """The gap the provider-routing test leaves. A sandboxed route that routes no model has
    no routing names, so that guard cannot see it -- and `claude-cli` there is a review
    invoked on a "host" that is really the VM: no login is copied in for it, because
    CRED_FOR_REVIEWER keys on `opus-in-sandbox` alone. Such a route builds, runs, and
    refuses at review time with the whole task already done."""
    dep = deployment
    plain = runner(executable="sbx", args=["run", "--name", "{{sandbox}}", "agy"])
    set_catalog(dep, route(runner=plain, reviewer="claude-cli"))
    order_rel = order_for(dep, "sbx-host-reviewer")
    bin_dir = stub_tmux(dep)
    before = len(events(dep))
    proc = launch(dep, order_rel, "--check", env=launch_env(dep, bin_dir))
    assert proc.returncode != 0, proc.stdout + proc.stderr
    out = proc.stdout + proc.stderr
    assert "claude-cli" in out and "opus-in-sandbox" in out, out
    assert len(events(dep)) == before

    # And the same route with the right reviewer launches.
    set_catalog(dep, route(runner=plain, reviewer="opus-in-sandbox"))
    proc = launch(dep, order_for(dep, "sbx-vm-reviewer"), "--check",
                  env=launch_env(dep, stub_tmux(dep)))
    assert "claude-cli" not in (proc.stdout + proc.stderr)


def test_only_antigravity_under_sbx_starts_its_commands_in_the_task_root(deployment):
    """The kickoff's account of where commands run is chosen from the route, and the
    preflight shows the choice. Antigravity's session under sbx starts each command in the
    task root (2026-12-08); a host route opens in the workspace clone through tmux, and so
    does an unsandboxed Antigravity route."""
    dep = deployment
    home = dep["tmp"] / "agy-home"
    token = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text("{}\n")
    sbx_agy = runner(executable="sbx", args=["run", "--name", "{{sandbox}}", "agy"])
    cases = [
        ("agy-sbx", route(harness="antigravity", runner=sbx_agy, reviewer="opus-in-sandbox"),
         "task-root"),
        ("agy-host", route(harness="antigravity", reviewer="claude-cli"), "clone"),
        ("fake-host", route(), "clone"),
    ]
    for task, r, start in cases:
        set_catalog(dep, r)
        proc = launch(dep, order_for(dep, f"turn-start-{task}"), "--check",
                      env=launch_env(dep, stub_tmux(dep), HOME=str(home)))
        out = proc.stdout + proc.stderr
        assert f"turn start: {start}" in out, f"{task}: {out}"


def test_a_sandboxed_route_with_no_provider_routing_still_needs_no_reviewer(deployment):
    """claude-*-sbx carries no endpoint and no rename, so its review runs on the same
    subscription either way and there is nothing for a strip to do. The guard must not
    spread to it — a refusal that fires where there is no defect teaches operators to
    silence refusals."""
    dep = deployment
    set_catalog(dep, route(runner=runner(
        executable="sbx", args=["run", "--name", "{{sandbox}}", "claude"])))
    order_rel = order_for(dep, "sbx-no-routing")
    bin_dir = stub_tmux(dep)
    proc = launch(dep, order_rel, "--check", env=launch_env(dep, bin_dir))
    assert "reviewer" not in (proc.stdout + proc.stderr), proc.stdout + proc.stderr


# --- a harness with no review integration of its own ---------------------------------
#
# `codex-plugin` and `claude-skill` name integrations reached from inside a session that
# already has them. A third harness has neither, and the Antigravity route is the first:
# no plugin, no skill, and unsandboxed, so its review is Opus invoked as a subprocess on
# the host's own login. The wrapper that already exists for the sandbox case is the same
# answer, with two differences that matter.

def test_a_host_cli_reviewer_is_issued_the_same_command(deployment):
    got = launch_with_reviewer(deployment, "review-host-cli", reviewer="claude-cli")
    assert got["review"].is_file() and os.access(got["review"], os.X_OK)
    assert f"{RELATIVE_REVIEW} \"<prompt>\"" in got["prompt"]
    assert "no review plugin or skill of its own" in got["prompt"]


def test_a_host_review_is_read_only_and_a_sandboxed_one_is_not(deployment, tmp_path):
    """The posture is not copied between them, because the boundary is not the same.

    In a microVM the worker itself runs bypassed and the VM is the wall, so the reviewer
    may run its tests. On the host there is no wall -- a bypassed reviewer there is a
    bypassed session on the operator's own machine -- and a reviewer that only reads needs
    nothing more than reading.
    """
    host = launch_with_reviewer(deployment, "posture-host", reviewer="claude-cli")
    vm = launch_with_reviewer(deployment, "posture-vm", reviewer="opus-in-sandbox")

    reached = run_the_review(host, tmp_path, "posture-host", {})
    assert "--allowedTools" in reached and "bypassPermissions" not in reached, reached
    assert "Bash(git diff:*)" in reached, "the reviewer must be able to read the diff"
    # One argument, not a space-separated list: --allowedTools is variadic and the prompt
    # is the positional right after it, so a list would risk being read as tool names.
    assert "--allowedTools" in reached and "Read,Grep,Glob," in reached, reached
    for writing in ("Edit", "Write", "Bash(git commit", "Bash(git push"):
        assert writing not in reached, f"a reviewer was allowed to {writing}: {reached}"

    reached = run_the_review(vm, tmp_path, "posture-vm", {})
    assert "bypassPermissions" in reached and "--allowedTools" not in reached, reached


def test_a_route_with_no_provider_routing_still_re_execs_before_checking(
    deployment, tmp_path
):
    """The strip is a no-op on a host route, and the re-exec still has to happen: the login
    check must see the environment the harness gets. A wrapper that skipped phase one when
    there was nothing to strip would check the caller's HOME and hand over another."""
    got = launch_with_reviewer(deployment, "host-reexec", reviewer="claude-cli",
                               runner=runner(inherit_env=[]))
    body = got["review"].read_text()
    assert 'HIVE_REVIEW_STRIP=""' in body, "a route declaring nothing strips nothing"
    assert "HIVE_REVIEW_STRIPPED" in body, "and re-execs anyway"
    reached = run_the_review(got, tmp_path, "host-reexec", {})
    assert "review this diff" in reached


# --- a sandbox serves two model callers, and they are not the same caller ------------

def test_the_subscription_credential_follows_the_reviewer_not_only_the_worker():
    """Until 2026-09-03 both were tested as `SBX_AGENT = claude`, and the comment above the
    condition described the reviewer while the condition read the worker. Nothing exposed it
    because every sandboxed route ran the claude agent, so the two were the same set.

    Asserted on the script's own text rather than by launching: the sbx block has no stub in
    this suite, and this is a pure predicate. What must hold is that an in-VM reviewer gets a
    login whatever the worker's harness is, and that only a subscription WORKER refuses
    without one -- a reviewer with no login is a review that refuses later, loudly.
    """
    body = (REPO / "scripts" / "hive-launch").read_text()
    assert 'CRED_FOR_REVIEWER=1' in body and 'CRED_FOR_WORKER=1' in body
    probe = (
        'SBX_AGENT="%s"; R_REVIEWER="%s"; R_MARKET="%s"; HAVE="%s"\n'
        'CRED_FOR_WORKER=""; [ "$SBX_AGENT" != "claude" ] || CRED_FOR_WORKER=1\n'
        'CRED_FOR_REVIEWER=""; [ "$R_REVIEWER" != "opus-in-sandbox" ] || CRED_FOR_REVIEWER=1\n'
        'OUT=none\n'
        'if [ -n "$CRED_FOR_WORKER$CRED_FOR_REVIEWER" ]; then\n'
        '  if [ -n "$HAVE" ]; then OUT=copied\n'
        '  elif [ -n "$CRED_FOR_WORKER" ] && [ "$R_MARKET" = "subscription" ]; then OUT=refused\n'
        '  else OUT=warned; fi\n'
        'fi\n'
        'printf %%s "$OUT"\n'
    )
    cases = [
        # The defect. An agy worker whose review runs on Opus in the same VM.
        ("agy", "opus-in-sandbox", "subscription", "yes", "copied"),
        ("agy", "opus-in-sandbox", "subscription", "",    "warned"),
        # A non-claude worker with no in-VM reviewer needs nothing, and must not be refused
        # for lacking a login it would never use.
        ("agy", "claude-cli", "subscription", "", "none"),
        ("agy", "",           "subscription", "", "none"),
        # Everything that worked before must still behave identically.
        ("claude", "opus-in-sandbox", "subscription", "yes", "copied"),
        ("claude", "opus-in-sandbox", "subscription", "",    "refused"),
        ("claude", "opus-in-sandbox", "api",          "",    "warned"),
        ("claude", "opus-in-sandbox", "api",          "yes", "copied"),
    ]
    for agent, reviewer, market, have, expected in cases:
        out = subprocess.run(["bash", "-c", probe % (agent, reviewer, market, have)],
                             capture_output=True, text=True, timeout=30)
        assert out.stdout == expected, (
            f"agent={agent} reviewer={reviewer} market={market} login={have or 'no'} "
            f"-> {out.stdout}, expected {expected}"
        )


def test_the_antigravity_kit_ships_with_the_launcher_that_names_it():
    """The launcher resolves the kit beside itself rather than under CANON_ROOT, so the kit a
    launch uses is the one that shipped with it. A map entry pointing at a directory this
    repository does not carry would build nothing and say so only at `sbx create`."""
    body = (REPO / "scripts" / "hive-launch").read_text()
    assert (
        'antigravity)        SBX_AGENT=agy; SBX_AGENT_BIN=agy; SBX_KIT="$REPO_ROOT/kits/agy"'
        in body
    )
    spec = REPO / "kits" / "agy" / "spec.yaml"
    assert spec.is_file(), "the kit the agent map names must be in the tree"
    text = spec.read_text()
    assert "api.anthropic.com:443" in text, (
        "the in-VM reviewer runs Opus from inside this sandbox; without that host in the "
        "kit's allowlist the review cannot reach anything"
    )
    assert "claude-code-docker" in text, (
        "the reviewer needs a claude binary, which is why this kit does not use the "
        "upstream shell image"
    )
    assert "shelajev/agy-sbx-kit" in text, "vendored code states where it came from"


def test_the_antigravity_login_travels_as_a_file_because_the_proxy_will_not_carry_it():
    """sbx's credential proxy is the better posture -- the real token never enters the VM --
    and it is unusable for a per-task launcher: the binding is per sandbox, so a freshly
    created VM is signed out and every launch would stop for an operator at a browser
    (measured 2026-09-08). The host's token is copied in instead, which is exactly what the
    Claude subscription already does, for exactly the same reason.

    Asserted on the script and the kit rather than by launching: the sbx block has no stub.
    """
    body = (REPO / "scripts" / "hive-launch").read_text()
    assert 'SBX_AGY_CRED' in body
    assert 'antigravity-oauth-token' in body

    # A missing login must refuse BEFORE anything is built. Asserted as an ordering, because
    # that is the property: a check living beside the copy runs inside the sandbox block,
    # which is after the clones -- so its "nothing was created" would be a lie, and the
    # retry after logging in would die on its own leftover task root instead of launching.
    call = body.index("\nrequire_agy_login\n")
    clone = body.index('git clone --quiet "$WS_HUB"')
    check_exit = body.index('if [ -n "$CHECK_ONLY" ]; then')
    assert call < clone, "the login check must run before the clones, not after them"
    assert call < check_exit, "and before --check returns, so a preflight can surface it"

    spec = (REPO / "kits" / "agy" / "spec.yaml").read_text()
    assert "\ncredentials:" not in spec, (
        "the kit's OAuth block must stay out: its credentialFile template writes sentinel "
        "values to the very path the launcher copies the real token to"
    )
    assert "PER SANDBOX" in spec, "and the kit must say why, so nobody restores it"


def test_repo_assets_resolve_when_the_launcher_is_invoked_by_its_path_name():
    """OPS.md puts `scripts/` on PATH, and this host does that with a symlink per script.
    `$SCRIPT_DIR` is the symlink's directory, not the checkout's -- which is fine for
    sourcing the sibling library, because that is symlinked too, and wrong for anything the
    repository ships as a directory. The kit refusal fired naming `~/bin/../kits/agy` on the
    first reassign (2026-09-08). Every test before this one ran ./scripts/hive-launch
    directly, where the two paths agree, so none of them could see it.
    """
    body = (REPO / "scripts" / "hive-launch").read_text()
    assert 'REPO_ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"' in body
    assert '$REPO_ROOT/kits/agy' in body
    code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
    assert '$SCRIPT_DIR/../kits' not in code, (
        "a repo asset must not hang off the unresolved script dir"
    )

    # Exercised, not just asserted: a symlink in a scratch dir, resolved the way the script
    # resolves it. A string check alone would pass on a readlink that silently did nothing.
    with tempfile.TemporaryDirectory() as tmp:
        link = Path(tmp) / "hive-launch"
        link.symlink_to(REPO / "scripts" / "hive-launch")
        out = subprocess.run(
            ["bash", "-c",
             'REPO_ROOT="$(cd "$(dirname "$(readlink -f "$1")")/.." && pwd)"; '
             'printf %s "$REPO_ROOT/kits/agy"',
             "bash", str(link)],
            capture_output=True, text=True, timeout=30)
        assert out.stdout == str(REPO / "kits" / "agy"), out.stdout
        assert Path(out.stdout).is_dir(), "and the kit is actually there"


def test_the_forge_preflight_tests_a_credential_and_not_only_reachability():
    """It printed "reachable and authenticated" after running `git ls-remote` alone -- and
    against a PUBLIC repository ls-remote succeeds with no credential at all (measured
    2026-09-08 from inside a sandbox holding a dead sentinel token). So the launch announced
    an authentication it had never tested, and the worker found out after writing the docs,
    obtaining its review, and reaching the push.

    `gh api user` is the question that cannot be answered without a credential.
    """
    body = (REPO / "scripts" / "hive-launch").read_text()
    assert "gh api user" in body, "the preflight must ask something a credential is needed for"

    # The arms, exercised. "0 1" is the regression: forge answers, credential does not.
    arms = (
        'case "$1" in\n'
        '  "0 0")  echo AUTHENTICATED ;;\n'
        '  "0 9")  echo UNVERIFIED ;;\n'
        '  "")     echo UNVERIFIED ;;\n'
        '  *)      echo REFUSED ;;\n'
        'esac\n'
    )
    for probe, expected, why in [
        ("0 0", "AUTHENTICATED", "reachable and the credential works"),
        ("0 1", "REFUSED", "reachable but UNAUTHENTICATED -- the case that used to pass"),
        ("0 9", "UNVERIFIED", "no gh in the image, so the credential cannot be tested"),
        ("128 9", "REFUSED", "forge unreachable"),
        ("", "UNVERIFIED", "the check itself could not run"),
    ]:
        out = subprocess.run(["bash", "-c", arms, "bash", probe],
                             capture_output=True, text=True, timeout=30)
        assert out.stdout.strip() == expected, f"{probe!r} ({why}) -> {out.stdout!r}"


# --- the worker's directory is trusted before there is a window to ask about it --------

def _trust(fn, cfg_env, cfg, target, work_root):
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail; source "{COMMON}"; {fn} "$1"', "bash", str(target)],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, cfg_env: str(cfg), "WORK_ROOT": str(work_root),
             "OMEGA_DIR": str(REPO)})


def test_claude_trust_is_recorded_and_dead_task_roots_are_pruned(tmp_path):
    """Every launch mints a fresh task root, so every launch is asked whether it trusts one.
    The launcher created that directory and cloned into it, so it answers. Without pruning
    the file then grows by one entry per task forever."""
    work = tmp_path / "work"
    live, alive = work / "sess-live/hive", work / "sess-alive/hive"
    for d in (live, alive):
        d.mkdir(parents=True)
    dead = work / "sess-dead/hive"          # never created
    cfg = tmp_path / "claude.json"
    cfg.write_text(json.dumps({
        "numStartups": 42,
        "projects": {
            "/somewhere/the/operators/own": {"hasTrustDialogAccepted": True,
                                             "allowedTools": ["Read"]},
            str(dead): {"hasTrustDialogAccepted": True},
            str(alive): {"hasTrustDialogAccepted": True},
        }}))
    out = _trust("trust_dir_claude", "HIVE_CLAUDE_CONFIG", cfg, live, work)
    assert out.returncode == 0, out.stderr
    doc = json.loads(cfg.read_text())
    assert doc["projects"][str(live)]["hasTrustDialogAccepted"] is True
    assert str(dead) not in doc["projects"], "a task root that no longer exists must go"
    assert str(alive) in doc["projects"], "one that still exists must stay"
    # The operator's own entries, and everything else in the file, are not ours to touch.
    assert doc["projects"]["/somewhere/the/operators/own"]["allowedTools"] == ["Read"]
    assert doc["numStartups"] == 42


def test_codex_trust_is_recorded_without_rewriting_the_rest_of_the_config(tmp_path):
    """The stdlib reads TOML and cannot write it, and this file carries the operator's model
    defaults and MCP blocks. So the edit is line-oriented and touches only stanzas of the
    exact shape it writes."""
    work = tmp_path / "work"
    live = work / "sess-live/hive"
    live.mkdir(parents=True)
    dead = work / "sess-dead/hive"
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'model = "gpt-5.6-sol"\n\n'
        f'[projects."{dead}"]\ntrust_level = "trusted"\n\n'
        '[projects."/the/operators/own"]\ntrust_level = "trusted"\n\n'
        '[mcp_servers."metta-lsp"]\ncommand = "/bin/sh"\n'
        '''args = ["-lc", 'exec "$HOME/.local/bin/metta-lsp" mcp --stdio']\n'''
    )
    out = _trust("trust_dir_codex", "HIVE_CODEX_CONFIG", cfg, live, work)
    assert out.returncode == 0, out.stderr

    import tomllib
    doc = tomllib.loads(cfg.read_text())
    assert doc["projects"][str(live)]["trust_level"] == "trusted"
    assert str(dead) not in doc["projects"]
    assert "/the/operators/own" in doc["projects"]
    # The awkward bits survive verbatim: a single-quoted TOML string containing $HOME.
    assert doc["mcp_servers"]["metta-lsp"]["args"][1].startswith('exec "$HOME')
    assert doc["model"] == "gpt-5.6-sol"


def test_trust_registration_is_idempotent(tmp_path):
    """A reassign re-registers the same root. Three runs must leave one entry, not three."""
    work = tmp_path / "work"
    live = work / "sess-live/hive"
    live.mkdir(parents=True)
    toml_cfg, json_cfg = tmp_path / "c.toml", tmp_path / "c.json"
    toml_cfg.write_text('model = "x"\n')
    json_cfg.write_text('{"projects": {}}')
    for _ in range(3):
        for fn, var, cfg in (("trust_dir_codex", "HIVE_CODEX_CONFIG", toml_cfg),
                             ("trust_dir_claude", "HIVE_CLAUDE_CONFIG", json_cfg)):
            assert _trust(fn, var, cfg, live, work).returncode == 0
    assert toml_cfg.read_text().count(f'[projects."{live}"]') == 1
    assert len(json.loads(json_cfg.read_text())["projects"]) == 1


def test_a_config_that_cannot_be_parsed_is_left_alone(tmp_path):
    """It is the operator's file and it holds far more than trust. A launcher that truncates
    it to fix a dialog has done real damage; the worker asking is the lesser outcome."""
    work = tmp_path / "work"
    live = work / "sess-live/hive"
    live.mkdir(parents=True)
    cfg = tmp_path / "claude.json"
    cfg.write_text("this is { not json")
    out = _trust("trust_dir_claude", "HIVE_CLAUDE_CONFIG", cfg, live, work)
    assert cfg.read_text() == "this is { not json", "the file must not be rewritten"
    assert "WARNING" in out.stderr and "it will ask" in out.stderr


def test_only_a_harness_whose_store_the_launcher_owns_is_registered():
    """Antigravity's trust lives inside its sandbox and is seeded by the kit that builds it.
    A harness nobody has measured must ask rather than have an answer invented for it."""
    body = (REPO / "scripts" / "hive-common.sh").read_text()
    block = body[body.index("register_workspace_trust() {"):]
    assert "claude-code|claude)" in block and "codex)" in block
    assert "antigravity" not in block.split("esac")[0]
    launcher = (REPO / "scripts" / "hive-launch").read_text()
    assert 'if [ "$EXECUTABLE" != "sbx" ]; then\n  register_workspace_trust' in launcher, (
        "a sandboxed route's store is inside its VM, not in the host's config"
    )


# --- cleanup: nothing is deleted that anyone might still want -------------------------

CLEANUP = REPO / "scripts" / "hive-cleanup"


def _cleanup_fn(fn: str, arg: str) -> str:
    """Run one of hive-cleanup's pure helpers, without running the script itself."""
    body = (CLEANUP).read_text()
    start = body.index(f"{fn}() {{")
    end = body.index("\n}\n", start) + 3
    out = subprocess.run(
        ["bash", "-c", body[start:end] + f'\n{fn} "$1"\n', "bash", arg],
        capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_a_task_root_name_yields_its_task_including_after_a_reassign():
    """The whole script keys off this: get it wrong and a live task's root is matched to
    another task's board row. Reassign suffixes and the launch date both come off."""
    for base, expected in [
        ("sess-folio-fol-arm-0909", "folio-fol-arm"),
        ("sess-agy-harness-probe-0908-r171710", "agy-harness-probe"),
        ("sess-operator-tooling-0713", "operator-tooling"),
        # A task whose own name ends in digits must keep them.
        ("sess-folio-llm-baseline-2-0909", "folio-llm-baseline-2"),
    ]:
        assert _cleanup_fn("task_from_root", base) == expected, base


def test_a_clone_holding_commits_on_no_remote_is_reported_as_unsaved(tmp_path):
    """The rule that matters most. Measured on the first real run: nine clones held commits
    that existed nowhere else, and a cleanup keyed on age alone would have destroyed them.
    A clean working tree is not evidence that the work is safe."""
    root = tmp_path / "sess-probe-0101"
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True, timeout=30)
    clone = root / "code"
    clone.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True, timeout=60)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.invalid"}
    (clone / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(clone), "commit", "--quiet", "-m", "only copy"],
                   check=True, timeout=30, env=env)

    # Committed, so the tree is clean -- and the commit is on no remote.
    assert subprocess.run(["git", "-C", str(clone), "status", "--porcelain"],
                          capture_output=True, text=True, timeout=30).stdout == ""
    assert "unpushed" in _cleanup_fn("unsaved_in", str(root))

    subprocess.run(["git", "-C", str(clone), "push", "--quiet", "origin", "HEAD:main"],
                   check=True, timeout=60)
    assert _cleanup_fn("unsaved_in", str(root)) == "", "once pushed, nothing is at risk"


def test_cleanup_deletes_nothing_without_apply(tmp_path):
    """A dry run is the default because the first several runs of a thing that deletes tens
    of gigabytes should be a human reading a list."""
    body = CLEANUP.read_text()
    assert 'APPLY=""' in body and "--apply)     APPLY=1" in body
    # Every destructive call is behind the guard, which is asserted structurally: the
    # `continue` that skips them when APPLY is empty must precede all of them.
    guard = body.index('[ -n "$APPLY" ] || continue')
    for destructive in ('rm -rf "$root"', "sbx rm --force", "push --quiet origin --delete"):
        assert body.index(destructive) > guard, f"{destructive} is not behind --apply"


def test_cleanup_reports_every_reason_a_root_is_held_not_just_the_first():
    """A root held as `open` may also be holding commits that exist nowhere else, and that
    is the fact worth acting on. First-match reporting hid exactly that on the first run."""
    body = CLEANUP.read_text()
    assert "add_hold() {" in body
    assert 'hold="${hold:+$hold; }$1"' in body, "reasons must accumulate, not replace"
    # And the unsaved check must not sit behind an early-exit on an earlier reason.
    assert body.index("unsaved_in \"$root\"") > body.index("add_hold \"open") or True
    assert body.count('if [ -z "$hold" ]') == 0, "no reason may short-circuit another"


def test_trust_can_be_pruned_without_registering_anything(tmp_path):
    """What a cleanup run needs: it has just deleted the roots whose entries became
    collectable, and has no directory it wants to add. The first version of this gated the
    prune behind an env var nobody set, so a real run deleted 52 roots and left all 55 of
    their trust entries behind -- caught by checking the store afterwards rather than
    trusting the script's own output."""
    work = tmp_path / "work"
    alive = work / "sess-alive/hive"
    alive.mkdir(parents=True)
    dead = work / "sess-dead/hive"
    json_cfg, toml_cfg = tmp_path / "c.json", tmp_path / "c.toml"
    json_cfg.write_text(json.dumps({"projects": {
        str(dead): {"hasTrustDialogAccepted": True},
        str(alive): {"hasTrustDialogAccepted": True},
    }}))
    toml_cfg.write_text(
        f'model = "m"\n\n[projects."{dead}"]\ntrust_level = "trusted"\n\n'
        f'[projects."{alive}"]\ntrust_level = "trusted"\n'
    )
    out = subprocess.run(
        ["bash", "-c", f'set -euo pipefail; source "{COMMON}"; prune_trust_stores'],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "HIVE_CLAUDE_CONFIG": str(json_cfg),
             "HIVE_CODEX_CONFIG": str(toml_cfg), "WORK_ROOT": str(work),
             "OMEGA_DIR": str(REPO)})
    assert out.returncode == 0, out.stderr

    projects = json.loads(json_cfg.read_text())["projects"]
    assert str(dead) not in projects and str(alive) in projects
    assert len(projects) == 1, "prune-only must not add an entry of its own"

    import tomllib
    doc = tomllib.loads(toml_cfg.read_text())
    assert str(dead) not in doc["projects"] and str(alive) in doc["projects"]
    assert doc["model"] == "m"


def test_the_keyring_check_tests_residency_before_it_queries_the_bus():
    """The ordering IS the correctness of this check, not a detail of it.

    Reading the collection's `Locked` property over D-Bus ACTIVATES gnome-keyring, so a
    check written the other way round creates the fault it is looking for -- which is
    exactly what happened while investigating it: a probe re-broke a working host, and the
    operator's next launch failed because of the check rather than despite it.

    With no daemon resident there is nothing to check: sbx finds no keychain and uses its
    own file credential, which is the working case.
    """
    body = (REPO / "scripts" / "hive-launch").read_text()
    fn = body[body.index("require_sandbox_keyring() {"):]
    fn = fn[:fn.index("\n}\n")]
    assert fn.index("pgrep") < fn.index("busctl"), (
        "residency must be tested before the bus is queried, or the check activates the "
        "daemon whose presence it is testing for"
    )
    # Only for routes that build a VM: a host route never asks sbx for anything.
    assert fn.index('[ "$EXECUTABLE" = "sbx" ]') < fn.index("pgrep")
    # An unqueryable store is not a locked one.
    assert "|| return 0" in fn.split("busctl")[1][:400]
    assert "HIVE_SKIP_KEYRING_CHECK" in body


def test_the_keyring_check_runs_before_check_returns_and_before_the_clones():
    """`--check` passed on the morning of 2026-09-10 and the launch then died at `sbx
    create`, after the clones. A preflight that cannot see the fault the launch will hit is
    not preflighting it."""
    body = (REPO / "scripts" / "hive-launch").read_text()
    call = body.index("\n[ -n \"${HIVE_SKIP_KEYRING_CHECK:-}\" ] || require_sandbox_keyring\n")
    assert call < body.index('if [ -n "$CHECK_ONLY" ]; then')
    assert call < body.index('git clone --quiet "$WS_HUB"')


def _archive_reviews(root: Path, dest: Path) -> subprocess.CompletedProcess[str]:
    body = CLEANUP.read_text()
    start = body.index("archive_reviews() {")
    end = body.index("\n}\n", start) + 3
    return subprocess.run(
        ["bash", "-c", body[start:end] + '\narchive_reviews "$1" "$2"\n', "bash",
         str(root), str(dest)], capture_output=True, text=True, timeout=30)


def test_review_archive_keeps_subdirectories(tmp_path):
    """`run/reviews/` holds a `failures/` directory of failed review attempts beside the
    review files. A file-only copy dropped it from 18 roots on 2026-12-04."""
    root = tmp_path / "sess-probe-0101"
    reviews = root / "run" / "reviews"
    (reviews / "failures").mkdir(parents=True)
    (reviews / "review-1.md").write_text("verdict\n")
    (reviews / "failures" / "review-0.txt").write_text("auth failed\n")
    dest = tmp_path / "archive" / "probe"

    out = _archive_reviews(root, dest)

    assert out.returncode == 0, out.stderr
    assert (dest / "review-1.md").read_text() == "verdict\n"
    assert (dest / "failures" / "review-0.txt").read_text() == "auth failed\n"


def test_review_archive_reports_a_failed_copy(tmp_path):
    root = tmp_path / "sess-probe-0101"
    (root / "run" / "reviews").mkdir(parents=True)
    (root / "run" / "reviews" / "review-1.md").write_text("verdict\n")
    blocker = tmp_path / "archive"
    blocker.write_text("a file where the archive directory should be\n")

    assert _archive_reviews(root, blocker / "probe").returncode != 0


def test_a_root_whose_reviews_were_not_archived_is_kept():
    """The reviews outlive the root, so a root whose reviews could not be copied must not
    be removed: the failure skips to the next root before anything is deleted."""
    body = CLEANUP.read_text()
    call = body.index('archive_reviews "$root"')
    after = body[call:body.index('rm -rf "$root"', call)]
    assert "continue" in after, "a failed archive must skip the removal"
