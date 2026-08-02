#!/usr/bin/env python3
"""FlowScope Phase 4 - Markdown Export.

Pure formatter: reads the self-contained blocks.json produced by Phase 3
(Heuristics) and renders it as a readable Markdown transcript. Does NOT
touch the raw session log or re-run terminal emulation -- that work was
already done and persisted by Heuristics.

This is deliberate: once AI Classification (Phase 5) and AI Captions
(Phase 6) start writing tags/captions into blocks.json, this exporter
picks them up automatically just by reading the file, with no changes
needed here.

No dependency on pyte -- this module only touches JSON.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def _safe_fence(content: str) -> str:
    """Pick a backtick fence longer than any backtick run already inside
    the content, so a command/output that happens to contain ``` doesn't
    break out of the code block."""
    longest = max((len(run) for run in re.findall(r"`+", content)), default=0)
    return "`" * max(3, longest + 1)


def _render_block(block: dict) -> str:
    content = f"$ {block['command']}"
    if block.get("output"):
        content += "\n" + "\n".join(block["output"])
    fence = _safe_fence(content)

    lines = [f"{fence}console", content, fence]

    # Forward-compatible: render classification/caption fields once
    # Phase 5/6 start adding them, without needing changes here.
    if block.get("caption"):
        lines.insert(0, f"**{block['caption']}**\n")
    if block.get("tags"):
        lines.append("\n" + ", ".join(f"`{t}`" for t in block["tags"]))

    return "\n".join(lines)


def render_markdown(blocks_path: Path) -> str:
    payload = json.loads(blocks_path.read_text(encoding="utf-8"))

    parts = [
        "# FlowScope Session Transcript",
        "",
        f"- **Session ID:** {payload.get('session_id', '')}",
        f"- **Shell:** {payload.get('shell', '')}",
        f"- **Started:** {payload.get('started_at', '')}",
        f"- **Ended:** {payload.get('ended_at', '')}",
        f"- **Duration:** {payload.get('duration', '')}s",
        "",
        "---",
        "",
    ]

    for block in payload.get("blocks", []):
        parts.append(_render_block(block))
        parts.append("")

    return "\n".join(parts).rstrip() + "\n"


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(f"Usage: {sys.argv[0]} <blocks.json> [--out transcript.md]")

    blocks_path = Path(sys.argv[1])
    out_path = None
    if "--out" in sys.argv:
        out_path = Path(sys.argv[sys.argv.index("--out") + 1])

    markdown = render_markdown(blocks_path)

    if out_path:
        out_path.write_text(markdown, encoding="utf-8")
        print(f"Markdown written to {out_path}")
    else:
        print(markdown)


if __name__ == "__main__":
    main()