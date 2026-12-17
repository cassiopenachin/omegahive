"""The rebuild hint in deploy checks 8 and 12 recreates only the long-running services.

A bare `compose up -d` also starts every one-shot service in the compose file: seed,
coordinator, worker, review, test, lint and the deploy checks themselves, against the
durable spine. Recreating means the services that were running: the ones built from the
omegahive image that restart on their own.
"""
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent


def _long_running_image_services() -> set[str]:
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
    return {name for name, svc in services.items()
            if svc.get("restart") == "unless-stopped" and svc.get("image") == "omegahive:dev"}


def test_the_long_running_services_are_the_notifier_and_the_ui():
    assert _long_running_image_services() == {"notifier", "ui"}


def test_every_rebuild_hint_names_the_long_running_services():
    body = (REPO / "scripts" / "deploy_checks.sh").read_text()
    hints = re.findall(r"up -d[^\n]*", body)
    assert len(hints) == 2, hints
    for hint in hints:
        named = set(hint.removeprefix("up -d").split())
        assert named == _long_running_image_services(), hint
