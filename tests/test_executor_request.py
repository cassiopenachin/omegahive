"""The seat's publication request: a fixed form whose answer body travels in one literal
code block, decoded from Slack's transport escaping exactly once (disposition C3/C5, D4)."""

from __future__ import annotations

import pytest

from omegahive.executor.request import RequestError, parse_request, render_request


def slack_escape(text: str) -> str:
    """What Slack does to a message's text in transit: escape &, <, > once."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


ANSWERS = [
    "Use event time.",
    "Line one.\n\nLine three, with a [link](https://example.com/a?b=c&d=e).",
    "```python\nif a < b and c > d & e:\n    pass\n```",
    "Literal &lt; must stay four characters, and &amp; too.",
    "  indented\n\ttabbed\ntrailing   ",
    "A fence ```` of four and ``` of three inside.",
]


@pytest.mark.parametrize("answer", ANSWERS)
def test_a_request_round_trips_through_slack_escaping(answer):
    text = render_request("agimaze", "nil-chainer-probe", 22586, answer)
    parsed = parse_request(slack_escape(text))
    assert (parsed.run, parsed.task, parsed.question_seq) == ("agimaze", "nil-chainer-probe",
                                                              22586)
    assert parsed.answer == answer


def test_the_request_says_it_is_not_an_approval():
    first = render_request("r", "t", 1, "x").splitlines()[0]
    assert first == "Publication request (not an approval)"


@pytest.mark.parametrize(("text", "why"), [
    ("just some reply", "not a publication request"),
    ("Publication request (not an approval)\nRun: r\nTask: t\n```\nx\n```", "Question"),
    ("Publication request (not an approval)\nRun: r\nTask: t\nQuestion: 1\nno block", "block"),
    ("Publication request (not an approval)\nRun: r\nTask: t\nQuestion: 1\n```\nx",
     "closing fence"),
    ("Publication request (not an approval)\nRun: r\nTask: t\nQuestion: 1\n```\nx\n```\nmore",
     "after the closing fence"),
    ("Publication request (not an approval)\nRun: r\nTask: t\nQuestion: 1\n```\n\n```",
     "empty"),
    ("Publication request (not an approval)\nRun: r x\nTask: t\nQuestion: 1\n```\nx\n```",
     "Run"),
])
def test_a_malformed_request_is_refused_with_its_reason(text, why):
    with pytest.raises(RequestError, match=why):
        parse_request(text)


def test_an_oversized_answer_is_refused_not_truncated():
    from omegahive.answer_block import MAX_CHARS
    text = render_request("r", "t", 1, "x" * (MAX_CHARS + 1))
    with pytest.raises(RequestError, match=str(MAX_CHARS)):
        parse_request(slack_escape(text))
