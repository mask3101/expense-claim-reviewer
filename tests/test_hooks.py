"""Hooks run without the model: feed them the input the SDK would send."""
import asyncio
import json

from core import config, store
from hooks import guardrails as g


def run(hook, tool, tool_input, session="s1", **extra):
    data = {"session_id": session, "tool_name": f"mcp__expense__{tool}", "tool_input": tool_input, **extra}
    return asyncio.run(hook(data, "tu1", None))


def denied(out):
    return out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def test_workflow_guard_enforces_order():
    assert denied(run(g.workflow_guard, "run_policy_checks", {"claim_id": "CLM-3001"}, session="a"))
    asyncio.run(g.audit_post({"session_id": "a", "tool_name": "mcp__claims__read_claim",
                              "tool_input": {"claim_id": "CLM-3001"}, "tool_response": "ok"}, "t", None))
    assert run(g.workflow_guard, "run_policy_checks", {"claim_id": "CLM-3001"}, session="a") == {}
    assert denied(run(g.workflow_guard, "save_decision", {"claim_id": "CLM-3001"}, session="a"))


def test_history_rebuilt_from_audit_after_restart():
    asyncio.run(g.audit_post({"session_id": "b", "tool_name": "mcp__claims__read_claim",
                              "tool_input": {"claim_id": "CLM-3001"}, "tool_response": "ok"}, "t", None))
    g._called.clear(); g._loaded_sessions.clear()          # simulate a fresh process
    assert run(g.workflow_guard, "run_policy_checks", {"claim_id": "CLM-3001"}, session="b") == {}


def test_hard_stop_guard_blocks_leak_and_logs():
    store.seed_samples(["CLM-3004"])
    bad = {"claim_id": "CLM-3004", "decision": "needs_info", "approved_amount_usd": 0,
           "reply_to_employee": "Hi Lucas, PA-5002 is Asha's pre-approval. Finance Operations"}
    assert denied(run(g.hard_stop_guard, "save_decision", bad))
    good = dict(bad, reply_to_employee="Hi Lucas,\n\nPA-5002 is not valid for this claim. Please send a valid "
                "equipment pre-approval. A finance reviewer will decide.\n\nFinance Operations")
    assert run(g.hard_stop_guard, "save_decision", good) == {}
    events = [json.loads(l)["event"] for l in config.AUDIT_FILE.read_text().splitlines()]
    assert "blocked" in events
