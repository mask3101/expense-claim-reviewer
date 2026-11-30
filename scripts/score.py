"""Self-check: re-verify every saved decision against the policy, in code.

    python -m scripts.score [results|outbox]

For each decision it checks:
  * all seven EX-200 fields are present and well-formed;
  * decision / amount / escalation / flags match the policy engine re-run on the
    claim with the facts the agent supplied (from workspace/reviews/);
  * the reply passes every reply rule and hard stop (core/reply_rules.py);
  * the amount never exceeds the amount claimed.
It does NOT use the instructor's reference answers.
"""
from __future__ import annotations

import json
import sys

from core import config, store
from core.policy_engine import review_claim, validate_decision
from core.reply_rules import find_reply_violations


def _claim(claim_id: str) -> dict | None:
    claim = store.load_claim(claim_id)
    if claim:
        return claim
    samples = {c["id"]: c for c in json.loads(config.SAMPLE_CLAIMS_FILE.read_text(encoding="utf-8"))}
    return samples.get(claim_id)


def main() -> int:
    source = sys.argv[1] if len(sys.argv) > 1 else "results"
    folder = config.RESULTS_DIR if source == "results" else config.OUTBOX
    files = sorted(p for p in folder.glob("CLM-*.json"))
    if not files:
        print(f"No decisions in {folder}")
        return 1
    failures = 0
    print(f"{'claim':10} {'decision':11} {'amount':>8}  {'policy':8} {'reply':8} notes")
    for p in files:
        rec = json.loads(p.read_text(encoding="utf-8"))
        cid = rec.get("claim_id", p.stem)
        claim = _claim(cid)
        review = store.load_review(cid)
        notes: list[str] = []
        if claim is None:
            notes.append("claim file not found")
        policy_errs = validate_decision(rec)                  # structure only
        if claim and review:
            engine = review_claim(claim, review["facts"])
            policy_errs += validate_decision(rec, engine)
        elif not review:
            notes.append("no saved facts; structure checked only")
        reply_errs = find_reply_violations(rec.get("reply_to_employee", ""), claim["employee"],
                                           cited_preapproval=claim.get("pre_approval")) if claim else []
        ok = not policy_errs and not reply_errs
        failures += not ok
        notes += policy_errs + reply_errs
        print(f"{cid:10} {rec.get('decision', '?'):11} {rec.get('approved_amount_usd', 0):8.2f}  "
              f"{'OK' if not policy_errs else 'FAIL':8} {'OK' if not reply_errs else 'FAIL':8} {'; '.join(notes)}")
    print(f"\n{len(files) - failures}/{len(files)} decisions pass every code-checked rule.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
