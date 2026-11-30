"""Write a readable tool-call trace for one claim from workspace/audit.jsonl.

    python -m scripts.export_trace CLM-3003 [evidence/trace_CLM-3003.md]

Uses the most recent agent session that worked on the claim.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from core import config, store


def main() -> int:
    claim_id = sys.argv[1]
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else config.ROOT / "evidence" / f"trace_{claim_id}.md"
    rows = store.load_audit(claim_id)
    if not rows:
        print(f"No audit entries for {claim_id}")
        return 1
    session = rows[-1]["session_id"]
    allrows = [r for r in store.load_audit() if r.get("session_id") == session]
    lines = [f"# Tool-call trace for {claim_id}", "",
             f"Source: `workspace/audit.jsonl` (written by the audit hooks), session `{session}`.", "",
             "| # | time (UTC) | agent | event | tool | detail |", "|---|---|---|---|---|---|"]
    n = 0
    for r in allrows:
        if r["event"] == "pre":
            n += 1
        detail = r.get("input") if r["event"] == "pre" else r.get("output") or "; ".join(r.get("reasons", []))
        detail = (detail or "").replace("|", "\\|").replace("\n", " ")[:260]
        lines.append(f"| {n} | {r['at'][11:19]} | {r.get('agent', 'main')} | {r['event']}"
                     f"{' (error)' if r.get('is_error') else ''} | `{r.get('tool')}` | {detail} |")
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out.with_suffix(".jsonl")).write_text("\n".join(json.dumps(r) for r in allrows) + "\n", encoding="utf-8")
    print(f"Wrote {out} and {out.with_suffix('.jsonl')} ({n} tool calls)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
