"""Shared helpers for the Streamlit pages: imports, async bridge, agent runs, decision card."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from core import config, store  # noqa: E402
from core.policy_engine import load_employees  # noqa: E402

DECISION_STYLE = {
    "approve": ("green", ":material/check_circle:"),
    "reject": ("red", ":material/cancel:"),
    "needs_info": ("orange", ":material/help:"),
    "escalate": ("violet", ":material/arrow_upward:"),
}


def run_async(coro):
    """Run a coroutine from Streamlit's synchronous script thread."""
    loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def api_key_ok() -> bool:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return True
    st.error("Copy `.env.example` to `.env`, add your key and restart.", title="ANTHROPIC_API_KEY is not set")
    return False


def employee_names() -> list[str]:
    return list(load_employees().keys())


def run_agent(claim_id: str, prompt: str, kind: str, container=None) -> dict | None:
    """Run one agent turn (new review or follow-up), streaming tool calls into a status panel."""
    if not api_key_ok():
        return None
    from agents.reviewer_agent import ReviewSession  # lazy import keeps first paint fast

    target = container or st.container()
    label = "Reviewing" if kind == "review" else "Working on your question"
    with target.status(f":shimmer[{label} {claim_id}]", expanded=True) as status:
        status.write("Starting the session and both MCP servers...")

        def echo(line: str) -> None:
            status.markdown(f"`{line.strip()}`")

        async def go():
            session = ReviewSession(claim_id, echo=echo) if kind == "review" else \
                ReviewSession.for_claim(claim_id, echo=echo)
            async with session as s:
                return await s.ask(prompt)

        try:
            summary = run_async(go())
        except Exception as exc:  # noqa: BLE001 - surface any failure
            status.update(label="Agent run failed", state="error")
            st.error(f"{type(exc).__name__}: {exc}")
            return None
        status.update(label=f"Done: {summary['turns']} turns, {len(summary['tools'])} tool calls, "
                            f"${summary['cost_usd']:.4f}",
                      state="complete" if summary["subtype"] == "success" else "error", expanded=False)
    store.log_run(claim_id, kind, summary)
    return summary


def decision_card(claim_id: str) -> None:
    d = store.load_decision(claim_id)
    if not d:
        st.info("This claim has not been reviewed yet.", icon=":material/hourglass_empty:")
        return
    color, icon = DECISION_STYLE.get(d["decision"], ("gray", ":material/info:"))
    with st.container(border=True):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.badge(d["decision"].replace("_", " "), icon=icon, color=color)
            st.caption(f"Revision {d['revision']} · saved {d['saved_at']} · settled at check "
                       f"{d.get('settled_by_step', '?')}")
        c1, c2, c3 = st.columns(3)
        c1.metric("Approved amount (USD)", f"${d['approved_amount_usd']:,.2f}")
        c2.metric("Escalate to", d["escalate_to"])
        c3.metric("Policy refs", ", ".join(d["policy_refs"]))
        if d["escalate_to"] != "none":
            st.caption(f":material/subdirectory_arrow_right: {d.get('escalate_reason', '')}")
        if d["flags"]:
            with st.container(horizontal=True):
                for f in d["flags"]:
                    st.badge(f, color="gray")
        st.markdown("**Draft reply to the employee**")
        with st.container(border=True):
            st.markdown(d["reply_to_employee"])
        approval = d.get("reviewer_approval")
        if approval and approval.get("revision") == d["revision"]:
            st.success(f"Approved for sending by {approval['by']} at {approval['at']}.",
                       icon=":material/verified:")
        else:
            with st.container(horizontal=True, vertical_alignment="bottom"):
                who = st.text_input("Reviewer name", key=f"approver_{claim_id}", placeholder="Your name")
                if st.button("Approve reply", icon=":material/verified:", key=f"approve_{claim_id}"):
                    store.approve_reply(claim_id, who)
                    st.rerun()
            st.caption("The reply is held until a person approves it. Nothing is ever sent automatically.")
