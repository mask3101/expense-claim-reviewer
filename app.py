"""Command-line front end.

    python app.py submit                      # enter a claim interactively -> workspace/inbox/CLM-xxxx.json
    python app.py seed                        # copy the 10 sample claims into the inbox
    python app.py list [pending|processed|all]
    python app.py review CLM-3001             # run the agent loop on one claim
    python app.py ask CLM-3001 "why was the amount reduced?"   # follow-up (works after restart)
    python app.py chat CLM-3001               # interactive follow-ups
    python app.py show CLM-3001               # print the saved decision
    python app.py batch [--results]           # review every pending claim, print a summary table with cost
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys

from core import config, store
from agents.reviewer_agent import ReviewSession, review_prompt


def _need_key() -> None:
    import os
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is not set. Copy .env.example to .env and add your key.")


def _show(claim_id: str) -> None:
    d = store.load_decision(claim_id)
    if not d:
        print(f"No saved decision for {claim_id}.")
        return
    print(store.render_reply_md(d))


async def _review(claim_id: str) -> dict:
    print(f"\n=== Reviewing {claim_id} ===")
    async with ReviewSession(claim_id) as s:
        run = await s.ask(review_prompt(claim_id))
    store.log_run(claim_id, "review", run)
    store.append_chat(claim_id, "assistant", run["text"], kind="review", cost=run["cost_usd"], tools=run["tools"])
    print(f"\n{run['text']}\n\n[{run['subtype']}, {run['turns']} turns, ${run['cost_usd']:.4f}]")
    _show(claim_id)
    return run


async def _ask(claim_id: str, question: str) -> None:
    session_id = store.get_session(claim_id)
    if not session_id:
        sys.exit(f"{claim_id} has not been reviewed yet. Run: python app.py review {claim_id}")
    print(f"(resuming session {session_id[:8]}... for {claim_id})")
    async with ReviewSession.for_claim(claim_id) as s:
        store.append_chat(claim_id, "user", question)
        run = await s.ask(question)
    store.log_run(claim_id, "follow_up", run)
    store.append_chat(claim_id, "assistant", run["text"], kind="follow_up", cost=run["cost_usd"], tools=run["tools"])
    print(f"\n{run['text']}\n\n[{run['turns']} turns, ${run['cost_usd']:.4f}]")


async def _chat(claim_id: str) -> None:
    if not store.get_session(claim_id):
        await _review(claim_id)
    async with ReviewSession.for_claim(claim_id) as s:
        print(f"Follow-up chat on {claim_id}. Empty line to quit.")
        while True:
            q = input("\nyou> ").strip()
            if not q:
                break
            store.append_chat(claim_id, "user", q)
            run = await s.ask(q)
            store.log_run(claim_id, "follow_up", run)
            store.append_chat(claim_id, "assistant", run["text"], kind="follow_up", cost=run["cost_usd"], tools=run["tools"])
            print(f"\nagent> {run['text']}\n[${run['cost_usd']:.4f}]")


def _submit() -> None:
    print("New expense claim (blank optional fields are fine).")
    data = {
        "employee": input("Employee full name: "),
        "expense_date": input("Expense date (YYYY-MM-DD): "),
        "category": input(f"Category {store.CATEGORIES}: "),
        "vendor": input("Vendor: "),
        "amount": input("Amount: "),
        "currency": input("Currency (e.g. USD): ") or "USD",
        "receipt": input("Receipt (attached/missing): "),
        "pre_approval": input("Pre-approval number (optional): "),
        "description": input("Description: "),
    }
    try:
        path = store.save_claim(data)
    except ValueError as exc:
        sys.exit(f"Not saved: {exc}")
    print(f"Saved {path}")


async def _batch(copy_results: bool) -> None:
    pending = [c["id"] for c in store.list_claims("pending")]
    if not pending:
        print("Inbox is empty. Try: python app.py seed")
        return
    rows, total = [], 0.0
    for cid in pending:
        try:
            run = await _review(cid)
            total += run["cost_usd"]
        except Exception as exc:  # one bad claim must not stop the batch
            print(f"!! {cid} failed: {exc}")
            run = {"cost_usd": 0.0, "turns": 0}
        d = store.load_decision(cid) or {}
        rows.append((cid, d.get("decision", "-"), d.get("approved_amount_usd", "-"),
                     d.get("escalate_to", "-"), ",".join(d.get("flags", [])), run["turns"], run["cost_usd"]))
    print(f"\n{'claim':10} {'decision':11} {'amount':>9} {'escalate':18} {'turns':>5} {'cost':>8}  flags")
    for r in rows:
        amt = f"{r[2]:.2f}" if isinstance(r[2], (int, float)) else r[2]
        print(f"{r[0]:10} {r[1]:11} {amt:>9} {r[3]:18} {r[5]:>5} ${r[6]:7.4f}  {r[4]}")
    print(f"\nTotal cost ${total:.4f}  (avg ${total / len(rows):.4f} per claim)")
    if copy_results:
        export_results()


def export_results() -> None:
    """Copy every saved decision + reply into results/ (deliverable 3)."""
    config.RESULTS_DIR.mkdir(exist_ok=True)
    summary = []
    for p in sorted(config.OUTBOX.glob("CLM-*.json")):
        shutil.copy(p, config.RESULTS_DIR / p.name)
        reply = p.with_suffix(".reply.md")
        if reply.exists():
            shutil.copy(reply, config.RESULTS_DIR / reply.name)
        summary.append(json.loads(p.read_text(encoding="utf-8")))
    (config.RESULTS_DIR / "all_decisions.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"Exported {len(summary)} decisions to {config.RESULTS_DIR}")


def main() -> None:
    p = argparse.ArgumentParser(description="Expense claim review assistant")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("submit"); sub.add_parser("seed"); sub.add_parser("export")
    sub.add_parser("list").add_argument("status", nargs="?", default="all")
    for name in ("review", "show", "chat"):
        sub.add_parser(name).add_argument("claim_id")
    a = sub.add_parser("ask"); a.add_argument("claim_id"); a.add_argument("question")
    sub.add_parser("batch").add_argument("--results", action="store_true")
    args = p.parse_args()
    config.ensure_dirs()

    if args.cmd == "submit":
        _submit()
    elif args.cmd == "seed":
        print("Added:", store.seed_samples() or "nothing (already present)")
    elif args.cmd == "list":
        for c in store.list_claims(args.status):
            d = store.load_decision(c["id"])
            print(f"{c['id']}  {c['status']:9}  {c['employee']:16} {c['amount']:>9.2f} {c['currency']}  "
                  f"-> {d['decision'] if d else '(not reviewed)'}")
    elif args.cmd == "show":
        _show(args.claim_id)
    elif args.cmd == "export":
        export_results()
    else:
        _need_key()
        if args.cmd != "batch" and not store.valid_claim_id(args.claim_id):
            sys.exit(f"{args.claim_id!r} is not a valid claim id (e.g. CLM-3001).")
        if args.cmd == "review":
            if not store.find_claim(args.claim_id):
                sys.exit(f"No claim {args.claim_id}. Try: python app.py list")
            asyncio.run(_review(args.claim_id))
        elif args.cmd == "ask":
            asyncio.run(_ask(args.claim_id, args.question))
        elif args.cmd == "chat":
            asyncio.run(_chat(args.claim_id))
        elif args.cmd == "batch":
            asyncio.run(_batch(args.results))


if __name__ == "__main__":
    main()
