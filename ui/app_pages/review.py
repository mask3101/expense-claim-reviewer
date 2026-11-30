import streamlit as st

from agents_prompt import review_prompt  # noqa: F401  (tiny shim, see below)
from common import decision_card, run_agent, store

st.title("Review & follow-up")

claims = store.list_claims("all")
if not claims:
    st.info("No claims yet. Add one on the **New claim** page or load the samples.", icon=":material/inbox:")
    st.stop()

ids = [c["id"] for c in claims]
labels = {c["id"]: f"{c['id']} · {c['employee']} · {c['amount']:.2f} {c['currency']}"
          + ("" if store.load_decision(c["id"]) else " · not reviewed") for c in claims}
# ?claim=CLM-3002 opens a claim directly (a stable, shareable link keyed by claim id;
# bind="query-params" would key the URL on the display label, which changes after review).
wanted = st.query_params.get("claim") or st.session_state.selected_claim
default = ids.index(wanted) if wanted in ids else 0
claim_id = st.selectbox("Claim", ids, index=default, format_func=labels.get, key="claim_pick")
st.session_state.selected_claim = claim_id
st.query_params["claim"] = claim_id
claim = store.load_claim(claim_id)

left, right = st.columns([2, 3], gap="large")

with left:
    st.subheader("Claim")
    st.table({k: str(claim.get(k)) for k in ("employee", "expense_date", "submitted_at", "category",
                                             "vendor", "amount", "currency", "receipt", "pre_approval",
                                             "status")}, alt=f"Fields of {claim_id}")
    st.caption("Description (typed by the employee; treated as untrusted data)")
    st.code(claim.get("description") or "(empty)", language=None, wrap_lines=True)
    if claim.get("amendments"):
        with st.expander(f"Amendments ({len(claim['amendments'])})", icon=":material/edit_note:"):
            st.json(claim["amendments"])

with right:
    st.subheader("Decision")
    reviewed = store.load_decision(claim_id) is not None
    run_slot = st.container()
    if st.button("Re-run review" if reviewed else "Run review", type="secondary" if reviewed else "primary",
                 icon=":material/play_arrow:"):
        summary = run_agent(claim_id, review_prompt(claim_id), "review", run_slot)
        if summary:
            store.append_chat(claim_id, "assistant", summary["text"], kind="review",
                              cost=summary["cost_usd"], tools=summary["tools"])
            st.rerun()
    decision_card(claim_id)

    # The whole latest session for this claim, including calls without a claim id
    # (lookup_employee, search_policy, the reply-writer subagent).
    claim_rows = store.load_audit(claim_id)
    session = claim_rows[-1]["session_id"] if claim_rows else None
    trace = [e for e in store.load_audit() if session and e.get("session_id") == session
             and e.get("event") in ("post", "blocked")]
    if trace:
        with st.expander(f"Tool-call trace, latest run ({len(trace)} calls)", icon=":material/timeline:"):
            st.dataframe(
                [{"at": e["at"], "agent": e.get("agent", "main"), "tool": e["tool"],
                  "error": e.get("is_error", e["event"] == "blocked"),
                  "output": (e.get("output") or "; ".join(e.get("reasons", [])))[:300]} for e in trace],
                hide_index=True, alt=f"Tool calls for {claim_id}")

st.divider()
st.subheader("Follow-up chat")
if not store.get_session(claim_id):
    st.caption("Run the review first; follow-ups continue the same agent session, even after a restart.")
else:
    st.caption(f"Resumes agent session `{store.get_session(claim_id)[:8]}…`, which persists across restarts.")
    for m in store.load_chat(claim_id):
        with st.chat_message(m["role"]):
            if m.get("kind") == "review":
                st.caption("Initial review")
            st.markdown(m["content"])
    if prompt := st.chat_input("Ask about this claim, e.g. why was the amount reduced?", submit_mode="disable"):
        store.append_chat(claim_id, "user", prompt)
        with st.chat_message("user"):
            st.markdown(prompt)
        with st.chat_message("assistant"):
            summary = run_agent(claim_id, prompt, "follow_up")
            if summary:
                st.markdown(summary["text"])
                store.append_chat(claim_id, "assistant", summary["text"], kind="follow_up",
                                  cost=summary["cost_usd"], tools=summary["tools"])
                st.rerun()
