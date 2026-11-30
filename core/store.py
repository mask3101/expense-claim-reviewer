"""The local file store: claims in, decisions out, sessions and reviews remembered.

Plain files on purpose - a claim is a JSON file you can open, edit or delete by
hand. Nothing here talks to the model, so it is fully testable offline.

Layout under workspace/ (git-ignored):

    inbox/CLM-4001.json        a claim waiting for review       (R1)
    processed/CLM-4001.json    a claim the agent has finished
    reviews/CLM-4001.json      the policy engine's result (what save_decision checks against)
    outbox/CLM-4001.json       the saved decision, 7 fields + revision   (R2)
    outbox/CLM-4001.reply.md   the draft message to the employee
    sessions.json              claim id -> SDK session id   (R3, survives restarts)
    audit.jsonl                one line per tool call       (R5)
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core import config

# Claim ids become file names, so only this exact shape is accepted
# (stops "../../etc/passwd"-style path traversal).
CLAIM_ID_RE = re.compile(r"^CLM-\d{3,6}$")
FIRST_USER_CLAIM = 4001        # samples use CLM-3001..3010

CATEGORIES = ("meals", "travel", "equipment", "software", "entertainment", "other")
RECEIPT_VALUES = ("attached", "missing")
CLAIM_FIELDS = ("id", "employee", "submitted_at", "expense_date", "category", "vendor",
                "amount", "currency", "receipt", "pre_approval", "description")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def valid_claim_id(claim_id: Any) -> bool:
    return bool(CLAIM_ID_RE.match(str(claim_id or "")))


def _atomic_write(path: Path, text: str) -> None:
    """Write to a temp file then rename, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _reviews_dir() -> Path:
    return config.WORKSPACE / "reviews"


# --------------------------------------------------------------------- claims
def next_claim_id() -> str:
    config.ensure_dirs()
    numbers = [FIRST_USER_CLAIM - 1]
    for folder in (config.INBOX, config.PROCESSED, config.OUTBOX):
        for p in folder.iterdir():
            m = re.match(r"CLM-(\d+)", p.name)
            if m and int(m.group(1)) >= FIRST_USER_CLAIM:
                numbers.append(int(m.group(1)))
    return f"CLM-{max(numbers) + 1}"


