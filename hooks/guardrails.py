"""Hooks: Python that runs around every tool call, outside the model's control.

A prompt asks the model to behave; a hook makes it.

1. audit_pre / audit_post  - every tool call (and its result) -> workspace/audit.jsonl,
                             including calls made by the reply-writer subagent.
2. workflow_guard          - enforces the method in code: no policy checks before the
                             claim was read, no save before the checks ran.
3. hard_stop_guard         - blocks save_decision when the reply breaks a hard stop or a
                             reply rule (core/reply_rules.py). The model gets the reasons
                             back and rewrites. save_decision checks again (defence in depth).
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from claude_agent_sdk import HookMatcher

from core import config, store
from core.reply_rules import find_reply_violations

EXPENSE = "mcp__expense__"
CLAIMS = "mcp__claims__"

# session id -> {(tool short name, claim id)} already called. Rebuilt from the audit
# log after a restart, so a resumed session keeps its history.
_called: dict[str, set[tuple[str, str]]] = defaultdict(set)
_loaded_sessions: set[str] = set()


def _short(tool_name: str) -> str:
    return tool_name.split("__")[-1]


def _write_audit(entry: dict[str, Any]) -> None:
    config.ensure_dirs()
    with config.AUDIT_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")


def _history(session_id: str) -> set[tuple[str, str]]:
    if session_id and session_id not in _loaded_sessions:
        _loaded_sessions.add(session_id)
        if config.AUDIT_FILE.exists():
            for line in config.AUDIT_FILE.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if e.get("session_id") == session_id and e.get("event") == "post" and not e.get("is_error"):
                    _called[session_id].add((e.get("tool", ""), e.get("claim_id") or ""))
    return _called[session_id]


def _deny(reason: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _response_is_error(resp: Any) -> bool:
    if isinstance(resp, dict):
        return bool(resp.get("is_error") or resp.get("isError"))
    text = json.dumps(resp, default=str)[:300].lower()
    return text.startswith('"refused') or "not a valid claim id" in text


# ---------------------------------------------------------------- audit
async def audit_pre(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    tool_input = input_data.get("tool_input") or {}
    _write_audit({"at": store.now_iso(), "event": "pre", "session_id": input_data.get("session_id"),
                  "agent": input_data.get("agent_type") or "main", "tool_use_id": tool_use_id,
                  "tool": _short(input_data.get("tool_name", "")), "claim_id": tool_input.get("claim_id"),
                  "input": json.dumps(tool_input, default=str)[:1500]})
    return {}


async def audit_post(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    tool_input = input_data.get("tool_input") or {}
    resp = input_data.get("tool_response")
    is_error = _response_is_error(resp)
    tool, claim_id = _short(input_data.get("tool_name", "")), tool_input.get("claim_id") or ""
    if not is_error and input_data.get("session_id"):
        _history(input_data["session_id"]).add((tool, claim_id))
    _write_audit({"at": store.now_iso(), "event": "post", "session_id": input_data.get("session_id"),
                  "agent": input_data.get("agent_type") or "main", "tool_use_id": tool_use_id,
                  "tool": tool, "claim_id": claim_id, "is_error": is_error,
                  "duration_ms": input_data.get("duration_ms"),
                  "output": json.dumps(resp, default=str)[:1500]})
    return {}


# ---------------------------------------------------------------- workflow order
async def workflow_guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    tool = _short(input_data.get("tool_name", ""))
    claim_id = (input_data.get("tool_input") or {}).get("claim_id") or ""
    done = _history(input_data.get("session_id") or "")
    if tool == "run_policy_checks" and ("read_claim", claim_id) not in done:
        return _deny(f"Call read_claim for {claim_id} first: you must read the claim yourself before checking it.")
    if tool == "save_decision" and ("run_policy_checks", claim_id) not in done:
        return _deny(f"Call run_policy_checks for {claim_id} in this conversation before saving a decision.")
    return {}


# ---------------------------------------------------------------- hard stops
async def hard_stop_guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    args = input_data.get("tool_input") or {}
    claim = store.load_claim(args.get("claim_id") or "")
    if claim is None:
        return {}  # save_decision itself returns a clear error for unknown ids
    problems = find_reply_violations(str(args.get("reply_to_employee") or ""), claim["employee"],
                                     cited_preapproval=claim.get("pre_approval"))
    try:
        if float(args.get("approved_amount_usd") or 0) > 0 and args.get("decision") != "approve":
            problems.append("approved_amount_usd must be 0 unless the decision is approve.")
    except (TypeError, ValueError):
        pass
    if not problems:
        return {}
    _write_audit({"at": store.now_iso(), "event": "blocked", "session_id": input_data.get("session_id"),
                  "tool": "save_decision", "claim_id": claim["id"], "reasons": problems})
    return _deny("Blocked by policy hard stops / reply rules:\n- " + "\n- ".join(problems) +
                 "\nRewrite the reply (or fix the fields) and call save_decision again.")


def build_hooks() -> dict[str, list[HookMatcher]]:
    return {
        "PreToolUse": [
            HookMatcher(hooks=[audit_pre]),
            HookMatcher(matcher=f"{EXPENSE}run_policy_checks|{EXPENSE}save_decision", hooks=[workflow_guard]),
            HookMatcher(matcher=f"{EXPENSE}save_decision", hooks=[hard_stop_guard]),
        ],
        "PostToolUse": [HookMatcher(hooks=[audit_post])],
    }
