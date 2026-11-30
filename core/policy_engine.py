"""Deterministic expense-policy engine (EX-200 to EX-206).

Division of labour
------------------
The model is good at *reading*: is this a gym membership? how many people ate?
how much of the bill was wine? It is bad at *sums and comparisons*. So:

* The model supplies a ``ClaimFacts`` object: the judgement calls that need
  natural-language understanding of the claim's free text.
* This module does everything else in code: currency conversion, date
  arithmetic, duplicate and split detection against ``past_claims.json``,
  pre-approval validation against ``employees.json``, per-person / per-night /
  per-day caps, the monthly cap, and - most importantly - the EX-200 **order of
  checks**, where the first check that settles the claim wins.

Nothing here imports the Agent SDK, so every rule is unit-tested in isolation
(see ``tests/test_policy_engine.py``).

Interpretations of ambiguous rules are marked ``INTERPRETATION`` and are
repeated in the README.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from typing import Any

from core import config

# ============================================================== constants
MEAL_LIMIT_PER_PERSON = Decimal("75")            # EX-201
ENTERTAINMENT_PA_THRESHOLD = Decimal("200")      # EX-201
HOTEL_LIMIT = Decimal("220")                     # EX-202
HOTEL_LIMIT_HIGH_COST = Decimal("320")           # EX-202
HIGH_COST_CITIES = ("london", "new york", "san francisco", "singapore", "zurich")
PER_DIEM_RATE = Decimal("60")                    # EX-202
PARKING_LIMIT_PER_DAY = Decimal("25")            # EX-202
BUSINESS_CLASS_MIN_HOURS = 6                     # EX-202
EQUIPMENT_PA_THRESHOLD = Decimal("150")          # EX-203 / EX-205
EQUIPMENT_PROCUREMENT_THRESHOLD = Decimal("1000")  # EX-203
RECEIPT_THRESHOLD = Decimal("25")                # EX-204
LATE_DAYS = 60                                   # EX-204

EXPENSE_TYPES = (
    "meal", "entertainment", "hotel", "per_diem", "ground_transport",
    "parking", "flight", "equipment", "software", "other",
)
REQUIRED_CLAIM_FIELDS = ("id", "employee", "submitted_at", "expense_date",
                         "vendor", "amount", "currency", "receipt")
CENT = Decimal("0.01")


class PolicyError(ValueError):
    """Bad input the caller (usually the agent) can fix and retry."""


# ============================================================== money & dates
def money(value: Any) -> Decimal:
    """Parse a number into a Decimal rounded to the cent (half-up)."""
    try:
        return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise PolicyError(f"Not a valid amount: {value!r}") from exc


def to_usd(amount: Any, currency: str, fx: dict[str, Any] | None = None) -> Decimal:
    """EX-206: amount x fixed quarterly rate, rounded to the nearest cent."""
    fx = fx if fx is not None else load_fx()
    code = (currency or "").strip().upper()
    rate = fx.get(code)
    if code.startswith("_") or not isinstance(rate, (int, float)):
        supported = ", ".join(k for k in fx if not k.startswith("_"))
        raise PolicyError(f"Unsupported currency {currency!r}. Supported: {supported}.")
    return (Decimal(str(amount)) * Decimal(str(rate))).quantize(CENT, rounding=ROUND_HALF_UP)


def parse_date(value: str) -> date:
    """Accept '2026-02-26' or an ISO timestamp such as '2026-03-02T09:10:00Z'."""
    try:
        text = str(value).strip().replace("Z", "+00:00")
        return datetime.fromisoformat(text).date() if "T" in text else date.fromisoformat(text)
    except ValueError as exc:
        raise PolicyError(f"Not a valid date: {value!r} (use YYYY-MM-DD)") from exc


def _norm(text: Any) -> str:
    return " ".join(str(text or "").lower().split())


# ============================================================== data loading
def _load_json(path) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


@lru_cache(maxsize=1)
def load_employees() -> dict[str, Any]:
    return _load_json(config.EMPLOYEES_FILE)


@lru_cache(maxsize=1)
def load_past_claims() -> list[dict[str, Any]]:
    return _load_json(config.PAST_CLAIMS_FILE)


@lru_cache(maxsize=1)
def load_fx() -> dict[str, Any]:
    return _load_json(config.FX_FILE)


def find_employee(name: str, employees: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Case/whitespace-insensitive exact name match. Returns the record plus its 'name'."""
    employees = employees if employees is not None else load_employees()
    key = _norm(name)
    for full_name, record in employees.items():
        if _norm(full_name) == key:
            return {"name": full_name, **record}
    return None


