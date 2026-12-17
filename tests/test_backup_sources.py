"""The daily archive names the host state that no repository holds, and no secrets.

A rebuild from scratch gets code, units and skills from Git. What only this host holds is
the council clone's drafts, the room config, the deployment policy, the workspace hub's
post-receive hook, the Codex worker configuration and the archived reviews. One drop-in
lists them all: systemd replaces, rather than appends to, a variable set in two drop-ins.
"""
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DROPIN = REPO / "deploy" / "systemd" / "omegahive-bundle.service.d" / "archive-sources.conf"

EXPECTED = {
    "%h/workspaces/hive-council",
    "%h/.config/omegahive/council-room/openclaw.json",
    "%h/.config/omegahive/deployment.json",
    "%h/repos/hive-workspace.git/hooks/post-receive",
    "%h/.codex/config.toml",
    "%h/.codex/rules",
    "%h/omegahive-reviews",
}


def _sources() -> list[str]:
    for line in DROPIN.read_text().splitlines():
        if line.startswith("Environment=OMEGAHIVE_ARCHIVE_SOURCES="):
            return line.split("=", 2)[2].split(":")
    raise AssertionError("no OMEGAHIVE_ARCHIVE_SOURCES line")


def test_the_drop_in_archives_every_piece_of_host_only_state():
    assert set(_sources()) == EXPECTED


def test_no_source_is_a_secrets_location():
    for source in _sources():
        assert "secret" not in source and "auth.json" not in source, source
        assert source != "%h/.config/omegahive" and source != "%h/.codex", source


def test_there_is_one_drop_in_setting_the_sources():
    setting = [p for p in REPO.glob("deploy/**/omegahive-bundle.service.d/*.conf")
               if "OMEGAHIVE_ARCHIVE_SOURCES" in p.read_text()]
    assert setting == [DROPIN]
