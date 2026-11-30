import streamlit as st

from common import config, run_agent, store

st.title("Batch & costs")

claims = store.list_claims("all")
pending = [c["id"] for c in claims if c["status"] == "pending"]
runs = store.load_runs()
cost_by_claim: dict[str, float] = {}
for r in runs:
    cost_by_claim[r["claim_id"]] = cost_by_claim.get(r["claim_id"], 0.0) + (r["cost_usd"] or 0.0)

total = sum(cost_by_claim.values())
reviews = [r for r in runs if r["kind"] == "review"]
with st.container(horizontal=True):
    st.metric("Claims", len(claims), border=True)
    st.metric("Pending", len(pending), border=True)
    st.metric("Total spend", f"${total:.4f}", border=True)
    st.metric("Avg per review", f"${(sum(r['cost_usd'] for r in reviews) / len(reviews)) if reviews else 0:.4f}",
              border=True)

with st.container(horizontal=True):
    if st.button(f"Review all pending ({len(pending)})", type="primary", icon=":material/play_arrow:",
                 disabled=not pending):
        from agents_prompt import review_prompt
        bar = st.progress(0.0, text="Starting...")
        for i, cid in enumerate(pending, 1):
            bar.progress((i - 1) / len(pending), text=f"Reviewing {cid} ({i}/{len(pending)})")
            s = run_agent(cid, review_prompt(cid), "review")
            if s:
                store.append_chat(cid, "assistant", s["text"], kind="review", cost=s["cost_usd"], tools=s["tools"])
        bar.progress(1.0, text="Done")
        st.rerun()
    if st.button("Export to results/", icon=":material/folder_zip:"):
        import shutil, json
        config.RESULTS_DIR.mkdir(exist_ok=True)
        out = []
        for p in sorted(config.OUTBOX.glob("CLM-*.json")):
            shutil.copy(p, config.RESULTS_DIR / p.name)
            if p.with_suffix(".reply.md").exists():
                shutil.copy(p.with_suffix(".reply.md"), config.RESULTS_DIR / p.with_suffix(".reply.md").name)
            out.append(json.loads(p.read_text(encoding="utf-8")))
        (config.RESULTS_DIR / "all_decisions.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        st.toast(f"Exported {len(out)} decisions to results/")

rows = []
for c in claims:
    d = store.load_decision(c["id"]) or {}
    rows.append({"claim": c["id"], "employee": c["employee"], "claimed": f"{c['amount']:.2f} {c['currency']}",
                 "decision": d.get("decision", "—"), "approved_usd": d.get("approved_amount_usd"),
                 "escalate_to": d.get("escalate_to", "—"), "flags": d.get("flags", []),
                 "revision": d.get("revision"), "reply_approved": bool(d.get("reviewer_approval")),
                 "cost_all_runs_usd": round(cost_by_claim.get(c["id"], 0.0), 4)})
st.dataframe(rows, hide_index=True, height="content", alt="All claims with decisions and cost",
             column_config={"approved_usd": st.column_config.NumberColumn(format="$%.2f"),
                            "cost_all_runs_usd": st.column_config.NumberColumn(
                                "cost (all runs)", format="$%.4f", help="Initial review plus every follow-up"),
                            "flags": st.column_config.ListColumn()})
