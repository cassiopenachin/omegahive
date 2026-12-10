"""`hive executor serve`: the approval executor's process.

Reads the deployment policy (the approver, the team, the council map, the operation
service's socket, the receipts directory and the notifier's state file) and its two Slack
tokens from its unit's environment file. It holds no database credential: task state comes
from the operation service, and the council thread map from the notifier's state file,
read-only.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..deployment import lookup, resolve
from ..ops_service import OpsClient
from .core import Executor
from .proposals import ProposalStore
from .slack import ExecutorSlack, SocketMode, WebApi, dispatch

log = logging.getLogger("omegahive.executor")

BOT_TOKEN, APP_TOKEN = "SLACK_EXECUTOR_BOT_TOKEN", "SLACK_EXECUTOR_APP_TOKEN"


class NotConfigured(RuntimeError):
    pass


def council_threads(path: Path) -> dict[str, dict[str, str]]:
    """The notifier's council thread map; empty if the file is missing or unreadable, so a
    request is then refused as "not the council thread" rather than crashing the executor."""
    try:
        threads = json.loads(path.read_text()).get("council", {}).get("threads", {})
    except (OSError, ValueError, AttributeError):
        return {}
    return threads if isinstance(threads, dict) else {}


def build(env: Mapping[str, str], *, slack: Any = None, ops: Any = None) -> tuple[Executor,
                                                                                    dict]:
    policy = resolve(env)
    missing = [name for name in (BOT_TOKEN, APP_TOKEN) if not env.get(name)]
    approver, team = lookup(policy, "authority.slack.user"), lookup(policy, "authority.slack.team")
    if not approver:
        missing.append("authority.slack.user (deployment policy)")
    if not policy.get("council"):
        missing.append("council (deployment policy)")
    if missing:
        raise NotConfigured("the approval executor needs: " + ", ".join(missing))
    receipts = Path(str(policy["receipts_dir"]))
    state = Path(str(policy["notifier_state"]))
    council = dict(policy["council"])
    executor = Executor(
        slack or ExecutorSlack(WebApi(env[BOT_TOKEN], secrets=(env[APP_TOKEN],))),
        ops or OpsClient(str(policy["ops_socket"])),
        ProposalStore(receipts / "proposals"),
        council,
        approver=str(approver),
        team=team,
        threads=lambda: council_threads(state),
        pending=receipts / "executor-pending",
        clone=Path(str(policy["council_clone"])),
        link_base=policy.get("council_link_base"),
    )
    return executor, council


def serve() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    env = dict(os.environ)
    executor, council = build(env)
    channels = frozenset(entry["channel"] for entry in council.values())
    resumed = executor.recover()
    if resumed:
        log.info("executor: resumed %d held operation(s)", resumed)
    mode = SocketMode(WebApi(env[APP_TOKEN], secrets=(env[BOT_TOKEN],)),
                      lambda envelope: dispatch(envelope, channels, executor.on_message,
                                                executor.on_block_action))
    # SIGTERM keeps its default (terminate): the read loop cannot be interrupted. An
    # approved operation is held on disk until the service has returned its receipt, and
    # resent on start; a stop after that, before the outcome is posted, loses only the
    # post (the receipt is the record, and a re-click replays it).
    stop = threading.Event()
    log.info("executor: watching %d council channel(s)", len(channels))
    mode.run_forever(stop)