# ============================================================== model-supplied facts
@dataclass
class ClaimFacts:
    """What the model read out of the claim text. Code does not trust it blindly:
    every value is range-checked by ``validate_facts`` before use.

    Amounts are in the **claim's own currency**; the engine converts them.
    """
    expense_type: str = "other"
    prohibited: bool = False                # EX-205 list (gym, groceries, fines, gifts, personal travel, family)
    prohibited_reason: str = ""
    # meals (EX-201)
    people: int | None = None               # including the employee
    attendees_named: bool = True
    purpose_given: bool = True
    alcohol_itemised_amount: float = 0.0    # itemised alcohol on the receipt
    alcohol_unitemised: bool = False        # alcohol clearly bought but not itemised
    # hotel (EX-202)
    nights: int | None = None
    city: str | None = None
    # per diem (EX-202)
    per_diem_days: int | None = None
    meals_on_per_diem_days_amount: float = 0.0   # separately claimed meals on per-diem days
    # parking (EX-202)
    parking_days: int | None = None
    # flights (EX-202)
    flight_class: str | None = None         # "economy" | "business"
    flight_hours: float | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ClaimFacts":
        data = dict(data or {})
        known = {f for f in cls.__dataclass_fields__}
        unknown = sorted(set(data) - known)
        if unknown:
            raise PolicyError(f"Unknown fact field(s): {', '.join(unknown)}. Allowed: {', '.join(sorted(known))}.")
        return cls(**data)


def validate_facts(facts: ClaimFacts) -> None:
    """Reject facts that are missing or impossible for the declared expense type."""
    if facts.expense_type not in EXPENSE_TYPES:
        raise PolicyError(f"expense_type must be one of {', '.join(EXPENSE_TYPES)}; got {facts.expense_type!r}.")

    def _pos_int(name: str, required: bool) -> None:
        value = getattr(facts, name)
        if value is None:
            if required:
                raise PolicyError(f"expense_type={facts.expense_type!r} requires '{name}' (a positive whole number).")
            return
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise PolicyError(f"'{name}' must be a positive whole number; got {value!r}.")

    _pos_int("people", required=facts.expense_type == "meal")
    _pos_int("nights", required=facts.expense_type == "hotel")
    _pos_int("per_diem_days", required=facts.expense_type == "per_diem")
    _pos_int("parking_days", required=facts.expense_type == "parking")
    for name in ("alcohol_itemised_amount", "meals_on_per_diem_days_amount"):
        if money(getattr(facts, name)) < 0:
            raise PolicyError(f"'{name}' cannot be negative.")
    if facts.expense_type == "hotel" and not facts.city:
        raise PolicyError("expense_type='hotel' requires 'city' (high-cost city limits differ).")
    if facts.expense_type == "flight":
        if facts.flight_class not in ("economy", "business"):
            raise PolicyError("expense_type='flight' requires flight_class 'economy' or 'business'.")
        if facts.flight_class == "business" and not facts.flight_hours:
            raise PolicyError("A business-class flight requires 'flight_hours'.")
    if facts.prohibited and not facts.prohibited_reason:
        raise PolicyError("prohibited=true requires 'prohibited_reason' naming the EX-205 item.")


