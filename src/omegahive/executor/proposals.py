"""Proposal content files: the exact answer text each executor reply shows.

One immutable JSON file per publication request, beside the operation receipts
(`<receipts_dir>/proposals/`), written atomically before the executor posts its reply and
read only by the executor (M3 disposition C3, D1). It holds the task, the question, the
worker the answer is for, the requesting seat and the answer text. It records no approval
and no task state: that is the receipt's and the spine's.

Keyed by the request's own Slack identity, `<channel>-<request ts>`, because the reply's
message ID does not exist until Slack assigns it. Once the reply is posted, a small index
file binds the reply's ID to the request key. A click whose reply has no bound proposal is
refused with "request publication again"; the text is never rebuilt from Slack.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def _key(channel: str, ts: str) -> str:
    return f"{channel}-{ts}"


class ProposalStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._replies = root / "by-reply"

    def save(self, channel: str, request_ts: str, proposal: dict[str, Any]) -> str | None:
        """Write a new proposal; return its key, or None if this request was already seen
        (Slack can deliver an event twice). Never overwrites."""
        self.root.mkdir(parents=True, exist_ok=True)
        key = _key(channel, request_ts)
        tmp = self.root / f".{key}.tmp"
        tmp.write_text(json.dumps({**proposal, "key": key}, indent=2))
        try:
            os.link(tmp, self.root / f"{key}.json")   # atomic, and fails if it exists
        except FileExistsError:
            return None
        finally:
            tmp.unlink(missing_ok=True)
        return key

    def bind_reply(self, key: str, channel: str, reply_ts: str) -> None:
        self._replies.mkdir(parents=True, exist_ok=True)
        (self._replies / _key(channel, reply_ts)).write_text(key)

    def by_reply(self, channel: str, reply_ts: str) -> dict[str, Any] | None:
        try:
            key = (self._replies / _key(channel, reply_ts)).read_text().strip()
            proposal: dict[str, Any] = json.loads((self.root / f"{key}.json").read_text())
        except (OSError, ValueError):
            return None
        proposal["reply_ts"] = reply_ts
        return proposal

    def latest_for(self, run: str, task: str, question_seq: int) -> str | None:
        """The newest proposal with a posted reply for one question. An older one is
        superseded and its button no longer approves anything."""
        bound = set()
        if self._replies.exists():
            bound = {p.read_text().strip() for p in self._replies.iterdir()}
        best: tuple[float, str] | None = None
        for path in self.root.glob("*.json"):
            try:
                p = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if (p.get("run"), p.get("task"), p.get("question_seq")) != (run, task, question_seq) \
                    or p.get("key") not in bound:
                continue
            stamp = float(p.get("request_ts") or 0)
            if best is None or stamp > best[0]:
                best = (stamp, p["key"])
        return best[1] if best else None
