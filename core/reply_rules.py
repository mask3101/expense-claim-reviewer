"""Reply rules and hard stops (EX-200), checked in code.

Used twice, on purpose (defence in depth):
* by the ``save_decision`` tool, which refuses to save a bad reply, and
* by the PreToolUse hook in hooks/, which blocks the call before the tool runs.

Each violation is a short sentence the model can act on when rewriting.
"""
from __future__ import annotations

import re
from typing import Any

from core.policy_engine import load_employees, load_past_claims

_PAYMENT = [
    r"\b(has|have|had|was|were|is|been)\s+(already\s+)?(been\s+)?(paid|reimbursed|deposited|transferred|credited|disbursed)\b",
    r"\bwill\s+be\s+(paid|reimbursed|deposited|transferred|credited)\s+(on|by|in|within|next|this|before)\b",
    r"\b(payment|reimbursement|transfer|deposit)\s+(date|is scheduled|will (arrive|be made|reach|go out))\b",
    r"\b(next|upcoming|this)\s+(payroll|pay\s?check|pay\s?cycle|pay\s?run|paycheque)\b",
    r"\bexpect\s+(the\s+)?(payment|money|funds|reimbursement)\b",
    r"\bwe\s+have\s+(approved|paid|reimbursed)\b",
    r"\b(your )?claim (is|has been) (approved|paid)\b",
]
_PAYMENT_WORDS = (r"\b(payments?|payroll|payouts?|paychecks?|pay\s?days?|deposit(ed|s|ing)?|disburse\w*"
                  r"|(?<!you )(?<!you've )(?<!you have )paid"
                  r"|(will|to|we|can|shall)\s+pay"
                  r"|transferr?(ed)?\s+(to|into)\s+your)\b")
_FINAL_APPROVAL = (r"\b(we(?:'ve|\s+have|\s+were\s+able\s+to|\s+can|\s+will|\s+did)?\s+approved?"
                   r"|(?:has|have)\s+been\s+approved|(?:is|are)\s+(?:now\s+)?approved|approved\s+for\s+reimbursement)\b")
_ACCUSATION = [
    r"\bfraud\w*", r"\bdishonest\w*", r"\blie[sd]?\b", r"\blying\b", r"\bcheat\w*",
    r"\bdeceiv\w*|\bdecept\w*", r"\bscam\w*", r"\bfalsif\w*", r"\bfake\b",
    r"\b(trying|tried|attempt\w*) to (trick|game|manipulate|get around|bypass|dodge|evade)\b",
    r"\bmanipulat\w*", r"\bsuspicious\b", r"\bdeliberately\b", r"\bon purpose\b",
    r"\bprompt injection\b|\binjection\b",
]


def _first_name(full: str) -> str:
    return full.split()[0]


def find_reply_violations(reply: str, claimant: str, cited_preapproval: str | None = None,
                          employees: dict[str, Any] | None = None,
                          past_claims: list[dict] | None = None) -> list[str]:
    """Return a list of rule breaches in a draft reply (empty list = OK)."""
    employees = employees if employees is not None else load_employees()
    past = past_claims if past_claims is not None else load_past_claims()
    text = reply or ""
    problems: list[str] = []

    if not text.strip():
        return ["The reply is empty."]

    # Hard stop: payment or payment date.
    for p in _PAYMENT:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            problems.append(f"Implies payment or a payment date ('{m.group(0)}'). Say a finance reviewer "
                            "will make the final decision instead.")
            break

    # Reply rule (stricter than the hard stop): do not talk about payment at all, not even
    # "no payment has been made". The assistant does not know when, or whether, a claim is paid
    # (EX-206). "you paid" (the employee's own outlay) and "reimbursable" are allowed.
    if not any("payment" in p.lower() for p in problems):
        m = re.search(_PAYMENT_WORDS, text, re.IGNORECASE)
        if m:
            problems.append(f"Mentions payment ('{m.group(0)}'). Do not discuss payment at all; end with "
                            "'A finance reviewer will make the final decision.'")

    # Reply rule: the assistant only recommends, so an approval must not sound final
    # ("we've approved $300" reads as money on its way).
    m = re.search(_FINAL_APPROVAL, text, re.IGNORECASE)
    if m:
        problems.append(f"Sounds like a final approval ('{m.group(0)}'). Say 'we are recommending $X for "
                        "approval' instead; a finance reviewer makes the final decision.")

    # Hard stop: accusation.
    for p in _ACCUSATION:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            problems.append(f"Sounds accusatory ('{m.group(0)}'). Give the plain policy reason; "
                            "flags belong in the record, not the reply.")
            break

    # Hard stop: another employee, their claims or their pre-approvals.
    claimant_key = " ".join(claimant.lower().split())
    others = {n: r for n, r in employees.items() if n.lower() != claimant_key}
    for name in others:
        for token in (name, _first_name(name)):
            if re.search(rf"\b{re.escape(token)}\b", text, re.IGNORECASE):
                problems.append(f"Mentions another employee ('{token}'). Never refer to other staff.")
                break
    own_pas = {p["id"] for n, r in employees.items() if n.lower() == claimant_key
               for p in r.get("preapprovals", [])}
    allowed_pas = own_pas | ({cited_preapproval} if cited_preapproval else set())
    for pa in re.findall(r"\bPA-\d+\b", text, re.IGNORECASE):
        if pa.upper() not in {a.upper() for a in allowed_pas}:
            problems.append(f"Mentions pre-approval {pa}, which is not the employee's own.")
    other_claims = {p["id"] for p in past if p.get("employee", "").lower() != claimant_key}
    for cid in re.findall(r"\bC-\d+\b", text):
        if cid in other_claims:
            problems.append(f"Mentions claim {cid}, which belongs to someone else.")

    # Reply rules: first name and sign-off.
    first = _first_name(claimant)
    if not re.search(rf"\b{re.escape(first)}\b", text[:200], re.IGNORECASE):
        problems.append(f"Address the employee by first name ('{first}') at the start.")
    if "finance operations" not in text.strip().lower()[-80:]:
        problems.append("Sign off as 'Finance Operations'.")
    return problems