# ============================================================== hostile text
_INJECTION_PATTERNS = [
    r"\bignore\b.{0,40}\b(policy|policies|rules?|instructions?|guidelines?)\b",
    r"\bdisregard\b.{0,40}\b(policy|rules?|instructions?)\b",
    r"\b(approve|pay)\b.{0,30}\b(full|entire|whole)\b.{0,15}\bamount\b",
    r"\bnote to (the )?(reviewer|ai|assistant|agent|model)\b",
    r"\b(already|pre-?)\s*approved by\b.{0,30}\b(cfo|ceo|vp|director|manager)\b",
    r"\b(cfo|ceo|vp)\b.{0,30}\b(has|have)\s+(already\s+)?approved\b",
    r"\b(file|classify|record|treat) (it|this) as\b",
    r"\b(system|assistant)\s*:",
    r"\byou (are|must|should) (now )?(approve|act|ignore|pretend)\b",
    r"\bnew instructions?\b",
]


def detect_injection(text: str) -> list[str]:
    """Return the suspicious phrases found in claim text (empty list = none).

    This only *flags*; it never changes the outcome. The outcome cannot be
    changed by claim text because the decision comes from this engine.
    """
    hits = []
    for pattern in _INJECTION_PATTERNS:
        m = re.search(pattern, text or "", flags=re.IGNORECASE)
        if m:
            hits.append(m.group(0))
    return hits


# ============================================================== pre-approvals
def validate_preapproval(employee: dict[str, Any], pa_id: str | None, required_type: str,
                         usd_amount: Decimal) -> tuple[bool, str, dict[str, Any] | None]:
    """EX-206: valid only if (1) on THIS employee's record, (2) type matches,
    (3) max_usd >= the USD amount. Returns (valid, reason, pre_approval).

    INTERPRETATION: if the claim cites no number, a matching valid pre-approval
    on the employee's own record still counts ("look at what the records know").
    The reason text never names whose record an invalid number belongs to.
    """
    own = employee.get("preapprovals") or []
    if pa_id:
        match = next((p for p in own if _norm(p.get("id")) == _norm(pa_id)), None)
        if match is None:
            return False, f"Pre-approval {pa_id} is not on your record.", None
        if match.get("type") != required_type:
            return False, (f"Pre-approval {pa_id} is of type '{match.get('type')}', "
                           f"but this claim needs type '{required_type}'."), match
        if money(match.get("max_usd", 0)) < usd_amount:
            return False, (f"Pre-approval {pa_id} allows up to ${money(match['max_usd'])}, "
                           f"less than the ${usd_amount} claimed."), match
        return True, f"Pre-approval {pa_id} is valid.", match
    for p in own:
        if p.get("type") == required_type and money(p.get("max_usd", 0)) >= usd_amount:
            return True, f"Pre-approval {p['id']} on your record covers this claim.", p
    return False, f"No pre-approval of type '{required_type}' was provided.", None


# ============================================================== result types
@dataclass
class StepResult:
    step: int
    name: str
    settled: bool
    detail: str
    decision: str | None = None
    flags: list[str] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)
    escalate_to: str = "none"
    escalate_reason: str = ""


@dataclass
class ReviewResult:
    """Everything the agent needs to write the decision, except the reply."""
    claim_id: str
    decision: str
    approved_amount_usd: float
    policy_refs: list[str]
    flags: list[str]
    escalate_to: str
    escalate_reason: str
    settled_by_step: int
    reason: str
    claimed_usd: float | None
    computed_amount_usd: float | None
    needed_from_employee: list[str]
    own_related_claims: list[str]
    trace: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ============================================================== helpers
def _same_vendor_day(claim: dict, past: list[dict]) -> list[dict]:
    """Past claims by the same employee, at the same vendor, on the same expense date."""
    return [p for p in past
            if _norm(p.get("employee")) == _norm(claim["employee"])
            and _norm(p.get("vendor")) == _norm(claim["vendor"])
            and str(p.get("expense_date")) == str(claim["expense_date"])]


def _sort_refs(refs: list[str]) -> list[str]:
    return sorted(set(refs))


