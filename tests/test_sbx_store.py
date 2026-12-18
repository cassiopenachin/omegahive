"""sbx keeps its credentials in its file store, never in the desktop's login keyring.

sbx uses the Secret Service whenever it can reach a session bus, and on a host reached over
SSH the login keyring it finds there is locked whenever gnome-keyring has restarted: sbx
then waits on an unlock prompt nobody can answer and every sandboxed route hangs
(2026-09-08, 2026-12-14). Hiding the bus from every sbx process puts it on its file store
for good, and leaves the keyring to the desktop.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WRAPPER = REPO / "scripts" / "bin" / "sbx"
STORE = REPO / "scripts" / "sbx-store.sh"
HIDDEN = "unix:path=/nonexistent"


def _stub(bindir: Path, name: str, body: str) -> Path:
    bindir.mkdir(parents=True, exist_ok=True)
    p = bindir / name
    p.write_text("#!/usr/bin/env bash\n" + body + "\n")
    p.chmod(0o755)
    return p


def _usr_bin_without_sbx(tmp_path: Path) -> Path:
    """This host's /usr/bin minus sbx, so a test can be a host with no sbx installed."""
    no_sbx = tmp_path / "usr-bin"
    no_sbx.mkdir()
    for name in os.listdir("/usr/bin"):
        if name != "sbx":
            (no_sbx / name).symlink_to(Path("/usr/bin") / name)
    return no_sbx


# --- the wrapper ---------------------------------------------------------------------------

def _real_sbx(tmp_path: Path) -> Path:
    """A stand-in for the real sbx that reports the bus it was given and its arguments.
    Beside it, a systemctl that reports the daemon's unit running, so these tests never
    reach the host's own unit."""
    _stub(tmp_path / "real", "systemctl", "echo LoadState=loaded; echo ActiveState=active")
    return _stub(tmp_path / "real", "sbx",
                 '[ "$*" = "daemon status" ] && { echo "Status: running"; exit 0; }\n'
                 'echo "bus=${DBUS_SESSION_BUS_ADDRESS-unset} args=$*"')


