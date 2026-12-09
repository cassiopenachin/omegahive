"""A multi-line answer in an order's `## Answers` section, written and read back exactly.

A one-line answer stays a list item, `- <date> — <text>`. An answer with several lines,
code or lists is written as a dated list item followed by the answer in a fenced block,
indented two spaces so it belongs to the item:

    - 2026-12-09 — answer to question 22586:

      ````
      The answer, exactly as approved,
      including ``` fences of its own.
      ````

The fence is backticks, one more than the longest run of backticks in the answer (at least
three), so nothing inside can close it. Every non-empty line of the answer is indented by
two spaces and an empty line stays empty, so reading strips exactly two spaces from each
line and gets the answer back, apart from trailing newlines, which are not part of it.
That reversibility is the point: the text recorded is the text approved, byte for byte.

Standard library only: hive-answer runs this file with the host's `python3 -I`, as
hive-common.sh runs deployment.py.

    python3 -I answer_block.py format <date> <question_seq> <file>   # prints the entry
"""

from __future__ import annotations

import re
import sys

# Well under Slack's message limit, so the executor can show the whole answer it records.
MAX_CHARS = 30000

_HEAD = re.compile(r"- \d{4}-\d{2}-\d{2} — answer to question \d+:")
_INDENT = "  "


class AnswerTooLarge(ValueError):
    pass


def _fence(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def normalize(text: str) -> str:
    """The answer as it is recorded, and as the approval executor shows it before approval:
    a one-line answer without its surrounding whitespace; a multi-line answer without its
    trailing newlines, every other character kept."""
    return text.rstrip("\n") if "\n" in text.strip("\n") else text.strip()


def format_entry(date: str, text: str, *, question_seq: int) -> str:
    """The `## Answers` entry for one answer, ending in a newline."""
    body = text.rstrip("\n")
    if not body.strip():
        raise ValueError("an answer cannot be empty")
    if len(body) > MAX_CHARS:
        raise AnswerTooLarge(f"an answer is at most {MAX_CHARS} characters, got {len(body)}")
    fence = _fence(body)
    lines = [f"- {date} — answer to question {question_seq}:", "", f"{_INDENT}{fence}"]
    lines += [f"{_INDENT}{line}" if line else "" for line in body.split("\n")]
    lines += [f"{_INDENT}{fence}", ""]
    return "\n".join(lines) + "\n"


def parse_entries(order: str) -> list[str]:
    """Every block answer under `## Answers`, in order, exactly as written."""
    lines = order.split("\n")
    try:
        start = lines.index("## Answers")
    except ValueError:
        return []
    out: list[str] = []
    i = start + 1
    while i < len(lines):
        if _HEAD.fullmatch(lines[i]) and i + 2 < len(lines) and lines[i + 1] == "" \
                and re.fullmatch(r"  (`{3,})", lines[i + 2]):
            fence = lines[i + 2]
            j = i + 3
            body: list[str] = []
            while j < len(lines) and lines[j] != fence:
                body.append(lines[j][len(_INDENT):] if lines[j] else "")
                j += 1
            out.append("\n".join(body))
            i = j + 1
            continue
        i += 1
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 4 or argv[0] != "format" or not argv[2].isdigit():
        print("usage: answer_block.py format <date> <question_seq> <file>", file=sys.stderr)
        return 2
    _, date, seq, path = argv
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        sys.stdout.write(format_entry(date, text, question_seq=int(seq)))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"answer_block: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