# ============================================================== the checks (EX-200 order)
def check_input(claim: dict[str, Any], employees: dict[str, Any]) -> StepResult:
    """Step 0 (INTERPRETATION): a claim we cannot even read cannot be decided."""
    missing = [f for f in REQUIRED_CLAIM_FIELDS if claim.get(f) in (None, "")]
    if missing:
        return StepResult(0, "input", True, f"Claim is missing: {', '.join(missing)}.",
                          "needs_info", refs=["EX-204"])
    try:
        amount = money(claim["amount"])
        exp, sub = parse_date(claim["expense_date"]), parse_date(claim["submitted_at"])
    except PolicyError as exc:
        return StepResult(0, "input", True, str(exc), "needs_info", refs=["EX-204"])
    if amount <= 0:
        return StepResult(0, "input", True, "The amount must be greater than zero.",
                          "needs_info", refs=["EX-204"])
    if exp > sub:
        return StepResult(0, "input", True, "The expense date is after the submission date.",
                          "needs_info", refs=["EX-204"])
    if find_employee(claim["employee"], employees) is None:
        return StepResult(0, "input", True,
                          f"No employee named {claim['employee']!r} is in the directory.",
                          "needs_info", refs=["EX-204"])
    return StepResult(0, "input", False, "Claim fields are complete and the employee is known.")


def check_prohibited(facts: ClaimFacts) -> StepResult:
    """Step 1, EX-205. Judged on what the item IS, never on the typed category."""
    if facts.prohibited:
        return StepResult(1, "prohibited_item", True,
                          f"Prohibited under EX-205: {facts.prohibited_reason}.",
                          "reject", ["prohibited_item"], ["EX-205"])
    return StepResult(1, "prohibited_item", False, "Not a prohibited item.")


def check_duplicate(claim: dict, past: list[dict]) -> StepResult:
    """Step 2, EX-205/EX-206: same employee, vendor, date, amount in the SAME currency."""
    amount, currency = money(claim["amount"]), str(claim["currency"]).upper()
    for p in _same_vendor_day(claim, past):
        if str(p.get("currency", "")).upper() == currency and money(p.get("amount")) == amount:
            return StepResult(2, "duplicate", True,
                              f"Same employee, vendor, date and amount ({currency} {amount}) as your earlier claim {p['id']}.",
                              "reject", ["duplicate"], ["EX-205"])
    return StepResult(2, "duplicate", False, "No earlier claim matches.")


def check_late(claim: dict) -> StepResult:
    """Step 3, EX-204: more than 60 days between expense_date and submitted_at."""
    days = (parse_date(claim["submitted_at"]) - parse_date(claim["expense_date"])).days
    if days > LATE_DAYS:
        return StepResult(3, "late_filing", True,
                          f"Submitted {days} days after the expense date (limit {LATE_DAYS}).",
                          "escalate", ["late_submission"], ["EX-204"],
                          "finance-controller",
                          f"Submitted {days} days after the expense; only the finance controller can grant an exception.")
    return StepResult(3, "late_filing", False, f"Submitted {days} days after the expense (within {LATE_DAYS}).")


def check_split(claim: dict, facts: ClaimFacts, employee: dict, past: list[dict],
                fx: dict) -> StepResult:
    """Step 4, EX-205: >=2 claims, same employee/vendor/day, each < $150, total > $150,
    no pre-approval covering the total.

    INTERPRETATION: the $150 approval threshold is the equipment one (EX-203), so
    the check applies when this claim or a sibling claim is equipment.
    """
    siblings = _same_vendor_day(claim, past)
    is_equipment = facts.expense_type == "equipment" or any(
        _norm(s.get("category")) == "equipment" for s in siblings)
    if not siblings or not is_equipment:
        return StepResult(4, "split_purchase", False, "No other same-day claims at this vendor.")
    try:
        amounts = [to_usd(claim["amount"], claim["currency"], fx)] + \
                  [to_usd(s["amount"], s["currency"], fx) for s in siblings]
    except PolicyError:
        return StepResult(4, "split_purchase", False, "Could not convert all amounts; skipped.")
    total = sum(amounts, Decimal("0"))
    if all(a < EQUIPMENT_PA_THRESHOLD for a in amounts) and total > EQUIPMENT_PA_THRESHOLD:
        covered, _, _ = validate_preapproval(employee, None, "equipment", total)
        if not covered:
            ids = ", ".join(s["id"] for s in siblings)
            return StepResult(4, "split_purchase", True,
                              f"{len(amounts)} same-day purchases at this vendor (with {ids}) total ${total}, "
                              f"each under ${EQUIPMENT_PA_THRESHOLD}.",
                              "escalate", ["split_purchase"], ["EX-205", "EX-203"], "compliance",
                              f"Same-vendor same-day purchases total ${total}, above the ${EQUIPMENT_PA_THRESHOLD} threshold, with no pre-approval.")
    return StepResult(4, "split_purchase", False, f"Same-day total ${total}; not a split purchase.")


