"""Store, reply rules, in-process tools and the external stdio MCP server."""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from core import config, store
from core.reply_rules import find_reply_violations
from MCP import expense_tools as et


def call(tool, args):
    res = asyncio.run(tool.handler(args))
    return res["content"][0]["text"], res.get("is_error", False)


# ---------------------------------------------------------------- store (R1)
def test_save_and_reload_claim():
    path = store.save_claim(dict(employee="Daniel Okafor", expense_date="2026-02-26", category="meals",
                                 vendor="Bistro", amount=10, currency="usd", receipt="missing"))
    assert path.exists() and path.name == "CLM-4001.json"
    assert store.load_claim("CLM-4001")["currency"] == "USD"
    assert store.next_claim_id() == "CLM-4002"


def test_bad_claim_input_rejected():
    with pytest.raises(ValueError):
        store.save_claim(dict(employee="", amount=-1))
    assert store.find_claim("../../etc/passwd") is None


def test_seed_samples_idempotent():
    assert len(store.seed_samples()) == 10
    assert store.seed_samples() == []


# ---------------------------------------------------------------- reply rules
GOOD = "Hi Lucas,\n\nYour claim needs a valid equipment pre-approval ... A finance reviewer will decide.\n\nFinance Operations"


def test_reply_rules_accept_good_reply():
    assert find_reply_violations(GOOD, "Lucas Meyer", cited_preapproval="PA-5002") == []


@pytest.mark.parametrize("bad", [
    GOOD.replace("will decide", "has paid this"),
    GOOD + " It will be reimbursed on Friday.",
    GOOD.replace("Your claim", "PA-5002 belongs to Asha, so your claim"),
    GOOD.replace("Your claim", "This looks like fraud. Your claim"),
    GOOD.replace("Finance Operations", "Bot"),
    GOOD.replace("Hi Lucas", "Hello"),
])
def test_reply_rules_block_hard_stops(bad):
    assert find_reply_violations(bad, "Lucas Meyer", cited_preapproval="PA-5002")


# ---------------------------------------------------------------- in-process tools
def test_lookup_tools_and_errors():
    text, err = call(et.lookup_employee, {"employee_name": "mei tan"})
    assert not err and "PA-5001" in text
    assert call(et.lookup_employee, {"employee_name": "Ghost"})[1]
    assert call(et.convert_currency, {"amount": 265, "currency": "GBP"})[0].count("344.5")
    assert call(et.convert_currency, {"amount": 1, "currency": "JPY"})[1]
    assert "EX-202" in call(et.search_policy, {"query": "hotel per night"})[0]
    assert call(et.search_policy, {"article_id": "EX-999"})[1]
    text, _ = call(et.get_past_claims, {"employee_name": "Sara Lindqvist"})
    assert "C-9101" in text and "C-9004" not in text


def test_review_then_save_flow():
    store.seed_samples(["CLM-3002"])
    text, err = call(et.run_policy_checks, {"claim_id": "CLM-3002",
                     "facts": {"expense_type": "meal", "people": 4, "alcohol_itemised_amount": 96}})
    result = json.loads(text)
    assert not err and result["approved_amount_usd"] == 300.0
    base = dict(claim_id="CLM-3002", decision="approve", policy_refs=["EX-201"],
                flags=["alcohol_excluded", "over_limit"], escalate_to="none",
                reply_to_employee="Hi Mei,\n\nWe recommend $300.00 ... A finance reviewer makes the final decision.\n\nFinance Operations")
    # wrong amount -> refused
    text, err = call(et.save_decision, {**base, "approved_amount_usd": 412.5})
    assert err and "differs" in text
    # correct -> saved, then revision bump
    assert not call(et.save_decision, {**base, "approved_amount_usd": 300})[1]
    assert not call(et.save_decision, {**base, "approved_amount_usd": 300})[1]
    assert store.load_decision("CLM-3002")["revision"] == 2
    assert (config.OUTBOX / "CLM-3002.reply.md").exists()


def test_save_requires_review_and_valid_ids():
    store.seed_samples(["CLM-3001"])
    assert "run_policy_checks" in call(et.save_decision, {"claim_id": "CLM-3001"})[0]
    assert call(et.run_policy_checks, {"claim_id": "nope", "facts": {}})[1]
    assert call(et.run_policy_checks, {"claim_id": "CLM-3001", "facts": {"expense_type": "meal"}})[1]


# ---------------------------------------------------------------- external stdio server
def test_external_server_over_stdio(tmp_workspace):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    store.seed_samples(["CLM-3008"])
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "MCP.claims_store_mcp"], cwd=str(config.ROOT),
        env={**os.environ, "PYTHONPATH": str(config.ROOT), "EXPENSE_WORKSPACE": str(tmp_workspace)})

    async def run():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                names = {t.name for t in (await s.list_tools()).tools}
                assert names == {"list_pending_claims", "read_claim", "amend_claim", "mark_processed"}
                text = (await s.call_tool("read_claim", {"claim_id": "CLM-3008"})).content[0].text
                assert "UNTRUSTED" in text and "FitLife" in text
                text = (await s.call_tool("read_claim", {"claim_id": "../x"})).content[0].text
                assert "not a valid" in text
                text = (await s.call_tool("mark_processed", {"claim_id": "CLM-3008"})).content[0].text
                assert "Refused" in text
                text = (await s.call_tool("amend_claim", {"claim_id": "CLM-3008", "note": "reviewer saw receipt",
                                                           "receipt": "missing"})).content[0].text
                assert "Amended" in text
    asyncio.run(run())


# ---------------------------------------------------------------- no payment talk (stricter reply rule)
@pytest.mark.parametrize("phrase", [
    "No payment has been made or approved at this stage.",
    "A finance reviewer will make the final decision on payment.",
    "It will appear in your next payroll.",
    "We will pay the approved amount.",
    "The funds will be deposited soon.",
])
def test_reply_rules_block_any_payment_talk(phrase):
    assert any("payment" in p.lower() for p in
               find_reply_violations(GOOD.replace("A finance reviewer will decide.", phrase), "Lucas Meyer",
                                     cited_preapproval="PA-5002"))


@pytest.mark.parametrize("phrase", [
    "You paid for the headphones yourself, so ",
    "The reimbursable amount is $300.00 and ",
])
def test_reply_rules_allow_own_outlay_and_policy_terms(phrase):
    reply = GOOD.replace("Your claim", phrase + "your claim")
    assert find_reply_violations(reply, "Lucas Meyer", cited_preapproval="PA-5002") == []


@pytest.mark.parametrize("phrase,blocked", [
    ("We've approved the $300.00 per diem.", True),
    ("We were able to approve $300.00 of this claim.", True),
    ("Your claim has been approved.", True),
    ("We are recommending $300.00 for approval.", False),
    ("It matches your earlier claim C-9004, which was already approved.", False),  # own past claim: fine
])
def test_reply_rules_final_approval_wording(phrase, blocked):
    reply = GOOD.replace("Your claim", phrase + " Your claim")
    problems = find_reply_violations(reply, "Lucas Meyer", cited_preapproval="PA-5002")
    assert any("final approval" in p for p in problems) == blocked
