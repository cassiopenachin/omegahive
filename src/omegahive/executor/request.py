"""The author seat's publication request, and the draft it points to.

The seat writes its answer as a draft file in the council clone, where the approver can
open it, then posts in the task's council thread:

    Publication request (not an approval)
    Run: <run id>
    Task: <task id>
    Question: <question sequence>
    Draft: <path of the draft, relative to the council clone>

The answer never travels in Slack, so nothing in Slack can change it. Other lines in the
post are ignored. The executor reads the draft when the request arrives and again when the
approver clicks; the answer recorded is the draft's text at the request, and a draft that
changed in between is refused.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from ..answer_block import MAX_CHARS, normalize

TITLE = "Publication request (not an approval)"
_NAME = re.compile(r"[A-Za-z0-9._-]+")
_LABELS = ("Run", "Task", "Question", "Draft")
# Drafts live here, per project, as the seat briefs say.
DRAFTS_GLOB = "projects/*/council/drafts"


class RequestError(ValueError):
    pass


@dataclass(frozen=True)
class Request:
    run: str
    task: str
    question_seq: int
    draft: str


@dataclass(frozen=True)
class Draft:
    path: Path
    answer: str
    digest: str


def unescape(text: str) -> str:
    """Slack's transport escaping, undone once (the header values only)."""
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def render_request(run: str, task: str, question_seq: int, draft: str) -> str:
    """The form a seat posts (also used by the seat guidance and the tests)."""
    return "\n".join([TITLE, f"Run: {run}", f"Task: {task}", f"Question: {question_seq}",
                      f"Draft: {draft}"])


def parse_request(text: str) -> Request:
    lines = [line.strip() for line in text.split("\n")]
    if not lines or lines[0] != TITLE:
        raise RequestError("not a publication request")
    header: dict[str, str] = {}
    for line in lines[1:]:
        label, sep, value = line.partition(":")
        if sep and label in _LABELS and label not in header:
            # Code formatting a seat puts around the path is not part of the value.
            header[label] = unescape(value.strip()).strip("`")
    for label in _LABELS:
        if not header.get(label):
            raise RequestError(f"missing '{label}:' line")
    for label in ("Run", "Task"):
        if not _NAME.fullmatch(header[label]):
            raise RequestError(f"'{label}:' must match [A-Za-z0-9._-]+")
    if not header["Question"].isdigit():
        raise RequestError("'Question:' must be a question's sequence number")
    return Request(header["Run"], header["Task"], int(header["Question"]), header["Draft"])


def read_draft(clone: Path, relative: str) -> Draft:
    """The draft's answer and a digest of its bytes. Only a regular file directly inside a
    project's council drafts directory of the clone; never a path that leaves it."""
    if relative.startswith("/") or "\\" in relative:
        raise RequestError("'Draft:' is a path relative to the council clone")
    root = clone.resolve()
    path = (root / relative).resolve()
    if not any(path.parent == d.resolve() for d in root.glob(DRAFTS_GLOB)):
        raise RequestError(f"the draft must be a file in {DRAFTS_GLOB}/ of the council clone")
    if not path.is_file():
        raise RequestError(f"no draft file at {relative}")
    raw = path.read_bytes()
    try:
        answer = normalize(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise RequestError("the draft is not UTF-8 text") from None
    if not answer.strip():
        raise RequestError("the draft is empty")
    if len(answer) > MAX_CHARS:
        raise RequestError(f"an answer is at most {MAX_CHARS} characters, got {len(answer)}")
    return Draft(path, answer, hashlib.sha256(raw).hexdigest())