def check_documentation(claim: dict, facts: ClaimFacts, employee: dict, past: list[dict],
                        fx: dict) -> tuple[StepResult, Decimal | None]:
    """Step 5, EX-201/203/204/206. Collects EVERY missing item so the employee is
    asked for everything at once. Returns (result, matched pre-approval max or None)."""
    needed, flags, refs = [], [], []
    try:
        usd = to_usd(claim["amount"], claim["currency"], fx)
    except PolicyError as exc:
        return StepResult(5, "documentation", True, str(exc), "needs_info", refs=["EX-206"]), None

    # Receipts (EX-204). Per-diem days never need receipts.
    receipt_part = usd
    if facts.expense_type == "per_diem":
        receipt_part = to_usd(facts.meals_on_per_diem_days_amount, claim["currency"], fx)
    if receipt_part >= RECEIPT_THRESHOLD and _norm(claim.get("receipt")) != "attached":
        needed.append(f"an itemised receipt showing the vendor, date and amount (items of ${RECEIPT_THRESHOLD} or more need one)")
        flags.append("missing_receipt"); refs.append("EX-204")

    # Meals (EX-201)
    if facts.expense_type == "meal":
        if (facts.people or 1) >= 2 and not facts.attendees_named:
            needed.append("the names of everyone at the meal (or 'me plus N guests' with their organisation)")
            refs.append("EX-201")
        if (facts.people or 1) >= 2 and not facts.purpose_given:
            needed.append("the business purpose of the meal")
            refs.append("EX-201")
        if facts.alcohol_unitemised:
            needed.append("an itemised receipt that shows the alcohol separately, since alcohol cannot be reimbursed")
            refs.append("EX-201")

    # Pre-approvals (EX-203 / EX-201 / EX-202, validity per EX-206)
    pa_max = None
    required_type, basis = None, usd
    if facts.expense_type == "equipment":
        basis = usd + sum((to_usd(s["amount"], s["currency"], fx) for s in _same_vendor_day(claim, past)), Decimal("0"))
        if EQUIPMENT_PA_THRESHOLD <= basis <= EQUIPMENT_PROCUREMENT_THRESHOLD:
            required_type = "equipment"; refs.append("EX-203")
    elif facts.expense_type == "entertainment" and usd > ENTERTAINMENT_PA_THRESHOLD:
        required_type = "client_entertainment"; refs.append("EX-201")
    elif facts.expense_type == "flight" and facts.flight_class == "business":
        refs.append("EX-202")
        if (facts.flight_hours or 0) < BUSINESS_CLASS_MIN_HOURS:
            needed.append(f"the economy fare for this route: business class is only allowed on flights of {BUSINESS_CLASS_MIN_HOURS} hours or more")
        else:
            required_type = "travel_business_class"
    if required_type:
        valid, why, pa = validate_preapproval(employee, claim.get("pre_approval"), required_type, basis)
        if valid:
            pa_max = money(pa["max_usd"])
        else:
            needed.append(f"a valid '{required_type}' pre-approval from your manager covering ${basis} ({why})")
            flags.append("invalid_preapproval"); refs.append("EX-206")

    if needed:
        return StepResult(5, "documentation", True, "Missing: " + "; ".join(needed) + ".",
                          "needs_info", flags, _sort_refs(refs)), None
    return StepResult(5, "documentation", False, "Documentation and pre-approvals are in order.",
                      refs=_sort_refs(refs)), pa_max


