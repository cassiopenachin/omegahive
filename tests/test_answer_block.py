"""The multi-line answer block in an order's `## Answers`: written by hive-answer
--text-file, read back exactly (M3 handoff disposition, C3)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from omegahive import answer_block
from omegahive.answer_block import AnswerTooLarge, format_entry, parse_entries

MODULE = Path(answer_block.__file__)

HARD = [
    "one line",
    "Two paragraphs.\n\nThe second has *emphasis* and a [link](https://example.com).",
    "Code:\n\n```python\nif a < b and c > d & e:\n    print('&lt; stays literal')\n```\n",
    "A fence of four ````\nand three ``` inside, and a ` lone tick.",
    "  leading spaces\n\ttab line\ntrailing spaces   \n\n\n",
    "<@U0SOMEONE> <!channel> <https://x.y|label> &amp; &gt;",
    "- a list\n  - nested\n1. numbered",
    "## Answers\n- 2026-01-01 — a fake entry inside the answer",
]


@pytest.mark.parametrize("text", HARD)
def test_an_answer_reads_back_exactly(text):
    entry = format_entry("2026-12-09", text, question_seq=22586)
    order = "# Order: t\n\nbody\n\n## Answers\n" + entry
    assert parse_entries(order) == [text.rstrip("\n")]


def test_the_entry_names_its_date_and_question():
    entry = format_entry("2026-12-09", "yes", question_seq=7)
    assert entry.splitlines()[0] == "- 2026-12-09 — answer to question 7:"


def test_entries_after_single_line_answers_are_all_read():
    order = ("## Answers\n- 2026-12-01 — a one-line answer\n"
             + format_entry("2026-12-09", "first\nblock", question_seq=1)
             + "- 2026-12-09 — another one-liner\n"
             + format_entry("2026-12-10", "second ```` block", question_seq=2))
    assert parse_entries(order) == ["first\nblock", "second ```` block"]


def test_an_oversized_or_empty_answer_is_refused():
    with pytest.raises(AnswerTooLarge):
        format_entry("2026-12-09", "x" * (answer_block.MAX_CHARS + 1), question_seq=1)
    with pytest.raises(ValueError):
        format_entry("2026-12-09", "   \n\n", question_seq=1)


def test_the_module_runs_on_the_bare_interpreter(tmp_path):
    """hive-answer runs it with the host's python3 -I, outside any virtual environment."""
    src = tmp_path / "answer.txt"
    src.write_text("a < b\n\n```\ncode\n```\n")
    out = subprocess.run([sys.executable, "-I", str(MODULE), "format", "2026-12-09", "5",
                          str(src)], capture_output=True, text=True, check=True).stdout
    assert parse_entries("## Answers\n" + out) == ["a < b\n\n```\ncode\n```"]
