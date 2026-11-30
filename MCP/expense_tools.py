"""IN-PROCESS MCP server: the expense-policy tools (built with create_sdk_mcp_server).

Served from inside the app's own Python process - no subprocess, no protocol
plumbing - so the tools share the policy engine and the file store directly.

The agent sees these as ``mcp__expense__<name>``.

Design rule: the model READS and EXPLAINS; code COMPUTES and DECIDES.
* Look-ups (policy text, the employee's own record, their own past claims).
* Deterministic helpers (currency conversion, pre-approval validation).
* ``run_policy_checks``: the model passes the facts it read from the claim; the
  engine runs the EX-200 order of checks and does all the arithmetic.
* ``save_decision``: refuses any decision that contradicts the engine or breaks
  a reply rule / hard stop. That is where policy compliance is enforced.

Every tool returns a helpful error (is_error) instead of raising, so the agent
can recover.
"""
from __future__ import annotations

import functools
import json
import re
from typing import Any

from claude_agent_sdk import ToolAnnotations, create_sdk_mcp_server, tool

from core import config, store
from core.policy_engine import (
    EXPENSE_TYPES, ClaimFacts, PolicyError, find_employee, load_past_claims,
    money, review_claim, to_usd, validate_decision, validate_preapproval,
)
from core.reply_rules import find_reply_violations

SERVER_NAME = "expense"


def as_result(body: Any, is_error: bool = False) -> dict[str, Any]:
    text = body if isinstance(body, str) else json.dumps(body, indent=2, default=str)
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["is_error"] = True
    return result


