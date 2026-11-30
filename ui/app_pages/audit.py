import streamlit as st

from common import store

st.title("Audit log")
st.caption("Every tool call the agent (and its reply-writer subagent) made, written by a hook to `workspace/audit.jsonl`.")

rows = store.load_audit()
if not rows:
    st.info("No tool calls yet.", icon=":material/policy:")
    st.stop()

claim_ids = sorted({r["claim_id"] for r in rows if r.get("claim_id")})
with st.container(horizontal=True, vertical_alignment="bottom"):
    pick = st.selectbox("Claim", ["All"] + claim_ids)
    events = st.pills("Events", ["pre", "post", "blocked"], selection_mode="multi", default=["post", "blocked"])

shown = [r for r in rows if (pick == "All" or r.get("claim_id") == pick) and r.get("event") in (events or [])]
st.dataframe([{"at": r["at"], "event": r["event"], "agent": r.get("agent", "main"), "tool": r.get("tool"),
               "claim": r.get("claim_id"), "error": r.get("is_error", r["event"] == "blocked"),
               "detail": (r.get("input") or r.get("output") or "; ".join(r.get("reasons", [])))[:400]}
              for r in reversed(shown)], hide_index=True, alt="Audit log of tool calls")