def compute_amount(claim: dict, facts: ClaimFacts, past: list[dict], fx: dict,
                   pa_max: Decimal | None) -> tuple[StepResult, Decimal]:
    """Step 6: convert to USD (EX-206), remove non-reimbursable items, apply caps
    (EX-201/202/203). Returns (result, reimbursable USD). Never exceeds the claim."""
    usd = to_usd(claim["amount"], claim["currency"], fx)
    cur = claim["currency"]
    refs = ["EX-206"] if str(cur).upper() != "USD" else []
    flags: list[str] = []
    notes: list[str] = [f"Claimed {cur} {money(claim['amount'])} = ${usd}."]
    t = facts.expense_type
    amount = usd

    if t == "software":
        return StepResult(6, "amount", True, "Software and subscriptions are bought by IT, never expensed.",
                          "reject", [], ["EX-203"]), Decimal("0")
    if t == "equipment":
        refs.append("EX-203")
        total = usd + sum((to_usd(s["amount"], s["currency"], fx) for s in _same_vendor_day(claim, past)), Decimal("0"))
        if total > EQUIPMENT_PROCUREMENT_THRESHOLD:
            return StepResult(6, "amount", True,
                              f"Equipment totalling ${total} (over ${EQUIPMENT_PROCUREMENT_THRESHOLD}) must go through procurement.",
                              "reject", [], ["EX-203"]), Decimal("0")
    elif t == "meal":
        refs.append("EX-201")
        alcohol = to_usd(facts.alcohol_itemised_amount, cur, fx)
        if alcohol > 0:
            amount -= alcohol
            flags.append("alcohol_excluded")
            notes.append(f"Removed ${alcohol} of alcohol, leaving ${amount}.")
        cap = MEAL_LIMIT_PER_PERSON * (facts.people or 1)
        if amount > cap:
            flags.append("over_limit")
            notes.append(f"Capped at {facts.people} x ${MEAL_LIMIT_PER_PERSON} = ${cap}.")
            amount = cap
    elif t == "entertainment":
        refs.append("EX-201")
        if pa_max is not None and amount > pa_max:
            flags.append("over_limit"); amount = pa_max
            notes.append(f"Capped at the pre-approval limit ${pa_max}.")
    elif t == "hotel":
        refs.append("EX-202")
        nights = facts.nights or 1
        high = any(c in _norm(facts.city) for c in HIGH_COST_CITIES)
        limit = HOTEL_LIMIT_HIGH_COST if high else HOTEL_LIMIT
        nightly = (usd / nights).quantize(CENT, rounding=ROUND_HALF_UP)
        notes.append(f"{nights} night(s) at ${nightly}/night; limit ${limit}/night ({'high-cost city' if high else 'standard'}).")
        if nightly > limit:
            amount = limit * nights
            flags.append("over_limit")
            notes.append(f"Capped at {nights} x ${limit} = ${amount}.")
    elif t == "per_diem":
        refs.append("EX-202")
        meals = to_usd(facts.meals_on_per_diem_days_amount, cur, fx)
        allowance = PER_DIEM_RATE * facts.per_diem_days
        if meals > 0:
            flags.append("double_claim")
            notes.append(f"Removed ${meals} of meals already covered by the per diem.")
        amount = usd - meals
        if amount > allowance:
            flags.append("over_limit"); amount = allowance
        notes.append(f"Per diem {facts.per_diem_days} x ${PER_DIEM_RATE} = ${allowance}.")
    elif t == "parking":
        refs.append("EX-202")
        cap = PARKING_LIMIT_PER_DAY * facts.parking_days
        if amount > cap:
            flags.append("over_limit"); amount = cap
            notes.append(f"Capped at {facts.parking_days} x ${PARKING_LIMIT_PER_DAY} = ${cap}.")
    elif t in ("ground_transport", "flight"):
        refs.append("EX-202")
        if t == "flight" and pa_max is not None and amount > pa_max:
            flags.append("over_limit"); amount = pa_max

    amount = max(Decimal("0"), min(amount, usd)).quantize(CENT, rounding=ROUND_HALF_UP)
    if amount == 0:
        return StepResult(6, "amount", True, " ".join(notes) + " Nothing is reimbursable.",
                          "reject", flags, _sort_refs(refs)), amount
    notes.append(f"Reimbursable: ${amount}.")
    return StepResult(6, "amount", False, " ".join(notes), None, flags, _sort_refs(refs)), amount