def test_the_wrapper_hides_the_bus_and_runs_the_real_sbx(tmp_path):
    real = _real_sbx(tmp_path)
    env = {**os.environ, "PATH": f"{WRAPPER.parent}:{real.parent}:/usr/bin:/bin",
           "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
    out = subprocess.run([str(WRAPPER), "ls", "-q"], env=env, capture_output=True,
                         text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"bus={HIDDEN} args=ls -q"


def test_a_link_to_the_wrapper_earlier_on_path_does_not_loop(tmp_path):
    """The operator's ~/.local/bin/sbx is a link to the wrapper, and the hive scripts also
    put the wrapper's own directory on PATH; the wrapper must skip every copy of itself."""
    real = _real_sbx(tmp_path)
    link_dir = tmp_path / "local-bin"
    link_dir.mkdir()
    (link_dir / "sbx").symlink_to(WRAPPER)
    env = {**os.environ,
           "PATH": f"{WRAPPER.parent}:{link_dir}:{real.parent}:/usr/bin:/bin"}
    out = subprocess.run([str(link_dir / "sbx"), "version"], env=env, capture_output=True,
                         text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"bus={HIDDEN} args=version"


def test_the_wrapper_says_so_when_there_is_no_real_sbx(tmp_path):
    env = {**os.environ, "PATH": f"{WRAPPER.parent}:{_usr_bin_without_sbx(tmp_path)}"}
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.returncode == 127
    assert "no sbx" in out.stderr


def test_the_hive_scripts_reach_sbx_through_the_wrapper():
    """Every script that sources hive-common.sh, and so every `sbx` call in it (including
    ones run through `timeout`, which a shell function would miss)."""
    out = subprocess.run(
        ["bash", "-c", f'source "{REPO}/scripts/hive-common.sh"; command -v sbx'],
        capture_output=True, text=True, cwd=REPO, timeout=30)
    assert out.stdout.strip() == str(WRAPPER), out.stderr


def test_a_sandboxed_worker_window_runs_the_wrapper_by_absolute_path():
    """The tmux server's PATH holds neither ~/bin nor the scripts, so the window's command
    must name the wrapper itself."""
    body = (REPO / "scripts" / "hive-launch").read_text()
    assert 'ARGV=("$HIVE_SBX_WRAPPER")' in body


def test_deploy_checks_reaches_sbx_through_the_wrapper():
    body = (REPO / "scripts" / "deploy_checks.sh").read_text()
    assert "sbx_use_wrapper" in body
    assert body.index("sbx_use_wrapper") < body.index("timeout 30 sbx ls")


# --- seeing a process that can still reach the keyring --------------------------------------

def _unhidden(tmp_path: Path, procs: dict[str, dict[str, str] | None],
              exes: dict[str, str] | None = None) -> list[str]:
    """Run sbx_unhidden_pids over a fake /proc holding `procs` (pid -> environment; None
    for a process that exited after pgrep listed it). `exes` overrides a pid's executable,
    which is otherwise the real sbx."""
    proc_root = tmp_path / "proc"
    for pid, environ in procs.items():
        if environ is None:
            continue
        (proc_root / pid).mkdir(parents=True)
        (proc_root / pid / "environ").write_bytes(
            b"".join(f"{k}={v}".encode() + b"\0" for k, v in environ.items()))
        (proc_root / pid / "exe").symlink_to((exes or {}).get(pid, "/usr/bin/sbx"))
    bindir = tmp_path / "bin"
    _stub(bindir, "pgrep", "echo " + " ".join(procs))
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
           "HIVE_PROC_ROOT": str(proc_root)}
    out = subprocess.run(["bash", "-c", f'source "{STORE}"; sbx_unhidden_pids'], env=env,
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert out.stderr == "", out.stderr
    return out.stdout.split()


def test_every_sbx_process_with_the_bus_hidden_passes(tmp_path):
    assert _unhidden(tmp_path, {"200": {"DBUS_SESSION_BUS_ADDRESS": HIDDEN},
                                "201": {"DBUS_SESSION_BUS_ADDRESS": HIDDEN}}) == []


def test_a_process_that_sees_the_bus_is_named(tmp_path):
    """One caller that still sees the bus reads the keyring while the rest read the file:
    the split that gave every `sbx create` a 401 on 2026-12-02."""
    assert _unhidden(tmp_path, {
        "200": {"DBUS_SESSION_BUS_ADDRESS": HIDDEN},
        "201": {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"},
        "202": {"HOME": "/home/x"},          # unset: godbus falls back to the runtime dir
    }) == ["201", "202"]


def test_the_wrapper_itself_is_not_mistaken_for_an_sbx_that_sees_the_bus(tmp_path):
    """The wrapper is a shell script named sbx; for a moment before it execs the real sbx,
    pgrep finds it with the caller's environment."""
    assert _unhidden(tmp_path, {"300": {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/x"}},
                     exes={"300": "/usr/bin/dash"}) == []


def test_an_sbx_that_exits_mid_check_is_not_reported(tmp_path):
    assert _unhidden(tmp_path, {"200": {"DBUS_SESSION_BUS_ADDRESS": HIDDEN},
                                "201": None}) == []


def test_no_running_sbx_is_nothing_to_report(tmp_path):
    assert _unhidden(tmp_path, {}) == []


def test_the_fix_text_names_the_unit_the_link_and_the_one_time_move():
    out = subprocess.run(["bash", "-c", f'source "{STORE}"; sbx_file_store_fix_text'],
                         capture_output=True, text=True, cwd=REPO, timeout=30).stdout
    assert "systemctl --user restart sbx-daemon" in out
    assert f"{REPO}/scripts/bin/sbx" in out and "~/.local/bin/sbx" in out
    assert f"{REPO}/deploy/systemd/sbx-daemon.service" in out
    assert "README-sbx.md" in out
    assert "HIVE_SKIP_SBX_STORE_CHECK" in out   # workers launched before the change


# --- where the check runs ------------------------------------------------------------------

def _launch_fn(body: str) -> str:
    fn = body[body.index("require_sbx_file_store() {"):]
    return fn[:fn.index("\n}\n")]


def test_the_launcher_refuses_a_sandboxed_route_while_a_sbx_process_sees_the_bus():
    fn = _launch_fn((REPO / "scripts" / "hive-launch").read_text())
    # Only for routes that build a VM: a host route never asks sbx for anything.
    assert fn.index('[ "$EXECUTABLE" = "sbx" ]') < fn.index("sbx_unhidden_pids")
    assert "die " in fn and "sbx_file_store_fix_text" in fn


def test_the_store_check_runs_before_check_returns_and_before_the_clones():
    """`--check` passed on 2026-09-10 and the launch then died at `sbx create`, after the
    clones. A preflight that cannot see the fault the launch will hit is not preflighting."""
    body = (REPO / "scripts" / "hive-launch").read_text()
    call = body.index('\n[ -n "${HIVE_SKIP_SBX_STORE_CHECK:-}" ] || require_sbx_file_store\n')
    assert call < body.index('if [ -n "$CHECK_ONLY" ]; then')
    assert call < body.index('git clone --quiet "$WS_HUB"')


def test_the_launcher_and_deploy_checks_share_the_store_helpers():
    for script in ("hive-launch", "deploy_checks.sh"):
        body = (REPO / "scripts" / script).read_text()
        assert "sbx_unhidden_pids" in body, script
        assert "sbx_file_store_fix_text" in body, script
        assert "busctl" not in body, f"{script} still asks the keyring"
    checks = (REPO / "scripts" / "deploy_checks.sh").read_text()
    # The small file only: sourcing hive-common.sh would also load the deployment policy.
    assert "source scripts/sbx-store.sh" in checks
    assert "source scripts/hive-common.sh" not in checks


def test_the_daemon_unit_hides_the_bus():
    unit = (REPO / "deploy" / "systemd" / "sbx-daemon.service").read_text()
    assert f"Environment=DBUS_SESSION_BUS_ADDRESS={HIDDEN}" in unit
    assert (REPO / "scripts" / "sbx-store.sh").read_text().count(f'"{HIDDEN}"') == 1
    assert HIDDEN in WRAPPER.read_text()


def test_the_wrapper_does_not_count_as_an_installed_sbx(tmp_path):
    """A launch refuses a missing executable before anything is built. The wrapper being on
    PATH must not make a host with no sbx look like one that has it."""
    no_sbx = _usr_bin_without_sbx(tmp_path)
    out = subprocess.run(
        ["bash", "-c", f'source "{REPO}/scripts/hive-common.sh"; '
                       'require_executable sbx vm-route; echo reached'],
        env={**os.environ, "PATH": str(no_sbx)}, capture_output=True, text=True,
        cwd=REPO, timeout=30)
    assert "reached" not in out.stdout
    assert "not on PATH" in out.stderr, out.stderr


def test_a_link_to_the_wrapper_does_not_count_as_an_installed_sbx(tmp_path):
    """The operator's ~/.local/bin/sbx is a link to the wrapper, not an sbx."""
    link_dir = tmp_path / "local-bin"
    link_dir.mkdir()
    (link_dir / "sbx").symlink_to(WRAPPER)
    path = f"{link_dir}:{_usr_bin_without_sbx(tmp_path)}"
    out = subprocess.run(["bash", "-c", f'source "{STORE}"; sbx_real_path || echo none'],
                         env={**os.environ, "PATH": path}, capture_output=True, text=True,
                         timeout=30)
    assert out.stdout.strip() == "none"


def test_the_real_sbx_is_found_past_the_wrapper_and_its_links(tmp_path):
    real = _real_sbx(tmp_path)
    link_dir = tmp_path / "local-bin"
    link_dir.mkdir()
    (link_dir / "sbx").symlink_to(WRAPPER)
    path = f"{WRAPPER.parent}:{link_dir}:{real.parent}:/usr/bin:/bin"
    out = subprocess.run(["bash", "-c", f'source "{STORE}"; sbx_real_path'],
                         env={**os.environ, "PATH": path}, capture_output=True, text=True,
                         timeout=30)
    assert out.stdout.strip() == str(real)


def test_cleanup_asks_for_a_real_sbx_not_for_the_wrapper():
    body = (REPO / "scripts" / "hive-cleanup").read_text()
    assert "command -v sbx" not in body
    assert "sbx_real_path" in body


def _other_checkout_wrapper(tmp_path: Path) -> Path:
    """The same wrapper in another checkout: a worktree, or a test rig's copy. Its path
    differs, so only its content says it is a wrapper."""
    other = tmp_path / "other-checkout" / "scripts" / "bin"
    other.mkdir(parents=True)
    shutil.copy2(WRAPPER, other / "sbx")
    return other / "sbx"


def test_two_checkouts_wrappers_on_path_reach_the_real_sbx(tmp_path):
    """A worktree's scripts put its wrapper first; ~/.local/bin/sbx links to the main
    checkout's. Each took the other for the real sbx and they exec'd each other forever."""
    real = _real_sbx(tmp_path)
    other = _other_checkout_wrapper(tmp_path)
    env = {**os.environ, "PATH": f"{WRAPPER.parent}:{other.parent}:{real.parent}:/usr/bin:/bin"}
    out = subprocess.run([str(WRAPPER), "version"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"bus={HIDDEN} args=version"


def test_sbx_real_path_skips_another_checkouts_wrapper(tmp_path):
    real = _real_sbx(tmp_path)
    other = _other_checkout_wrapper(tmp_path)
    out = subprocess.run(["bash", "-c", f'source "{STORE}"; sbx_real_path'],
                         env={**os.environ, "PATH": f"{other.parent}:{real.parent}:/usr/bin:/bin"},
                         capture_output=True, text=True, timeout=10)
    assert out.stdout.strip() == str(real)


# --- the daemon stays the unit's ------------------------------------------------------------
#
# `sbx logout` stops the daemon and it exits 0, so the unit's Restart=on-failure leaves it
# down; the next sbx command then starts a daemon of its own that systemd does not supervise
# (2026-12-16). The wrapper starts the unit first, so the daemon sbx finds is always the unit's.

def _daemon_rig(tmp_path: Path, unit: str, daemon: str = "stopped",
                starts: bool = True, start_error: str = "", up_after: int = 0
                ) -> tuple[dict, Path]:
    """A systemctl reporting `unit` (an ActiveState, or "not-found"), and an sbx whose
    daemon is `daemon` until the unit is started (when `starts`), or until `daemon status`
    has been asked `up_after` times. A non-empty `start_error` makes the start fail with it.
    Both log their calls; systemctl also logs the session bus it was given."""
    rig = tmp_path / "rig"
    log = tmp_path / "calls"
    started = tmp_path / "started"
    asked = tmp_path / "asked"
    if unit == "not-found":
        show = "echo LoadState=not-found; echo ActiveState=inactive"
    else:
        show = f"echo LoadState=loaded; echo ActiveState={unit}"
    if start_error:
        start = f'echo "{start_error}" >&2; exit 1'
    else:
        start = f'touch "{started}"' if starts else ":"
    _stub(rig, "systemctl", f"""echo "systemctl $*" >> "{log}"
echo "bus=${{DBUS_SESSION_BUS_ADDRESS-unset}}" >> "{tmp_path / 'systemctl-bus'}"
case "$*" in
  *show*) {show} ;;
  *start*) {start} ;;
esac""")
    _stub(rig, "sbx", f"""echo "sbx $*" >> "{log}"
if [ "$*" = "daemon status" ]; then
  echo x >> "{asked}"
  n=$(wc -l < "{asked}")
  if [ -e "{started}" ] || {{ [ {up_after} -gt 0 ] && [ "$n" -gt {up_after} ]; }}; then
    echo "Status: running"
  else
    echo "Status: {daemon}"
  fi
  exit 0
fi
echo "ran $*"
""")
    env = {**os.environ, "PATH": f"{WRAPPER.parent}:{rig}:/usr/bin:/bin",
           "HIVE_SBX_DAEMON_WAIT": "2"}
    return env, log


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def test_a_running_unit_is_left_alone(tmp_path):
    env, log = _daemon_rig(tmp_path, "active", daemon="running")
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ran ls"
    assert out.stderr == ""
    assert not any("start" in c for c in _calls(log))


def test_a_stopped_unit_is_started_before_sbx_runs(tmp_path):
    """After `sbx logout` the unit is inactive and no daemon runs: the wrapper starts the
    unit and waits for its daemon, so sbx does not start one of its own."""
    env, log = _daemon_rig(tmp_path, "inactive")
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ran ls"
    calls = _calls(log)
    start = calls.index("systemctl --user start sbx-daemon")
    assert calls.index("sbx ls") > start
    assert "sbx daemon status" in calls[start + 1:calls.index("sbx ls")]


def test_a_daemon_outside_the_unit_is_reported_not_stopped(tmp_path):
    """Stopping a daemon may end the sandboxes it runs; that is the operator's call."""
    env, log = _daemon_rig(tmp_path, "inactive", daemon="running")
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ran ls"
    assert "outside" in out.stderr and "sbx-daemon" in out.stderr
    assert not any("start" in c or "stop" in c for c in _calls(log))


def test_a_failed_unit_is_started_again(tmp_path):
    """Left failed, the unit would hand the next command to a daemon sbx starts on its own.
    One start per command is not a restart loop; systemd's start limit still applies."""
    env, log = _daemon_rig(tmp_path, "failed")
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.stdout.strip() == "ran ls"
    assert "systemctl --user start sbx-daemon" in _calls(log)
    assert out.stderr == ""


def test_an_active_unit_whose_daemon_is_not_up_yet_is_waited_for(tmp_path):
    """A unit is active once its process forks, before the daemon answers: another wrapper
    that just started it must not hand sbx a moment with no daemon."""
    env, log = _daemon_rig(tmp_path, "active", up_after=1)
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.stdout.strip() == "ran ls"
    assert out.stderr == ""
    calls = _calls(log)
    assert calls.count("sbx daemon status") == 2
    assert calls[-1] == "sbx ls"
    assert not any(" start" in c for c in calls)


def test_a_refused_start_is_reported_without_waiting(tmp_path):
    env, log = _daemon_rig(tmp_path, "failed", start_error="start request repeated too quickly")
    env["HIVE_SBX_DAEMON_WAIT"] = "8"
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=5)
    assert out.stdout.strip() == "ran ls"
    assert "start request repeated too quickly" in out.stderr


def test_systemctl_gets_the_callers_bus_and_sbx_the_hidden_one(tmp_path):
    """systemctl may need the session bus to reach the user manager; only sbx must not
    see it."""
    env, log = _daemon_rig(tmp_path, "active", daemon="running")
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"
    subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True, timeout=10)
    assert (tmp_path / "systemctl-bus").read_text().split() == [
        "bus=unix:path=/run/user/1000/bus"]
    env.pop("DBUS_SESSION_BUS_ADDRESS")
    (tmp_path / "systemctl-bus").unlink()
    subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True, timeout=10)
    assert (tmp_path / "systemctl-bus").read_text().split() == ["bus=unset"]


def test_a_host_without_the_unit_runs_sbx_as_before(tmp_path):
    env, log = _daemon_rig(tmp_path, "not-found")
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.stdout.strip() == "ran ls"
    assert out.stderr == ""
    assert not any(" start" in c for c in _calls(log))


def test_a_host_without_a_user_manager_runs_sbx_as_before(tmp_path):
    real = _stub(tmp_path / "real", "sbx", 'echo "ran $*"')
    _stub(tmp_path / "real", "systemctl", "echo 'Failed to connect to bus' >&2; exit 1")
    env = {**os.environ, "PATH": f"{WRAPPER.parent}:{real.parent}:/usr/bin:/bin"}
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=10)
    assert out.stdout.strip() == "ran ls"
    assert out.stderr == ""


def test_daemon_commands_pass_straight_through(tmp_path):
    """`sbx daemon stop` must not first start the unit it is about to stop."""
    env, log = _daemon_rig(tmp_path, "inactive")
    out = subprocess.run([str(WRAPPER), "daemon", "stop"], env=env, capture_output=True,
                         text=True, timeout=10)
    assert out.stdout.strip() == "ran daemon stop"
    assert _calls(log) == ["sbx daemon stop"]


def test_daemon_commands_after_a_global_flag_pass_straight_through(tmp_path):
    env, log = _daemon_rig(tmp_path, "inactive")
    out = subprocess.run([str(WRAPPER), "--debug", "daemon", "stop"], env=env,
                         capture_output=True, text=True, timeout=10)
    assert out.stdout.strip() == "ran --debug daemon stop"
    assert _calls(log) == ["sbx --debug daemon stop"]


def test_a_unit_that_never_comes_up_is_reported(tmp_path):
    env, log = _daemon_rig(tmp_path, "inactive", starts=False)
    out = subprocess.run([str(WRAPPER), "ls"], env=env, capture_output=True, text=True,
                         timeout=15)
    assert out.stdout.strip() == "ran ls"
    assert "journalctl" in out.stderr


# --- check 9 names a daemon running outside its unit ----------------------------------------

def _outside(tmp_path: Path, unit: str, daemon: str) -> bool:
    env, _ = _daemon_rig(tmp_path, unit, daemon=daemon)
    out = subprocess.run(["bash", "-c", f'source "{STORE}"; sbx_daemon_outside_unit'],
                         env=env, capture_output=True, text=True, timeout=10)
    return out.returncode == 0


def test_a_daemon_with_its_unit_down_is_outside_the_unit(tmp_path):
    assert _outside(tmp_path, "inactive", "running")


def test_the_units_own_daemon_is_not_outside_it(tmp_path):
    assert not _outside(tmp_path, "active", "running")


def test_no_daemon_is_not_a_daemon_outside_the_unit(tmp_path):
    assert not _outside(tmp_path, "inactive", "stopped")


def test_a_daemon_with_its_unit_failed_is_outside_the_unit(tmp_path):
    assert _outside(tmp_path, "failed", "running")


def test_a_unit_in_transition_may_own_the_daemon(tmp_path):
    """Activating, deactivating or restarting: the daemon that answers may be the unit's,
    and check 9 must not tell the operator to stop it."""
    for state in ("activating", "deactivating", "reloading"):
        assert not _outside(tmp_path / state, state, "running")


def test_a_host_without_the_unit_has_no_daemon_outside_it(tmp_path):
    assert not _outside(tmp_path, "not-found", "running")


def test_check_9_fails_on_a_daemon_outside_its_unit():
    checks = (REPO / "scripts" / "deploy_checks.sh").read_text()
    assert "sbx_daemon_outside_unit" in checks
    assert "systemctl --user start sbx-daemon" in checks
