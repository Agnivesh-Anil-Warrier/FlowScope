#!/usr/bin/env python3
"""FlowScope Phase 3 - Heuristics.

Groups the Parser's flat list of reconstructed lines into command blocks:
{prompt, command, output}. This is what answers "what produced this
output" -- the Parser intentionally doesn't know, because deciding what
counts as a command shouldn't require hardcoding a shell's prompt format.

Core heuristic:
    A line is a *command* line if a human was actually pressing keys
    while that row was being built; it's an *output* line if nothing was
    typed during that window. This comes straight from the raw log's
    `input` events and doesn't need to know anything about PS1, bash vs.
    zsh, colors, etc. -- it works the same way regardless of prompt
    style.

    Once lines are tagged, consecutive output lines are attached to the
    nearest preceding command line to form a block.

Secondary heuristic (best-effort, documented limitation below):
    For a command line's raw text (e.g. "user@host:~$ echo hi"), we
    split off the "command" part by finding the *last* occurrence of a
    common shell prompt terminator ($, #, %, >) followed by whitespace.
    This works for typical prompts but can misfire if the command text
    itself contains one of those characters followed by a space before
    the real prompt terminator (e.g. weird edge cases are more likely
    than the prompt itself containing one). When it can't confidently
    split, the whole line is returned as `command` with an empty
    `prompt`, rather than guessing wrong.

Requires: flowscope_parser.py (Phase 2) in the same directory.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path

from flowscope_parser import parse_session, ParsedSession, ParsedLine

# Matches "...<prompt-terminator><whitespace><command>" using the LAST
# occurrence of a terminator char, since prompts commonly end in one of
# these followed by a space before the typed command begins.
_PROMPT_SPLIT_RE = re.compile(r"^(.*[#$%>])\s+(.*)$")


@dataclass
class CommandBlock:
    line_index: int       # index of the command line in the parsed session
    prompt: str             # best-effort prompt text (may be empty if we couldn't split it)
    command: str             # best-effort typed command (falls back to the full line)
    output: list[str]         # lines produced in response, in order
    started_at: str            # timestamp the command line was finalized (Enter pressed)
    ended_at: str                # timestamp of the last associated output line

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _line_has_input_activity(
    window_start: str, window_end: str, input_events: list[dict]
) -> bool:
    start, end = _parse_ts(window_start), _parse_ts(window_end)
    for ev in input_events:
        t = _parse_ts(ev["time"])
        if start < t <= end:
            return True
    return False


def _split_prompt_and_command(text: str) -> tuple[str, str]:
    m = _PROMPT_SPLIT_RE.match(text)
    if m:
        return m.group(1), m.group(2)
    return "", text


def classify_lines(session_path: Path) -> tuple[ParsedSession, list[bool]]:
    """Returns the parsed session plus a parallel list of booleans:
    True where a line had input activity (a "command" line), False
    where it was pure program output."""
    raw = json.loads(session_path.read_text(encoding="utf-8"))
    input_events = [e for e in raw.get("events", []) if e.get("type") == "input"]

    parsed = parse_session(session_path)

    is_command: list[bool] = []
    prev_ts = raw.get("started_at", "")
    for line in parsed.lines:
        is_command.append(_line_has_input_activity(prev_ts, line.timestamp, input_events))
        prev_ts = line.timestamp

    return parsed, is_command


def build_blocks(session_path: Path) -> list[CommandBlock]:
    parsed, is_command = classify_lines(session_path)

    blocks: list[CommandBlock] = []
    current: CommandBlock | None = None

    for line, cmd_flag in zip(parsed.lines, is_command):
        if cmd_flag:
            if current is not None:
                blocks.append(current)
            prompt, command = _split_prompt_and_command(line.text)
            current = CommandBlock(
                line_index=line.index,
                prompt=prompt,
                command=command,
                output=[],
                started_at=line.timestamp,
                ended_at=line.timestamp,
            )
        else:
            if current is None:
                # Output with no preceding command in this session (e.g.
                # the initial prompt banner before anything was typed).
                # Skip rather than inventing a fake command line.
                continue
            # The trailing empty row the Parser leaves at the very end
            # of a session is a display artifact, not real output.
            is_trailing_blank = (
                line is parsed.lines[-1] and line.text == ""
            )
            if not is_trailing_blank:
                current.output.append(line.text)
            current.ended_at = line.timestamp

    if current is not None:
        blocks.append(current)

    return blocks


def session_blocks_payload(session_path: Path) -> dict:
    """Self-contained artifact: session metadata + blocks together, so
    downstream phases (Markdown Export, AI Classification, AI Captions)
    can work from this file alone without re-touching the raw session
    log or re-running terminal emulation."""
    parsed = parse_session(session_path)
    blocks = build_blocks(session_path)
    return {
        "session_id": parsed.session_id,
        "shell": parsed.shell,
        "started_at": parsed.started_at,
        "ended_at": parsed.ended_at,
        "duration": parsed.duration,
        "columns": parsed.columns,
        "blocks": [b.to_dict() for b in blocks],
    }


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(f"Usage: {sys.argv[0]} <session.json> [--out blocks.json]")

    session_path = Path(sys.argv[1])
    out_path = None
    if "--out" in sys.argv:
        out_path = Path(sys.argv[sys.argv.index("--out") + 1])

    payload = session_blocks_payload(session_path)

    if out_path:
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Blocks written to {out_path}")
    else:
        for b in payload["blocks"]:
            print(f"$ {b['command']}")
            for line in b["output"]:
                print(f"  {line}")
            print()


if __name__ == "__main__":
    main()