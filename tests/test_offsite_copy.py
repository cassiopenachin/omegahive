"""The off-host copy uploads finished backups and prunes the remote by age, never by mirror.

Beastie's backups sit on its own disk, so a lost disk loses them with everything else.
deploy/offsite_copy.sh copies them to a remote. Two properties make that copy worth having:
it is a copy, not a sync, so wiping the local directory never deletes the remote; and old
remote files go by age only, after an upload that succeeded.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "deploy" / "offsite_copy.sh"


def _run(tmp_path: Path, *, fail_copy: bool = False, remote: str | None = "drive:hive",
         days: str | None = None) -> tuple[subprocess.CompletedProcess, list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls"
    (bindir / "rclone").write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'prev=""; for a in "$@"; do [ "$prev" = --exclude-from ] && '
        f'cp "$a" "{tmp_path}/excluded"; prev="$a"; done\n'
        + ('[ "$1" = copy ] && exit 5\n' if fail_copy else "")
        + "exit 0\n")
    (bindir / "rclone").chmod(0o755)
    backups = tmp_path / "backups"
    backups.mkdir(exist_ok=True)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path),
           "OMEGAHIVE_BACKUP_DIR": str(backups)}
    if remote is not None:
        env["OMEGAHIVE_OFFSITE_REMOTE"] = remote
    if days is not None:
        env["OMEGAHIVE_OFFSITE_KEEP_DAYS"] = days
    out = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True,
                         timeout=30)
    calls = log.read_text().splitlines() if log.exists() else []
    return out, calls


def test_it_copies_then_prunes_the_remote_by_age(tmp_path):
    out, calls = _run(tmp_path)
    assert out.returncode == 0, out.stderr
    assert [c.split()[0] for c in calls] == ["copy", "delete"]
    copy, delete = calls
    assert f"{tmp_path}/backups drive:hive" in copy
    assert delete.startswith("delete drive:hive ") and "--min-age 14d" in delete


def test_the_remote_never_loses_a_file_the_host_still_keeps(tmp_path):
    """Local rotation keeps the newest 14 by COUNT; the remote prunes by AGE. A routes
    snapshot changes rarely, and a dump outage stops new dumps, so the files the host still
    keeps can be older than the retention. They are excluded from the remote prune."""
    backups = tmp_path / "backups"
    backups.mkdir()
    for name in ("routes-20260101T000000Z.json", "omegahive-20260101T000000Z.sql"):
        (backups / name).write_text("x")
    _, calls = _run(tmp_path)
    delete = calls[1]
    assert "--exclude-from" in delete
    log = (tmp_path / "excluded").read_text().split()
    assert sorted(log) == ["omegahive-20260101T000000Z.sql", "routes-20260101T000000Z.json"]


def test_a_backup_still_being_written_is_not_uploaded(tmp_path):
    _, calls = _run(tmp_path)
    assert "--min-age 10m" in calls[0]


def test_it_never_mirrors_or_purges(tmp_path):
    _, calls = _run(tmp_path)
    for call in calls:
        assert call.split()[0] not in {"sync", "purge", "rmdirs", "move"}, call


def test_only_finished_backup_files_are_uploaded(tmp_path):
    _, calls = _run(tmp_path)
    copy = calls[0]
    for pattern in ("omegahive-*.sql", "hive-workspace-*.bundle", "files-*.tar.gz",
                    "routes-*.json"):
        assert f"--include {pattern}" in copy, pattern
    # Partials are hidden (.files-<ts>.tar.gz.partial) and match none of the includes.


def test_a_failed_upload_prunes_nothing_and_fails(tmp_path):
    out, calls = _run(tmp_path, fail_copy=True)
    assert out.returncode != 0
    assert [c.split()[0] for c in calls] == ["copy"]


def test_the_retention_is_configurable(tmp_path):
    _, calls = _run(tmp_path, days="30")
    assert "--min-age 30d" in calls[1]


def test_no_remote_is_a_loud_failure_not_a_silent_skip(tmp_path):
    out, calls = _run(tmp_path, remote=None)
    assert out.returncode != 0 and calls == []
    assert "OMEGAHIVE_OFFSITE_REMOTE" in out.stderr


def test_a_nonsense_retention_is_refused_before_any_call(tmp_path):
    for bad in ("0", "00", "000", "abc", "-3", ""):
        out, calls = _run(tmp_path, days=bad)
        assert out.returncode != 0 and calls == [], bad


def test_check_11_compares_the_installed_copy():
    body = (REPO / "scripts" / "deploy_checks.sh").read_text()
    assert '["deploy/offsite_copy.sh"]="omegahive-offsite"' in body


def test_the_unit_runs_after_both_backups():
    unit = (REPO / "deploy" / "systemd" / "omegahive-offsite.service").read_text()
    timer = (REPO / "deploy" / "systemd" / "omegahive-offsite.timer").read_text()
    assert "ExecStart=%h/.local/bin/omegahive-offsite" in unit
    assert "OMEGAHIVE_OFFSITE_REMOTE=gdrive:omegahive-backups" in unit
    assert "OMEGAHIVE_OFFSITE_KEEP_DAYS=14" in unit
    assert "OnCalendar=*-*-* 03:45:00" in timer
    assert "After=omegahive-backup.service omegahive-bundle.service" in unit


def test_a_failed_dump_never_leaves_a_file_named_like_a_finished_one():
    body = (REPO / "scripts" / "pg_backup.sh").read_text()
    assert 'pg_dump "${DSN}" -f "${part}"' in body
    assert 'mv "${part}" "${out}"' in body
