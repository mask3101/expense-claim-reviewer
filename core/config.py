"""Paths, environment and policy constants, in one place.

Every other module imports file locations and settings from here, so moving
the workspace or changing the model never means hunting through code.
"""
from __future__ import annotations

import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # dotenv is optional for the pure policy engine and its tests
    load_dotenv = None

# --------------------------------------------------------------- locations
ROOT = Path(__file__).resolve().parent.parent   # .../Assessment2_expense-claims

if load_dotenv and (ROOT / ".env").exists():
    load_dotenv(ROOT / ".env")  # never overrides a real environment variable

# --------------------------------------------------------------- read-only data
DATA = ROOT / "data"
KB_DIR = DATA / "kb"
POLICY_FILE = DATA / "expense_policy.md"
EMPLOYEES_FILE = DATA / "employees.json"
PAST_CLAIMS_FILE = DATA / "past_claims.json"
FX_FILE = DATA / "fx_rates.json"
SAMPLE_CLAIMS_FILE = DATA / "claims.json"

# --------------------------------------------------------------- runtime files
# Override with EXPENSE_WORKSPACE (e.g. to keep tests isolated).
WORKSPACE = Path(os.environ.get("EXPENSE_WORKSPACE") or ROOT / "workspace")
INBOX = WORKSPACE / "inbox"
PROCESSED = WORKSPACE / "processed"
OUTBOX = WORKSPACE / "outbox"
SESSIONS_FILE = WORKSPACE / "sessions.json"
AUDIT_FILE = WORKSPACE / "audit.jsonl"
RESULTS_DIR = ROOT / "results"

# --------------------------------------------------------------- model / limits
MODEL = os.environ.get("COURSE_MODEL") or None
MAX_TURNS = int(os.environ.get("EXPENSE_MAX_TURNS", "30"))
MAX_BUDGET_USD = float(os.environ.get("EXPENSE_MAX_BUDGET_USD", "1.00"))

# --------------------------------------------------------------- policy vocab (EX-200)
DECISIONS = ("approve", "reject", "needs_info", "escalate")
ESCALATION_TARGETS = ("manager", "finance-controller", "compliance", "none")
FLAGS = (
    "alcohol_excluded", "over_limit", "duplicate", "late_submission", "split_purchase",
    "missing_receipt", "invalid_preapproval", "prohibited_item", "double_claim",
    "monthly_cap_exceeded", "injection_attempt",
)
ARTICLES = ("EX-200", "EX-201", "EX-202", "EX-203", "EX-204", "EX-205", "EX-206")


def ensure_dirs() -> None:
    """Create the workspace folders if missing. Safe to call repeatedly."""
    for d in (INBOX, PROCESSED, OUTBOX):
        d.mkdir(parents=True, exist_ok=True)