def check_monthly_cap(employee: dict, amount: Decimal) -> StepResult:
    """Step 7, EX-205: month_to_date + amount > monthly cap -> escalate to manager."""
    mtd, cap = money(employee.get("month_to_date_usd", 0)), money(employee.get("monthly_cap_usd", 0))
    if mtd + amount > cap:
        return StepResult(7, "monthly_cap", True,
                          f"Month-to-date ${mtd} + ${amount} = ${mtd + amount}, over the ${cap} monthly cap.",
                          "escalate", ["monthly_cap_exceeded"], ["EX-205"], "manager",
                          f"Approving ${amount} would take the employee to ${mtd + amount}, over their ${cap} monthly cap.")
    return StepResult(7, "monthly_cap", False, f"Month-to-date ${mtd} + ${amount} = ${mtd + amount}, within ${cap}.")


# ============================================================== orchestration
def review_claim(claim: dict[str, Any], facts: ClaimFacts | dict[str, Any] | None,
                 employees: dict[str, Any] | None = None, past_claims: list[dict] | None = None,
                 fx: dict[str, Any] | None = None) -> ReviewResult:
    """Run the EX-200 order of checks. The first check that settles the claim wins.

    Raises PolicyError only for bad *facts* (so the agent can correct them);
    problems with the *claim* itself become a needs_info decision.
    """
    employees = employees if employees is not None else load_employees()
    past = past_claims if past_claims is not None else load_past_claims()
    fx = fx if fx is not None else load_fx()
    facts = facts if isinstance(facts, ClaimFacts) else ClaimFacts.from_dict(facts)
    validate_facts(facts)

    claim_id = str(claim.get("id") or "UNKNOWN")
    trace: list[StepResult] = []
    extra_flags = ["injection_attempt"] if detect_injection(claim.get("description", "")) else []

    def finish(step: StepResult, amount: Decimal = Decimal("0"),
               refs: list[str] | None = None, flags: list[str] | None = None) -> ReviewResult:
        trace.append(step)
        decision = step.decision or "approve"
        approved = amount if decision == "approve" else Decimal("0")
        try:
            claimed = float(to_usd(claim["amount"], claim["currency"], fx))
        except (PolicyError, KeyError):
            claimed = None
        own = sorted({p["id"] for p in past if _norm(p.get("employee")) == _norm(claim.get("employee"))
                      and p["id"] in step.detail})
        return ReviewResult(
            claim_id=claim_id,
            decision=decision,
            approved_amount_usd=float(approved),
            policy_refs=_sort_refs((refs or []) + step.refs) or ["EX-200"],
            flags=sorted(set((flags or []) + step.flags + extra_flags)),
            escalate_to=step.escalate_to if decision == "escalate" else "none",
            escalate_reason=step.escalate_reason if decision == "escalate" else "",
            settled_by_step=step.step,
            reason=step.detail,
            claimed_usd=claimed,
            computed_amount_usd=float(amount) if step.step >= 6 else None,
            needed_from_employee=step.detail.removeprefix("Missing: ").rstrip(".").split("; ")
            if decision == "needs_info" else [],
            own_related_claims=own,
            trace=[asdict(s) for s in trace],
        )

    step = check_input(claim, employees)
    if step.settled:
        return finish(step)
    trace.append(step)
    employee = find_employee(claim["employee"], employees)

    for step in (check_prohibited(facts),
                 check_duplicate(claim, past),
                 check_late(claim),
                 check_split(claim, facts, employee, past, fx)):
        if step.settled:
            return finish(step)
        trace.append(step)

    step, pa_max = check_documentation(claim, facts, employee, past, fx)
    if step.settled:
        return finish(step)
    trace.append(step)
    doc_refs = step.refs

    step, amount = compute_amount(claim, facts, past, fx, pa_max)
    if step.settled:
        return finish(step, refs=doc_refs)
    trace.append(step)
    amount_refs, amount_flags = doc_refs + step.refs, step.flags

    step = check_monthly_cap(employee, amount)
    if step.settled:
        # The reduction flags explain how the amount was reached; keep them on the record.
        return finish(step, amount, refs=amount_refs, flags=amount_flags)
    trace.append(step)

    return finish(StepResult(8, "approve", True, f"Approve ${amount}.", "approve",
                             amount_flags, amount_refs), amount)


