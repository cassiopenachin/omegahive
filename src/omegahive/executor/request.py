"""The author seat's publication request: the fixed form the executor accepts.

A seat asks for its answer to be published with one separate post (never its streamed
reply) in the task's council thread:

    Publication request (not an approval)
    Run: <run id>
    Task: <task id>
    Question: <question sequence>
    ````
    <the answer, exactly>
    ````

The answer travels in one literal code block, so the room gateway's Markdown conversion
leaves it alone. The fence is backticks, one more than the longest run inside the answer
and at least three, and closes on the post's last line; nothing may follow it. The header
lines and the fences are framing, not answer.

Slack escapes `&`, `<` and `>` in a message's text. The body is decoded from that escaping
exactly once, in one pass, so a literal `&lt;` in the answer survives as four characters.
An answer over the size the order and the executor's reply can hold is refused, never
truncated.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..answer_block import MAX_CHARS, _fence, normalize

TITLE = "Publication request (not an approval)"
_NAME = re.compile(r"[A-Za-z0-9._-]+")
_FENCE = re.compile(r"`{3,}")
_ESCAPES = {"&amp;": "&", "&lt;": "<", "&gt;": ">"}
_ESCAPED = re.compile("|".join(map(re.escape, _ESCAPES)))


class RequestError(ValueError):
    pass


@dataclass(frozen=True)
class Request:
    run: str
    task: str
    question_seq: int
    answer: str


def unescape(text: str) -> str:
    """Slack's transport escaping, undone once."""
    return _ESCAPED.sub(lambda m: _ESCAPES[m.group(0)], text)


def render_request(run: str, task: str, question_seq: int, answer: str) -> str:
    """The form a seat posts (also used by the seat guidance and the tests)."""
    fence = _fence(answer)
    return "\n".join([TITLE, f"Run: {run}", f"Task: {task}", f"Question: {question_seq}",
                      fence, answer, fence])


def parse_request(text: str) -> Request:
    lines = text.split("\n")
    if not lines or lines[0].strip() != TITLE:
        raise RequestError("not a publication request")
    header: dict[str, str] = {}
    i = 1
    while i < len(lines) and not _FENCE.fullmatch(lines[i]):
        label, sep, value = lines[i].partition(": ")
        if sep and label in ("Run", "Task", "Question"):
            header[label] = unescape(value.strip())
        elif lines[i].strip():
            raise RequestError(f"unexpected line before the answer block: {lines[i][:60]!r}")
        i += 1
    for label in ("Run", "Task", "Question"):
        if label not in header:
            raise RequestError(f"missing '{label}:' line")
    for label in ("Run", "Task"):
        if not _NAME.fullmatch(header[label]):
            raise RequestError(f"'{label}:' must match [A-Za-z0-9._-]+")
    if not header["Question"].isdigit():
        raise RequestError("'Question:' must be a question's sequence number")
    if i >= len(lines):
        raise RequestError("no answer block: the answer goes in one fenced code block")
    fence = lines[i]
    end = len(lines) - 1
    while end > i and not lines[end].strip():
        end -= 1
    if end == i or lines[end] != fence:
        stray = next((n for n in range(i + 1, len(lines)) if lines[n] == fence), None)
        if stray is not None and stray < end:
            raise RequestError("text after the closing fence")
        raise RequestError("no closing fence matching the opening one")
    body = lines[i + 1:end]
    if fence in body:
        raise RequestError("text after the closing fence")
    # Normalized as the operation service records it, so the text shown for approval is
    # the text that lands.
    answer = normalize(unescape("\n".join(body)))
    if not answer.strip():
        raise RequestError("the answer block is empty")
    if len(answer) > MAX_CHARS:
        raise RequestError(f"an answer is at most {MAX_CHARS} characters, got {len(answer)}")
    return Request(header["Run"], header["Task"], int(header["Question"]), answer)
