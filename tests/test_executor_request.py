"""The seat's publication request points to a draft in the council clone; the answer never
travels in Slack."""

from __future__ import annotations

import os

import pytest

from omegahive.executor.request import (
    RequestError,
    parse_request,
    read_draft,
    render_request,
)

DRAFT = "projects/agi-maze-poc/council/drafts/answer-q7.md"


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@pytest.fixture
def clone(tmp_path):
    (tmp_path / "projects/agi-maze-poc/council/drafts").mkdir(parents=True)
    return tmp_path


def test_a_request_names_the_task_question_and_draft():
    text = render_request("agimaze", "nil-chainer-probe", 22586, DRAFT)
    parsed = parse_request(slack_escape(text))
    assert (parsed.run, parsed.task, parsed.question_seq, parsed.draft) == (
        "agimaze", "nil-chainer-probe", 22586, DRAFT)


def test_other_lines_and_code_formatting_around_the_path_are_ignored():
    text = ("Publication request (not an approval)\nHere is my answer.\nRun: agimaze\n"
            f"Task: t1\nQuestion: 7\nDraft: `{DRAFT}`\nThanks!")
    assert parse_request(text).draft == DRAFT


@pytest.mark.parametrize(("text", "why"), [
    ("just some reply", "not a publication request"),
    ("Publication request (not an approval)\nRun: r\nTask: t\nDraft: x", "Question"),
    ("Publication request (not an approval)\nRun: r\nTask: t\nQuestion: 1", "Draft"),
    ("Publication request (not an approval)\nRun: r x\nTask: t\nQuestion: 1\nDraft: x", "Run"),
    ("Publication request (not an approval)\nRun: r\nTask: t\nQuestion: one\nDraft: x",
     "sequence"),
])
def test_a_malformed_request_is_refused_with_its_reason(text, why):
    with pytest.raises(RequestError, match=why):
        parse_request(text)


def test_the_draft_is_read_exactly(clone):
    answer = "Line one.\n```python\nif a < b & c:\n    pass\n```\nLiteral &lt; stays.\n"
    (clone / DRAFT).write_text(answer)
    draft = read_draft(clone, DRAFT)
    assert draft.answer == answer.rstrip("\n") and len(draft.digest) == 64


@pytest.mark.parametrize(("path", "why"), [
    ("/etc/passwd", "relative"),
    ("projects/agi-maze-poc/orders/x.md", "drafts"),
    ("projects/agi-maze-poc/council/drafts/../../../../etc/passwd", "drafts"),
    ("projects/agi-maze-poc/council/drafts/missing.md", "no draft"),
])
def test_a_draft_outside_the_drafts_directories_is_refused(clone, path, why):
    with pytest.raises(RequestError, match=why):
        read_draft(clone, path)


def test_a_symlink_out_of_the_drafts_directory_is_refused(clone, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_text("not a draft")
    os.symlink(outside, clone / "projects/agi-maze-poc/council/drafts/link.md")
    with pytest.raises(RequestError, match="drafts"):
        read_draft(clone, "projects/agi-maze-poc/council/drafts/link.md")


def test_an_empty_or_oversized_draft_is_refused(clone):
    from omegahive.answer_block import MAX_CHARS
    (clone / DRAFT).write_text("\n\n")
    with pytest.raises(RequestError, match="empty"):
        read_draft(clone, DRAFT)
    (clone / DRAFT).write_text("x" * (MAX_CHARS + 1))
    with pytest.raises(RequestError, match=str(MAX_CHARS)):
        read_draft(clone, DRAFT)


def test_a_symlinked_drafts_directory_is_refused(clone, tmp_path_factory):
    """A symlink anywhere on the path, not only the file itself, leaves the clone."""
    outside = tmp_path_factory.mktemp("secrets")
    (outside / "notifier.env").write_text("TOKEN=x")
    (clone / "projects/evil/council").mkdir(parents=True)
    os.symlink(outside, clone / "projects/evil/council/drafts")
    with pytest.raises(RequestError, match="drafts"):
        read_draft(clone, "projects/evil/council/drafts/notifier.env")
