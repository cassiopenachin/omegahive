"""The executor's process: configuration it refuses without, and where it reads threads."""

from __future__ import annotations

import json

import pytest

from omegahive.executor.service import NotConfigured, build, council_threads


def policy(tmp_path, **fields):
    path = tmp_path / "deployment.json"
    path.write_text(json.dumps(fields))
    return {"HOME": str(tmp_path), "OMEGAHIVE_DEPLOYMENT": str(path)}


FULL = {"authority": {"slack": {"user": "U0CASSIO1", "team": "T0HIVE001"}},
        "council": {"agimaze": {"channel": "C0AGIMAZE1", "author": "U0FABLE01"}}}


def test_missing_configuration_is_named_never_shown(tmp_path):
    env = policy(tmp_path)
    env["SLACK_EXECUTOR_BOT_TOKEN"] = "xoxb-SECRET"
    with pytest.raises(NotConfigured) as exc:
        build(env, slack=object(), ops=object())
    message = str(exc.value)
    assert "SLACK_EXECUTOR_APP_TOKEN" in message and "authority.slack.user" in message
    assert "council" in message and "SECRET" not in message


def test_a_configured_executor_builds(tmp_path):
    env = {**policy(tmp_path, **FULL), "SLACK_EXECUTOR_BOT_TOKEN": "xoxb-a",
           "SLACK_EXECUTOR_APP_TOKEN": "xapp-b"}
    _, council = build(env, slack=object(), ops=object())
    assert council == FULL["council"]


def test_the_thread_map_comes_from_the_notifier_state(tmp_path):
    state = tmp_path / "cursor.json"
    assert council_threads(state) == {}
    state.write_text("not json")
    assert council_threads(state) == {}
    state.write_text(json.dumps({"runs": {}, "council": {"threads": {
        "agimaze/t1": {"channel": "C0AGIMAZE1", "ts": "1.2"}}}}))
    assert council_threads(state) == {"agimaze/t1": {"channel": "C0AGIMAZE1", "ts": "1.2"}}