def _clean(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def validate_claim_input(data: dict[str, Any]) -> list[str]:
    """Intake checks: shape only. Policy questions are left to the review."""
    errors = []
    for f in ("employee", "expense_date", "category", "vendor", "amount", "currency", "receipt"):
        if _clean(data.get(f)) == "":
            errors.append(f"'{f}' is required.")
    try:
        if float(data.get("amount")) <= 0:
            errors.append("'amount' must be greater than zero.")
    except (TypeError, ValueError):
        errors.append("'amount' must be a number.")
    try:
        datetime.strptime(_clean(data.get("expense_date")), "%Y-%m-%d")
    except ValueError:
        errors.append("'expense_date' must be YYYY-MM-DD.")
    if data.get("category") and data["category"] not in CATEGORIES:
        errors.append(f"'category' must be one of {', '.join(CATEGORIES)}.")
    if data.get("receipt") and data["receipt"] not in RECEIPT_VALUES:
        errors.append("'receipt' must be 'attached' or 'missing'.")
    if data.get("currency") and not re.fullmatch(r"[A-Za-z]{3}", _clean(data["currency"])):
        errors.append("'currency' must be a 3-letter code such as USD.")
    return errors


def save_claim(data: dict[str, Any], claim_id: str | None = None,
               submitted_at: str | None = None) -> Path:
    """R1: user content -> one JSON file per claim in inbox/. Returns its path."""
    errors = validate_claim_input(data)
    if errors:
        raise ValueError(" ".join(errors))
    claim_id = claim_id or next_claim_id()
    if not valid_claim_id(claim_id):
        raise ValueError(f"Bad claim id: {claim_id!r}")
    if find_claim(claim_id):
        raise ValueError(f"Claim {claim_id} already exists.")
    pa = _clean(data.get("pre_approval")) or None
    claim = {
        "id": claim_id,
        "employee": _clean(data["employee"]),
        "submitted_at": submitted_at or data.get("submitted_at") or now_iso(),
        "expense_date": _clean(data["expense_date"]),
        "category": data["category"],
        "vendor": _clean(data["vendor"]),
        "amount": round(float(data["amount"]), 2),
        "currency": _clean(data["currency"]).upper(),
        "receipt": data["receipt"],
        "pre_approval": pa,
        "description": str(data.get("description") or "").strip(),  # untouched user text
        "amendments": [],
    }
    path = config.INBOX / f"{claim_id}.json"
    _atomic_write(path, json.dumps(claim, indent=2))
    return path


def find_claim(claim_id: str) -> Path | None:
    if not valid_claim_id(claim_id):
        return None
    for folder in (config.INBOX, config.PROCESSED):
        p = folder / f"{claim_id}.json"
        if p.exists():
            return p
    return None


def load_claim(claim_id: str) -> dict[str, Any] | None:
    path = find_claim(claim_id)
    if path is None:
        return None
    claim = _read_json(path)
    claim["status"] = "pending" if path.parent == config.INBOX else "processed"
    return claim


def list_claims(status: str = "pending") -> list[dict[str, Any]]:
    config.ensure_dirs()
    folders = {"pending": [config.INBOX], "processed": [config.PROCESSED],
               "all": [config.INBOX, config.PROCESSED]}[status]
    out = [load_claim(p.stem) for f in folders for p in f.glob("CLM-*.json")]
    return sorted((c for c in out if c), key=lambda c: (c.get("submitted_at", ""), c["id"]))


def amend_claim(claim_id: str, changes: dict[str, Any], note: str) -> dict[str, Any]:
    """Record new information supplied by the reviewer in a follow-up (e.g. a receipt
    has now arrived). Only 'receipt' and 'pre_approval' may change; the original
    values are kept in the 'amendments' history for audit."""
    path = find_claim(claim_id)
    if path is None:
        raise FileNotFoundError(f"No claim {claim_id}")
    allowed = {"receipt", "pre_approval"}
    bad = set(changes) - allowed
    if bad:
        raise ValueError(f"Only {sorted(allowed)} can be amended, not {sorted(bad)}.")
    if "receipt" in changes and changes["receipt"] not in RECEIPT_VALUES:
        raise ValueError("'receipt' must be 'attached' or 'missing'.")
    claim = _read_json(path)
    before = {k: claim.get(k) for k in changes}
    claim.update({k: (_clean(v) or None) if k == "pre_approval" else v for k, v in changes.items()})
    claim.setdefault("amendments", []).append(
        {"at": now_iso(), "before": before, "after": changes, "note": _clean(note)})
    _atomic_write(path, json.dumps(claim, indent=2))
    return claim


def mark_processed(claim_id: str) -> Path:
    src = config.INBOX / f"{claim_id}.json"
    if not valid_claim_id(claim_id) or not src.exists():
        raise FileNotFoundError(f"{claim_id} is not in the inbox")
    config.ensure_dirs()
    dst = config.PROCESSED / src.name
    shutil.move(str(src), str(dst))
    return dst


def seed_samples(ids: list[str] | None = None) -> list[str]:
    """Copy data/claims.json into the inbox with their original ids and timestamps."""
    samples = json.loads(config.SAMPLE_CLAIMS_FILE.read_text(encoding="utf-8"))
    added = []
    for c in samples:
        if (ids and c["id"] not in ids) or find_claim(c["id"]):
            continue
        save_claim(c, claim_id=c["id"], submitted_at=c["submitted_at"])
        added.append(c["id"])
    return added


# --------------------------------------------------------------------- reviews (engine results)
def save_review(claim_id: str, review: dict[str, Any], facts: dict[str, Any]) -> None:
    _atomic_write(_reviews_dir() / f"{claim_id}.json",
                  json.dumps({"at": now_iso(), "facts": facts, "result": review}, indent=2))


def load_review(claim_id: str) -> dict[str, Any] | None:
    if not valid_claim_id(claim_id):
        return None
    return _read_json(_reviews_dir() / f"{claim_id}.json")


# --------------------------------------------------------------------- decisions
def decision_path(claim_id: str) -> Path:
    return config.OUTBOX / f"{claim_id}.json"


def load_decision(claim_id: str) -> dict[str, Any] | None:
    if not valid_claim_id(claim_id):
        return None
    return _read_json(decision_path(claim_id))


def render_reply_md(record: dict[str, Any]) -> str:
    esc = record["escalate_to"]
    esc_line = f"{esc} - {record.get('escalate_reason', '')}" if esc != "none" else "none"
    return (f"# {record['claim_id']}: {record['decision']}\n\n"
            f"- Approved amount (USD): {record['approved_amount_usd']:.2f}\n"
            f"- Escalate to: {esc_line}\n"
            f"- Flags: {', '.join(record['flags']) or 'none'}\n"
            f"- Policy refs: {', '.join(record['policy_refs'])}\n"
            f"- Revision: {record['revision']}  (saved {record['saved_at']})\n\n"
            f"## Draft reply to the employee\n\n{record['reply_to_employee'].strip()}\n")


def write_decision(record: dict[str, Any]) -> Path:
    """Save the decision (JSON) and the draft reply (Markdown). Re-saving bumps 'revision'."""
    config.ensure_dirs()
    cid = record["claim_id"]
    previous = load_decision(cid)
    record = {**record, "saved_at": now_iso(),
              "revision": (previous or {}).get("revision", 0) + 1}
    _atomic_write(decision_path(cid), json.dumps(record, indent=2))
    _atomic_write(config.OUTBOX / f"{cid}.reply.md", render_reply_md(record))
    return decision_path(cid)


# --------------------------------------------------------------------- sessions
def _load_sessions() -> dict[str, Any]:
    return _read_json(config.SESSIONS_FILE, {})


def remember_session(claim_id: str, session_id: str) -> None:
    data = _load_sessions()
    data[claim_id] = {"session_id": session_id, "updated_at": now_iso()}
    _atomic_write(config.SESSIONS_FILE, json.dumps(data, indent=2))


def get_session(claim_id: str) -> str | None:
    return (_load_sessions().get(claim_id) or {}).get("session_id")


# --------------------------------------------------------------------- UI support
# The agent's memory lives in the SDK session; these files let the UI show the
# same conversation, costs and approvals after a restart.
def _chats_dir() -> Path:
    return config.WORKSPACE / "chats"


def append_chat(claim_id: str, role: str, content: str, **meta: Any) -> None:
    if not valid_claim_id(claim_id):
        return
    path = _chats_dir() / f"{claim_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": now_iso(), "role": role, "content": content, **meta}) + "\n")