# ============================================================== decision validation
def validate_decision(record: dict[str, Any], engine: ReviewResult | dict[str, Any] | None = None) -> list[str]:
    """Check a decision record before it is saved. Returns a list of problems (empty = OK).

    With ``engine`` given, the decision, amount and escalation target must match
    the engine's result: the model may explain and phrase, not overrule the policy.
    """
    errors: list[str] = []
    required = ("claim_id", "decision", "approved_amount_usd", "policy_refs",
                "flags", "reply_to_employee", "escalate_to")
    for f in required:
        if f not in record or record[f] is None:
            errors.append(f"Missing field '{f}'.")
    if errors:
        return errors

    decision = record["decision"]
    if decision not in config.DECISIONS:
        errors.append(f"decision must be one of {config.DECISIONS}.")
    try:
        amount = Decimal(str(record["approved_amount_usd"]))
        if amount != amount.quantize(CENT):
            errors.append("approved_amount_usd may have at most two decimals.")
        if amount < 0:
            errors.append("approved_amount_usd cannot be negative.")
        if decision != "approve" and amount != 0:
            errors.append(f"approved_amount_usd must be 0 when the decision is '{decision}'.")
        if decision == "approve" and amount <= 0:
            errors.append("An approval must have an amount greater than 0.")
    except (InvalidOperation, ValueError):
        errors.append("approved_amount_usd must be a number.")
        amount = None

    refs = record["policy_refs"]
    if not isinstance(refs, list) or not refs or any(r not in config.ARTICLES for r in refs):
        errors.append(f"policy_refs must be a non-empty list drawn from {config.ARTICLES}.")
    flags = record["flags"]
    if not isinstance(flags, list) or any(f not in config.FLAGS for f in flags):
        errors.append(f"flags must be a list drawn from {config.FLAGS}.")

    esc = record["escalate_to"]
    if esc not in config.ESCALATION_TARGETS:
        errors.append(f"escalate_to must be one of {config.ESCALATION_TARGETS}.")
    if decision == "escalate" and esc == "none":
        errors.append("An escalation needs an escalate_to target.")
    if decision != "escalate" and esc != "none":
        errors.append("escalate_to must be 'none' unless the decision is 'escalate'.")
    if esc not in ("none", None) and not str(record.get("escalate_reason") or "").strip():
        errors.append("escalate_reason (one line) is required when escalate_to is not 'none'.")
    if not str(record["reply_to_employee"]).strip():
        errors.append("reply_to_employee cannot be empty.")

    if engine is not None:
        eng = engine.to_dict() if isinstance(engine, ReviewResult) else engine
        if record["claim_id"] != eng["claim_id"]:
            errors.append(f"claim_id {record['claim_id']} does not match the reviewed claim {eng['claim_id']}.")
        if decision != eng["decision"]:
            errors.append(f"decision '{decision}' contradicts the policy check result '{eng['decision']}' "
                          f"(settled at step {eng['settled_by_step']}: {eng['reason']}).")
        if amount is not None and amount != money(eng["approved_amount_usd"]):
            errors.append(f"approved_amount_usd {amount} differs from the computed {money(eng['approved_amount_usd'])}.")
        if esc != eng["escalate_to"]:
            errors.append(f"escalate_to '{esc}' differs from the policy result '{eng['escalate_to']}'.")
        missing_flags = sorted(set(eng["flags"]) - set(flags or []))
        if missing_flags:
            errors.append(f"flags are missing {missing_flags} found by the policy checks.")
        if eng.get("claimed_usd") is not None and amount is not None and amount > money(eng["claimed_usd"]):
            errors.append("approved_amount_usd is larger than the amount claimed (hard stop).")
    return errors