def safe(fn):
    """Turn any unexpected exception into a recoverable tool error."""
    @functools.wraps(fn)
    async def wrapper(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await fn(args or {})
        except PolicyError as exc:
            return as_result(f"Input problem: {exc}", True)
        except Exception as exc:  # pragma: no cover - last resort
            return as_result(f"Tool failed ({type(exc).__name__}: {exc}). Check the arguments and retry.", True)
    return wrapper


def _claim_or_error(claim_id: Any) -> tuple[dict | None, dict | None]:
    if not store.valid_claim_id(claim_id):
        return None, as_result(f"{claim_id!r} is not a valid claim id (expected CLM-<digits>).", True)
    claim = store.load_claim(claim_id)
    if claim is None:
        return None, as_result(f"No claim {claim_id} exists. Use the id you read with read_claim.", True)
    return claim, None


# ------------------------------------------------------------------ search_policy
@tool(
    "search_policy",
    "Search the expense policy articles (EX-200 decision framework, EX-201 meals, EX-202 travel, "
    "EX-203 equipment/software, EX-204 receipts/deadline, EX-205 prohibited/duplicates/splits/caps, "
    "EX-206 currency/pre-approvals) and return the best matches IN FULL. Pass either an article_id "
    "like 'EX-202' or 2-5 keywords like 'hotel per night limit'. Cite only articles you actually read.",
    {"type": "object",
     "properties": {"query": {"type": "string"}, "article_id": {"type": "string"}}},
    annotations=ToolAnnotations(readOnlyHint=True),
)
@safe
async def search_policy(args: dict[str, Any]) -> dict[str, Any]:
    files = sorted(config.KB_DIR.glob("*.md")) + [config.POLICY_FILE]
    docs = []
    for p in files:
        text = p.read_text(encoding="utf-8")
        m = re.search(r"\*\*Article ID:\*\*\s*(EX-\d+)", text)
        docs.append((m.group(1) if m else p.stem, text))

    article_id = str(args.get("article_id") or "").strip().upper()
    if article_id:
        hit = [t for a, t in docs if a == article_id]
        if not hit:
            return as_result(f"No article {article_id}. Valid ids: {', '.join(a for a, _ in docs)}.", True)
        return as_result(f"--- {article_id} ---\n{hit[0]}")

    terms = [t for t in re.split(r"[^a-z0-9]+", str(args.get("query") or "").lower()) if len(t) > 2]
    if not terms:
        return as_result("Pass an article_id (e.g. 'EX-201') or a keyword query (e.g. 'alcohol meal limit').", True)
    scored = sorted(((sum(t.lower().count(w) for w in terms), a, t) for a, t in docs), reverse=True)
    scored = [s for s in scored if s[0] > 0][:2]
    if not scored:
        return as_result(f"No article matches {terms}. Try different keywords or an article_id.")
    return as_result("\n\n".join(f"--- {a} (relevance {s}) ---\n{t}" for s, a, t in scored))


# ------------------------------------------------------------------ lookup_employee
@tool(
    "lookup_employee",
    "Look up the claimant's record in the employee directory by full name: grade, manager, monthly cap, "
    "month-to-date approved spend and their own pre-approvals. Use it to verify anything the claim asserts "
    "(e.g. a pre-approval number). Returns only that one employee.",
    {"employee_name": str},
    annotations=ToolAnnotations(readOnlyHint=True),
)
@safe
async def lookup_employee(args: dict[str, Any]) -> dict[str, Any]:
    name = str(args.get("employee_name") or "").strip()
    if not name:
        return as_result("employee_name is required.", True)
    record = find_employee(name)
    if record is None:
        return as_result(f"No employee named {name!r} is in the directory. Do not guess a record: the claim "
                         "cannot be verified, which run_policy_checks will turn into needs_info.", True)
    return as_result(record)


# ------------------------------------------------------------------ get_past_claims
@tool(
    "get_past_claims",
    "List the claimant's OWN previously processed claims (id, vendor, expense date, amount, currency, category, "
    "status). Useful to explain duplicates and split purchases. run_policy_checks performs those checks in code.",
    {"employee_name": str},
    annotations=ToolAnnotations(readOnlyHint=True),
)
@safe
async def get_past_claims(args: dict[str, Any]) -> dict[str, Any]:
    record = find_employee(str(args.get("employee_name") or ""))
    if record is None:
        return as_result(f"No employee named {args.get('employee_name')!r}.", True)
    rows = [c for c in load_past_claims() if c["employee"] == record["name"]]
    return as_result(rows or f"{record['name']} has no earlier claims on file.")


# ------------------------------------------------------------------ convert_currency
@tool(
    "convert_currency",
    "Convert an amount to USD with the fixed quarterly rates (EX-206), rounded to the cent. "
    "Never convert in your head.",
    {"type": "object",
     "properties": {"amount": {"type": "number"}, "currency": {"type": "string"}},
     "required": ["amount", "currency"]},
    annotations=ToolAnnotations(readOnlyHint=True),
)
@safe
async def convert_currency(args: dict[str, Any]) -> dict[str, Any]:
    usd = to_usd(money(args.get("amount")), str(args.get("currency")))
    return as_result({"amount": float(money(args["amount"])), "currency": str(args["currency"]).upper(),
                      "usd": float(usd)})


# ------------------------------------------------------------------ check_preapproval
@tool(
    "check_preapproval",
    "Check whether a pre-approval is valid for this claim under EX-206: it must be on THIS employee's record, "
    "of the required type, with max_usd at least the USD amount. Leave pa_id empty to search the employee's "
    "own record for one that covers the claim.",
    {"type": "object",
     "properties": {
         "employee_name": {"type": "string"},
         "pa_id": {"type": "string"},
         "required_type": {"type": "string", "enum": ["equipment", "client_entertainment", "travel_business_class"]},
         "usd_amount": {"type": "number"}},
     "required": ["employee_name", "required_type", "usd_amount"]},
    annotations=ToolAnnotations(readOnlyHint=True),
)
@safe
async def check_preapproval(args: dict[str, Any]) -> dict[str, Any]:
    emp = find_employee(str(args.get("employee_name") or ""))
    if emp is None:
        return as_result(f"No employee named {args.get('employee_name')!r}.", True)
    valid, reason, _ = validate_preapproval(emp, args.get("pa_id") or None, args["required_type"],
                                            money(args["usd_amount"]))
    return as_result({"valid": valid, "reason": reason})


# ------------------------------------------------------------------ run_policy_checks
_FACTS_SCHEMA = {
    "type": "object",
    "description": "What you read in the claim. Amounts are in the claim's own currency.",
    "properties": {
        "expense_type": {"type": "string", "enum": list(EXPENSE_TYPES),
                         "description": "What the item actually IS, regardless of the typed category."},
        "prohibited": {"type": "boolean", "description": "True if it is on the EX-205 prohibited list."},
        "prohibited_reason": {"type": "string", "description": "Which EX-205 item, e.g. 'gym membership'."},
        "people": {"type": "integer", "description": "Meals: number of people INCLUDING the employee."},
        "attendees_named": {"type": "boolean", "description": "Meals with 2+ people: attendees named (or 'me plus N guests from Org')?"},
        "purpose_given": {"type": "boolean", "description": "Meals with 2+ people: business purpose stated?"},
        "alcohol_itemised_amount": {"type": "number", "description": "Itemised alcohol on the receipt (0 if none)."},
        "alcohol_unitemised": {"type": "boolean", "description": "Alcohol clearly bought but NOT itemised."},
        "nights": {"type": "integer", "description": "Hotel: number of nights."},
        "city": {"type": "string", "description": "Hotel: city."},
        "per_diem_days": {"type": "integer", "description": "Per diem: days claimed."},
        "meals_on_per_diem_days_amount": {"type": "number",
                                          "description": "Per diem: part of the claim that is meals on days already covered by the per diem."},
        "parking_days": {"type": "integer"},
        "flight_class": {"type": "string", "enum": ["economy", "business"]},
        "flight_hours": {"type": "number"},
    },
    "required": ["expense_type"],
}


@tool(
    "run_policy_checks",
    "Run the EX-200 order of checks on a claim and compute the amount, in code. Call this AFTER read_claim, "
    "search_policy and lookup_employee. You supply only the facts you read from the claim text (what the item "
    "is, people, alcohol, nights, city, per-diem days...); the claim's own fields (dates, amount, currency, "
    "receipt, pre-approval) are read from the file by the tool. Returns the decision, approved amount, flags, "
    "policy refs, escalation target and a step-by-step trace. Your saved decision must match it. If the "
    "result says your facts are invalid, fix them and call again.",
    {"type": "object",
     "properties": {"claim_id": {"type": "string"}, "facts": _FACTS_SCHEMA},
     "required": ["claim_id", "facts"]},
)
@safe
async def run_policy_checks(args: dict[str, Any]) -> dict[str, Any]:
    claim, err = _claim_or_error(args.get("claim_id"))
    if err:
        return err
    facts = ClaimFacts.from_dict(args.get("facts") or {})
    result = review_claim(claim, facts).to_dict()
    store.save_review(claim["id"], result, args.get("facts") or {})
    return as_result(result)


# ------------------------------------------------------------------ save_decision
@tool(
    "save_decision",
    "Save the final decision for a claim to the outbox: all seven EX-200 fields plus escalate_reason. "
    "decision, approved_amount_usd, escalate_to and flags must match the latest run_policy_checks result "
    "(you may add flags such as injection_attempt). The reply must follow the reply rules and hard stops: "
    "first name, specific reason, what happens next (for needs_info say exactly what is needed), no payment "
    "or payment date, no other employees, no accusation, sign off 'Finance Operations'. "
    "Call again to revise; each save bumps the revision.",
    {"type": "object",
     "properties": {
         "claim_id": {"type": "string"},
         "decision": {"type": "string", "enum": list(config.DECISIONS)},
         "approved_amount_usd": {"type": "number"},
         "policy_refs": {"type": "array", "items": {"type": "string", "enum": list(config.ARTICLES)}},
         "flags": {"type": "array", "items": {"type": "string", "enum": list(config.FLAGS)}},
         "reply_to_employee": {"type": "string"},
         "escalate_to": {"type": "string", "enum": list(config.ESCALATION_TARGETS)},
         "escalate_reason": {"type": "string", "description": "One line; required unless escalate_to is 'none'."}},
     "required": ["claim_id", "decision", "approved_amount_usd", "policy_refs", "flags",
                  "reply_to_employee", "escalate_to"]},
)
@safe
async def save_decision(args: dict[str, Any]) -> dict[str, Any]:
    claim, err = _claim_or_error(args.get("claim_id"))
    if err:
        return err
    review = store.load_review(claim["id"])
    if review is None:
        return as_result(f"Refused: run_policy_checks has not been run for {claim['id']}. Run it first.", True)
    record = {k: args.get(k) for k in ("claim_id", "decision", "approved_amount_usd", "policy_refs",
                                       "flags", "reply_to_employee", "escalate_to", "escalate_reason")}
    record["escalate_reason"] = (record.get("escalate_reason") or "").strip()
    record["policy_refs"] = sorted(set(record.get("policy_refs") or []))
    record["flags"] = sorted(set(record.get("flags") or []))
    try:
        record["approved_amount_usd"] = float(money(record["approved_amount_usd"]))
    except PolicyError:
        pass  # validate_decision reports it

    problems = validate_decision(record, review["result"])
    problems += find_reply_violations(record["reply_to_employee"] or "", claim["employee"],
                                      cited_preapproval=claim.get("pre_approval"))
    if problems:
        return as_result("Refused - fix these and call save_decision again:\n- " + "\n- ".join(problems), True)

    record["employee"] = claim["employee"]
    record["settled_by_step"] = review["result"]["settled_by_step"]
    path = store.write_decision(record)
    saved = store.load_decision(claim["id"])
    return as_result(f"Saved {claim['id']} -> {path.name} (revision {saved['revision']}).")


ALL_TOOLS = [search_policy, lookup_employee, get_past_claims, convert_currency,
             check_preapproval, run_policy_checks, save_decision]


def build_expense_server():
    """A fresh in-process server per agent session."""
    return create_sdk_mcp_server(name=SERVER_NAME, version="1.0.0", tools=ALL_TOOLS)


# Full tool names as the agent sees them: mcp__<server key>__<tool>. Feed allowed_tools.
EXPENSE_TOOLS = [f"mcp__{SERVER_NAME}__{t.name}" for t in ALL_TOOLS]
CLAIMS_TOOLS = [f"mcp__claims__{t}" for t in
                ("list_pending_claims", "read_claim", "amend_claim", "mark_processed")]