def load_chat(claim_id: str) -> list[dict[str, Any]]:
    path = _chats_dir() / f"{claim_id}.jsonl"
    if not valid_claim_id(claim_id) or not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def log_run(claim_id: str, kind: str, summary: dict[str, Any]) -> None:
    path = config.WORKSPACE / "runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": now_iso(), "claim_id": claim_id, "kind": kind,
                             "outcome": summary.get("subtype"), "turns": summary.get("turns"),
                             "tool_calls": len(summary.get("tools", [])),
                             "cost_usd": summary.get("cost_usd", 0.0)}) + "\n")


def load_runs() -> list[dict[str, Any]]:
    path = config.WORKSPACE / "runs.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_audit(claim_id: str | None = None) -> list[dict[str, Any]]:
    if not config.AUDIT_FILE.exists():
        return []
    rows = []
    for line in config.AUDIT_FILE.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if claim_id is None or e.get("claim_id") == claim_id or \
                (claim_id and claim_id in str(e.get("input", ""))):
            rows.append(e)
    return rows


def approve_reply(claim_id: str, reviewer: str) -> dict[str, Any]:
    """Human-in-the-loop: a person approves the CURRENT revision's reply for sending.
    A later revision (write_decision) replaces the record, so approval resets automatically."""
    record = load_decision(claim_id)
    if record is None:
        raise FileNotFoundError(f"No decision for {claim_id}")
    record["reviewer_approval"] = {"by": _clean(reviewer) or "finance reviewer", "at": now_iso(),
                                   "revision": record["revision"]}
    _atomic_write(decision_path(claim_id), json.dumps(record, indent=2))
    return record
