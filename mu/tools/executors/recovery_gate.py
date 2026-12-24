#!/usr/bin/env python3
"""Pipeline recovery gate: failure classification and Tier 1–3 recovery.

Design doc: mu/docs/agents/PipelineRecovery.v0.md
Import constraints: stdlib + executor_common at module import time.
The hybrid Tier 3 implementer path lazy-loads phase_b_implementer at runtime.
"""
from __future__ import annotations

import ast
import atexit
import fcntl
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import unicodedata
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any, Callable, NamedTuple, Optional

SCRIPT_DIR = Path(__file__).resolve().parent

try:
    from executor_common import (
        agent_bus_path,
        agent_bus_relpath,
        emit_pipeline_agent_event,
        load_executor_config,
        load_routing_record,
        normalize_wave_id,
        resolve_agent_bus_dir,
    )
except ImportError:
    import importlib.util as _ilu
    _common_path = SCRIPT_DIR / "executor_common.py"
    _spec = _ilu.spec_from_file_location("executor_common", str(_common_path))
    _mod = _ilu.module_from_spec(_spec)
    assert _spec.loader is not None
    _spec.loader.exec_module(_mod)
    agent_bus_path = _mod.agent_bus_path
    agent_bus_relpath = _mod.agent_bus_relpath
    emit_pipeline_agent_event = _mod.emit_pipeline_agent_event
    load_executor_config = _mod.load_executor_config
    load_routing_record = _mod.load_routing_record
    normalize_wave_id = _mod.normalize_wave_id
    resolve_agent_bus_dir = _mod.resolve_agent_bus_dir

_ACTIVE_BUS_DIR: ContextVar[Path | None] = ContextVar("recovery_gate_bus_dir", default=None)


def _active_bus_dir() -> Path | None:
    return _ACTIVE_BUS_DIR.get()


def _resolve_routing_record(repo_root: Path, bus_dir: Path | None) -> Any:
    return load_routing_record(repo_root, bus_dir=bus_dir)


def _bus_path(repo_root: Path, *parts: str) -> Path:
    return agent_bus_path(repo_root, _active_bus_dir(), *parts)


def _bus_relpath(*parts: str) -> Path:
    return agent_bus_relpath(_active_bus_dir(), *parts)


def _recovery_path(repo_root: Path, *parts: str) -> Path:
    return agent_bus_path(repo_root, _active_bus_dir(), "recovery", *parts)


def _recovery_relpath(*parts: str) -> Path:
    return agent_bus_relpath(_active_bus_dir(), "recovery", *parts)

# ---------------------------------------------------------------------------
# Failure classification taxonomy
# ---------------------------------------------------------------------------

class FailureClass(Enum):
    """Pipeline failure categories by recovery tier."""
    # Tier 1 -- deterministic auto-fix (zero tokens)
    STALE_BRIDGE_LOCK = "stale_bridge_lock"
    STALE_GIT_INDEX_LOCK = "stale_git_index_lock"
    STALE_EXECUTOR_STATE = "stale_executor_state"
    STALE_CONTINUATION = "stale_continuation"
    MIXED_STAGING = "mixed_staging"
    TRACKER_NOTE_CONTRACT = "tracker_note_contract"
    FEATURE_BRANCH_MISMATCH = "feature_branch_mismatch"
    MISSING_BRIDGE_CONFIG = "missing_bridge_config"
    POST_REENTRY_NEEDS_PHASE_B = "post_reentry_needs_phase_b"
    PHASE_B_PLAN_REQUIRED = "phase_b_plan_required"
    MISSING_PHASE_A_LOCK = "missing_phase_a_lock"
    MISSING_PLAN_TASK_HEADER = "missing_plan_task_header"
    MISMATCHED_PLAN_TASK_HEADER = "mismatched_plan_task_header"
    PHASE_A_PLAN_NAME_NORMALIZATION = "phase_a_plan_name_normalization"
    PHASE_A_STRICT_L4_SCOPE_AUTHORITY = "phase_a_strict_l4_scope_authority"
    PHASE_A_PACKET_LINE_REF_CLEANUP = "phase_a_packet_line_ref_cleanup"
    STAGE_PATH_SYMLINK_ALIAS = "stage_path_symlink_alias"
    # A bridge round the supervisor decided GO, carrying ONLY findings accepted
    # by the shared deferrability contract, is a defer-and-proceed-to-commit
    # case -- NOT a reviewer/agent/bridge crash. Explicit/promoted blockers,
    # invalid dispositions, and absent-disposition high/critical findings keep
    # stranding.
    BRIDGE_GO_DEFERRABLE_FINDINGS = "bridge_go_deferrable_findings"
    # Tier 2 -- auto-retry with adjustment (zero tokens)
    PROCESS_TIMEOUT = "process_timeout"
    TRANSIENT_KILL = "transient_kill"
    UPSTREAM_CONNECTIVITY = "upstream_connectivity"
    # A transient adapter rate/session/spend/usage limit (e.g. "You've hit your
    # session limit - resets 3:50am"). Distinct sibling of TRANSIENT_KILL: the
    # limit is temporary and resets on its own, so it routes to a REAL bounded,
    # reset-aware back-off WAIT (fix_transient_rate_limit) — never the no-op
    # TRANSIENT_KILL handler, which would retry immediately and burn the budget.
    TRANSIENT_RATE_LIMIT = "transient_rate_limit"
    AGGREGATION_HANG = "aggregation_hang"
    IMPLEMENTER_STALE = "implementer_stale"
    PR_MERGE_CONFLICT = "pr_merge_conflict"
    PR_CONFLICTING = "pr_conflicting"
    STALE_ACTIVE_ITEMS = "stale_active_items"
    HANDOFF_RECEIPT_BUILDER_REFRESH = "handoff_receipt_builder_refresh"
    COMMIT_SUPERVISOR_OUT_OF_WAVE_TASKS_TRACKER_NOTE = "commit_supervisor_out_of_wave_tasks_tracker_note"
    # Tier 3 -- LLM diagnosis (small focused prompt)
    GIT_STAGING_CONFLICT = "git_staging_conflict"
    TEST_FAILURE = "test_failure"
    PRIVATE_ATTR_TEST_INTEGRITY = "private_attr_test_integrity"
    AGENT_REVIEW_CRASH = "agent_review_crash"
    UNKNOWN_ERROR = "unknown_error"
    NEEDS_PHASE_B = "needs_phase_b"
    BOT_FINDINGS_PENDING = "bot_findings_pending"
    MAX_TURNS_REACHED = "max_turns_reached"
    PRE_PUSH_FAILED = "pre_push_failed"
    STAGE_FAILED = "stage_failed"
    IMPLEMENTER_ERROR = "implementer_error"
    BRIDGE_ERROR = "bridge_error"
    L4_CONTRACT_VIOLATION = "l4_contract_violation"
    DRAFT_PR_READY_FAILED = "draft_pr_ready_failed"
    PHASE_B_WAVE_CLASS_PACKAGE_GAP = "phase_b_wave_class_package_gap"
    COMMIT_SUPERVISOR_STRUCTURAL_OVERRIDE_PACKAGE_GAP = "commit_supervisor_structural_override_package_gap"
    PHASE_B_L4_STRUCTURAL_TRACKER_NOTE_GAP = "phase_b_l4_structural_tracker_note_gap"
    # Tier 4 -- escalate (never recover)
    NEEDS_PHASE_A = "needs_phase_a"
    CODEX_PROVIDER_SAFETY_REFUSAL = "codex_provider_safety_refusal"
    LOCAL_REVIEW_TERMINAL = "local_review_terminal"
    TERMINAL_POLICY = "terminal_policy"
    UNCLASSIFIED = "unclassified"

_TIER_MAP: dict[FailureClass, int] = {
    FailureClass.STALE_BRIDGE_LOCK: 1, FailureClass.STALE_GIT_INDEX_LOCK: 2,
    FailureClass.STALE_EXECUTOR_STATE: 1, FailureClass.STALE_CONTINUATION: 1,
    FailureClass.MIXED_STAGING: 1, FailureClass.TRACKER_NOTE_CONTRACT: 1,
    FailureClass.FEATURE_BRANCH_MISMATCH: 1,
    FailureClass.MISSING_BRIDGE_CONFIG: 1,
    FailureClass.POST_REENTRY_NEEDS_PHASE_B: 1,
    FailureClass.PHASE_B_PLAN_REQUIRED: 1,
    FailureClass.MISSING_PHASE_A_LOCK: 1,
    FailureClass.MISSING_PLAN_TASK_HEADER: 1,
    FailureClass.MISMATCHED_PLAN_TASK_HEADER: 1,
    FailureClass.PHASE_A_PLAN_NAME_NORMALIZATION: 1,
    FailureClass.PHASE_A_STRICT_L4_SCOPE_AUTHORITY: 1,
    FailureClass.PHASE_A_PACKET_LINE_REF_CLEANUP: 1,
    FailureClass.STAGE_PATH_SYMLINK_ALIAS: 1,
    FailureClass.BRIDGE_GO_DEFERRABLE_FINDINGS: 1,
    FailureClass.PROCESS_TIMEOUT: 2, FailureClass.TRANSIENT_KILL: 2,
    FailureClass.UPSTREAM_CONNECTIVITY: 2,
    FailureClass.TRANSIENT_RATE_LIMIT: 2,
    FailureClass.AGGREGATION_HANG: 2, FailureClass.IMPLEMENTER_STALE: 2,
    FailureClass.PR_MERGE_CONFLICT: 2,
    FailureClass.PR_CONFLICTING: 2,
    FailureClass.STALE_ACTIVE_ITEMS: 2,
    FailureClass.HANDOFF_RECEIPT_BUILDER_REFRESH: 2,
    FailureClass.COMMIT_SUPERVISOR_OUT_OF_WAVE_TASKS_TRACKER_NOTE: 2,
    FailureClass.GIT_STAGING_CONFLICT: 3, FailureClass.TEST_FAILURE: 3,
    FailureClass.PRIVATE_ATTR_TEST_INTEGRITY: 3,
    FailureClass.AGENT_REVIEW_CRASH: 3, FailureClass.UNKNOWN_ERROR: 3,
    FailureClass.NEEDS_PHASE_B: 3,
    FailureClass.BOT_FINDINGS_PENDING: 3,
    FailureClass.MAX_TURNS_REACHED: 3,
    FailureClass.PRE_PUSH_FAILED: 3,
    FailureClass.STAGE_FAILED: 3,
    FailureClass.IMPLEMENTER_ERROR: 3,
    FailureClass.BRIDGE_ERROR: 3,
    FailureClass.L4_CONTRACT_VIOLATION: 3,
    FailureClass.DRAFT_PR_READY_FAILED: 3,
    FailureClass.PHASE_B_WAVE_CLASS_PACKAGE_GAP: 2,
    FailureClass.COMMIT_SUPERVISOR_STRUCTURAL_OVERRIDE_PACKAGE_GAP: 2,
    FailureClass.PHASE_B_L4_STRUCTURAL_TRACKER_NOTE_GAP: 2,
    FailureClass.NEEDS_PHASE_A: 4,
    FailureClass.CODEX_PROVIDER_SAFETY_REFUSAL: 4,
    FailureClass.LOCAL_REVIEW_TERMINAL: 4,
    FailureClass.TERMINAL_POLICY: 4, FailureClass.UNCLASSIFIED: 4,
}

_TERMINAL_STATUSES = frozenset({
    "question_for_founder", "max_rounds_reached",
    "supervisor_rejected",
})
_STANDALONE_STATUS_FAILURE_CLASSES: dict[str, FailureClass] = {
    "pre_push_failed": FailureClass.PRE_PUSH_FAILED,
    "stage_failed": FailureClass.STAGE_FAILED,
    "implementer_error": FailureClass.IMPLEMENTER_ERROR,
    "bridge_error": FailureClass.BRIDGE_ERROR,
    "l4_contract_violation": FailureClass.L4_CONTRACT_VIOLATION,
}
_TRANSIENT_KILL_CODES = frozenset({-9, -15, 137})
# Transient adapter rate/session/spend/usage-limit recovery (wave
# pipeline-fix-31-transient-rate-limit-recovery-2026-06-21). An adapter that
# hits a temporary provider limit exits NON-ZERO with a limit message (observed
# on PR #1140: "Adapter 'claude' exited 1 ... You've hit your session limit -
# resets 3:50am"). That is not a kill code, so it is detected from the result
# envelope TEXT and routed to a REAL bounded, reset-aware back-off WAIT — the
# no-op fix_transient_kill does not wait. Signatures are PRECISE provider-limit
# phrasing (never a bare "limit") so a genuine test_failure/unknown_error whose
# output merely mentions limits is not misclassified as transient.
_RATE_LIMIT_SIGNATURES = (
    "session limit",
    "usage limit",
    "spend limit",
    "spending limit",
    "monthly limit",
    "account limit",
    "rate limit reached",
    "rate limit exceeded",
    "rate limit hit",
    "rate-limit reached",
    "rate-limit exceeded",
    "rate_limit_error",
    "rate-limited",
    "rate limited",
    "ratelimited",
    "too many requests",
    "quota exceeded",
    "exceeded your current quota",
    "hour limit reached",
)
# Bounded back-off knobs. Every WAIT is hard-capped by RATE_LIMIT_BACKOFF_MAX_S
# (never unbounded); when no reset time is parseable the handler waits a fixed
# RATE_LIMIT_BACKOFF_DEFAULT_S. The per-tuple attempt budget
# (MAX_TRANSIENT_RATE_LIMIT_ATTEMPTS_PER_TUPLE, defined near attempt_recovery)
# lets a few capped waits span a longer reset window.
RATE_LIMIT_BACKOFF_MIN_S = 1.0
RATE_LIMIT_BACKOFF_DEFAULT_S = 60.0
RATE_LIMIT_BACKOFF_MAX_S = 1800.0
# "resets 3:50am" / "resets at 15:30" / "resets 3pm" — a clock time shortly
# after the word "reset(s)". The bounded {0,10} gap keeps an unrelated "reset …"
# sentence from binding a distant number elsewhere in the text.
_RATE_LIMIT_RESET_RE = re.compile(
    r"reset[s]?\b[^0-9]{0,10}?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?"
    r"\s*(?P<meridiem>am|pm)?",
    re.IGNORECASE,
)
PHASE_B_RECOVERY_PLAN_ENV = "RCX_RECOVERY_PHASE_B_PLAN_PATH"
PHASE_B_RECOVERY_PLAN_WAVE_ENV = "RCX_RECOVERY_PHASE_B_PLAN_WAVE_ID"
STALE_BRIDGE_LOCK_WAIT_TIMEOUT_S = 30.0
STALE_BRIDGE_LOCK_WAIT_POLL_S = 0.5
CONTROL_PLANE_PACKET_PREFIX = "reports/control_plane/"
_PHASE_A_PLAN_NAME_MAX_LEN = 80
_PHASE_A_PLAN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
_PHASE_A_PLAN_NAME_CHARS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_PHASE_A_PLAN_DATE_SUFFIX_RE = re.compile(
    r"^(?P<base>[a-z0-9][a-z0-9_-]*?)(?P<suffix>_\d{4}-\d{2}-\d{2})$"
)
_PHASE_A_PLAN_NAME_ERROR_RE = re.compile(
    r"(?:Unsafe|Path traversal in) plan_name:\s*"
    r"(?P<value>'(?:\\.|[^'])*'|\"(?:\\.|[^\"])*\"|\S+)"
)
_PHASE_A_STRICT_L4_SCOPE_GUARD_PREFIX = (
    "Phase A strict staged L4 guard failed before lock:"
)
_PHASE_A_STRICT_L4_SCOPE_GUARD_FRAGMENT = (
    "packet requires strict staged L4 --wave-id validation but Scope does "
    "not include TASKS.md tracker-sync authority"
)
_PHASE_A_TASKS_SCOPE_AUTHORITY_LINE = (
    "- `TASKS.md` - tracker-sync authority for strict staged L4 --wave-id validation."
)
_PHASE_A_TASKS_LINE_REF_RE = re.compile(r"`TASKS\.md:\d+`|\bTASKS\.md:\d+\b")
_PHASE_A_CODE_LINE_REF_EXTENSIONS_FALLBACK = (
    "py",
    "js",
    "md",
    "sh",
    "json",
    "yaml",
    "yml",
    "txt",
)
_FEATURE_BRANCH_RE = re.compile(
    r"On branch (?P<current>[^,\n]+), expected (?P<base>\S+) or (?P<target>\S+)"
)
_TASKS_TRACKER_LINE_RE = re.compile(
    r"^\s*-\s+Tracker sync (?:note|follow-up)\b",
    re.IGNORECASE,
)
_TASKS_TRACKER_WAVE_RE = re.compile(
    r"^\s*-\s+Tracker sync (?:note|follow-up)\s+\((?P<meta>[^)]*)\):",
    re.IGNORECASE,
)
_DIFF_HUNK_RE = re.compile(
    r"^@@\s+-(?P<old_start>\d+)(?:,(?P<old_count>\d+))?\s+"
    r"\+(?P<start>\d+)(?:,(?P<count>\d+))?\s+@@"
)


class _TasksTrackerAddition(NamedTuple):
    line_number: int
    text: str
    wave_id: str


def tier_for(fc: FailureClass) -> int:
    """Return the recovery tier (1-4) for a failure class."""
    return _TIER_MAP[fc]


def _json_field_equals(value: Any, field_names: frozenset[str], expected: str) -> bool:
    """Return true when a nested JSON-like payload carries field == expected."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in field_names and str(item).strip() == expected:
                return True
            if _json_field_equals(item, field_names, expected):
                return True
    if isinstance(value, list):
        return any(_json_field_equals(item, field_names, expected) for item in value)
    return False


# ---------------------------------------------------------------------------
# Deferrable bridge GO detection -- pure dict inspection
# ---------------------------------------------------------------------------

# Bridge REVIEW decisions (phase_b / supervisor) recognized as a converged GO.
# Scoped to the bridge-review "GO" token named by the recurring strand symptom;
# the commit-receipt "COMMIT_GO"/"COMMIT_GO_HOLD_PUSH" family is a DIFFERENT
# surface and is intentionally NOT folded in (folding it in could weaken a
# genuine commit-side strand, which this change must not touch).
_BRIDGE_GO_DECISIONS = frozenset({"GO"})

# The fail-closed severity floor for findings whose reviewer disposition is
# absent. A present canonical disposition controls current impact after exact
# mandatory-evidence promotion has been ruled out.
_TRUE_BLOCKING_SEVERITIES = frozenset({"high", "critical"})
_CANONICAL_FINDING_DISPOSITIONS = frozenset({"blocking", "non_blocking"})
_MANDATORY_IMPACT_CLASS = "declared hard-invariant violation"
_MANDATORY_MERGE_DISPOSITION = "blocking"


def _bridge_decision_and_findings(result: dict[str, Any]) -> tuple[str, list[Any]]:
    """Extract the bridge decision token + findings list from a result dict.

    Inspects the top-level result, an embedded stdout/stderr JSON object, and a
    nested ``parsed`` payload (phase_b wraps the supervisor verdict under
    ``parsed``). Returns the first decision string and the first findings list
    found, or ("", []) when absent. Pure dict inspection -- no external calls.
    """
    if not isinstance(result, dict):
        return "", []
    bases: list[dict[str, Any]] = [result]
    for stream_key in ("stdout", "stderr"):
        embedded = _parse_json_object(result.get(stream_key, ""))
        if embedded:
            bases.append(embedded)
    expanded: list[dict[str, Any]] = []
    for base in bases:
        if isinstance(base, dict):
            expanded.append(base)
            parsed = base.get("parsed")
            if isinstance(parsed, dict):
                expanded.append(parsed)
    decision = ""
    findings: list[Any] = []
    for src in expanded:
        if not decision:
            candidate = src.get("decision")
            if isinstance(candidate, str) and candidate.strip():
                decision = candidate.strip()
        if not findings:
            candidate = src.get("findings")
            if isinstance(candidate, list):
                findings = candidate
    return decision, findings


def _finding_has_mandatory_blocking_evidence(finding: Any) -> bool:
    """Return whether exact structured evidence promotes *finding* to blocking.

    ``evidence_result`` is reviewer prose containing optional ``key=value``
    clauses separated by semicolons or newlines. Only the complete, normalized
    clause pair for the declared hard-invariant impact and blocking merge
    disposition has authority. Free text, partial clauses, and substring
    matches neither promote nor downgrade a finding.
    """
    if not isinstance(finding, dict):
        return False
    evidence_result = finding.get("evidence_result")
    if not isinstance(evidence_result, str):
        return False

    clauses: set[tuple[str, str]] = set()
    for raw_clause in re.split(r"[;\r\n]+", evidence_result):
        raw_key, separator, raw_value = raw_clause.partition("=")
        if not separator:
            continue
        key = raw_key.strip().casefold()
        value = raw_value.strip().casefold()
        if key and value:
            clauses.add((key, value))

    return {
        ("technical_impact_class", _MANDATORY_IMPACT_CLASS),
        ("merge_disposition", _MANDATORY_MERGE_DISPOSITION),
    }.issubset(clauses)


def _finding_is_deferrable_on_go(finding: Any) -> bool:
    """Return True when a finding may be deferred on a GO round.

    Exact mandatory-impact evidence promotes first. Otherwise a present
    canonical structured disposition is authoritative at every severity:
    ``blocking`` remains blocking and ``non_blocking`` may be deferred. A
    present but non-canonical disposition fails closed. Only findings that omit
    the disposition field use the existing high/critical severity floor and
    sub-high deferrability fallback. Non-dict input is not deferrable.
    """
    if not isinstance(finding, dict):
        return False
    if _finding_has_mandatory_blocking_evidence(finding):
        return False
    if "disposition" in finding:
        disposition = finding["disposition"]
        if not isinstance(disposition, str):
            return False
        if disposition not in _CANONICAL_FINDING_DISPOSITIONS:
            return False
        return disposition == "non_blocking"
    severity = str(finding.get("severity") or "").strip().lower()
    if severity in _TRUE_BLOCKING_SEVERITIES:
        return False
    return True


def _is_bridge_go_with_only_deferrable_findings(
    decision: str, findings: list[Any]
) -> bool:
    """Return True for a bridge GO round whose findings are ALL deferrable.

    The deferrable-GO guard fires ONLY when the supervisor decided GO AND there
    is at least one finding AND every finding passes the shared deferrability
    contract. A genuine NO_GO, or a GO carrying any structured, promoted,
    invalid, or absent-disposition severity-floor blocker, returns False and
    keeps its existing strand classification.
    """
    if str(decision or "").strip().upper() not in _BRIDGE_GO_DECISIONS:
        return False
    if not findings:
        return False
    return all(_finding_is_deferrable_on_go(f) for f in findings)


# ---------------------------------------------------------------------------
# Classifier -- pure dict inspection, no external calls
# ---------------------------------------------------------------------------

_FATAL_CODEX_LAUNCH_HINTS = (
    "codex cannot access session files", "failed to create session",
    "missing bearer or basic authentication in header", "401 unauthorized",
)


def _canonical_reviewer_refusal(result: dict[str, Any]) -> bool:
    """Consume PR1296 fields from a Phase B result, never arbitrary text/nesting."""
    payload = result
    if result.get("executor") == "phase_b_executor":
        # The dispatcher's public process result wraps one complete Phase B
        # JSON result in stdout. Do not use the general text-search parser.
        if result.get("status") != "failed" or type(result.get("exit_code")) is not int or result["exit_code"] == 0:
            return False
        def strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            obj: dict[str, Any] = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("duplicate JSON key")
                obj[key] = value
            return obj

        def reject_constant(value: str) -> None:
            raise ValueError(f"invalid JSON constant: {value}")

        try:
            payload = json.loads(result.get("stdout", ""), object_pairs_hook=strict_object, parse_constant=reject_constant)
        except (ValueError, TypeError, RecursionError):
            return False
    if not isinstance(payload, dict) or payload.get("status") != "error":
        return False
    terminal = payload.get("bridge_terminal_result")
    if not isinstance(terminal, dict):
        return False
    job_id = payload.get("bridge_job_id")
    if (
        not isinstance(job_id, str) or not job_id.strip()
        or type(payload.get("bridge_exit_code")) is not int
        or payload["bridge_exit_code"] in (0, -1, -2, -3)
        or any(not isinstance(payload.get(key), str) or not payload[key].strip()
               for key in ("bridge_stdout_path", "bridge_stderr_path"))
        or terminal.get("source") != "bridge_supervisor"
        or type(terminal.get("version")) is not int or terminal["version"] != 1
        or terminal.get("status") != "error"
        or terminal.get("error_code") != "CODEX_PROVIDER_SAFETY_REFUSAL"
        or terminal.get("terminal_decision") != "POLICY_BOUND"
        or terminal.get("job_id") != job_id
        or terminal.get("agent_role") != "reviewer" or terminal.get("provider") != "codex"
    ):
        return False
    count, attempts = terminal.get("refusal_count"), terminal.get("fresh_review_attempts")
    refusals = terminal.get("refusals")
    if (
        type(count) is not int or count not in (1, 2)
        or type(attempts) is not int or attempts not in (0, 1)
        or not isinstance(refusals, list) or len(refusals) != count
    ):
        return False
    turns = []
    for evidence in refusals:
        if (
            not isinstance(evidence, dict) or evidence.get("job_id") != job_id
            or evidence.get("agent_role") != "reviewer" or evidence.get("provider") != "codex"
            or type(evidence.get("returncode")) is not int or evidence["returncode"] == 0
            or any(not isinstance(evidence.get(key), str) or not evidence[key].strip()
                   for key in ("turn_id", "raw_output_path", "raw_stdout", "adapter_error"))
            or not isinstance(evidence.get("raw_stderr"), str)
            or type(evidence.get("error_line")) is not int or evidence["error_line"] < 1
            or type(evidence.get("failed_line")) is not int or evidence["failed_line"] <= evidence["error_line"]
        ):
            return False
        turns.append(evidence["turn_id"])
    if len(set(turns)) != count or terminal.get("turn_id") != turns[-1]:
        return False
    reason, fresh_id = terminal.get("terminal_reason"), terminal.get("fresh_turn_id")
    if reason == "repeated_refusal":
        # The fresh review may have completed REQUEST_CHANGES before a later
        # normal round refuses; that still cannot replenish the refusal budget.
        return count == 2 and attempts == 1 and isinstance(fresh_id, str) and bool(fresh_id.strip()) and fresh_id != turns[0]
    if reason == "fresh_turn_unavailable":
        return count == 1 and attempts == 0 and fresh_id is None
    return (
        reason in ("fresh_turn_unresolved", "fresh_turn_stale") and count == 1 and attempts == 1
        and isinstance(fresh_id, str) and bool(fresh_id.strip()) and fresh_id not in turns
    )


def local_review_terminal_payload(result: dict[str, Any]) -> dict[str, Any] | None:
    """Admit only a native commit result bound to its complete immutable receipt.

    Text, stderr, provider events and nested examples grant no producer authority.
    Reuse the dispatcher's strict standalone parser lazily to keep import-time
    recovery dependencies unchanged and the Phase B parser contract intact.
    """
    if result.get("executor") != "commit_executor":
        return None
    payload = result
    if result.get("failure_class") != "local_review_terminal":
        if result.get("status") != "failed" or type(result.get("exit_code")) is not int:
            return None
        from executor_dispatch import _extract_structured_stdout_payload
        payload = _extract_structured_stdout_payload(result.get("stdout", ""))
    if (not isinstance(payload, dict) or payload.get("status") != "error"
            or payload.get("executor") != "commit_executor"
            or payload.get("step") != "ensure_review_clear_and_merge"
            or payload.get("failure_class") != "local_review_terminal"
            or payload.get("terminal_decision") != "REPAIR_REQUIRED"
            or payload.get("retry_allowed") is not False):
        return None

    def digest(value: Any) -> bool:
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    proof = payload.get("local_pr_review")
    if not isinstance(proof, dict) or proof.get("source") != "commit_executor":
        return None
    receipt = proof.get("receipt")
    if not isinstance(receipt, dict) or not digest(proof.get("receipt_sha256")):
        return None
    try:
        receipt_digest = hashlib.sha256((json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode()).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return None
    if receipt_digest != proof["receipt_sha256"]:
        return None
    identity, reviewer, request = (receipt.get(k) for k in ("identity", "reviewer", "request_comment"))
    job, turn, path = receipt.get("job_id"), receipt.get("turn_id"), proof.get("receipt_path")
    if (type(receipt.get("version")) is not int or receipt["version"] not in (1, 2)
            or receipt.get("receipt_type") != "github_quota_local_review"
            or receipt.get("status") not in ("ERROR", "STARTED")
            or not isinstance(job, str) or re.fullmatch(r"local-pr-review-[0-9a-f]{32}", job) is None
            or turn != job + "--reviewer" or not isinstance(path, str)
            or not isinstance(identity, dict) or not isinstance(reviewer, dict) or not isinstance(request, dict)
            or not receipt.get("wave_id") or receipt["wave_id"] != payload.get("wave_id")
            or not digest(receipt.get("source_sha256"))):
        return None
    parts = Path(path).parts
    if (len(parts) != 5 or not parts[0].startswith(".agent_bus")
            or parts[1:4] != ("meta", "local_pr_reviews", job)
            or parts[4] != ("attempt.json" if receipt["status"] == "STARTED" else "receipt.json")):
        return None
    # The reviewer is the one this digest-bound receipt recorded: the native
    # producer launched it only after matching the registry committed then. The
    # current registry governs launch and approval (commit_executor), never this
    # stop, so a moved, missing or unreadable registry cannot make it retryable.
    if (any(not isinstance(identity.get(k), str) or re.fullmatch(r"[0-9a-f]{40}", identity[k]) is None
            for k in ("head_sha", "base_sha", "merge_base_sha"))
            or not digest(identity.get("diff_sha256"))
            or type(identity.get("pr_number")) is not int or identity["pr_number"] <= 0
            or payload.get("pr_number") != str(identity["pr_number"])
            or payload.get("commit_sha") != identity["head_sha"]
            or any(not isinstance(identity.get(k), str) or not identity[k]
                   for k in ("repository", "repo_root", "head_branch", "base_branch", "url"))
            or type(request.get("databaseId")) is not int or request["databaseId"] <= 0
            or not isinstance(request.get("author"), dict) or request["author"].get("__typename") != "User"
            or reviewer.get("selected_agent") != "codex"
            or not all(isinstance(reviewer.get(k), str) and reviewer[k] and reviewer[k] == reviewer[k].strip()
                       for k in ("model", "effort"))
            or reviewer.get("sandbox") != "read-only"
            or any(not digest(reviewer.get(k)) for k in
                   ("command_sha256", "bridge_config_sha256", "executor_config_sha256"))):
        return None
    artifacts = receipt.get("artifacts")
    if (not isinstance(artifacts, dict) or not artifacts
            or any(not isinstance(p, str) or Path(p).parent != Path(path).parent or not digest(h)
                   for p, h in artifacts.items())
            or artifacts.get(str(Path(path).with_name("pr.diff"))) != identity["diff_sha256"]
            or not digest(artifacts.get(str(Path(path).with_name("prompt.md"))))):
        return None
    for key in ("output", "raw_stdout", "raw_stderr"):
        if key + "_sha256" in receipt and (
                not isinstance(receipt.get(key), str)
                or hashlib.sha256(receipt[key].encode()).hexdigest() != receipt[key + "_sha256"]):
            return None
    refusal = receipt.get("provider_refusal")
    if refusal is not None and (
            not isinstance(refusal, dict) or refusal.get("job_id") != job or refusal.get("turn_id") != turn
            or refusal.get("provider") != "codex" or refusal.get("agent_role") != "reviewer"
            or type(refusal.get("returncode")) is not int or refusal["returncode"] == 0
            or refusal["returncode"] != receipt.get("process_exit_code")
            or refusal.get("raw_stdout") != receipt.get("raw_stdout")
            or refusal.get("raw_stderr") != (receipt.get("raw_stderr") or "")
            or type(refusal.get("error_line")) is not int or refusal["error_line"] < 1
            or type(refusal.get("failed_line")) is not int or refusal["failed_line"] <= refusal["error_line"]):
        return None
    return payload


def classify_failure(result: dict[str, Any]) -> FailureClass:
    """Classify an executor failure result into a FailureClass."""
    if local_review_terminal_payload(result) is not None:
        return FailureClass.LOCAL_REVIEW_TERMINAL
    # Preserve the existing exact Phase A terminal fence before tracker repair.
    if _looks_like_structured_pre_commit_needs_phase_a(result):
        return FailureClass.NEEDS_PHASE_A
    supervisor, authority_error = _commit_supervisor_failure_context(result)
    if authority_error:
        return FailureClass.UNCLASSIFIED
    if supervisor is not None:
        # Classify the current failure, not source/docs printed by its reviewer.
        # Keep the caller's complete result intact for diagnostics and re-entry.
        result = supervisor
    status = result.get("status", "")
    stderr = result.get("stderr", "")
    exit_code = result.get("exit_code")
    step = result.get("step", "")
    stdout = result.get("stdout", "")
    embedded_stdout = _parse_json_object(stdout)
    embedded_stderr = _parse_json_object(stderr)
    embedded_status = (
        embedded_stdout.get("status")
        or embedded_stderr.get("status")
        or ""
    )
    embedded_step = (
        embedded_stdout.get("step")
        or embedded_stdout.get("executor")
        or embedded_stderr.get("step")
        or embedded_stderr.get("executor")
        or ""
    )
    embedded_reason = " ".join(
        part
        for part in (
            _summarize_json_value(embedded_stdout),
            _summarize_json_value(embedded_stderr),
        )
        if part
    )
    embedded_stream_text = "\n".join(
        _embedded_json_context_lines(stdout, line_limit=40)
        + _embedded_json_context_lines(stderr, line_limit=40)
    )
    combined_text = " ".join(
        part
        for part in (stderr, stdout, embedded_reason, embedded_stream_text)
        if isinstance(part, str) and part
    )
    combined_lower = combined_text.lower()
    reason_text = _summarize_result_reason(result)
    reason_lower = reason_text.lower()
    step_lower = " ".join(part for part in (step, embedded_step) if part).lower()
    status_failed = status in ("error", "failed") or embedded_status in ("error", "failed")
    if (result.get("validation_budget_hold") is True
            or embedded_stdout.get("validation_budget_hold") is True
            or embedded_stderr.get("validation_budget_hold") is True
            or any(payload.get("error_code") == "VALIDATION_BUDGET_HOLD"
                   for payload in (result, embedded_stdout, embedded_stderr))
            or status == "validation_budget_hold" or embedded_status == "validation_budget_hold"):
        return FailureClass.TERMINAL_POLICY

    # Narrow exception before terminal policy: a pre-commit supervisor rejection
    # caused by package-local wave identity or staged-scope loss is recoverable
    # once the package producer/consumer source supports that propagation.
    if _looks_like_phase_b_wave_class_package_gap(result):
        return FailureClass.PHASE_B_WAVE_CLASS_PACKAGE_GAP
    if _looks_like_commit_supervisor_structural_override_package_gap(result):
        return FailureClass.COMMIT_SUPERVISOR_STRUCTURAL_OVERRIDE_PACKAGE_GAP
    if _looks_like_phase_b_l4_structural_tracker_note_gap(result):
        return FailureClass.PHASE_B_L4_STRUCTURAL_TRACKER_NOTE_GAP

    # Tier 4: terminal policy outcomes (check first, never recover)
    if status in _TERMINAL_STATUSES:
        return FailureClass.TERMINAL_POLICY
    if embedded_status in _TERMINAL_STATUSES:
        return FailureClass.TERMINAL_POLICY

    if status_failed and _canonical_reviewer_refusal(result):
        # Preserve auth and accepted-GO precedence, but never let incidental
        # raw/error evidence route a canonical refusal into a mutating tier.
        if any(hint in combined_lower or hint in reason_lower for hint in _FATAL_CODEX_LAUNCH_HINTS):
            return FailureClass.UNCLASSIFIED
        go_decision, go_findings = _bridge_decision_and_findings(result)
        if _is_bridge_go_with_only_deferrable_findings(go_decision, go_findings):
            return FailureClass.BRIDGE_GO_DEFERRABLE_FINDINGS
        return FailureClass.CODEX_PROVIDER_SAFETY_REFUSAL

    if _looks_like_commit_supervisor_out_of_wave_tasks_tracker_note(result):
        return FailureClass.COMMIT_SUPERVISOR_OUT_OF_WAVE_TASKS_TRACKER_NOTE

    status_key = str(status or embedded_status or "").strip().lower()
    explicit_failure_class = str(
        result.get("failure_class")
        or embedded_stdout.get("failure_class")
        or embedded_stderr.get("failure_class")
        or ""
    ).strip().lower()
    if status_failed and explicit_failure_class == FailureClass.TEST_FAILURE.value:
        return FailureClass.TEST_FAILURE
    if status_failed and explicit_failure_class == FailureClass.DRAFT_PR_READY_FAILED.value:
        return FailureClass.DRAFT_PR_READY_FAILED
    early_local_gate_signal = f"{reason_lower} {combined_lower}"
    if status_failed and _looks_like_local_gate_pytest_failure(
        step_lower,
        early_local_gate_signal,
    ):
        return FailureClass.TEST_FAILURE
    if any(
        _json_field_equals(candidate, frozenset({"error_subtype", "subtype"}), "error_max_turns")
        for candidate in (result, embedded_stdout, embedded_stderr)
    ):
        return FailureClass.MAX_TURNS_REACHED
    private_attr_signal = " ".join(
        part
        for part in (reason_lower, combined_lower, step_lower)
        if part
    )
    if (
        status_failed
        and "private-attr checker" in private_attr_signal
        and "timed out after" in private_attr_signal
    ):
        return FailureClass.PROCESS_TIMEOUT
    if "found private attr access in tests/" in private_attr_signal:
        return FailureClass.PRIVATE_ATTR_TEST_INTEGRITY
    if status_key in _STANDALONE_STATUS_FAILURE_CLASSES:
        return _STANDALONE_STATUS_FAILURE_CLASSES[status_key]

    # Tier 1: a post-reentry supervisor NEEDS_PHASE_B veto can deterministically
    # seed the in-branch re-entry checkpoint and retry Phase B without Tier 3.
    if _looks_like_post_reentry_needs_phase_b(result):
        return FailureClass.POST_REENTRY_NEEDS_PHASE_B

    if (
        status_failed
        and ("use --plan" in reason_lower or "use --plan" in combined_lower)
        and ("tracked packet" in reason_lower or "tracked packet" in combined_lower)
        and (
            "derive_planless_context" in step_lower
            or "planless mode" in reason_lower
            or "planless mode" in combined_lower
        )
    ):
        return FailureClass.PHASE_B_PLAN_REQUIRED

    # Tier 3: needs_phase_b is recoverable (retry Phase B)
    # Commit executor currently wraps a supervisor NEEDS_PHASE_B return as a
    # generic error payload whose reason begins with "Supervisor returned
    # NEEDS_PHASE_B". Recognize that structured reason so commit-side re-entry
    # routes back through Phase B instead of falling into stale-state recovery.
    if (
        status == "needs_phase_b"
        or embedded_status == "needs_phase_b"
        or (status_failed and "supervisor returned needs_phase_b" in reason_lower)
        or (status_failed and "supervisor returned needs_phase_b" in combined_lower)
    ):
        return FailureClass.NEEDS_PHASE_B

    # Tier 3: bot_findings_pending with P1 unresolved → re-invoke implementer
    if status == "bot_findings_pending" or embedded_status == "bot_findings_pending":
        return FailureClass.BOT_FINDINGS_PENDING

    stdout_lower = stdout.lower() if isinstance(stdout, str) else ""
    if status_failed and _looks_like_upstream_connectivity_failure(f"{combined_text}\n{reason_text}"):
        return FailureClass.UPSTREAM_CONNECTIVITY
    # An executor that EXPLICITLY tags a result pr_conflicting -- a deliberate
    # PR-state signal, not a substring scraped from test output -- is honored
    # ahead of the pre-push pytest reorder below.
    if (
        result.get("failure_class") == "pr_conflicting"
        or embedded_stdout.get("failure_class") == "pr_conflicting"
        or embedded_stderr.get("failure_class") == "pr_conflicting"
    ):
        return FailureClass.PR_CONFLICTING

    l4_signal = f"{reason_lower} {combined_lower}"
    # A local-gate (pre-commit or pre-push) pytest/test failure is classified
    # TEST_FAILURE BEFORE the broad pr_conflicting SUBSTRING match: a failing test
    # whose CONTENT mentions merge-state strings (e.g. the
    # _resolve_post_merge_verify_root regression asserting on mergeStateStatus=DIRTY)
    # is a test to fix, not a PR conflict -- otherwise fix_pr_conflicting finds no
    # PR and the wave strands. The guard (_looks_like_local_gate_pytest_failure: a
    # run_pre_commit_script / run_pre_push_script step or "pre-push-fast failed"
    # signal PLUS a pytest indicator) keeps a genuine PR conflict on a non-local-gate
    # step falling through to PR_CONFLICTING below.
    if status_failed and _looks_like_local_gate_pytest_failure(step_lower, l4_signal):
        return FailureClass.TEST_FAILURE
    if (
        "mergeable=conflicting" in reason_lower
        or "mergeable=conflicting" in combined_lower
        or "mergeable=conflicting" in stdout_lower
        or "mergestatestatus=dirty" in reason_lower
        or "mergestatestatus=dirty" in combined_lower
        or "mergestatestatus=dirty" in stdout_lower
        or "mergestatestatus=behind" in reason_lower
        or "mergestatestatus=behind" in combined_lower
        or "mergestatestatus=behind" in stdout_lower
        or "mergeable_state=behind" in reason_lower
        or "mergeable_state=behind" in combined_lower
        or "mergeable_state=behind" in stdout_lower
    ):
        return FailureClass.PR_CONFLICTING

    if status_failed and "merge_pr.sh failed" in reason_lower and (
        "not mergeable" in reason_lower
        or "cannot be cleanly created" in reason_lower
        or "merge conflict" in reason_lower
    ):
        return FailureClass.PR_MERGE_CONFLICT

    if _looks_like_git_index_permission_failure(f"{combined_text}\n{reason_text}"):
        return FailureClass.UNCLASSIFIED
    if status_failed and _looks_like_direct_git_index_lock_failure(result):
        return FailureClass.STALE_GIT_INDEX_LOCK
    if status_failed and _looks_like_stale_active_items_failure(l4_signal):
        return FailureClass.STALE_ACTIVE_ITEMS
    if status_failed and (
        "l4 execution contract" in l4_signal
        or "non-structural adjacency cap" in l4_signal
        or "rolling structural quota" in l4_signal
        or "founder_override" in l4_signal
    ) and (
        "violation" in l4_signal
        or "use founder_override" in l4_signal
        or "pre-push-fast failed" in l4_signal
    ):
        return FailureClass.L4_CONTRACT_VIOLATION
    # Tier 1: deterministic lock/state issues
    if "bridge config not found" in reason_lower or "bridge config not found" in combined_lower:
        return FailureClass.MISSING_BRIDGE_CONFIG
    if "bridge.lock" in reason_lower or "bridge.lock" in combined_lower:
        return FailureClass.STALE_BRIDGE_LOCK
    if "index.lock" in reason_lower or "index.lock" in combined_lower:
        return FailureClass.STALE_GIT_INDEX_LOCK
    if "phase_b_state.json" in reason_lower or "phase_b_state.json" in combined_lower or "stale_state" in status:
        return FailureClass.STALE_EXECUTOR_STATE
    if (
        "stale continuation" in reason_lower
        or "continuation record is stale" in reason_lower
    ):
        return FailureClass.STALE_CONTINUATION
    if _looks_like_mixed_staging(result):
        return FailureClass.MIXED_STAGING
    if _looks_like_tracker_note_contract_mismatch(result):
        return FailureClass.TRACKER_NOTE_CONTRACT
    if _extract_stage_path_symlink_aliases(result):
        return FailureClass.STAGE_PATH_SYMLINK_ALIAS
    if _looks_like_feature_branch_mismatch(result):
        return FailureClass.FEATURE_BRANCH_MISMATCH
    if _looks_like_phase_a_plan_name_normalization(result):
        return FailureClass.PHASE_A_PLAN_NAME_NORMALIZATION
    if _looks_like_phase_a_strict_l4_scope_authority(result):
        return FailureClass.PHASE_A_STRICT_L4_SCOPE_AUTHORITY
    if _looks_like_phase_a_packet_line_ref_cleanup(result):
        return FailureClass.PHASE_A_PACKET_LINE_REF_CLEANUP
    if _looks_like_missing_phase_a_lock(result):
        return FailureClass.MISSING_PHASE_A_LOCK
    if _looks_like_missing_plan_task_header(result):
        return FailureClass.MISSING_PLAN_TASK_HEADER
    if _looks_like_mismatched_plan_task_header(result):
        return FailureClass.MISMATCHED_PLAN_TASK_HEADER

    if status_failed and _looks_like_handoff_receipt_builder_refresh_failure(l4_signal):
        return FailureClass.HANDOFF_RECEIPT_BUILDER_REFRESH

    # Tier 2: transient / timeout issues
    if (
        status_failed
        and step_lower in ("bridge_subprocess", "reentry_bridge_subprocess")
        and ("timed out after" in reason_lower or "timed out after" in combined_lower)
    ):
        return FailureClass.PROCESS_TIMEOUT
    if status == "timeout":
        return FailureClass.PROCESS_TIMEOUT
    if exit_code is not None and exit_code in _TRANSIENT_KILL_CODES:
        return FailureClass.TRANSIENT_KILL
    # A transient adapter rate/session/spend/usage limit (e.g. "You've hit your
    # session limit - resets 3:50am") exits NON-ZERO without a kill code, so it
    # is detected from the envelope TEXT — not just the exit code — and routed to
    # a DEDICATED bounded reset-aware back-off WAIT (fix_transient_rate_limit),
    # NOT TRANSIENT_KILL (whose handler is a no-op that would retry immediately
    # and burn the attempt budget against an un-reset limit). Checked AFTER the
    # kill-code guard so kill-code behavior is unchanged, and before the broad
    # TEST_FAILURE/AGENT_REVIEW_CRASH/UNKNOWN_ERROR fall-throughs below.
    if status_failed and _looks_like_transient_rate_limit(
        _rate_limit_envelope_text(result)
    ):
        return FailureClass.TRANSIENT_RATE_LIMIT
    if "aggregation" in combined_lower:
        return FailureClass.AGGREGATION_HANG
    if result.get("implementer_status") == "stale":
        return FailureClass.IMPLEMENTER_STALE

    # Tier 3: needs diagnosis
    staging_steps = {
        "stage_files",
        "git_commit",
        "staging",
        "bridge_staging",
        "reentry_bridge_staging",
        "reentry_staging",
    }
    structured_step_names = {
        str(candidate).strip().lower()
        for candidate in (step, embedded_step)
        if str(candidate or "").strip()
    }
    if structured_step_names.intersection(staging_steps) and (
        "git add" in combined_lower
        or "git add" in reason_lower
        or "failed to stage files" in combined_lower
        or "failed to stage files" in reason_lower
    ):
        return FailureClass.GIT_STAGING_CONFLICT
    if status_failed and any(
        hint in combined_lower or hint in reason_lower
        for hint in _FATAL_CODEX_LAUNCH_HINTS
    ):
        return FailureClass.UNCLASSIFIED
    # Deferrable bridge GO guard -- placed AHEAD of the broad review-crash
    # branches below. A bridge round the supervisor decided GO, carrying ONLY
    # findings accepted by the shared disposition contract, is a
    # defer-and-proceed-to-commit case, NOT a reviewer/agent/bridge crash.
    # Without this guard such a round matches the
    # broad "reviewer" text hint (or an "agent"/"bridge" step) and misclassifies
    # as AGENT_REVIEW_CRASH -> tier 3 -> tier3_exhausted strand (the recurring
    # GO-with-deferrable-findings strand). A genuine NO_GO or any GO carrying a
    # structured, promoted, invalid, or absent-disposition severity-floor
    # blocker still falls through to AGENT_REVIEW_CRASH. The real
    # codex-auth-crash terminal above wins
    # (a crashed reviewer cannot have produced a genuine GO verdict).
    if status_failed:
        _go_decision, _go_findings = _bridge_decision_and_findings(result)
        if _is_bridge_go_with_only_deferrable_findings(_go_decision, _go_findings):
            return FailureClass.BRIDGE_GO_DEFERRABLE_FINDINGS
    review_crash_hints = (
        "bridge subprocess failed",
        "produced no stdout",
        "adapter 'codex'",
        'adapter "codex"',
        "--packet-review",
        "reviewer",
    )
    if status_failed and any(hint in combined_lower for hint in review_crash_hints):
        return FailureClass.AGENT_REVIEW_CRASH
    if status_failed and ("agent" in step_lower or "bridge" in step_lower):
        return FailureClass.AGENT_REVIEW_CRASH
    if status_failed and _looks_like_engine_discipline_assert_set_failure(l4_signal):
        return FailureClass.TEST_FAILURE
    if "test" in combined_lower and ("fail" in combined_lower or "error" in combined_lower):
        return FailureClass.TEST_FAILURE
    if status_failed:
        return FailureClass.UNKNOWN_ERROR

    return FailureClass.UNCLASSIFIED


def _looks_like_handoff_receipt_builder_refresh_failure(signal: str) -> bool:
    """Return true for handoff/receipt failures that can be rebuilt from live staged truth."""
    lowered = signal.lower()
    if "path traversal" in lowered or "escapes repo root" in lowered:
        return False
    direct_hints = (
        "no phase b handoff file",
        "cannot retry commit: handoff file missing",
        "phase b converged but no handoff file found",
        "produced no handoff",
        "phase b handoff missing at",
        "phase b handoff validation failed",
        "phase b handoff does not match stale routing record",
        "phase b handoff is not valid json",
        "phase b handoff must decode to a json object",
        "phase b handoff wave_id mismatch",
        "phase b handoff task_id mismatch",
        "phase b handoff tracked_packet mismatch",
        "requires a pre-prepared phase b handoff",
        "receipt chain would be broken",
        "phase b handoff receipt not found at",
        "phase b handoff receipt decision",
        "phase b handoff receipt unreadable",
        "commit continuation has no commit-capable receipt decision",
        "commit continuation receipt_decision is",
        "commit continuation missing handoff_sha",
    )
    return any(hint in lowered for hint in direct_hints)


def _looks_like_engine_discipline_assert_set_failure(signal: str) -> bool:
    """Return true for the engine-discipline pytest assertion family.

    This is deliberately narrower than "any AssertionError": it requires the
    structural engine discipline context and the source-line shape
    ``assert set(...)`` that pytest includes for these shape checks.
    """
    lowered = signal.lower()
    if "assertionerror" not in lowered:
        return False
    if not re.search(r"\bassert\s+set\s*\(", signal):
        return False
    return any(
        hint in lowered
        for hint in (
            "test_engine_pipeline_discipline.py",
            "engine pipeline discipline",
            "engine-discipline",
            "engine discipline",
        )
    )


def _looks_like_local_gate_pytest_failure(step_lower: str, signal: str) -> bool:
    # Local pytest-bearing gates: commit_executor Step 8 (run_pre_commit_script,
    # a pre-commit-doc-check + targeted pytest gate) and the pre-push-fast gate
    # (run_pre_push_script, or its "pre-push-fast failed" signal). A failing test
    # at EITHER local gate -- even one whose content mentions a merge-state string
    # -- is a test to fix, not a PR conflict. The pytest-indicator requirement
    # below keeps a genuine non-pytest failure falling through to PR_CONFLICTING.
    if (
        "run_pre_commit_script" not in step_lower
        and "run_pre_push_script" not in step_lower
        and "pre-push-fast failed" not in signal
    ):
        return False
    test_path = re.search(r"(?:^|[^A-Za-z0-9_]|\\n)(?:tests|mu/tests)/", signal)
    return bool(
        re.search(r"\bfailed\s+(?:tests|mu/tests)/", signal)
        or re.search(r"\b[1-9]\d*\s+failed,\s+\d+\s+passed\b", signal)
        or ("timeoutexpired" in signal and test_path)
        or ("timed out after" in signal and test_path)
        or "=================================== failures ===================================" in signal
    )


def _looks_like_stale_active_items_failure(signal: str) -> bool:
    text = signal.lower()
    return (
        "check_stale_next_items.sh" in text
        and (
            "stale active item" in text
            or "merged prs/branches not marked landed" in text
            or "not marked landed" in text
        )
    )


_DIRECT_GIT_INDEX_LOCK_STEPS = frozenset({
    "stage_files",
    "git_commit",
    "ensure_feature_branch",
    "bridge_staging",
    "reentry_bridge_staging",
    "staging",
    "reentry_staging",
})


def _iter_text_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            parts.extend(_iter_text_values(item))
        return parts
    if isinstance(value, dict):
        parts = []
        for item in value.values():
            parts.extend(_iter_text_values(item))
        return parts
    return []


def _looks_like_direct_git_index_lock_failure(result: dict[str, Any]) -> bool:
    for candidate in _extract_result_candidates(result):
        step = str(candidate.get("step", "") or "").strip().lower()
        if step not in _DIRECT_GIT_INDEX_LOCK_STEPS:
            continue
        text = "\n".join(_iter_text_values(candidate)).lower()
        if "index.lock" not in text:
            continue
        if (
            "unable to create" in text
            or "could not create" in text
            or "file exists" in text
            or "another git process" in text
            or "remove the file manually" in text
            or "git add failed" in text
            or "git commit failed" in text
            or "git checkout" in text
            or "git restore" in text
        ):
            return True
    return False


def _looks_like_mixed_staging(result: dict[str, Any]) -> bool:
    """Detect mixed staged/unstaged state from error signals.

    Structured non-staging commit failures must win over incidental raw stdout
    chatter. This keeps agent-stream text like "mixed staging state" from
    reclassifying a later `run_pre_push_script` failure as a staging defect.
    """
    stderr = str(result.get("stderr", "") or "")
    stdout = str(result.get("stdout", "") or "")
    step = str(result.get("step", "") or "")
    combined_lower = f"{stderr} {stdout}".lower()
    staging_steps = {
        "ensure_tracker_note",
        "stage_files",
        "collect_and_stage_indicator",
        "git_commit",
    }
    non_staging_commit_steps = {
        "validate_inputs",
        "ensure_feature_branch",
        "build_and_run_supervisor",
        "validate_receipt",
        "run_pre_commit_script",
        "hold_check",
        "run_pre_push_script",
        "git_push",
        "ensure_pr",
        "wait_ci",
        "ensure_review_clear_and_merge",
    }
    structured_steps = {
        str(candidate.get("step", "")).strip()
        for candidate in _extract_result_candidates(result)
        if candidate.get("step")
    }
    if step:
        structured_steps.add(step)
    if (
        structured_steps
        and structured_steps.isdisjoint(staging_steps)
        and not structured_steps.isdisjoint(non_staging_commit_steps)
    ):
        return False
    if "mixed" in combined_lower and "staging" in combined_lower:
        return True
    if step in ("stage_files", "git_commit"):
        for line in f"{stderr}\n{stdout}".splitlines():
            if len(line) >= 3 and line[2] == " ":
                if line[0] in "MADRCU" and line[1] in "MADRCU":
                    return True
    return False


def _extract_validation_errors(result: dict[str, Any]) -> list[str]:
    """Collect structured validation errors from the result and embedded JSON."""
    errors: list[str] = []
    for candidate in (
        result,
        _parse_json_object(result.get("stdout", "")),
        _parse_json_object(result.get("stderr", "")),
    ):
        if not isinstance(candidate, dict):
            continue
        raw_errors = candidate.get("errors")
        if not isinstance(raw_errors, list):
            continue
        for item in raw_errors:
            text = str(item).strip()
            if text:
                errors.append(text)
    return errors


def _decode_plan_name_repr(raw_value: str) -> str | None:
    try:
        parsed = ast.literal_eval(raw_value)
    except (SyntaxError, ValueError):
        parsed = raw_value.strip("'\"")
    return parsed if isinstance(parsed, str) else None


def _extract_phase_a_plan_name_error_value(result: dict[str, Any]) -> str | None:
    for candidate in _extract_result_candidates(result):
        for text in _iter_text_values(candidate):
            for line in text.splitlines():
                match = _PHASE_A_PLAN_NAME_ERROR_RE.search(line)
                if not match:
                    continue
                decoded = _decode_plan_name_repr(match.group("value"))
                if decoded:
                    return decoded
    return None


def _result_mentions_phase_a_executor(result: dict[str, Any]) -> bool:
    for candidate in _extract_result_candidates(result):
        executor = str(candidate.get("executor") or "").strip()
        step = str(candidate.get("step") or "").strip()
        if executor == "phase_a_executor" or step == "phase_a_executor":
            return True
    return "phase_a_executor" in "\n".join(_iter_text_values(result)).lower()


def _has_plan_name_control_char(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _phase_a_retry_plan_packet_path(plan_name: str) -> str | None:
    """Return the safe control-plane packet path for a Phase A retry name."""
    if not _PHASE_A_PLAN_NAME_RE.fullmatch(plan_name):
        return None
    packet_path = PurePosixPath(CONTROL_PLANE_PACKET_PREFIX) / f"{plan_name}.md"
    control_prefix = PurePosixPath(CONTROL_PLANE_PACKET_PREFIX)
    if packet_path.is_absolute() or ".." in packet_path.parts:
        return None
    try:
        packet_path.relative_to(control_prefix)
    except ValueError:
        return None
    if packet_path.name != f"{plan_name}.md":
        return None
    return packet_path.as_posix()


def _normalize_phase_a_retry_plan_name(raw_plan_name: Any) -> str | None:
    """Return a Phase A-safe plan_name, preserving a trailing date suffix.

    This is deliberately narrower than a general slugifier. It only normalizes
    internally generated ASCII plan slugs that are otherwise Phase A-compatible
    but exceed the 80-character guard; path separators, dots, and control
    characters remain invalid instead of being repaired.
    """
    if not isinstance(raw_plan_name, str):
        return None
    candidate = raw_plan_name.strip().lower()
    if not candidate:
        return None
    if "/" in candidate or "\\" in candidate or _has_plan_name_control_char(candidate):
        return None
    if not _PHASE_A_PLAN_NAME_CHARS_RE.fullmatch(candidate):
        return None
    if len(candidate) <= _PHASE_A_PLAN_NAME_MAX_LEN:
        return candidate if _phase_a_retry_plan_packet_path(candidate) else None

    match = _PHASE_A_PLAN_DATE_SUFFIX_RE.fullmatch(candidate)
    if not match:
        return None
    suffix = match.group("suffix")
    base_budget = _PHASE_A_PLAN_NAME_MAX_LEN - len(suffix)
    if base_budget < 1:
        return None
    base = match.group("base")[:base_budget].rstrip("-_")
    if not base:
        return None
    normalized = f"{base}{suffix}"
    return normalized if _phase_a_retry_plan_packet_path(normalized) else None


def _looks_like_phase_a_plan_name_normalization(result: dict[str, Any]) -> bool:
    if not _result_mentions_phase_a_executor(result):
        return False
    raw_plan_name = _extract_phase_a_plan_name_error_value(result)
    if raw_plan_name is None:
        return False
    normalized = _normalize_phase_a_retry_plan_name(raw_plan_name)
    return normalized is not None and normalized != raw_plan_name.strip().lower()


def _extract_phase_a_strict_l4_scope_guard_message(result: dict[str, Any]) -> str:
    for candidate in _extract_result_candidates(result):
        for text in _iter_text_values(candidate):
            if _PHASE_A_STRICT_L4_SCOPE_GUARD_PREFIX not in text:
                continue
            if _PHASE_A_STRICT_L4_SCOPE_GUARD_FRAGMENT not in text:
                continue
            for line in text.splitlines():
                if (
                    _PHASE_A_STRICT_L4_SCOPE_GUARD_PREFIX in line
                    and _PHASE_A_STRICT_L4_SCOPE_GUARD_FRAGMENT in line
                ):
                    return line.strip()
            return text.strip()
    return ""


def _looks_like_phase_a_strict_l4_scope_authority(result: dict[str, Any]) -> bool:
    if not _result_mentions_phase_a_executor(result):
        return False
    return bool(_extract_phase_a_strict_l4_scope_guard_message(result))


def _extract_phase_a_packet_line_ref_guard_message(result: dict[str, Any]) -> str:
    for candidate in _extract_result_candidates(result):
        for text in _iter_text_values(candidate):
            lowered = text.lower()
            if "cites code by line number" not in lowered:
                continue
            if "code line-number reference" not in lowered:
                continue
            if "plan-load pre-flight" not in lowered and "pre-flight rejected" not in lowered:
                continue
            for line in text.splitlines():
                line_lower = line.lower()
                if (
                    "code line-number reference" in line_lower
                    or "cites code by line number" in line_lower
                ):
                    return line.strip()
            return text.strip()
    return ""


def _looks_like_phase_a_packet_line_ref_cleanup(result: dict[str, Any]) -> bool:
    if not _result_mentions_phase_a_executor(result):
        return False
    return bool(_extract_phase_a_packet_line_ref_guard_message(result))


def _phase_a_scope_mentions_tasks_content(content: str) -> bool:
    """Return true only for explicit TASKS.md tracker-sync Scope authority."""
    in_scope = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("## ") and not stripped.startswith("### "):
            in_scope = stripped.lstrip("#").strip().lower().rstrip(":") == "scope"
            continue
        lower = line.lower()
        has_tracker_sync = "tracker-sync" in lower or "tracker sync" in lower
        has_strict_l4 = "--wave-id" in line or "strict staged l4" in lower
        if (
            in_scope
            and "TASKS.md" in line
            and has_tracker_sync
            and "authority" in lower
            and has_strict_l4
        ):
            return True
    return False


def _phase_a_packet_is_unlocked(content: str) -> bool:
    header = content.split("\n## ", 1)[0]
    return bool(re.search(r"(?m)^Phase-A-Lock:\s*UNLOCKED[ \t]*$", header))


def _extract_phase_a_packet_wave_id(content: str) -> str:
    header = content.split("\n## ", 1)[0]
    matches: list[str] = []
    for line in header.splitlines():
        stripped = line.strip()
        for prefix in ("Wave ID:", "wave_id:"):
            if stripped.startswith(prefix):
                value = stripped[len(prefix):].strip()
                if value:
                    matches.append(value)
                break
    return matches[0] if len(matches) == 1 else ""


def _phase_a_packet_wave_binding_error(
    content: str,
    *,
    active_wave_id: str,
    repair_name: str,
) -> dict[str, Any] | None:
    active_raw = str(active_wave_id or "").strip()
    active = normalize_wave_id(active_raw) if active_raw else ""
    if not active or active == "wave-unknown":
        return _fix_result(
            False,
            "active_wave_missing",
            f"{repair_name} requires active wave_id before mutating an unlocked packet",
        )

    packet_wave = _extract_phase_a_packet_wave_id(content)
    if not packet_wave:
        return _fix_result(
            False,
            "packet_wave_missing",
            f"{repair_name} requires exactly one packet Wave ID before mutating an unlocked packet",
        )

    if normalize_wave_id(packet_wave) != active:
        return _fix_result(
            False,
            "out_of_wave_packet",
            f"{repair_name} refuses out-of-wave packet: active wave_id {active_raw} "
            f"!= packet Wave ID {packet_wave}",
        )
    return None


def _plain_phase_a_tasks_scope_line(line: str) -> bool:
    stripped = line.strip()
    stripped = re.sub(r"^(?:[-*]|\d+\.)\s*", "", stripped).strip()
    stripped = stripped.rstrip(".,;").strip()
    return stripped in {"TASKS.md", "`TASKS.md`"}


def _insert_phase_a_tasks_scope_authority(content: str) -> tuple[str, bool, str]:
    if _phase_a_scope_mentions_tasks_content(content):
        return content, False, "scope_authority_already_present"
    lines = content.splitlines(keepends=True)
    scope_index: int | None = None
    next_section_index = len(lines)
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("## ") and not stripped.startswith("### "):
            title = stripped.lstrip("#").strip().lower().rstrip(":")
            if scope_index is None:
                if title == "scope":
                    scope_index = index
                continue
            next_section_index = index
            break
    if scope_index is None:
        return content, False, "scope_section_missing"

    for line_index in range(scope_index + 1, next_section_index):
        if "TASKS.md" not in lines[line_index]:
            continue
        if not _plain_phase_a_tasks_scope_line(lines[line_index]):
            continue
        line_ending = "\n" if lines[line_index].endswith("\n") else ""
        lines[line_index] = _PHASE_A_TASKS_SCOPE_AUTHORITY_LINE + line_ending
        return "".join(lines), True, "upgrade_tasks_scope_authority"

    insert_at = scope_index + 1
    while insert_at < next_section_index and not lines[insert_at].strip():
        insert_at += 1
    insertion = _PHASE_A_TASKS_SCOPE_AUTHORITY_LINE + "\n"
    if insert_at == scope_index + 1:
        insertion = "\n" + insertion
    lines.insert(insert_at, insertion)
    return "".join(lines), True, "insert_tasks_scope_authority"


_STAGE_PATH_SYMLINK_ALIAS_RE = re.compile(
    r"fatal:\s+pathspec\s+['\"](?P<path>[^'\"]+)['\"]\s+is\s+beyond\s+a\s+symbolic\s+link",
    re.IGNORECASE,
)


def _extract_stage_path_symlink_aliases(result: dict[str, Any]) -> list[str]:
    aliases: list[str] = []
    seen: set[str] = set()
    haystacks = list(_extract_validation_errors(result))
    for candidate in _extract_result_candidates(result):
        for key in ("stderr", "stdout", "reason", "detail"):
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                haystacks.append(value)
    for text in haystacks:
        for match in _STAGE_PATH_SYMLINK_ALIAS_RE.finditer(text):
            alias = match.group("path").strip()
            if alias and alias not in seen:
                seen.add(alias)
                aliases.append(alias)
    return aliases


def _looks_like_tracker_note_contract_mismatch(result: dict[str, Any]) -> bool:
    """Detect the commit validate_inputs tracker-note marker mismatch."""
    errors = _extract_validation_errors(result)
    if not errors:
        return False
    missing_markers = [
        text for text in errors
        if text.startswith("tracker_note_text missing required field marker:")
    ]
    if not missing_markers:
        return False
    missing_no_op = any("no_op_proof:" in text for text in missing_markers)
    missing_defer_reason = any("defer_reason_code:" in text for text in missing_markers)
    if not (missing_no_op and missing_defer_reason):
        return False
    steps = {
        str(candidate.get("step", "")).strip()
        for candidate in (
            result,
            _parse_json_object(result.get("stdout", "")),
            _parse_json_object(result.get("stderr", "")),
        )
        if isinstance(candidate, dict) and candidate.get("step")
    }
    return "validate_inputs" in steps or not steps


def _extract_result_candidates(result: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for candidate in (
        result,
        _parse_json_object(result.get("stdout", "")),
        _parse_json_object(result.get("stderr", "")),
    ):
        if isinstance(candidate, dict):
            candidates.append(candidate)
    return candidates


def _looks_like_structured_pre_commit_needs_phase_a(
    result: dict[str, Any],
) -> bool:
    """Return true only for one failed, commit-owned, non-prompt mapping."""
    return any(
        candidate.get("type") != "prompt"
        and candidate.get("status") in ("error", "failed")
        and candidate.get("pre_commit_decision") == "NEEDS_PHASE_A"
        and (
            candidate.get("step") == "build_and_run_supervisor"
            or candidate.get("executor") == "commit_executor"
        )
        for candidate in _extract_result_candidates(result)
    )


def _merge_result_candidates(result: dict[str, Any]) -> dict[str, Any]:
    """Merge outer executor wrapper state with embedded structured payloads."""
    merged: dict[str, Any] = {}
    for candidate in _extract_result_candidates(result):
        for key, value in candidate.items():
            if value in (None, ""):
                continue
            merged[key] = value
    return merged


def _effective_result_step(result: dict[str, Any]) -> str:
    for candidate in _extract_result_candidates(result):
        step = str(candidate.get("step", "")).strip()
        if step:
            return step
    for candidate in _extract_result_candidates(result):
        executor = str(candidate.get("executor", "")).strip()
        if executor:
            return executor
    return "unknown"


def _extract_feature_branch_expectation(result: dict[str, Any]) -> dict[str, str] | None:
    combined_parts: list[str] = []
    reason_text = _summarize_result_reason(result)
    if reason_text:
        combined_parts.append(reason_text)
    for candidate in _extract_result_candidates(result):
        for key in ("error", "detail", "message", "stderr", "stdout"):
            value = candidate.get(key)
            excerpt = _summarize_json_value(value)
            if excerpt:
                combined_parts.append(excerpt)
        errors = candidate.get("errors")
        if isinstance(errors, list):
            combined_parts.extend(str(item) for item in errors if isinstance(item, str))
    combined_text = "\n".join(combined_parts)
    match = _FEATURE_BRANCH_RE.search(combined_text)
    if not match:
        return None
    return {key: match.group(key).strip() for key in ("current", "base", "target")}


def _looks_like_feature_branch_mismatch(result: dict[str, Any]) -> bool:
    expectation = _extract_feature_branch_expectation(result)
    if expectation is None:
        return False
    steps = {
        str(candidate.get("step", "")).strip()
        for candidate in _extract_result_candidates(result)
        if candidate.get("step")
    }
    return "ensure_feature_branch" in steps or not steps

def _looks_like_post_reentry_needs_phase_b(result: dict[str, Any]) -> bool:
    candidates = _extract_result_candidates(result)
    reason_lower = " ".join(
        part
        for part in (
            _summarize_result_reason(result),
            *(_summarize_json_value(candidate) for candidate in candidates),
        )
        if part
    ).lower()
    candidate_steps = {
        str(candidate.get("step", "") or "").strip().lower()
        for candidate in candidates
        if str(candidate.get("step", "") or "").strip()
    }
    candidate_statuses = {
        str(candidate.get("status", "") or "").strip().lower()
        for candidate in candidates
        if str(candidate.get("status", "") or "").strip()
    }
    if "supervisor returned needs_phase_b" not in reason_lower:
        return (
            "needs_phase_b" in candidate_statuses
            and "post_reentry_supervisor" in candidate_steps
        )
    if "after reentry convergence" in reason_lower:
        return True
    return "post_reentry_supervisor" in candidate_steps


def _looks_like_phase_b_wave_class_package_gap(result: dict[str, Any]) -> bool:
    candidates = _extract_result_candidates(result)
    statuses = {
        str(candidate.get("status", "") or "").strip().lower()
        for candidate in candidates
        if str(candidate.get("status", "") or "").strip()
    }
    steps = {
        str(candidate.get("step", "") or "").strip().lower()
        for candidate in candidates
        if str(candidate.get("step", "") or "").strip()
    }
    if "supervisor_rejected" not in statuses and "pre_commit_supervisor" not in steps:
        return False
    text_parts = [
        _summarize_result_reason(result),
        *(_summarize_json_value(candidate) for candidate in candidates),
    ]
    signal = " ".join(part for part in text_parts if part).lower()
    if "founder_override_token requires wave_class" in signal:
        return True
    if (
        "package-scope contradiction" in signal
        or "staged files are not fully represented by changed_files" in signal
        or "staged files absent from changed_files" in signal
        or "wave class is inconsistent with repo truth" in signal
        or "package declares wave_class" in signal
    ):
        return True
    if "l4 execution contract" not in signal:
        return False
    return (
        "no-class" in signal
        or "wave class: (none)" in signal
        or "wave class reported as (none)" in signal
    )


def _looks_like_commit_supervisor_structural_override_package_gap(result: dict[str, Any]) -> bool:
    candidates = _extract_result_candidates(result)
    steps = {
        str(candidate.get("step", "") or "").strip().lower()
        for candidate in candidates
        if str(candidate.get("step", "") or "").strip()
    }
    if "build_and_run_supervisor" not in steps:
        return False
    text_parts = [
        _summarize_result_reason(result),
        *(_summarize_json_value(candidate) for candidate in candidates),
    ]
    signal = " ".join(part for part in text_parts if part).lower()
    if "founder_override_token requires wave_class" in signal:
        return True
    return (
        "error_package_invalid" in signal
        and "package failed schema validation" in signal
        and "founder_override_token" in signal
        and "wave_class" in signal
        and (
            "l4_structural" in signal
            or "not authorized" in signal
            or "requires wave_class" in signal
        )
    )


def _looks_like_phase_b_l4_structural_tracker_note_gap(result: dict[str, Any]) -> bool:
    candidates = _extract_result_candidates(result)
    steps = {
        str(candidate.get("step", "") or "").strip().lower()
        for candidate in candidates
        if str(candidate.get("step", "") or "").strip()
    }
    if "build_and_run_supervisor" not in steps and "pre_commit_supervisor" not in steps:
        return False
    text_parts = [
        _summarize_result_reason(result),
        *(_summarize_json_value(candidate) for candidate in candidates),
    ]
    signal = " ".join(part for part in text_parts if part).lower()
    if "l4_structural" not in signal or "l4 execution contract" not in signal:
        return False
    structural_note_markers = (
        "missing host_semantics_delta_before",
        "missing host_semantics_delta_after",
        "missing structural_artifact_ref",
        "missing workload_target",
        "post_gate_contract_sweep must reference",
    )
    return any(marker in signal for marker in structural_note_markers)


_OUT_OF_SCOPE_NEGATION_CUE_RE = re.compile(
    r"\b(?:no proven|contains no|free of|without|not|zero|no)\b"
)
_OUT_OF_SCOPE_NEGATION_WINDOW = 32


def _has_unnegated_out_of_scope_marker(
    text_parts: list[str], markers: tuple[str, ...]
) -> bool:
    """True when at least one out-of-scope marker occurrence is NOT governed by a
    negation cue within a bounded preceding window.

    Anchored, not blanket: each occurrence is judged only against the text
    immediately preceding it (within ``_OUT_OF_SCOPE_NEGATION_WINDOW`` chars) and
    per text-part, so a negation cue in one clause or part cannot veto a genuine
    un-negated marker carried by another. Returns False only when every
    occurrence is negated (or none is present) -- this is what removes the
    favorable-NEEDS_PHASE_B "no proven out-of-wave tracker-note additions" false
    positive without dropping genuine mixed-signal positives.
    """
    for part in text_parts:
        if not part:
            continue
        lowered = part.lower()
        for marker in markers:
            start = 0
            while True:
                idx = lowered.find(marker, start)
                if idx == -1:
                    break
                window = lowered[max(0, idx - _OUT_OF_SCOPE_NEGATION_WINDOW):idx]
                if not _OUT_OF_SCOPE_NEGATION_CUE_RE.search(window):
                    return True
                start = idx + len(marker)
    return False


_COMMIT_SUPERVISOR_STEPS = frozenset({
    "build_and_run_supervisor", "commit_ready_status_supervisor",
})
_SUPERVISOR_FAILURE_TEXT_FIELDS = (
    "error", "detail", "reason", "message", "pre_commit_summary",
)


def _commit_supervisor_failure_context(
    result: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    """Select one bounded supervisor failure without borrowing transcript fields.

    The native standalone parser consumes provider/tool events as whole values
    and rejects duplicate keys, multiple results and trailing/malformed output.
    Its refusal is never repaired by the permissive diagnostic JSON parser.
    The bool flags conflicting or malformed supervisor authority (a safe hold).
    Other executor failures retain their existing classification policy.
    """
    direct = isinstance(result.get("step"), str) and result["step"] in _COMMIT_SUPERVISOR_STEPS
    if result.get("type") is not None or (
        isinstance(result.get("status"), str) and result["status"] in _TERMINAL_STATUSES
    ):
        return None, False
    if not direct and result.get("executor") != "commit_executor":
        return None, False
    from executor_dispatch import _extract_structured_stdout_payload

    stdout = result.get("stdout", "")
    child = _extract_structured_stdout_payload(stdout)
    # A supervisor claim in a rejected transport only causes a hold. It cannot
    # provide any authority, including when it is inside a tool/source example.
    rejected_claim = child is None and isinstance(stdout, str) and "needs_phase_b" in stdout.lower() and re.search(
        r'"step"\s*:\s*"(?:build_and_run_supervisor|commit_ready_status_supervisor)"',
        stdout,
    ) is not None
    child_claim = child is not None and (
        "pre_commit_decision" in child
        or (isinstance(child.get("step"), str) and child["step"] in _COMMIT_SUPERVISOR_STEPS)
    )
    if not direct and not rejected_claim and not child_claim:
        return None, False
    if rejected_claim:
        return None, True
    candidate = child if child is not None else result
    # This boundary owns Phase B supervisor/tracker recovery only. In
    # particular, the existing exact/nonexact Phase A policy stays unchanged.
    finding_texts = [candidate.get(key, "") for key in _SUPERVISOR_FAILURE_TEXT_FIELDS]
    if isinstance(candidate.get("errors"), list):
        finding_texts.extend(candidate["errors"])
    if (candidate.get("status") != "needs_phase_b"
            and candidate.get("pre_commit_decision") != "NEEDS_PHASE_B"
            and candidate.get("failure_class") != "needs_phase_b"
            and not any(isinstance(part, str) and part.startswith("Supervisor returned NEEDS_PHASE_B:")
                        for part in finding_texts)):
        return None, False
    if (candidate.get("type") is not None
            or not isinstance(candidate.get("step"), str)
            or candidate.get("step") not in _COMMIT_SUPERVISOR_STEPS
            or candidate.get("status") not in ("error", "failed", "needs_phase_b")
            or candidate.get("executor", "commit_executor") != "commit_executor"):
        return None, True
    # stderr is diagnostic-only; a second result there is conflicting authority.
    if _extract_structured_stdout_payload(result.get("stderr", "")) is not None:
        return None, True
    if child is not None:
        if (result.get("status") not in ("error", "failed", "needs_phase_b")
                or result.get("executor", "commit_executor") != "commit_executor"
                or result.get("step") not in (None, "", "commit", "commit_executor", candidate["step"])):
            return None, True
        for key in ("pre_commit_decision", "failure_class", "wave_id", "plan_path", "tracked_packet"):
            if key in result and result[key] != candidate.get(key):
                return None, True

    fields = ("status", "step", "executor", "pre_commit_decision", "failure_class",
              "wave_id", "plan_path", "tracked_packet", "resume_after",
              *_SUPERVISOR_FAILURE_TEXT_FIELDS)
    context = {key: candidate[key] for key in fields if key in candidate}
    if any(not isinstance(value, str) for value in context.values()):
        return None, True
    errors = candidate.get("errors", [])
    if not isinstance(errors, list) or len(errors) > 64 or any(not isinstance(e, str) for e in errors):
        return None, True
    if sum(len(value) for value in [*context.values(), *errors]) > 65536:
        return None, True
    context["errors"] = list(errors)
    decision = context.get("pre_commit_decision")
    if decision is not None and decision not in ("NEEDS_PHASE_A", "NEEDS_PHASE_B"):
        return None, True
    if context.get("status") == "needs_phase_b" and decision not in (None, "NEEDS_PHASE_B"):
        return None, True
    if decision is not None and context.get("failure_class", decision.lower()) != decision.lower():
        return None, True
    return context, False


def _looks_like_commit_supervisor_out_of_wave_tasks_tracker_note(result: dict[str, Any]) -> bool:
    candidate, authority_error = _commit_supervisor_failure_context(result)
    if authority_error or candidate is None:
        return False
    text_parts = [candidate.get(key, "") for key in _SUPERVISOR_FAILURE_TEXT_FIELDS]
    text_parts.extend(candidate["errors"])
    if candidate.get("pre_commit_decision") not in (None, "NEEDS_PHASE_B"):
        return False
    if candidate.get("failure_class") not in (None, "needs_phase_b"):
        return False
    if (candidate["status"] != "needs_phase_b"
            and candidate.get("pre_commit_decision") != "NEEDS_PHASE_B"
            and not any(part.startswith("Supervisor returned NEEDS_PHASE_B:") for part in text_parts)):
        return False
    out_of_scope_markers = (
        "out-of-wave",
        "out of wave",
        "out-of-scope",
        "out of scope",
        "outside the package scope",
        "outside package scope",
        "scope drift",
        "unrelated structural tracker note",
    )
    # Anchored negation (not a blanket aggregate veto): an out-of-scope marker
    # counts as genuine evidence only when it is NOT governed by a negation cue
    # in a bounded preceding window, judged per text-part. A favorable
    # NEEDS_PHASE_B whose detail says it found "no proven out-of-wave
    # tracker-note additions" must NOT be misclassified; but a genuine
    # un-negated out-of-wave addition still classifies positive even if a negated
    # absence phrase co-occurs elsewhere in the aggregate. Return False only when
    # every out-of-scope occurrence is negated.
    tracker_markers = (
        "tracker note",
        "tracker-note",
        "tracker sync note",
        "tracker follow-up",
        "tracker sync follow-up",
    )
    staged_markers = ("staged", "git diff --cached", "added")
    # Require one explicit finding, not markers assembled from unrelated fields.
    return any(
        "tasks.md" in part.lower()
        and _has_unnegated_out_of_scope_marker([part], out_of_scope_markers)
        and any(marker in part.lower() for marker in tracker_markers)
        and any(marker in part.lower() for marker in staged_markers)
        for part in text_parts
    )


def _looks_like_upstream_connectivity_failure(detail: str) -> bool:
    """Detect transient Codex/OpenAI transport failures, excluding auth/session defects."""
    lowered = str(detail or "").lower()
    if not lowered:
        return False
    terminal_hints = (
        "401 unauthorized",
        "missing bearer or basic authentication",
        "codex cannot access session files",
        "failed to initialize rollout recorder",
    )
    if any(hint in lowered for hint in terminal_hints):
        return False
    upstream_hints = (
        "failed to lookup address information",
        "nodename nor servname provided",
        "temporary failure in name resolution",
    )
    if any(hint in lowered for hint in upstream_hints):
        return True
    if "responses_websocket" in lowered and "failed to connect to websocket" in lowered:
        return True
    if (
        "stream disconnected before completion" in lowered
        and "error sending request for url" in lowered
        and ("backend-api/codex" in lowered or "/v1/responses" in lowered)
    ):
        return True
    return False


def _rate_limit_envelope_text(result: dict[str, Any]) -> str:
    """Return all textual values in the adapter result envelope (untruncated).

    Used both to DETECT the limit signature and to PARSE a reset time that may
    sit at the tail of a long adapter "Output tail". _iter_text_values walks
    str/list/dict, so an ``errors`` list or an embedded-JSON string is fully
    included — without the 160-char excerpt truncation that
    classify_failure's reason summary applies (which could drop a trailing
    "resets 3:50am").
    """
    try:
        return " ".join(_iter_text_values(result))
    except Exception:
        return str(result.get("stderr", "") or "")


def _looks_like_transient_rate_limit(text: str) -> bool:
    """Detect a transient adapter rate/session/spend/usage-limit signature.

    Precise on purpose: matches known provider quota/limit phrasing only (never
    a bare "limit"), so a genuine test_failure/unknown_error whose output merely
    mentions limits is not misclassified as transient (which would mask a real
    bug). Distinct from TRANSIENT_KILL (kill codes) and its no-op handler.
    """
    lowered = str(text or "").lower()
    if not lowered:
        return False
    return any(signature in lowered for signature in _RATE_LIMIT_SIGNATURES)


def _parse_rate_limit_reset(text: str, now: datetime) -> Optional[datetime]:
    """Parse a "resets 3:50am"-style reset clock time into the next future dt.

    Pure and deterministic: ``now`` drives the today/tomorrow rollover (a parsed
    clock time already past today rolls to tomorrow). Returns None when the
    envelope carries no parseable reset time, so the caller applies the fixed
    bounded back-off instead. ``now`` is naive local time, matching the
    adapter's local-clock reset wording.
    """
    if not text:
        return None
    match = _RATE_LIMIT_RESET_RE.search(text)
    if not match:
        return None
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    meridiem = (match.group("meridiem") or "").lower()
    if meridiem == "pm" and hour != 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate = candidate + timedelta(days=1)
    return candidate


def _compute_rate_limit_backoff_seconds(
    reset_dt: Optional[datetime], now: datetime
) -> float:
    """Return a BOUNDED, reset-aware back-off delay in seconds (never unbounded).

    With a reset time: wait until reset, clamped to
    [RATE_LIMIT_BACKOFF_MIN_S, RATE_LIMIT_BACKOFF_MAX_S] (a reset already in the
    past collapses to the minimum positive back-off). Without one: a fixed
    bounded back-off (RATE_LIMIT_BACKOFF_DEFAULT_S). The hard
    RATE_LIMIT_BACKOFF_MAX_S cap guarantees a single wait can never block
    unbounded; the per-tuple attempt budget lets several capped waits span a
    longer reset.
    """
    if reset_dt is None:
        return RATE_LIMIT_BACKOFF_DEFAULT_S
    delta = (reset_dt - now).total_seconds()
    if delta <= RATE_LIMIT_BACKOFF_MIN_S:
        return RATE_LIMIT_BACKOFF_MIN_S
    return min(delta, RATE_LIMIT_BACKOFF_MAX_S)


def _looks_like_git_index_permission_failure(detail: str) -> bool:
    lowered = str(detail or "").lower()
    if "index.lock" not in lowered:
        return False
    if "operation not permitted" not in lowered and "permission denied" not in lowered:
        return False
    return "unable to create" in lowered or "could not create" in lowered


def _looks_like_missing_phase_a_lock(result: dict[str, Any]) -> bool:
    errors = _extract_validation_errors(result)
    if not errors:
        return False
    missing_lock = any(
        re.fullmatch(
            r"validate_inputs fatal: Plan Phase-A-Lock must be LOCKED "
            r"\(or ROUTING_RECORD_AUTHORITY for planless\), got",
            text,
        )
        for text in errors
    )
    if not missing_lock:
        return False
    steps = {
        str(candidate.get("step", "")).strip()
        for candidate in _extract_result_candidates(result)
        if candidate.get("step")
    }
    return "validate_inputs" in steps or not steps


def _looks_like_missing_plan_task_header(result: dict[str, Any]) -> bool:
    errors = _extract_validation_errors(result)
    if not errors:
        return False
    missing_task = any(
        re.search(
            r"validate_inputs fatal: Plan is missing authoritative Task "
            r"header required to match routing task_id\s+\S+",
            text,
        )
        for text in errors
    )
    if not missing_task:
        return False
    steps = {
        str(candidate.get("step", "")).strip()
        for candidate in _extract_result_candidates(result)
        if candidate.get("step")
    }
    return "validate_inputs" in steps or not steps


def _extract_mismatched_plan_task_id_from_errors(result: dict[str, Any]) -> str:
    for text in _extract_validation_errors(result):
        match = re.search(
            r"Plan task_id\s+.+?\s+does not match routing task_id\s+(?P<task_id>[^\s;]+)",
            str(text or ""),
        )
        if match:
            return match.group("task_id").strip().rstrip(".,;")
    return ""


def _looks_like_mismatched_plan_task_header(result: dict[str, Any]) -> bool:
    if not _extract_mismatched_plan_task_id_from_errors(result):
        return False
    steps = {
        str(candidate.get("step", "")).strip()
        for candidate in _extract_result_candidates(result)
        if candidate.get("step")
    }
    return "validate_inputs" in steps or not steps


def _extract_plan_path(result: dict[str, Any]) -> str:
    for candidate in _extract_result_candidates(result):
        plan_path = str(candidate.get("plan_path", "") or "").strip()
        if plan_path:
            return plan_path
    return ""


def _normalize_phase_a_lock_repair_packet_path(plan_path: str) -> str | None:
    candidate = str(plan_path or "").strip().replace("\\", "/")
    if not candidate:
        return None
    while candidate.startswith("./"):
        candidate = candidate[2:]
    if candidate.startswith("/"):
        return None

    parts: list[str] = []
    for part in PurePosixPath(candidate).parts:
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None

    normalized = PurePosixPath(*parts).as_posix()
    path = PurePosixPath(normalized)
    if path.parent.as_posix() != CONTROL_PLANE_PACKET_PREFIX.rstrip("/"):
        return None
    if path.suffix != ".md":
        return None
    return normalized


# ---------------------------------------------------------------------------
# Tier 1 auto-fix functions
# ---------------------------------------------------------------------------

def _fix_result(fixed: bool, action: str, detail: str) -> dict[str, Any]:
    return {"fixed": fixed, "action": action, "detail": detail}


def _phase_a_retry_record_with_plan_name(
    routing_record: dict[str, Any],
    *,
    plan_name: str,
) -> dict[str, Any]:
    retry_record = dict(routing_record)
    retry_record["decision"] = "ROUTE_PHASE_A"
    safe_packet = _phase_a_retry_plan_packet_path(plan_name)
    if safe_packet is None:
        raise ValueError(f"unsafe Phase A retry plan_name: {plan_name!r}")

    raw_candidates = routing_record.get("next_candidates")
    candidates = [
        dict(candidate)
        for candidate in raw_candidates
        if isinstance(candidate, dict)
    ] if isinstance(raw_candidates, list) else []
    selected_indexes = [
        idx for idx, candidate in enumerate(candidates)
        if candidate.get("bounded") is True
    ] or (list(range(len(candidates))) if candidates else [])
    if not selected_indexes:
        candidates = [{"bounded": True}]
        selected_indexes = [0]

    first = selected_indexes[0]
    source_wave = str(
        retry_record.get("wave_name")
        or retry_record.get("wave_id")
        or candidates[first].get("wave_name")
        or candidates[first].get("wave_id")
        or ""
    ).strip()
    original_tracked_packet = str(
        candidates[first].get("tracked_packet")
        or retry_record.get("tracked_packet")
        or ""
    ).strip()
    candidates[first]["bounded"] = True
    if source_wave:
        candidates[first]["wave_name"] = source_wave
    candidates[first]["candidate"] = plan_name
    candidates[first]["tracked_packet"] = safe_packet
    if original_tracked_packet and original_tracked_packet != safe_packet:
        candidates[first]["recovery_authority"] = FailureClass.PHASE_A_PLAN_NAME_NORMALIZATION.value
        candidates[first]["authority_tracked_packet"] = original_tracked_packet
    retry_record["next_candidates"] = candidates
    retry_record["tracked_packet"] = safe_packet
    if original_tracked_packet and original_tracked_packet != safe_packet:
        retry_record["recovery_authority"] = FailureClass.PHASE_A_PLAN_NAME_NORMALIZATION.value
        retry_record["authority_tracked_packet"] = original_tracked_packet
    return retry_record


def fix_phase_a_plan_name_normalization(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Normalize an overlong generated Phase A plan_name and request retry."""
    result = kw.get("result") if isinstance(kw.get("result"), dict) else {}
    raw_plan_name = _extract_phase_a_plan_name_error_value(result)
    normalized = _normalize_phase_a_retry_plan_name(raw_plan_name)
    if not raw_plan_name or not normalized:
        return _fix_result(
            False,
            "unsafe_phase_a_plan_name_rejected",
            f"Phase A plan_name is not safe to normalize: {raw_plan_name!r}",
        )

    try:
        routing_record = _resolve_routing_record(repo_root, _active_bus_dir())
    except Exception as exc:
        return _fix_result(
            False,
            "routing_record_missing",
            f"could not load routing record for Phase A plan_name retry: {exc}",
        )
    if not isinstance(routing_record, dict):
        return _fix_result(False, "routing_record_invalid", "routing record was not a JSON object")

    result["retry_record"] = _phase_a_retry_record_with_plan_name(
        routing_record,
        plan_name=normalized,
    )
    result["decision"] = "ROUTE_PHASE_A"
    result["executor"] = "phase_a_executor"
    return _fix_result(
        True,
        "normalize_phase_a_plan_name",
        f"normalized Phase A plan_name {raw_plan_name!r} to {normalized!r} for retry",
    )


def _phase_a_retry_record_for_existing_packet(
    repo_root: Path,
    *,
    plan_path: str,
    wave_id: str,
) -> dict[str, Any]:
    try:
        routing_record = _resolve_routing_record(repo_root, _active_bus_dir())
    except Exception:
        routing_record = {}
    if not isinstance(routing_record, dict):
        routing_record = {}

    retry_record = dict(routing_record)
    retry_record["decision"] = "ROUTE_PHASE_A"
    normalized_wave = normalize_wave_id(
        str(
            wave_id
            or retry_record.get("wave_name")
            or retry_record.get("wave_id")
            or Path(plan_path).stem
        )
    )
    if normalized_wave and normalized_wave != "wave-unknown":
        retry_record["wave_name"] = normalized_wave
    retry_record["tracked_packet"] = plan_path

    raw_candidates = retry_record.get("next_candidates")
    candidates = [
        dict(candidate)
        for candidate in raw_candidates
        if isinstance(candidate, dict)
    ] if isinstance(raw_candidates, list) else []
    if not candidates:
        candidates = [{"bounded": True}]
    selected_index = 0
    for index, candidate in enumerate(candidates):
        if str(candidate.get("tracked_packet") or "").strip() == plan_path:
            selected_index = index
            break
        if candidate.get("bounded") is True:
            selected_index = index
    selected = candidates[selected_index]
    selected["bounded"] = True
    selected["tracked_packet"] = plan_path
    selected["candidate"] = Path(plan_path).stem
    if normalized_wave and normalized_wave != "wave-unknown":
        selected["wave_name"] = normalized_wave
    retry_record["next_candidates"] = candidates
    return retry_record


def fix_phase_a_strict_l4_scope_authority(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Add explicit TASKS.md Scope authority after a strict staged L4 pre-lock stop."""
    result = kw.get("result") if isinstance(kw.get("result"), dict) else {}
    guard_message = _extract_phase_a_strict_l4_scope_guard_message(result)
    if not guard_message:
        return _fix_result(
            False,
            "strict_l4_scope_guard_missing",
            "Phase A strict staged L4 Scope-authority repair requires the pre-lock guard error",
        )

    plan_path = _extract_plan_path(result)
    if not plan_path:
        return _fix_result(
            False,
            "plan_path_missing",
            "strict staged L4 Scope-authority repair needs plan_path from the Phase A result",
        )
    normalized_plan_path = _normalize_phase_a_lock_repair_packet_path(plan_path)
    if normalized_plan_path is None:
        return _fix_result(
            False,
            "non_packet_plan_path",
            "strict staged L4 Scope-authority repair only applies to "
            f"{CONTROL_PLANE_PACKET_PREFIX}*.md packets: {plan_path}",
        )
    plan_path = normalized_plan_path

    repo_root_resolved = repo_root.resolve()
    try:
        plan_file = (repo_root / plan_path).resolve()
        plan_file.relative_to(repo_root_resolved)
        plan_file.relative_to((repo_root / CONTROL_PLANE_PACKET_PREFIX).resolve())
    except ValueError:
        return _fix_result(False, "unsafe_plan_path", f"unsafe plan_path outside repo: {plan_path}")
    if not plan_file.is_file():
        return _fix_result(False, "plan_missing", f"plan packet not found: {plan_path}")

    try:
        content = plan_file.read_text(encoding="utf-8")
    except OSError as exc:
        return _fix_result(False, "plan_read_failed", f"could not read {plan_path}: {exc}")
    if not _phase_a_packet_is_unlocked(content):
        return _fix_result(
            False,
            "phase_a_lock_not_unlocked",
            "strict staged L4 Scope-authority repair only applies before Phase-A-Lock is set",
        )
    wave_error = _phase_a_packet_wave_binding_error(
        content,
        active_wave_id=str(kw.get("wave_id") or ""),
        repair_name="strict staged L4 Scope-authority repair",
    )
    if wave_error is not None:
        return wave_error

    repaired_content, changed, action = _insert_phase_a_tasks_scope_authority(content)
    if not changed:
        if action == "scope_authority_already_present":
            result["retry_record"] = _phase_a_retry_record_for_existing_packet(
                repo_root,
                plan_path=plan_path,
                wave_id=str(kw.get("wave_id") or ""),
            )
            return _fix_result(
                True,
                "strict_l4_scope_authority_already_present",
                f"{plan_path} already includes TASKS.md Scope authority; retry Phase A",
            )
        return _fix_result(
            False,
            action,
            f"could not insert TASKS.md Scope authority into {plan_path}: {action}",
        )

    try:
        plan_file.write_text(repaired_content, encoding="utf-8")
    except OSError as exc:
        return _fix_result(False, "plan_write_failed", f"could not write {plan_path}: {exc}")

    result["retry_record"] = _phase_a_retry_record_for_existing_packet(
        repo_root,
        plan_path=plan_path,
        wave_id=str(kw.get("wave_id") or ""),
    )
    result["decision"] = "ROUTE_PHASE_A"
    result["executor"] = "phase_a_executor"
    return _fix_result(
        True,
        "insert_phase_a_strict_l4_tasks_scope_authority",
        f"inserted TASKS.md tracker-sync Scope authority in {plan_path}",
    )


def _control_packet_line_ref_checker_path(repo_root: Path) -> Path | None:
    candidates = [
        repo_root / "tools" / "checks" / "check_control_packet_line_refs.py",
        repo_root / "mu" / "tools" / "checks" / "check_control_packet_line_refs.py",
        SCRIPT_DIR.parent / "checks" / "check_control_packet_line_refs.py",
        SCRIPT_DIR.parents[2] / "tools" / "checks" / "check_control_packet_line_refs.py",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _load_control_packet_line_ref_checker(repo_root: Path) -> Any | None:
    checker_path = _control_packet_line_ref_checker_path(repo_root)
    if checker_path is None:
        return None
    spec = importlib.util.spec_from_file_location(
        "recovery_gate_control_packet_line_ref_checker",
        str(checker_path),
    )
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:
        return None
    return module


def _phase_a_code_line_ref_extensions(repo_root: Path) -> tuple[str, ...]:
    checker = _load_control_packet_line_ref_checker(repo_root)
    raw_extensions = getattr(checker, "CODE_EXTENSIONS", None) if checker is not None else None
    if isinstance(raw_extensions, (list, tuple)):
        extensions = tuple(
            str(extension).strip().lstrip(".")
            for extension in raw_extensions
            if str(extension).strip().lstrip(".")
        )
        if extensions:
            return extensions
    return _PHASE_A_CODE_LINE_REF_EXTENSIONS_FALLBACK


def _phase_a_code_line_ref_tail_re(repo_root: Path) -> re.Pattern[str]:
    extensions = _phase_a_code_line_ref_extensions(repo_root)
    ext_alternation = "|".join(sorted(map(re.escape, extensions), key=len, reverse=True))
    return re.compile(r"(\.(?:" + ext_alternation + r")):\d+(?:[:,-]\d+)*")


def _phase_a_packet_line_ref_offenses(
    repo_root: Path,
    content: str,
) -> list[tuple[int, str]]:
    checker = _load_control_packet_line_ref_checker(repo_root)
    finder = getattr(checker, "find_offending_lines", None) if checker is not None else None
    if callable(finder):
        offenses = finder(content)
        if isinstance(offenses, list):
            return offenses

    line_ref_re = _phase_a_code_line_ref_tail_re(repo_root)
    return [
        (lineno, line.strip())
        for lineno, line in enumerate(content.splitlines(), start=1)
        if line_ref_re.search(line)
    ]


def _replace_phase_a_packet_line_refs(
    repo_root: Path,
    content: str,
) -> tuple[str, bool, list[tuple[int, str]]]:
    def replace(match: re.Match[str]) -> str:
        if match.group(0).startswith("`"):
            return "`TASKS.md` tracker entry"
        return "TASKS.md tracker entry"

    repaired = _PHASE_A_TASKS_LINE_REF_RE.sub(replace, content)
    repaired = _phase_a_code_line_ref_tail_re(repo_root).sub(r"\1", repaired)
    return repaired, repaired != content, _phase_a_packet_line_ref_offenses(repo_root, repaired)


def fix_phase_a_packet_line_ref_cleanup(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Remove stale TASKS.md:<line> references from an unlocked Phase A packet."""
    result = kw.get("result") if isinstance(kw.get("result"), dict) else {}
    guard_message = _extract_phase_a_packet_line_ref_guard_message(result)
    if not guard_message:
        return _fix_result(
            False,
            "phase_a_packet_line_ref_guard_missing",
            "Phase A packet line-reference cleanup requires the plan-load pre-flight guard error",
        )

    plan_path = _extract_plan_path(result)
    if not plan_path:
        return _fix_result(
            False,
            "plan_path_missing",
            "Phase A packet line-reference cleanup needs plan_path from the Phase A result",
        )
    normalized_plan_path = _normalize_phase_a_lock_repair_packet_path(plan_path)
    if normalized_plan_path is None:
        return _fix_result(
            False,
            "non_packet_plan_path",
            "Phase A packet line-reference cleanup only applies to "
            f"{CONTROL_PLANE_PACKET_PREFIX}*.md packets: {plan_path}",
        )
    plan_path = normalized_plan_path

    repo_root_resolved = repo_root.resolve()
    try:
        plan_file = (repo_root / plan_path).resolve()
        plan_file.relative_to(repo_root_resolved)
        plan_file.relative_to((repo_root / CONTROL_PLANE_PACKET_PREFIX).resolve())
    except ValueError:
        return _fix_result(False, "unsafe_plan_path", f"unsafe plan_path outside repo: {plan_path}")
    if not plan_file.is_file():
        return _fix_result(False, "plan_missing", f"plan packet not found: {plan_path}")

    try:
        content = plan_file.read_text(encoding="utf-8")
    except OSError as exc:
        return _fix_result(False, "plan_read_failed", f"could not read {plan_path}: {exc}")
    if not _phase_a_packet_is_unlocked(content):
        return _fix_result(
            False,
            "phase_a_lock_not_unlocked",
            "Phase A packet line-reference cleanup only applies before Phase-A-Lock is set",
        )
    wave_error = _phase_a_packet_wave_binding_error(
        content,
        active_wave_id=str(kw.get("wave_id") or ""),
        repair_name="Phase A packet line-reference cleanup",
    )
    if wave_error is not None:
        return wave_error

    repaired_content, changed, remaining_offenses = _replace_phase_a_packet_line_refs(
        repo_root,
        content,
    )
    if remaining_offenses:
        rendered = "; ".join(
            f"line {lineno}: {line}" for lineno, line in remaining_offenses[:3]
        )
        return _fix_result(
            False,
            "phase_a_packet_line_refs_still_present",
            f"{plan_path} still has code line-number citations after cleanup: {rendered}",
        )
    if not changed:
        result["retry_record"] = _phase_a_retry_record_for_existing_packet(
            repo_root,
            plan_path=plan_path,
            wave_id=str(kw.get("wave_id") or ""),
        )
        result["decision"] = "ROUTE_PHASE_A"
        result["executor"] = "phase_a_executor"
        return _fix_result(
            True,
            "phase_a_packet_line_refs_already_clean",
            f"{plan_path} has no code line-number citations; retry Phase A",
        )

    try:
        plan_file.write_text(repaired_content, encoding="utf-8")
    except OSError as exc:
        return _fix_result(False, "plan_write_failed", f"could not write {plan_path}: {exc}")
    result["retry_record"] = _phase_a_retry_record_for_existing_packet(
        repo_root,
        plan_path=plan_path,
        wave_id=str(kw.get("wave_id") or ""),
    )
    result["decision"] = "ROUTE_PHASE_A"
    result["executor"] = "phase_a_executor"
    return _fix_result(
        True,
        "remove_phase_a_packet_line_refs",
        f"removed stale code line-number citations from {plan_path}",
    )


def fix_stale_bridge_lock(repo_root: Path) -> dict[str, Any]:
    """Remove .agent_bus/bridge.lock if no live process holds the flock.

    Uses _claim_and_remove_bridge_lock for atomic probe+remove: acquires
    LOCK_EX|LOCK_NB (proving no live holder), verifies inode identity, and
    unlinks — all while holding the exclusive lock.  This replaces the legacy
    PID-only check which false-positived recovery when the PID was dead but
    the flock was still held by a live fd (Bridge R4 Finding).
    """
    lock_path = _bus_path(repo_root, "bridge.lock")
    if not lock_path.exists():
        return _fix_result(False, "noop", "bridge.lock not found")
    if _claim_and_remove_bridge_lock(lock_path):
        return _fix_result(True, "claim_and_remove_stale_lock",
                           "bridge.lock atomically claimed and removed (flock unheld)")
    deadline = time.monotonic() + STALE_BRIDGE_LOCK_WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        time.sleep(STALE_BRIDGE_LOCK_WAIT_POLL_S)
        if _claim_and_remove_bridge_lock(lock_path):
            return _fix_result(
                True,
                "wait_and_remove_stale_lock",
                "bridge.lock released during bounded wait and was atomically removed",
            )
    return _fix_result(False, "noop",
                       "bridge.lock held by a live flock after bounded wait — cannot remove")


def fix_missing_phase_a_lock(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Repair a missing Phase-A-Lock header on a Phase B control-plane packet.

    This is intentionally narrow: it only repairs packets where the parsed
    Phase-A-Lock is absent. If the packet already declares UNLOCKED or any
    other non-empty value, recovery must not auto-upgrade it.
    """
    result = kw.get("result", {}) or {}
    plan_path = _extract_plan_path(result)
    if not plan_path:
        return _fix_result(
            False,
            "plan_path_missing",
            "missing Phase-A-Lock repair needs plan_path from the executor result",
        )

    repo_root_resolved = repo_root.resolve()
    normalized_plan_path = _normalize_phase_a_lock_repair_packet_path(plan_path)
    if normalized_plan_path is None:
        return _fix_result(
            False,
            "non_packet_plan_path",
            "missing Phase-A-Lock repair only applies to "
            f"{CONTROL_PLANE_PACKET_PREFIX}*.md packets: {plan_path}",
        )
    plan_path = normalized_plan_path

    try:
        plan_file = (repo_root / plan_path).resolve()
        plan_file.relative_to(repo_root_resolved)
        plan_file.relative_to((repo_root / CONTROL_PLANE_PACKET_PREFIX).resolve())
    except ValueError:
        return _fix_result(False, "unsafe_plan_path", f"unsafe plan_path outside repo: {plan_path}")
    if not plan_file.is_file():
        return _fix_result(False, "plan_missing", f"plan packet not found: {plan_path}")

    try:
        phase_a_mod = _load_executor_module_from_repo(repo_root, "phase_a_executor")
        phase_b_mod = _load_executor_module_from_repo(repo_root, "phase_b_executor")
    except Exception as exc:
        return _fix_result(False, "module_load_failed", f"could not load plan helpers: {exc}")

    try:
        plan = phase_b_mod.load_plan_packet(repo_root, plan_path)
    except Exception as exc:
        return _fix_result(False, "plan_parse_failed", f"could not parse plan packet: {exc}")

    phase_a_lock = str(plan.get("phase_a_lock", "") or "").strip()
    if phase_a_lock:
        return _fix_result(
            False,
            "phase_a_lock_present",
            f"{plan_path} already declares Phase-A-Lock: {phase_a_lock}; requires explicit Phase A or packet repair",
        )

    lock_path = _bus_path(repo_root, "bridge.lock")
    lock_detail = ""
    if lock_path.exists():
        if not _claim_and_remove_bridge_lock(lock_path):
            return _fix_result(
                False,
                "bridge_lock_live",
                "bridge.lock is still held by a live flock — cannot safely retry after repairing Phase-A-Lock",
            )
        lock_detail = " + cleared stale bridge.lock"

    try:
        phase_a_mod.lock_plan(repo_root, plan_path)
        repaired = phase_b_mod.load_plan_packet(repo_root, plan_path)
    except Exception as exc:
        return _fix_result(False, "lock_repair_failed", f"could not repair Phase-A-Lock: {exc}")

    if str(repaired.get("phase_a_lock", "") or "").strip() != "LOCKED":
        return _fix_result(
            False,
            "lock_repair_failed",
            f"{plan_path} did not converge to Phase-A-Lock: LOCKED after repair",
        )

    return _fix_result(
        True,
        "repair_missing_phase_a_lock",
        f"inserted and locked missing Phase-A-Lock in {plan_path}{lock_detail}",
    )


def _extract_missing_plan_task_id_from_errors(result: dict[str, Any]) -> str:
    for text in _extract_validation_errors(result):
        match = re.search(
            r"routing task_id\s+(?P<task_id>[^\s;]+)",
            str(text or ""),
        )
        if match:
            return match.group("task_id").strip().rstrip(".,;")
    return ""


def fix_missing_plan_task_header(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Repair a locked Phase A packet missing its authoritative Task header."""
    result = kw.get("result", {}) or {}
    plan_path = _extract_plan_path(result)
    if not plan_path:
        return _fix_result(
            False,
            "plan_path_missing",
            "missing Task header repair needs plan_path from the executor result",
        )

    repo_root_resolved = repo_root.resolve()
    normalized_plan_path = _normalize_phase_a_lock_repair_packet_path(plan_path)
    if normalized_plan_path is None:
        return _fix_result(
            False,
            "non_packet_plan_path",
            "missing Task header repair only applies to "
            f"{CONTROL_PLANE_PACKET_PREFIX}*.md packets: {plan_path}",
        )
    plan_path = normalized_plan_path

    try:
        plan_file = (repo_root / plan_path).resolve()
        plan_file.relative_to(repo_root_resolved)
        plan_file.relative_to((repo_root / CONTROL_PLANE_PACKET_PREFIX).resolve())
    except ValueError:
        return _fix_result(False, "unsafe_plan_path", f"unsafe plan_path outside repo: {plan_path}")
    if not plan_file.is_file():
        return _fix_result(False, "plan_missing", f"plan packet not found: {plan_path}")

    try:
        phase_a_mod = _load_executor_module_from_repo(repo_root, "phase_a_executor")
        phase_b_mod = _load_executor_module_from_repo(repo_root, "phase_b_executor")
    except Exception as exc:
        return _fix_result(False, "module_load_failed", f"could not load plan helpers: {exc}")

    try:
        routing_record = _resolve_routing_record(repo_root, _active_bus_dir())
    except Exception:
        routing_record = {}
    routing_task_id = (
        str(routing_record.get("task_id", "") or "").strip()
        or _extract_missing_plan_task_id_from_errors(result)
    )
    if not routing_task_id:
        return _fix_result(
            False,
            "routing_task_missing",
            "missing Task header repair requires routing task_id from routing record or validation error",
        )
    routing_record["task_id"] = routing_task_id

    lock_path = _bus_path(repo_root, "bridge.lock")
    lock_detail = ""
    if lock_path.exists():
        if not _claim_and_remove_bridge_lock(lock_path):
            return _fix_result(
                False,
                "bridge_lock_live",
                "bridge.lock is still held by a live flock — cannot safely retry after repairing Task header",
            )
        lock_detail = " + cleared stale bridge.lock"

    try:
        phase_a_mod.lock_plan(repo_root, plan_path, routing_record=routing_record)
        repaired = phase_b_mod.load_plan_packet(repo_root, plan_path)
    except Exception as exc:
        return _fix_result(False, "task_header_repair_failed", f"could not repair Task header: {exc}")

    repaired_task_id = str(repaired.get("task_id", "") or "").strip()
    if repaired_task_id != routing_task_id:
        return _fix_result(
            False,
            "task_header_repair_failed",
            f"{plan_path} has Task: {repaired_task_id or '(missing)'} after repair, expected {routing_task_id}",
        )

    return _fix_result(
        True,
        "repair_missing_plan_task_header",
        f"inserted authoritative Task header in {plan_path}{lock_detail}",
    )


def _replace_authoritative_task_header(content: str, routing_task_id: str) -> tuple[str, str]:
    lines = content.splitlines(keepends=True)
    body_start = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("## "):
            body_start = i
            break

    task_indexes = [
        i for i, line in enumerate(lines[:body_start])
        if line.lstrip().startswith("Task:")
    ]
    if len(task_indexes) != 1:
        return content, "expected exactly one authoritative Task header before the first section"

    index = task_indexes[0]
    original = lines[index]
    if original != original.lstrip():
        return content, "authoritative Task header must not be indented"
    if original.endswith("\r\n"):
        newline = "\r\n"
    elif original.endswith("\n"):
        newline = "\n"
    else:
        newline = ""

    lines[index] = f"Task: {routing_task_id}{newline}"
    return "".join(lines), ""


def fix_mismatched_plan_task_header(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Normalize a locked Phase A packet Task header to the routing task_id."""
    result = kw.get("result", {}) or {}
    plan_path = _extract_plan_path(result)
    if not plan_path:
        return _fix_result(
            False,
            "plan_path_missing",
            "mismatched Task header repair needs plan_path from the executor result",
        )

    repo_root_resolved = repo_root.resolve()
    normalized_plan_path = _normalize_phase_a_lock_repair_packet_path(plan_path)
    if normalized_plan_path is None:
        return _fix_result(
            False,
            "non_packet_plan_path",
            "mismatched Task header repair only applies to "
            f"{CONTROL_PLANE_PACKET_PREFIX}*.md packets: {plan_path}",
        )
    plan_path = normalized_plan_path

    try:
        plan_file = (repo_root / plan_path).resolve()
        plan_file.relative_to(repo_root_resolved)
        plan_file.relative_to((repo_root / CONTROL_PLANE_PACKET_PREFIX).resolve())
    except ValueError:
        return _fix_result(False, "unsafe_plan_path", f"unsafe plan_path outside repo: {plan_path}")
    if not plan_file.is_file():
        return _fix_result(False, "plan_missing", f"plan packet not found: {plan_path}")

    try:
        phase_b_mod = _load_executor_module_from_repo(repo_root, "phase_b_executor")
    except Exception as exc:
        return _fix_result(False, "module_load_failed", f"could not load plan helpers: {exc}")

    try:
        parsed = phase_b_mod.load_plan_packet(repo_root, plan_path)
    except Exception as exc:
        return _fix_result(False, "plan_parse_failed", f"could not parse plan packet: {exc}")
    current_task_id = str(parsed.get("task_id", "") or "").strip()
    packet_wave_id = str(parsed.get("wave_id", "") or "").strip()

    try:
        routing_record = _resolve_routing_record(repo_root, _active_bus_dir())
    except Exception:
        routing_record = {}
    live_routing_task_id = str(routing_record.get("task_id", "") or "").strip()
    live_routing_wave_id = str(
        routing_record.get("wave_name") or routing_record.get("wave_id") or ""
    ).strip()
    error_routing_task_id = _extract_mismatched_plan_task_id_from_errors(result)
    if live_routing_task_id and error_routing_task_id and live_routing_task_id != error_routing_task_id:
        return _fix_result(
            False,
            "routing_task_conflict",
            "mismatched Task header repair refuses conflicting routing identities: "
            f"live routing task_id {live_routing_task_id} != validation error task_id {error_routing_task_id}",
        )
    if (
        live_routing_wave_id
        and packet_wave_id
        and normalize_wave_id(live_routing_wave_id) != normalize_wave_id(packet_wave_id)
    ):
        return _fix_result(
            False,
            "routing_wave_conflict",
            "mismatched Task header repair refuses conflicting wave identities: "
            f"live routing wave {live_routing_wave_id} != packet Wave ID {packet_wave_id}",
        )

    routing_task_id = error_routing_task_id or live_routing_task_id
    if not routing_task_id:
        return _fix_result(
            False,
            "routing_task_missing",
            "mismatched Task header repair requires routing task_id from routing record or validation error",
        )

    if current_task_id == routing_task_id:
        return _fix_result(
            True,
            "task_header_already_normalized",
            f"{plan_path} already has authoritative Task: {routing_task_id}",
        )
    if not current_task_id:
        return _fix_result(
            False,
            "task_header_missing",
            "mismatched Task header repair found no authoritative Task header; use missing-header repair",
        )
    phase_a_lock = str(parsed.get("phase_a_lock", "") or "").strip()
    if phase_a_lock != "LOCKED":
        return _fix_result(
            False,
            "phase_a_lock_not_locked",
            f"mismatched Task header repair requires Phase-A-Lock: LOCKED, got {phase_a_lock or '(missing)'}",
        )

    lock_path = _bus_path(repo_root, "bridge.lock")
    lock_detail = ""
    if lock_path.exists():
        if not _claim_and_remove_bridge_lock(lock_path):
            return _fix_result(
                False,
                "bridge_lock_live",
                "bridge.lock is still held by a live flock — cannot safely retry after repairing Task header",
            )
        lock_detail = " + cleared stale bridge.lock"

    try:
        content = plan_file.read_text(encoding="utf-8")
        repaired_content, repair_error = _replace_authoritative_task_header(
            content,
            routing_task_id,
        )
        if repair_error:
            return _fix_result(False, "task_header_repair_failed", repair_error)
        plan_file.write_text(repaired_content, encoding="utf-8")
        repaired = phase_b_mod.load_plan_packet(repo_root, plan_path)
    except Exception as exc:
        return _fix_result(False, "task_header_repair_failed", f"could not repair Task header: {exc}")

    repaired_task_id = str(repaired.get("task_id", "") or "").strip()
    if repaired_task_id != routing_task_id:
        return _fix_result(
            False,
            "task_header_repair_failed",
            f"{plan_path} has Task: {repaired_task_id or '(missing)'} after repair, expected {routing_task_id}",
        )

    return _fix_result(
        True,
        "repair_mismatched_plan_task_header",
        f"normalized authoritative Task header in {plan_path} from {current_task_id} to {routing_task_id}{lock_detail}",
    )


def fix_stale_git_index_lock(repo_root: Path) -> dict[str, Any]:
    """Recover only index.lock cases that have already self-cleared.

    Existing lock files still fail closed because no sound ownership check
    proves stale vs. live. If the failure text named index.lock but the lock is
    gone by recovery time, the safest zero-mutation action is to grant a retry.
    """
    lock_path = repo_root / ".git" / "index.lock"
    if not lock_path.exists():
        return _fix_result(
            True,
            "transient_index_lock_released",
            "index.lock not found after index.lock failure; retry without deleting",
        )
    return _fix_result(False, "demoted_to_tier2",
                       "index.lock exists but Tier 1 auto-fix disabled — "
                       "no sound ownership check to prove lock is stale")


def fix_missing_bridge_config(repo_root: Path) -> dict[str, Any]:
    """Self-heal missing .agent_bus/bridge_config.json in a linked worktree.

    Phase B, recovery_gate, and bot_remediation all invoke LLM adapters via
    bridge_adapters.load_bridge_config, which raises if the config file is
    missing. commit_executor step-15 has an auto-heal for the same file, but
    phase_b and recovery_gate don't — leaving a chicken-and-egg where
    recovery can't fix the very infrastructure it needs to run an LLM.

    This Tier 1 fixer is deterministic (no LLM) and mirrors the commit_executor
    auto-heal: locate the main repo via the worktree's .git file pointer and
    copy its bridge_config.json into the worktree's .agent_bus/ directory.

    Returns a noop result if the file already exists, or an error if the main
    repo can't be located / its copy is missing.
    """
    import shutil

    dst = _bus_path(repo_root, "bridge_config.json")
    if dst.exists():
        return _fix_result(False, "noop", f"bridge_config.json already present at {dst}")

    git_pointer = repo_root / ".git"
    if not git_pointer.is_file():
        return _fix_result(
            False, "noop",
            f"{repo_root}/.git is not a worktree pointer file; cannot derive main repo",
        )

    try:
        content = git_pointer.read_text(encoding="utf-8").strip()
        if not content.startswith("gitdir:"):
            return _fix_result(
                False, "error",
                f"unexpected .git file content (no 'gitdir:' prefix): {content[:80]}",
            )
        gitdir_str = content.split("gitdir:", 1)[1].strip()
        if not gitdir_str:
            return _fix_result(
                False, "error",
                "empty gitdir value in .git pointer file",
            )
        gitdir = Path(gitdir_str)
        # Per gitfile(5), gitdir may be absolute or relative; relative paths
        # are resolved against the gitfile's parent (the worktree root), not
        # the process CWD. Normalize before taking parents so any '..'
        # segments collapse into a clean absolute path.
        if not gitdir.is_absolute():
            gitdir = repo_root / gitdir
        gitdir = gitdir.resolve()
        # gitdir = <main_repo>/.git/worktrees/<name>
        # main_repo = gitdir.parent.parent.parent
        main_repo = gitdir.parent.parent.parent
    except Exception as exc:
        return _fix_result(False, "error", f"failed to resolve main repo from .git pointer: {exc}")

    active_src = agent_bus_path(main_repo, _active_bus_dir(), "bridge_config.json")
    default_src = agent_bus_path(main_repo, None, "bridge_config.json")
    src_candidates = [active_src]
    if default_src != active_src:
        src_candidates.append(default_src)
    src = next((candidate for candidate in src_candidates if candidate.exists()), None)
    if src is None:
        candidate_relpaths = ", ".join(
            str(agent_bus_relpath(None if candidate == default_src else _active_bus_dir(), "bridge_config.json"))
            for candidate in src_candidates
        )
        return _fix_result(
            False, "error",
            f"main repo at {main_repo} has no {candidate_relpaths} to copy",
        )

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dst)
    except Exception as exc:
        return _fix_result(False, "error", f"copy from {src} to {dst} failed: {exc}")

    return _fix_result(
        True, "copy_bridge_config_from_main_repo",
        f"copied bridge_config.json from {src} to {dst}",
    )


def fix_stale_executor_state(repo_root: Path, wave_id: str = "") -> dict[str, Any]:
    """Remove phase_b_state.json if wave_id mismatches current routing."""
    state_path = _bus_path(repo_root, "executors", "phase_b_state.json")
    if not state_path.exists():
        return _fix_result(False, "noop", "phase_b_state.json not found")
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        state_path.unlink(missing_ok=True)
        return _fix_result(True, "unlink_corrupt_state", "phase_b_state.json corrupt, removed")
    state_wave = state.get("wave_id", "")
    if wave_id and state_wave == wave_id:
        return _fix_result(False, "noop",
                           f"phase_b_state.json wave_id matches current ({wave_id})")
    if not wave_id:
        # No wave_id to compare — can't determine staleness, don't delete
        return _fix_result(False, "noop",
                           f"no wave_id provided — cannot determine if "
                           f"phase_b_state.json (wave: {state_wave}) is stale")
    state_path.unlink(missing_ok=True)
    return _fix_result(True, "unlink_stale_state",
                       f"removed stale phase_b_state.json (was: {state_wave}, current: {wave_id})")


def fix_mixed_staging(repo_root: Path) -> dict[str, Any]:
    """Reset HEAD for files with mixed staged/unstaged state."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"], cwd=repo_root,
            capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "status_failed", f"git status failed: {exc}")
    if proc.returncode != 0:
        return _fix_result(False, "status_failed", f"git status returned {proc.returncode}")

    mixed_files: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        if line[0] not in (" ", "?") and line[1] not in (" ", "?"):
            mixed_files.append(line[3:])
    if not mixed_files:
        return _fix_result(False, "noop", "no mixed staged/unstaged files found")
    try:
        subprocess.run(
            ["git", "reset", "HEAD", "--"] + mixed_files, cwd=repo_root,
            capture_output=True, text=True, timeout=30, check=True)
        return _fix_result(True, "reset_mixed_files",
                           f"reset {len(mixed_files)} mixed-state file(s): {mixed_files}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "reset_failed", f"git reset failed: {exc}")


def _porcelain_dirty_paths(output: str) -> set[str]:
    paths: set[str] = set()
    for raw_line in output.splitlines():
        if not raw_line.strip():
            continue
        path_text = raw_line[3:] if len(raw_line) >= 4 else raw_line.strip()
        if " -> " in path_text:
            old_path, new_path = path_text.split(" -> ", 1)
            paths.add(old_path)
            paths.add(new_path)
        else:
            paths.add(path_text)
    return paths


def _commit_continuation_has_local_commit(path: Path, repo_root: Path) -> tuple[bool, str]:
    if not path.exists():
        return False, f"commit continuation missing at {path}"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return False, f"commit continuation unreadable at {path}: {exc}"
    if not isinstance(payload, dict):
        return False, f"commit continuation at {path} is not a JSON object"
    if payload.get("version") != 1:
        return False, "commit continuation version is not 1"
    status = str(payload.get("status", "") or "").strip()
    if status != "post_commit_pending":
        return False, f"commit continuation status is {status or '(missing)'}, expected post_commit_pending"
    receipt_decision = str(payload.get("receipt_decision", "") or "").strip()
    if receipt_decision not in {"COMMIT_GO", "COMMIT_GO_HOLD_PUSH"}:
        return False, f"commit continuation receipt_decision is {receipt_decision or '(missing)'}"
    target_branch = str(payload.get("target_branch", "") or "").strip()
    if not target_branch:
        return False, "commit continuation missing target_branch"
    steps_completed = payload.get("steps_completed", [])
    if not isinstance(steps_completed, list) or "git_commit" not in steps_completed:
        return False, "commit continuation has not completed git_commit"
    handoff_sha = str(payload.get("handoff_sha", "") or "").strip()
    if not handoff_sha:
        return False, "commit continuation missing handoff_sha"
    commit_sha = str(payload.get("commit_sha", "") or "").strip()
    if not commit_sha:
        return False, "commit continuation missing commit_sha"
    try:
        current_branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "cat-file", "-e", f"{commit_sha}^{{commit}}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit_sha, head_sha],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return False, f"commit continuation local git proof failed: {exc}"
    if current_branch != target_branch:
        return False, f"current branch {current_branch} does not match continuation target_branch {target_branch}"
    if ancestor.returncode != 0:
        return False, f"commit continuation commit_sha {commit_sha} is not an ancestor of HEAD {head_sha}"
    return True, f"post-commit continuation has local commit {commit_sha} on {target_branch}"


def _same_wave_handoff_tracked_packet(repo_root: Path, *, wave_id: str) -> str:
    if not wave_id:
        return ""
    handoff_path = _bus_path(repo_root, "executors", "phase_b_handoff.json")
    try:
        payload = json.loads(handoff_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return ""
    if not isinstance(payload, dict):
        return ""
    handoff_wave = normalize_wave_id(str(payload.get("wave_id") or ""))
    expected_wave = normalize_wave_id(wave_id)
    if handoff_wave != expected_wave:
        return ""
    tracked_packet = str(payload.get("tracked_packet") or "").strip()
    if not tracked_packet:
        scope_items = payload.get("scope_items")
        if isinstance(scope_items, list):
            for item in scope_items:
                candidate = str(item or "").strip()
                if candidate.startswith(CONTROL_PLANE_PACKET_PREFIX):
                    tracked_packet = candidate
                    break
    if (
        not tracked_packet
        or not tracked_packet.startswith(CONTROL_PLANE_PACKET_PREFIX)
        or Path(tracked_packet).is_absolute()
        or ".." in PurePosixPath(tracked_packet).parts
    ):
        return ""
    return tracked_packet


def fix_stale_active_items(repo_root: Path, *, wave_id: str = "", result: Any = None) -> dict[str, Any]:
    """Run the stale NEXT checker autofix and commit the resulting TASKS.md repair.

    This only applies after commit_executor has already created a local commit.
    A new repair commit keeps that original commit as an ancestor, allowing the
    post-commit continuation loader to resume safely at pre-push.
    """
    del result
    repo_root = Path(repo_root)
    checker = repo_root / "tools" / "checks" / "check_stale_next_items.sh"
    if not checker.exists():
        return _fix_result(False, "checker_missing", f"stale NEXT checker missing at {checker}")
    if not wave_id:
        return _fix_result(False, "wave_id_missing", "stale active item repair requires wave_id")

    continuation = _bus_path(repo_root, "executors", f"commit_executor_{wave_id}.json")
    continuation_ok, continuation_detail = _commit_continuation_has_local_commit(continuation, repo_root)
    if not continuation_ok:
        return _fix_result(False, "continuation_not_ready", continuation_detail)

    try:
        pre_fix_status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "status_failed", f"git status failed before stale NEXT autofix: {exc}")
    pre_fix_dirty_paths = _porcelain_dirty_paths(pre_fix_status.stdout)
    tracked_packet = _same_wave_handoff_tracked_packet(repo_root, wave_id=wave_id)
    allowed_preexisting_dirty = {tracked_packet} if tracked_packet else set()

    try:
        fix_proc = subprocess.run(
            ["bash", str(checker), "--fix"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "checker_fix_failed", f"stale NEXT autofix could not run: {exc}")
    if fix_proc.returncode != 0:
        detail = (fix_proc.stderr or fix_proc.stdout or "").strip()
        return _fix_result(
            False,
            "checker_fix_failed",
            f"stale NEXT autofix exited {fix_proc.returncode}: {detail[-1000:]}",
        )

    try:
        verify_proc = subprocess.run(
            ["bash", str(checker)],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "checker_verify_failed", f"stale NEXT verify could not run: {exc}")
    if verify_proc.returncode != 0:
        detail = (verify_proc.stderr or verify_proc.stdout or "").strip()
        return _fix_result(
            False,
            "checker_verify_failed",
            f"stale NEXT verify exited {verify_proc.returncode}: {detail[-1000:]}",
        )

    try:
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "status_failed", f"git status failed after stale NEXT autofix: {exc}")

    dirty_paths = _porcelain_dirty_paths(status_proc.stdout)
    if not dirty_paths:
        return _fix_result(True, "stale_active_items_already_fixed", "stale NEXT checker passes with clean worktree")
    tolerated_preexisting_dirty = pre_fix_dirty_paths & allowed_preexisting_dirty
    unexpected_dirty_paths = dirty_paths - {"TASKS.md"} - tolerated_preexisting_dirty
    if unexpected_dirty_paths:
        return _fix_result(
            False,
            "unexpected_dirty_paths",
            f"stale NEXT autofix dirtied unexpected paths: {sorted(unexpected_dirty_paths)}",
        )
    if "TASKS.md" not in dirty_paths:
        return _fix_result(
            True,
            "stale_active_items_already_fixed",
            "stale NEXT checker passes; preserved pre-existing commit-retry dirty paths: "
            f"{sorted(tolerated_preexisting_dirty)}",
        )

    try:
        subprocess.run(
            ["git", "add", "TASKS.md"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        commit_env = os.environ.copy()
        commit_env["RCX_SKIP_RECEIPT_CHECK"] = "1"
        commit_proc = subprocess.run(
            ["git", "commit", "-m", f"fix: mark stale active items landed for {wave_id}"],
            cwd=repo_root,
            env=commit_env,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "commit_failed", f"could not commit stale NEXT repair: {exc}")

    commit_line = next((line for line in commit_proc.stdout.splitlines() if line.strip()), "").strip()
    detail = f"{continuation_detail}; committed TASKS.md stale NEXT repair"
    if commit_line:
        detail = f"{detail}: {commit_line}"
    return _fix_result(True, "commit_stale_active_items_repair", detail)


def _load_executor_module_from_repo(repo_root: Path, module_name: str) -> Any:
    """Load an executor helper without adding bytecode to the candidate."""
    executors_dir = repo_root / "mu" / "tools" / "executors"
    module_path = executors_dir / f"{module_name}.py"
    if not module_path.is_file():
        raise ImportError(f"{module_name} not found at {module_path}")

    import importlib.util as _ilu

    module_key = (
        f"_rcx_recovery_{module_name}_"
        f"{hashlib.sha256(str(module_path.resolve()).encode('utf-8')).hexdigest()[:12]}"
    )
    spec = _ilu.spec_from_file_location(module_key, str(module_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"could not load spec for {module_name} from {module_path}")

    old_sys_path = list(sys.path)
    if str(executors_dir) not in sys.path:
        sys.path.insert(0, str(executors_dir))
    module = _ilu.module_from_spec(spec)
    sys.modules[module_key] = module
    prior_dont_write_bytecode = sys.dont_write_bytecode
    try:
        # Task/scope reads precede authority rebuilding; importing their helper
        # must not introduce out-of-allowlist .pyc files or transitive caches.
        sys.dont_write_bytecode = True
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = prior_dont_write_bytecode
        sys.path[:] = old_sys_path
        sys.modules.pop(module_key, None)
    return module


def _replace_stage_aliases_in_text(text: str, replacements: dict[str, str]) -> tuple[str, bool]:
    updated = text
    for alias, canonical in sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True):
        updated = updated.replace(alias, canonical)
    return updated, updated != text


def _replace_stage_aliases_in_string_list(
    values: Any,
    replacements: dict[str, str],
) -> tuple[list[str], bool]:
    if not isinstance(values, list):
        return [], False
    changed = False
    updated: list[str] = []
    for item in values:
        text = str(item).strip()
        if not text:
            continue
        replaced, item_changed = _replace_stage_aliases_in_text(text, replacements)
        changed = changed or item_changed
        updated.append(replaced)
    return updated, changed


def fix_stage_path_symlink_alias(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Repair handoff path aliases that make git add fail beyond repo symlinks."""
    result = kw.get("result", {})
    aliases = _extract_stage_path_symlink_aliases(result)
    if not aliases:
        return _fix_result(False, "alias_not_found", "no symbolic-link pathspec alias found in failure result")

    try:
        commit_mod = _load_executor_module_from_repo(repo_root, "commit_executor")
    except Exception as exc:
        return _fix_result(False, "module_load_failed", f"could not load commit_executor: {exc}")

    replacements: dict[str, str] = {}
    for alias in aliases:
        canonical = commit_mod._canonicalize_stage_path(  # ANTICHEAT_OK: recovery reuses commit_executor's stage-path canonicalizer
            repo_root,
            alias,
        )
        if canonical and canonical != alias:
            replacements[alias] = canonical
    if not replacements:
        return _fix_result(False, "alias_unresolved", f"could not canonicalize aliases: {aliases}")

    handoff_path = _bus_path(repo_root, "executors", "phase_b_handoff.json")
    if not handoff_path.exists():
        return _fix_result(False, "handoff_missing", f"handoff file missing at {handoff_path}")
    try:
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _fix_result(False, "handoff_invalid", f"could not read handoff JSON: {exc}")
    if not isinstance(handoff, dict):
        return _fix_result(False, "handoff_invalid", "handoff payload was not a JSON object")

    changed = False
    repaired = dict(handoff)
    for field in ("files_to_stage", "force_add_files", "scope_items", "fixes_implemented", "deferred_items"):
        updated, field_changed = _replace_stage_aliases_in_string_list(repaired.get(field), replacements)
        if field_changed:
            repaired[field] = updated
            changed = True
    for field in ("tracker_note_text", "pr_body"):
        value = repaired.get(field)
        if isinstance(value, str):
            updated, field_changed = _replace_stage_aliases_in_text(value, replacements)
            if field_changed:
                repaired[field] = updated
                changed = True

    valid, errors = commit_mod.validate_handoff(repaired)
    if not valid:
        return _fix_result(
            False,
            "repaired_handoff_invalid",
            "canonicalized handoff failed validation: " + "; ".join(errors[:5]),
        )

    tasks_changed = False
    wave_id = str(kw.get("wave_id") or repaired.get("wave_id") or "").strip()
    tasks_path = repo_root / "TASKS.md"
    if wave_id and tasks_path.exists():
        try:
            task_lines = tasks_path.read_text(encoding="utf-8").splitlines(keepends=True)
        except OSError:
            task_lines = []
        if task_lines:
            updated_lines: list[str] = []
            for line in task_lines:
                if wave_id in line:
                    updated_line, line_changed = _replace_stage_aliases_in_text(line, replacements)
                    tasks_changed = tasks_changed or line_changed
                    updated_lines.append(updated_line)
                else:
                    updated_lines.append(line)
            if tasks_changed:
                tasks_path.write_text("".join(updated_lines), encoding="utf-8")

    if not changed and not tasks_changed:
        return _fix_result(False, "noop", f"aliases not present in handoff or TASKS.md: {sorted(replacements)}")

    try:
        handoff_path.write_text(json.dumps(repaired, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        return _fix_result(False, "handoff_write_failed", f"could not rewrite handoff JSON: {exc}")

    detail = ", ".join(f"{alias}->{canonical}" for alias, canonical in sorted(replacements.items()))
    if tasks_changed:
        detail += "; updated current-wave TASKS.md tracker line"
    return _fix_result(True, "canonicalize_symlink_stage_paths", detail)


def _coerce_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return sorted({str(item).strip() for item in value if str(item).strip()})


def _bridge_scope_fingerprint_for_files(repo_root: Path, files: list[str]) -> str:
    digest = hashlib.sha256()
    for rel_path in sorted(files):
        digest.update(b"\0path\0")
        digest.update(rel_path.encode("utf-8", errors="surrogatepass"))
        full_path = repo_root / rel_path
        if not full_path.exists():
            digest.update(b"\0missing")
            continue
        digest.update(b"\0present\0")
        digest.update(full_path.read_bytes())
    return digest.hexdigest()


def _extract_recovery_receipt_path(result: dict[str, Any]) -> str:
    preferred_keys = ("receipt_path_from_supervisor", "receipt_path", "supervisor_receipt")
    payloads: list[Any] = [result]
    for key in ("stdout", "stderr"):
        parsed = _parse_json_object(result.get(key))
        if parsed:
            payloads.append(parsed)

    def walk(value: Any) -> str:
        if isinstance(value, dict):
            for key in preferred_keys:
                candidate = str(value.get(key) or "").strip()
                if candidate:
                    return candidate
            artifact_paths = value.get("artifact_paths")
            if isinstance(artifact_paths, dict):
                candidate = str(artifact_paths.get("supervisor_receipt") or "").strip()
                if candidate:
                    return candidate
            for nested in value.values():
                candidate = walk(nested)
                if candidate:
                    return candidate
        if isinstance(value, list):
            for item in value:
                candidate = walk(item)
                if candidate:
                    return candidate
        return ""

    for payload in payloads:
        candidate = walk(payload)
        if candidate:
            return candidate
    return ""


def _phase_b_retry_record_from_routing_record(routing_record: dict[str, Any]) -> dict[str, Any]:
    retry_record = dict(routing_record)
    plan_path = _routing_plan_path(routing_record)
    wave_id = str(
        retry_record.get("wave_name")
        or retry_record.get("wave_id")
        or ""
    ).strip()
    retry_record["decision"] = "ROUTE_PHASE_B"
    retry_record["summary"] = (
        "Retry Phase B to mint a fresh supervisor receipt after handoff/receipt failure"
    )
    if wave_id:
        retry_record["wave_name"] = normalize_wave_id(wave_id)
    if plan_path:
        retry_record["tracked_packet"] = plan_path
        retry_record["plan_path"] = plan_path
        if not isinstance(retry_record.get("next_candidates"), list):
            retry_record["next_candidates"] = [{
                "candidate": normalize_wave_id(wave_id or Path(plan_path).stem),
                "bounded": True,
                "tracked_packet": plan_path,
            }]
    return retry_record


def _handoff_refresh_signal(result: dict[str, Any]) -> str:
    return " ".join(
        part.lower()
        for part in (
            str(result.get("executor") or ""),
            str(result.get("decision") or ""),
            str(result.get("step") or ""),
            _summarize_result_reason(result),
            str(result.get("stdout") or ""),
            str(result.get("stderr") or ""),
        )
        if part
    )


def _requires_phase_b_receipt_chain(routing_record: dict[str, Any], result: dict[str, Any]) -> bool:
    decision = str(result.get("decision") or routing_record.get("decision") or "").strip()
    if decision in {"COMMIT_GO", "COMMIT_GO_HOLD_PUSH", "ROUTE_PHASE_B"}:
        return True
    signal = _handoff_refresh_signal(result)
    return "phase b handoff" in signal or "phase b receipt chain" in signal


def _arm_phase_b_retry_from_routing_record(repo_root: Path, routing_record: dict[str, Any]) -> str:
    plan_path = _routing_plan_path(routing_record)
    if not plan_path:
        return ""
    resolved = repo_root / plan_path
    if not resolved.exists():
        return ""
    os.environ[PHASE_B_RECOVERY_PLAN_ENV] = plan_path
    wave_name = str(routing_record.get("wave_name") or routing_record.get("wave_id") or "").strip()
    if wave_name:
        os.environ[PHASE_B_RECOVERY_PLAN_WAVE_ENV] = normalize_wave_id(wave_name)
    return plan_path


def fix_handoff_receipt_builder_refresh(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Refresh a stale/missing handoff through the owning phase builder/API."""
    result = kw.get("result") if isinstance(kw.get("result"), dict) else {}

    try:
        routing_record = _resolve_routing_record(repo_root, _active_bus_dir())
    except Exception as exc:
        return _fix_result(False, "routing_record_missing", f"could not load routing record: {exc}")
    if not isinstance(routing_record, dict):
        return _fix_result(False, "routing_record_invalid", "routing record was not a JSON object")

    requested_wave_raw = str(kw.get("wave_id") or "").strip()
    requested_wave = normalize_wave_id(requested_wave_raw) if requested_wave_raw else ""
    routing_wave = normalize_wave_id(
        str(routing_record.get("wave_name") or routing_record.get("wave_id") or "").strip()
    )
    if requested_wave and routing_wave and requested_wave != routing_wave:
        return _fix_result(
            False,
            "wave_mismatch",
            f"recovery wave {requested_wave} does not match routing wave {routing_wave}",
        )
    if not routing_wave:
        return _fix_result(False, "routing_wave_missing", "routing record missing wave_name/wave_id")

    receipt_path = _extract_recovery_receipt_path(result)
    if receipt_path:
        try:
            phase_b_mod = _load_executor_module_from_repo(repo_root, "phase_b_executor")
        except Exception as exc:
            return _fix_result(False, "module_load_failed", f"could not load phase_b_executor: {exc}")
        builder = getattr(phase_b_mod, "prepare_dispatcher_commit_handoff_from_routing_record", None)
        if not callable(builder):
            return _fix_result(
                False,
                "phase_b_builder_missing",
                "phase_b_executor has no prepare_dispatcher_commit_handoff_from_routing_record API",
            )
        try:
            handoff_path, errors = builder(
                repo_root,
                routing_record,
                receipt_path=receipt_path,
                plan_path=_routing_plan_path(routing_record) or None,
                bus_dir=_active_bus_dir(),
            )
        except Exception as exc:
            return _fix_result(False, "phase_b_builder_failed", f"Phase B handoff builder failed: {exc}")
        if errors:
            return _fix_result(False, "phase_b_builder_rejected", "; ".join(str(err) for err in errors[:5]))
        if not handoff_path:
            return _fix_result(False, "phase_b_builder_invalid", "Phase B handoff builder returned no path")
        return _fix_result(
            True,
            "rebuild_handoff_with_phase_b_builder",
            f"rebuilt {handoff_path} via phase_b_executor dispatcher handoff builder using receipt {receipt_path}",
        )

    if _requires_phase_b_receipt_chain(routing_record, result):
        plan_path = _arm_phase_b_retry_from_routing_record(repo_root, routing_record)
        if plan_path:
            result["retry_record"] = _phase_b_retry_record_from_routing_record(routing_record)
            result["decision"] = "ROUTE_PHASE_B"
            result["executor"] = "phase_b_executor"
            result["chained_from"] = None
            return _fix_result(
                True,
                "retry_phase_b_for_fresh_receipt",
                f"handoff/receipt failure lacks explicit receipt evidence; retry Phase B with --plan {plan_path}",
            )
        return _fix_result(
            False,
            "phase_b_receipt_required",
            "handoff/receipt failure requires Phase B receipt evidence; no plan path is available for retry",
        )

    try:
        commit_mod = _load_executor_module_from_repo(repo_root, "commit_executor")
    except Exception as exc:
        return _fix_result(False, "module_load_failed", f"could not load commit_executor: {exc}")
    builder_errors_by_mode: list[str] = []
    for standalone in (False, True):
        try:
            handoff, errors = commit_mod.prepare_handoff_from_routing_record(
                routing_record,
                repo_root,
                standalone=standalone,
                bus_dir=_active_bus_dir(),
            )
        except Exception as exc:
            mode = "standalone=True" if standalone else "standalone=False"
            return _fix_result(False, "builder_failed", f"commit handoff builder failed ({mode}): {exc}")
        mode = "standalone=True" if standalone else "standalone=False"
        if errors:
            builder_errors_by_mode.append(f"{mode}: " + "; ".join(str(err) for err in errors[:5]))
            continue
        if not isinstance(handoff, dict):
            builder_errors_by_mode.append(f"{mode}: commit handoff builder did not return a JSON object")
            continue

        handoff_wave = normalize_wave_id(str(handoff.get("wave_id") or "").strip())
        if handoff_wave != routing_wave:
            return _fix_result(
                False,
                "handoff_wave_mismatch",
                f"builder returned wave {handoff_wave or '(missing)'}, expected {routing_wave}",
            )
        valid, validation_errors = commit_mod.validate_handoff(handoff, repo_root=repo_root)
        if not valid:
            builder_errors_by_mode.append(
                f"{mode}: builder handoff failed validation: " + "; ".join(validation_errors[:5])
            )
            continue

        handoff_path = _bus_path(repo_root, "executors", "phase_b_handoff.json")
        try:
            handoff_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = handoff_path.with_name(f"{handoff_path.name}.{uuid.uuid4().hex}.tmp")
            tmp_path.write_text(json.dumps(handoff, indent=2) + "\n", encoding="utf-8")
            tmp_path.replace(handoff_path)
        except OSError as exc:
            return _fix_result(False, "handoff_write_failed", f"could not persist rebuilt handoff: {exc}")

        return _fix_result(
            True,
            "rebuild_handoff_with_commit_builder",
            (
                f"rebuilt {handoff_path} via commit_executor.prepare_handoff_from_routing_record"
                f"({mode}); supervisor receipt remains pending and no Phase B receipt was fabricated"
            ),
        )

    return _fix_result(
        False,
        "builder_rejected",
        " | ".join(builder_errors_by_mode[:4]) or "commit handoff builder rejected recovery",
    )


def _post_reentry_scope_files(
    repo_root: Path,
    result: dict[str, Any],
    plan_path: str,
    *,
    phase_b_readers: Any | None = None,
) -> list[str]:
    explicit_files = _coerce_string_list(result.get("changed_files"))
    if explicit_files:
        return explicit_files
    try:
        phase_b_mod = (
            phase_b_readers if phase_b_readers is not None
            else _load_executor_module_from_repo(repo_root, "phase_b_executor")
        )
        plan_declared_files = _coerce_string_list(result.get("plan_declared_files"))
        if not plan_declared_files and plan_path:
            try:
                plan_file = (repo_root / plan_path).resolve()
                plan_file.relative_to(repo_root.resolve())
                if plan_file.is_file() and hasattr(phase_b_mod, "_parse_plan_declared_files"):
                    plan_declared_files = _coerce_string_list(
                        phase_b_mod._parse_plan_declared_files(  # ANTICHEAT_OK: recovery mirrors Phase B scope parsing
                            plan_file.read_text(encoding="utf-8")
                        )
                    )
            except (OSError, ValueError):
                plan_declared_files = []
        return phase_b_mod._collect_wave_owned_files(  # ANTICHEAT_OK: recovery seeds the exact Phase B resume scope
            repo_root,
            plan_path,
            plan_declared_files or None,
            set(_coerce_string_list(result.get("implementer_changed"))) or None,
            set(_coerce_string_list(result.get("executor_created"))) or None,
            set(_coerce_string_list(result.get("baseline_wave_files"))) or None,
        )
    except Exception:
        return []


def fix_tracker_note_contract(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Regenerate a canonical MAINTENANCE tracker note for a Phase B handoff."""
    handoff_path = _bus_path(repo_root, "executors", "phase_b_handoff.json")
    if not handoff_path.exists():
        return _fix_result(False, "handoff_missing", f"handoff file missing at {handoff_path}")

    try:
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _fix_result(False, "handoff_invalid", f"could not read handoff JSON: {exc}")
    if not isinstance(handoff, dict):
        return _fix_result(False, "handoff_invalid", "handoff payload was not a JSON object")
    if str(handoff.get("caller", "")).strip() != "phase_b":
        return _fix_result(False, "unsupported_caller", "tracker-note repair only supports Phase B handoffs")
    if str(handoff.get("wave_class", "")).strip() != "MAINTENANCE":
        return _fix_result(False, "unsupported_wave_class", "tracker-note repair only supports MAINTENANCE handoffs")

    try:
        phase_b_mod = _load_executor_module_from_repo(repo_root, "phase_b_executor")
        commit_mod = _load_executor_module_from_repo(repo_root, "commit_executor")
    except Exception as exc:
        return _fix_result(False, "module_load_failed", f"could not load executor helpers: {exc}")

    files_to_stage = [
        str(path).strip()
        for path in handoff.get("files_to_stage", [])
        if str(path).strip()
    ]
    test_files = [
        path for path in files_to_stage
        if path.startswith("mu/tests/") or "/test_" in path or path.endswith("_test.py")
    ]
    scope_items = handoff.get("scope_items", [])
    plan_path = next(
        (str(item).strip() for item in scope_items if str(item).strip()),
        "<phase-b-plan-unavailable>",
    )
    plan_content = ""
    if plan_path != "<phase-b-plan-unavailable>":
        try:
            plan_file = (repo_root / plan_path).resolve()
            plan_file.relative_to(repo_root.resolve())
            if plan_file.is_file():
                plan_content = plan_file.read_text(encoding="utf-8")
        except (OSError, ValueError):
            plan_content = ""
    bridge_status = handoff.get("bridge_status", {})
    if not isinstance(bridge_status, dict):
        bridge_status = {}
    try:
        tracker_note_text = phase_b_mod._build_phase_b_tracker_note(  # ANTICHEAT_OK: recovery reuses the Phase B tracker-note generator
            wave_id=str(handoff.get("wave_id", "")).strip(),
            task_id=str(handoff.get("task_id", "")).strip() or "[PIPELINE-RECOVERY]",
            wave_class="MAINTENANCE",
            target_gate_id=str(handoff.get("target_gate_id", "G8")).strip() or "G8",
            plan_path=plan_path,
            plan_content=plan_content,
            changed_files=files_to_stage,
            test_files=test_files,
            receipt_path=str(handoff.get("pre_commit_receipt_path", "")).strip(),
            bridge_rounds=int(bridge_status.get("rounds", 0) or 0),
            reentry=bool(bridge_status.get("reentry")),
        )
    except Exception as exc:
        return _fix_result(False, "note_rebuild_failed", f"could not rebuild tracker note: {exc}")

    repaired_handoff = dict(handoff)
    repaired_handoff["tracker_note_text"] = tracker_note_text
    valid, errors = commit_mod.validate_handoff(repaired_handoff)
    if not valid:
        return _fix_result(
            False,
            "repaired_handoff_invalid",
            "rebuilt tracker note still failed validation: " + "; ".join(errors[:5]),
        )

    try:
        handoff_path.write_text(json.dumps(repaired_handoff, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        return _fix_result(False, "handoff_write_failed", f"could not rewrite handoff JSON: {exc}")

    return _fix_result(
        True,
        "rebuild_phase_b_handoff_tracker_note",
        f"rewrote tracker_note_text in {handoff_path} using the Phase B MAINTENANCE tracker-note generator",
    )


def fix_feature_branch_mismatch(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Move the worktree onto the canonical target branch for the active handoff."""
    result = kw.get("result", {})
    expectation = _extract_feature_branch_expectation(result)
    handoff_path = _bus_path(repo_root, "executors", "phase_b_handoff.json")
    if not handoff_path.exists():
        return _fix_result(False, "handoff_missing", f"handoff file missing at {handoff_path}")
    try:
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return _fix_result(False, "handoff_invalid", f"could not read handoff JSON: {exc}")
    if not isinstance(handoff, dict):
        return _fix_result(False, "handoff_invalid", "handoff payload was not a JSON object")

    wave_id = str(handoff.get("wave_id", "")).strip()
    branch_prefix = str(handoff.get("branch_prefix", "")).strip()
    base_branch = str(handoff.get("base_branch", "")).strip()
    if not wave_id or not branch_prefix or not base_branch:
        return _fix_result(
            False,
            "handoff_missing_branch_fields",
            "handoff missing wave_id, branch_prefix, or base_branch",
        )
    explicit_target_branch = str(handoff.get("target_branch", "")).strip()
    target_branch = explicit_target_branch or f"{branch_prefix}/{wave_id}"

    if expectation is not None:
        if expectation["base"] != base_branch or expectation["target"] != target_branch:
            return _fix_result(
                False,
                "branch_contract_mismatch",
                f"handoff expects {base_branch} or {target_branch}, but failure text expected "
                f"{expectation['base']} or {expectation['target']}",
            )

    try:
        current_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "current_branch_failed", f"git rev-parse HEAD failed: {exc}")
    if current_proc.returncode != 0:
        detail = (current_proc.stderr or current_proc.stdout or "").strip()
        return _fix_result(False, "current_branch_failed", detail or "git rev-parse HEAD failed")
    current_branch = current_proc.stdout.strip()

    if current_branch == target_branch:
        return _fix_result(True, "already_on_target_branch", f"already on {target_branch}")

    try:
        local_check = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{target_branch}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "target_branch_probe_failed", f"git rev-parse target branch failed: {exc}")
    local_target_exists = local_check.returncode == 0

    try:
        remote_check = subprocess.run(
            ["git", "ls-remote", "--heads", "origin", target_branch],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "target_branch_probe_failed", f"git ls-remote target branch failed: {exc}")
    remote_target_exists = bool(remote_check.stdout.strip())

    if local_target_exists or remote_target_exists:
        collisions: list[str] = []
        if local_target_exists:
            collisions.append(f"local branch {target_branch}")
        if remote_target_exists:
            collisions.append(f"remote branch origin/{target_branch}")
        collision_text = " and ".join(collisions)
        return _fix_result(
            False,
            "target_branch_collision",
            f"refusing to switch from {current_branch} to {target_branch}: {collision_text} already exists; "
            "feature-branch recovery must fail closed on branch collisions",
        )

    checkout_cmd = ["git", "checkout", "-b", target_branch, base_branch]

    try:
        checkout_proc = subprocess.run(
            checkout_cmd,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "branch_switch_failed", f"{' '.join(checkout_cmd)} failed: {exc}")
    if checkout_proc.returncode != 0:
        detail = (checkout_proc.stderr or checkout_proc.stdout or "").strip()
        return _fix_result(
            False,
            "branch_switch_failed",
            detail or f"{' '.join(checkout_cmd)} returned {checkout_proc.returncode}",
        )

    detail = f"created canonical target branch {target_branch} from {base_branch} and preserved the worktree"
    return _fix_result(True, "create_expected_feature_branch", detail)


def _post_reentry_resume_task_id(
    repo_root: Path,
    result_payload: dict[str, Any],
    plan_path: str,
    *,
    phase_b_readers: Any | None = None,
) -> str:
    """Resolve the task_id the resumed Phase B handoff will carry.

    The dispatcher validates the resumed Phase B handoff against this recovery's
    retry_record (executor_dispatch._validate_phase_b_handoff_identity).  On
    resume, Phase B injects the plan packet's authoritative Task header into the
    handoff (phase_b_executor injects plan.task_id when the routing record lacks
    one, and validate_inputs requires routing.task_id == plan.task_id), so a
    retry_record WITHOUT task_id makes the dispatcher's in-memory record compare
    expected=None against the handoff's real task_id and the commit chain is
    rejected fail-closed.  Resolve the SAME value Phase B will use: the plan
    packet's canonical task_id (the authority validate_inputs compares against),
    then the live routing record (the proven channel
    _phase_b_retry_record_from_routing_record copies via dict(routing_record)),
    then the failing result.  Best-effort: an unreadable source is skipped, not
    fatal — the already-seeded resume must not be aborted here, and a genuinely
    un-resolvable identity still fails safe downstream at validate_inputs / the
    dispatcher handoff-identity check rather than being masked.
    """
    # 1) Plan packet's authoritative Task header — the value validate_inputs and
    #    the Phase B handoff builder both resolve to.
    try:
        phase_b_mod = (
            phase_b_readers if phase_b_readers is not None
            else _load_executor_module_from_repo(repo_root, "phase_b_executor")
        )
        parsed = phase_b_mod.load_plan_packet(repo_root, plan_path)
        packet_task_id = str(parsed.get("task_id", "") or "").strip()
        if packet_task_id:
            return packet_task_id
    except Exception:
        pass

    # 2) Live routing record — the proven ROUTE_PHASE_B retry-record source.
    try:
        routing_record = _resolve_routing_record(repo_root, _active_bus_dir())
        routing_task_id = str(routing_record.get("task_id", "") or "").strip()
        if routing_task_id:
            return routing_task_id
    except Exception:
        pass

    # 3) Failing result payload (last resort; honored only when present).
    return str(result_payload.get("task_id", "") or "").strip()


def _post_reentry_resume_state_sha(repo_root: Path) -> str:
    """Resolve the freshness state_sha the resumed Phase B retry_record must carry.

    The dispatcher validates a recovered retry_record with
    executor_dispatch.validate_routing_record_freshness BEFORE routing it to
    phase_b_executor (default skip_freshness=False).  That gate's identity is
    meta_bridge_supervisor.compute_repo_state(repo_root).state_sha -- the SAME
    source the dispatcher itself imports.  A ROUTE_PHASE_B record built from a
    bare dict carries no state_sha, so the live retry is rejected as
    "Routing record has no state_sha -- cannot verify freshness" before Phase B
    and the seeded re-entry collapses into a full ROUTE_PHASE_A re-run (bridge
    round 4 finding).  Stamp the current state_sha so the record passes the real
    freshness gate and reaches phase_b_executor, which consumes the seeded state.

    The recovery has only just seeded phase_b_state.json under .agent_bus, which
    compute_repo_state excludes as a runtime path, so the seed does not perturb
    this sha; and the dispatcher applies no tracked-file mutation between this
    recovery and the retry dispatch (_apply_recovery_overrides is in-memory only
    for this Tier-1 path), so the value still matches when dispatch validates it.

    Best-effort: when the state cannot be computed (e.g. repo_root is not a git
    repo) this returns "" and the retry_record is emitted WITHOUT state_sha,
    which fails CLOSED at the dispatcher freshness gate -- surfacing an
    un-resumable post_reentry rather than silently weakening the check.
    """
    try:
        from meta_bridge_supervisor import compute_repo_state  # type: ignore
    except Exception:
        try:
            import importlib.util as _ilu

            meta_path = SCRIPT_DIR.parent / "agents" / "meta_bridge_supervisor.py"
            spec = _ilu.spec_from_file_location("meta_bridge_supervisor", str(meta_path))
            if spec is None or spec.loader is None:
                return ""
            mod = _ilu.module_from_spec(spec)
            sys.modules["meta_bridge_supervisor"] = mod
            try:
                spec.loader.exec_module(mod)
            except Exception:
                sys.modules.pop("meta_bridge_supervisor", None)
                return ""
            compute_repo_state = mod.compute_repo_state
        except Exception:
            return ""
    try:
        return str(compute_repo_state(repo_root).state_sha or "")
    except Exception:
        return ""


def _landed_post_reentry_phase_b_readers(revision: str) -> ModuleType:
    """Load only committed task/scope readers, without importing Phase B.

    Use the authority builder's exact revision and checkout. Importing even a
    committed Phase B module would bring in its working-tree dependencies;
    select only the existing readers and their fixed dependencies instead.
    Candidate plan contents and file inventories remain data for these readers.
    """
    filename = str(SCRIPT_DIR / "phase_b_executor.py")
    source = subprocess.run(
        ["git", "show", f"{revision}:mu/tools/executors/phase_b_executor.py"],
        cwd=SCRIPT_DIR, capture_output=True, check=True, timeout=30,
    ).stdout
    definitions = {
        "PhaseBExecutorError",
        "_normalize_plan_metadata_line",
        "_extract_plan_metadata_value",
        "_iter_authoritative_plan_header_lines",
        "_extract_authoritative_plan_header_metadata",
        "load_plan_packet",
        "_extract_founder_override_from_metadata_line",
        "_collect_changed_files",
        "_normalize_declared_path_token",
        "_parse_plan_declared_files",
        "_phase_b_broad_refresh_line_indices",
        "_is_phase_b_indicator_scope_refresh_temp_path",
        "_collect_wave_owned_files",
    }
    constants = {
        "PHASE_B_INDICATOR_SCOPE_REFRESH_START",
        "PHASE_B_INDICATOR_SCOPE_REFRESH_END",
        "PHASE_B_INDICATOR_SCOPE_BROAD_SNAPSHOT_MARKER",
        "_FOUNDER_OVERRIDE_TOKEN_RE",
        "_FOUNDER_OVERRIDE_METADATA_PREFIXES",
        "_WAVE_OWNED_PREFIXES",
        "_DECLARED_PATH_EXTENSIONS",
        "_DECLARED_ROOT_FILES",
        "_LINE_REF_RE",
        "_INLINE_PATH_RE",
    }
    tree = ast.parse(source, filename=filename)
    selected: list[ast.stmt] = []
    found: set[str] = set()
    for node in tree.body:
        name = ""
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in definitions:
            name = node.name
        elif (
            isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name) and node.targets[0].id in constants
        ):
            name = node.targets[0].id
        if not name:
            continue
        if name in found or any(
            isinstance(child, (ast.Import, ast.ImportFrom)) for child in ast.walk(node)
        ):
            raise ValueError(f"committed Phase B recovery reader is not isolated: {name}")
        selected.append(node)
        found.add(name)
    missing = (definitions | constants) - found
    if missing:
        raise ValueError(f"committed Phase B recovery readers are missing: {sorted(missing)}")
    # The future import keeps annotations unevaluated without importing Phase B
    # or its annotation dependencies. Compiling source creates no bytecode cache.
    reader_tree = ast.parse("from __future__ import annotations\n", filename=filename)
    reader_tree.body.extend(selected)
    readers = ModuleType("_rcx_landed_post_reentry_phase_b_readers")
    readers.__file__ = filename
    readers.__dict__.update({"Path": Path, "re": re, "subprocess": subprocess})
    exec(compile(reader_tree, filename, "exec"), readers.__dict__)
    return readers


@contextmanager
def _landed_post_reentry_authority():
    """Use the running executor's committed builder and task/scope readers.

    The builder and isolated readers come from one resolved HEAD of the
    executor checkout. Candidate Phase B Python must never run in this context:
    binding authority imports alone cannot prevent its module-level side effects.
    This is only the recovery authority boundary, not a general executor loader.
    """
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=SCRIPT_DIR,
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout.strip()
    names = ("executor_common", "candidate_authority")
    previous = {name: sys.modules.get(name) for name in names}
    try:
        for name in names:
            source = subprocess.run(
                ["git", "show", f"{revision}:mu/tools/executors/{name}.py"],
                cwd=SCRIPT_DIR, capture_output=True, check=True, timeout=30,
            ).stdout
            module = ModuleType(name)
            module.__file__ = str(SCRIPT_DIR / f"{name}.py")
            sys.modules[name] = module
            exec(compile(source, module.__file__, "exec"), module.__dict__)
        authority = sys.modules["candidate_authority"]
        authority.recovery_phase_b_readers = _landed_post_reentry_phase_b_readers(revision)
        yield authority
    finally:
        for name, original in previous.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


class _LaunchBinding(NamedTuple):
    """The launch-bound authority of a wave: its spec file and trusted identity."""

    spec_path: Path
    identity: dict[str, Any]
    required: bool


def _launch_spec_path(repo_root: Path, wave_id: str) -> Path:
    """Return where the selected bus holds the wave's launch spec."""
    return _bus_path(repo_root.resolve(), "meta", "candidate_authority", f"{wave_id}.spec.json")


def _candidate_authority_launch_binding(
    repo_root: Path,
    *,
    wave_id: str,
) -> tuple[dict[str, Any], dict[str, Any], _LaunchBinding | None]:
    """Decide from the selected routing record and wave spec whether launch binds the wave.

    Returns the routing record, the authority keys it carries, and ``None``
    only for the legacy state: no launch metadata, a requirement that is absent
    or exactly False, and no spec for the wave on the selected bus. Launch
    metadata binds the wave whatever its ``required`` value. Every other state
    raises, so each caller fails closed.
    """
    route_path = _bus_path(repo_root, "meta", "post_merge_routing.json")
    route = _resolve_routing_record(repo_root, _active_bus_dir()) if route_path.exists() else {}
    if not isinstance(route, dict):
        raise ValueError("candidate authority routing record is not an object")
    carried = {
        key: route[key]
        for key in ("candidate_authority_required", "candidate_authority")
        if key in route
    }
    expected_path = _launch_spec_path(repo_root, wave_id)
    required = route.get("candidate_authority_required")
    # Explicit non-authority legacy routes retain their optional consumer. An
    # orphaned launch spec is not evidence that required authority was disabled.
    if (
        "candidate_authority" not in route and not expected_path.exists()
        and (required is False or "candidate_authority_required" not in route)
    ):
        return route, carried, None
    metadata = route.get("candidate_authority")
    if not isinstance(metadata, dict) or not isinstance(metadata.get("required"), bool):
        raise ValueError("candidate authority requires launch metadata and a boolean requirement")
    if "candidate_authority_required" in route and (
        not isinstance(required, bool) or required is not metadata["required"]
    ):
        raise ValueError("candidate authority requirement disagrees with launch metadata")
    required = metadata["required"]
    identity = metadata.get("spec_identity")
    if not isinstance(identity, dict) or identity.get("authority_required") is not required:
        raise ValueError("candidate authority requires a paired launch-bound spec identity")
    raw_path = metadata.get("spec_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("candidate authority launch metadata is missing spec_path")
    spec_path = Path(raw_path)
    if not spec_path.is_absolute():
        spec_path = repo_root / spec_path
    if spec_path.resolve() != expected_path:
        raise ValueError("candidate authority spec_path does not belong to the selected wave/bus")
    return route, carried, _LaunchBinding(expected_path, identity, required)


def _load_launch_bound_spec(authority: Any, repo_root: Path, binding: _LaunchBinding) -> Any:
    """Read the wave's launch spec and verify it against the launch-bound identity."""
    spec = authority.load_authority_spec(binding.spec_path)
    authority.verify_authority_spec_identity(repo_root, spec, binding.identity)
    return spec


def _launch_record_mismatch(route: dict[str, Any], spec: Any, *, wave_id: str) -> str:
    """Return how the routing record and the launch spec are not one launch of the wave, or "".

    This is the one comparison of wave and packet that both the post-reentry
    retry and the Tier-3 repair list make: the spec and the routing record
    name ``wave_id``, the wave that recovery runs for, and the routing record
    names the spec's packet. The checks run in that order, and a later one
    runs only when the earlier ones pass.
    """
    if spec.wave_id != wave_id:
        return f"candidate authority spec belongs to wave {spec.wave_id!r}, not {wave_id!r}"
    route_wave = normalize_wave_id(str(route.get("wave_name") or route.get("wave_id") or ""))
    if route_wave != wave_id:
        return f"candidate authority routing record names wave {route_wave!r}, not {wave_id!r}"
    route_packet = _routing_plan_path(route)
    if route_packet != spec.plan_path:
        return (
            f"candidate authority routing record names packet {route_packet!r}, "
            f"not the spec's packet {spec.plan_path!r}"
        )
    return ""


def _prepare_post_reentry_candidate_authority(
    repo_root: Path,
    *,
    wave_id: str,
    plan_path: str,
    result_payload: dict[str, Any],
) -> tuple[dict[str, Any], str | None, list[str] | None]:
    """Bind the retry to selected launch truth and verify its rebuilt receipt."""
    route, carried, binding = _candidate_authority_launch_binding(repo_root, wave_id=wave_id)
    if binding is None:
        return carried, None, None

    with _landed_post_reentry_authority() as authority:
        spec = _load_launch_bound_spec(authority, repo_root, binding)
        # The retry's own packet, then the comparison the repair list shares.
        if spec.plan_path != plan_path or _launch_record_mismatch(route, spec, wave_id=wave_id):
            raise ValueError("candidate authority wave/packet does not match the recovery route")
        authority.guard_candidate_scope_before_mutation(repo_root, spec)
        task_id = _post_reentry_resume_task_id(
            repo_root, result_payload, plan_path,
            phase_b_readers=authority.recovery_phase_b_readers,
        )
        scope_files = _post_reentry_scope_files(
            repo_root, result_payload, plan_path,
            phase_b_readers=authority.recovery_phase_b_readers,
        )
        recovery_spec = authority.CandidateAuthoritySpec.from_mapping({
            **spec.to_dict(), "phase": "phase_b", "review_round": "recovery-post-reentry",
        })
        # Authorized edits can stale an earlier receipt. Rebuild from the
        # verified launch spec and re-check the actual current index; no receipt
        # or authority object supplied in the failing result is a trust source.
        receipt = authority.prepare_candidate_authority(
            repo_root, recovery_spec, bus_dir=_active_bus_dir(),
        )
        authority.verify_current_receipt(
            repo_root, Path(receipt["receipt_path"]), trusted_spec=recovery_spec,
            phase="phase_b", review_round="recovery-post-reentry",
        )
    carried["candidate_authority_required"] = binding.required
    return carried, task_id, scope_files


class _RepairList(NamedTuple):
    """The wave's launch-bound candidate allowlist as Tier-3 repairs see it.

    ``state`` is ``absent`` for a wave without a list (the legacy launch
    state), ``bound`` when the list was read and verified, and ``unreadable``
    for every other state; ``error`` then says why.
    """

    state: str
    paths: frozenset[str] = frozenset()
    error: str = ""


def _unresolved_launch_entry(path: Path) -> Path | None:
    """Return the entry that keeps a launch entry from resolving, or None.

    None means ``path`` resolves, or is missing: ``lstat`` finds no directory
    entry for it, and its parent is a directory or is missing in turn.
    ``Path.exists()`` alone follows links and so reads a dangling link as
    missing; here the entry found instead, ``path`` itself or a link above it,
    is returned. An ``lstat`` error other than "no such entry" raises.
    """
    if path.exists():
        return None
    entry = path
    while True:
        try:
            os.lstat(entry)
        except FileNotFoundError:
            parent = entry.parent
            if parent == entry or parent.is_dir():
                return None
            entry = parent
            continue
        return entry


def _load_repair_list(repo_root: Path, wave_id: str) -> _RepairList:
    """Read the wave's launch-bound candidate allowlist for Tier-3 repairs.

    Binding is decided as for the post-reentry retry: only from the selected
    routing record and the wave's launch spec. Before that, each of the two
    launch entries must resolve or be missing; one that is present but does
    not resolve, such as a dangling link, makes the list unreadable, never
    absent. The spec is read and verified by the running executor checkout's
    landed authority, so candidate Python cannot widen it, and no receipt is
    prepared. The list is read only when the routing record and the spec pass
    the retry's comparison of wave and packet; any other launch record makes
    it unreadable.
    """
    wave = normalize_wave_id(wave_id)
    try:
        for name, path in (
            ("routing record", _bus_path(repo_root, "meta", "post_merge_routing.json")),
            ("launch spec", _launch_spec_path(repo_root, wave)),
        ):
            entry = _unresolved_launch_entry(path)
            if entry is not None:
                raise ValueError(
                    f"the wave's {name} does not load: {entry} is present but does not resolve"
                )
        route, _carried, binding = _candidate_authority_launch_binding(repo_root, wave_id=wave)
        if binding is None:
            return _RepairList("absent")
        with _landed_post_reentry_authority() as authority:
            spec = _load_launch_bound_spec(authority, repo_root, binding)
        mismatch = _launch_record_mismatch(route, spec, wave_id=wave)
        if mismatch:
            raise ValueError(mismatch)
        return _RepairList("bound", frozenset(spec.candidate_allowlist))
    except Exception as exc:  # every state that does not verify refuses repairs
        return _RepairList("unreadable", error=f"{type(exc).__name__}: {exc}")


def _repair_target_file(repo_root: Path, raw_path: Any) -> str | None:
    """Return the repo-relative file a repair path names, or None.

    The path resolves exactly as the edit appliers resolve it, so a path
    through the repository's ``tests/`` or ``tools/`` link names the file
    under ``mu/``. A path that is not a string or that does not name a file
    inside the repository gives None.
    """
    if not isinstance(raw_path, str):
        return None
    try:
        relative = (repo_root / raw_path).resolve().relative_to(repo_root.resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    rel_path = relative.as_posix()
    return None if rel_path in ("", ".") else rel_path


def _edit_plan_paths(commands: Any) -> list[Any]:
    """Return the file path of each structured edit a plan would apply."""
    if not isinstance(commands, list):
        return []
    return [edit.get("file_path", "") for edit in commands if isinstance(edit, dict)]


def _off_list_reason(repo_root: Path, repair_list: _RepairList, raw_paths: list[Any]) -> str:
    """Name each of ``raw_paths`` whose file is not on the bound list, or return ""."""
    outside: list[str] = []
    for raw_path in raw_paths:
        target = _repair_target_file(repo_root, raw_path)
        if target is not None and target in repair_list.paths:
            continue
        if target is None:
            outside.append(f"{raw_path!r} (not a file in the repository)")
        elif target != raw_path:
            outside.append(f"{raw_path!r} (the file {target!r})")
        else:
            outside.append(repr(raw_path))
    if not outside:
        return ""
    return (
        "it names files outside the wave's candidate allowlist, which the wave "
        f"cannot commit: {', '.join(outside)}"
    )


def _repair_list_refusal(
    repo_root: Path,
    repair_list: _RepairList,
    raw_paths: list[Any],
    *,
    repair: str,
) -> str:
    """Return why a repair that changes ``raw_paths`` is refused, or "" to run it.

    A wave without a list runs as before. An unreadable list refuses every
    repair. A bound list refuses the whole plan when any file it would change
    or create is not on the list, and the reason names each such file.
    """
    if repair_list.state == "absent":
        return ""
    if repair_list.state != "bound":
        return (
            f"{repair} refused before any change: the wave's candidate allowlist "
            f"cannot be read ({repair_list.error})"
        )
    reason = _off_list_reason(repo_root, repair_list, raw_paths)
    return f"{repair} refused before any change: {reason}" if reason else ""


def _delegate_repair_list_refusal(
    repo_root: Path,
    repair_list: _RepairList,
    files_in_scope: list[Any],
) -> str:
    """Refuse a delegated plan that names files by wildcard or off the list.

    Both reasons are collected before the refusal is returned, so a plan with
    both names each wildcard entry and each named file outside the list.
    """
    if repair_list.state != "bound":
        return _repair_list_refusal(
            repo_root, repair_list, list(files_in_scope), repair="delegate_implementer",
        )
    wildcards = [path for path in files_in_scope if isinstance(path, str) and _has_hybrid_glob_meta(path)]
    reasons = [
        "a delegated plan must name each file one by one; wildcard entries: "
        + ", ".join(repr(path) for path in wildcards)
    ] if wildcards else []
    off_list = _off_list_reason(
        repo_root, repair_list, [path for path in files_in_scope if path not in wildcards],
    )
    if off_list:
        reasons.append(off_list)
    if not reasons:
        return ""
    return "delegate_implementer refused before any change: " + "; and ".join(reasons)


def _delegate_plan_files(response: Any) -> list[Any]:
    """Return each file a delegated plan names, normalized where it can be.

    The list check reads every delegated plan, also one that the delegate
    contract refuses, so its refusal names each file off the list whatever
    else the plan breaks. For a plan the contract admits this is exactly the
    contract's normalized ``files_in_scope``.
    """
    commands = response.get("commands") if isinstance(response, dict) else None
    files: list[Any] = []
    for command in commands if isinstance(commands, list) else []:
        entries = command.get("files_in_scope") if isinstance(command, dict) else None
        files.extend(
            _normalize_hybrid_repo_relative(entry) or entry
            for entry in (entries if isinstance(entries, list) else [])
        )
    return files


def _delegate_refusal(list_refusal: str, detail: str) -> dict[str, Any]:
    """Return a delegated plan's refusal; the list's reason, if any, comes first."""
    if not list_refusal:
        return {"ok": False, "detail": detail, "result_update": None}
    return {
        "ok": False,
        "detail": f"{list_refusal}; and {detail}" if detail else list_refusal,
        "result_update": None,
        "repair_list_refused": True,
    }


def _repair_list_prompt_section(repair_list: _RepairList | None, prior_refusal: str) -> str:
    """State the wave's list, or that it cannot be read, for the recovery agent."""
    if repair_list is None or repair_list.state == "absent":
        return ""
    if repair_list.state == "bound":
        lines = [
            "Candidate allowlist (launch-bound for this wave):",
            *[f"- {path}" for path in sorted(repair_list.paths)],
            'An "edit" or "delegate_implementer" repair may change or create only '
            "files on this list; the wave cannot commit a change outside it.",
            "A plan naming any other file is refused as a whole before anything runs.",
            "A path through the repository's tests/ or tools/ link names the file under mu/.",
            'A "delegate_implementer" plan must name each file one by one, by its path under mu/ '
            "or reports/ and not through that link; a wildcard is refused.",
        ]
    else:
        lines = [
            "Candidate allowlist: the wave's launch-bound list cannot be read "
            f"({repair_list.error}).",
            'Recovery refuses every "edit" and "delegate_implementer" repair while '
            "the list cannot be read.",
        ]
    if prior_refusal:
        lines.append(f"The previous iteration's repair was refused: {prior_refusal}")
    return "\n".join(lines)


def fix_post_reentry_needs_phase_b(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Resume the deterministic Phase B re-entry path after a post-reentry veto."""
    result = kw.get("result", {})
    result_payload = _merge_result_candidates(result)
    plan_path = _extract_plan_path(result_payload)
    if not plan_path:
        return _fix_result(
            False,
            "missing_plan_path",
            "post-reentry NEEDS_PHASE_B result missing plan_path",
        )

    # Prefer the recovery-supplied wave_id: attempt_recovery passes the dispatcher's
    # normalized routing wave_id as the `wave_id` kwarg, and Phase B mints its resume
    # handoff wave_id from the plan packet's declared `Wave ID:` -- the SAME
    # single-date value the routing wave_id carries.  Deriving the seed/retry_record
    # wave_id from kw["wave_id"] keeps the dispatcher's
    # _validate_phase_b_handoff_identity check matching on resume.
    # Path(plan_path).stem is a LAST-RESORT fallback only: control-plane packets are
    # named "<wave_id>_<date>.md", so the stem DOUBLES the date
    # (e.g. ...-2026-06-10-2026-06-10) and mismatches the single-date handoff
    # wave_id, fail-closing the resume (bridge round 3 finding -- this ignored the
    # kw and fell straight to the doubled stem).  The real Phase B post_reentry
    # result sets status/step/plan_path but NOT wave_id, so result_payload's wave_id
    # is normally absent and only kw["wave_id"] is authoritative.
    recovery_wave_id = str(kw.get("wave_id") or "").strip()
    wave_hint = str(
        recovery_wave_id
        or result_payload.get("wave_id")
        or Path(plan_path).stem
        or "wave-unknown"
    ).strip()
    bridge_rounds_raw = result_payload.get("bridge_rounds", 0)
    try:
        bridge_rounds = int(bridge_rounds_raw or 0)
    except (TypeError, ValueError):
        bridge_rounds = 0

    try:
        carried_authority, authority_task_id, authority_scope_files = (
            _prepare_post_reentry_candidate_authority(
                repo_root, wave_id=normalize_wave_id(wave_hint),
                plan_path=plan_path, result_payload=result_payload,
            )
        )
    except Exception as exc:
        return _fix_result(
            False, "candidate_authority_reentry_failed",
            f"cannot authorize post-reentry retry: {exc}",
        )

    findings = str(
        result_payload.get("pre_commit_summary")
        or _summarize_result_reason(result_payload)
        or _summarize_result_reason(result)
        or "Fix required"
    ).strip()

    # A post-reentry supervisor veto starts a fresh bounded re-entry cycle; the
    # exhausted prior bridge count is diagnostic evidence, not the resume cursor.
    resume_state: dict[str, Any] = {
        "plan_path": plan_path,
        "completed_step": "needs_phase_b_reentry",
        "wave_id": normalize_wave_id(wave_hint),
        "bridge_rounds": 0,
        "post_reentry_prior_bridge_rounds": bridge_rounds,
        "reentry_findings": findings,
    }
    scope_files = (
        authority_scope_files if authority_scope_files is not None
        else _post_reentry_scope_files(repo_root, result_payload, plan_path)
    )
    scope_fingerprint = str(result_payload.get("bridge_scope_fingerprint") or "").strip()
    if not scope_fingerprint:
        scope_fingerprint = _bridge_scope_fingerprint_for_files(repo_root, scope_files)
    resume_state["bridge_scope_fingerprint"] = scope_fingerprint
    if scope_files:
        resume_state["changed_files"] = scope_files

    for list_key in ("implementer_changed", "executor_created", "baseline_wave_files"):
        list_value = _coerce_string_list(result_payload.get(list_key))
        if list_value:
            resume_state[list_key] = list_value
    if scope_files and not resume_state.get("baseline_wave_files"):
        resume_state["baseline_wave_files"] = scope_files
    all_non_blocking = result_payload.get("all_non_blocking")
    if isinstance(all_non_blocking, list):
        resume_state["all_non_blocking"] = all_non_blocking
    finding_history = result_payload.get("finding_history")
    if isinstance(finding_history, dict):
        resume_state["finding_history"] = finding_history

    deferred_packet_path = str(result_payload.get("deferred_packet_path") or "").strip()
    if deferred_packet_path:
        resume_state["deferred_packet_path"] = deferred_packet_path

    state_path = _bus_path(repo_root, "executors", "phase_b_state.json")
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(resume_state, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        return _fix_result(
            False,
            "phase_b_state_write_failed",
            f"could not seed {state_path}: {exc}",
        )

    # Route the dispatcher retry to RESUME Phase B from the state just seeded
    # instead of a disproportionate full ROUTE_PHASE_A re-run.  The dispatcher's
    # _recovered_retry_record consumes result["retry_record"] in both
    # post-recovery routing paths and the preserved phase_b_state.json drives the
    # resume; without an explicit ROUTE_PHASE_B record the dispatcher falls back
    # to re-running Phase A and discards this seeded re-entry.  Mirrors the proven
    # retry_record channel fix_handoff_receipt_builder_refresh already uses (this
    # mutates the caller's result, which attempt_recovery passes by reference).
    resume_wave_id = resume_state["wave_id"]
    retry_record: dict[str, Any] = {
        **carried_authority,
        "decision": "ROUTE_PHASE_B",
        "wave_name": resume_wave_id,
        "summary": "Resume Phase B NEEDS_PHASE_B re-entry from recovery-seeded state",
        "tracked_packet": plan_path,
        "plan_path": plan_path,
        "next_candidates": [
            {
                "candidate": resume_wave_id,
                "bounded": True,
                "tracked_packet": plan_path,
            }
        ],
    }
    # Carry the wave's task_id so the dispatcher's post-resume handoff-identity
    # check (executor_dispatch._validate_phase_b_handoff_identity) matches the
    # task_id Phase B injects into the resumed handoff.  Omitting it makes the
    # in-memory record compare expected=None against the handoff's real task_id
    # and the commit chain is rejected fail-closed (bridge round 2 finding).
    resume_task_id = (
        authority_task_id if authority_task_id is not None
        else _post_reentry_resume_task_id(repo_root, result_payload, plan_path)
    )
    if resume_task_id:
        retry_record["task_id"] = resume_task_id
    # Carry the dispatcher's freshness identity (state_sha) so the resumed
    # ROUTE_PHASE_B record passes validate_routing_record_freshness under the
    # DEFAULT (skip_freshness=False) dispatch and actually reaches
    # phase_b_executor.  Without it the live retry is rejected as
    # "Routing record has no state_sha" before Phase B and the seeded re-entry
    # collapses into a full ROUTE_PHASE_A re-run (bridge round 4 finding).
    resume_state_sha = _post_reentry_resume_state_sha(repo_root)
    if resume_state_sha:
        retry_record["state_sha"] = resume_state_sha
    result["retry_record"] = retry_record

    return _fix_result(
        True,
        "resume_phase_b_reentry",
        f"seeded {state_path} so dispatcher retry resumes NEEDS_PHASE_B re-entry for {plan_path}",
    )


def _write_recovery_deferred_non_blocking_packet(
    repo_root: Path,
    wave_id: str,
    non_blocking_findings: list[dict[str, Any]],
) -> Path:
    """Write a deferred non-blocking findings packet (recovery-gate side).

    Mirrors phase_b_executor._write_deferred_non_blocking_packet's canonical
    location + format so the deferred GO findings land in the SAME lane the
    normal Phase B deferral uses:
    reports/deferred/non_blocking/<wave>_bridge_nonblockers.md.
    """
    deferred_dir = repo_root / "reports" / "deferred" / "non_blocking"
    deferred_dir.mkdir(parents=True, exist_ok=True)
    safe_wave = normalize_wave_id(wave_id) or "wave-unknown"
    packet_path = deferred_dir / f"{safe_wave}_bridge_nonblockers.md"
    lines = [
        f"# Deferred Non-Blocking Findings: {wave_id}",
        "",
        f"Wave: {wave_id}",
        "Status: DEFERRED_NON_BLOCKING",
        (
            "Filed by recovery_gate: bridge decision GO carried only findings "
            "the shared disposition contract classified as deferrable -- filed "
            "so the GO'd wave proceeds to commit instead of stranding in "
            "tier-3 recovery."
        ),
        f"{len(non_blocking_findings)} finding(s).",
        "",
    ]
    for i, finding in enumerate(non_blocking_findings, 1):
        if not isinstance(finding, dict):
            continue
        lines.append(f"## {i}. {finding.get('title', 'Untitled')}")
        lines.append(f"- **Class:** {finding.get('class', 'unknown')}")
        lines.append(f"- **Severity:** {finding.get('severity', 'unknown')}")
        lines.append(f"- **File:** {finding.get('file', 'unknown')}")
        lines.append("- **Disposition:** non_blocking")
        lines.append("")
    packet_path.write_text("\n".join(lines), encoding="utf-8")
    return packet_path


def fix_bridge_go_deferrable_findings(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Defer a GO round's explicitly or implicitly deferrable findings.

    A bridge round the supervisor decided GO, carrying ONLY findings accepted by
    the shared deferrability predicate, must proceed to commit rather than strand
    in tier-3 recovery. Explicit blockers, invalid dispositions,
    absent-disposition severity-floor blockers, and exact mandatory-evidence
    promotions never reach the rewrite below. Accepted findings are filed under
    reports/deferred/non_blocking/ and carried through the proven Phase B resume
    channel.
    """
    result = kw.get("result", {})
    if not isinstance(result, dict):
        return _fix_result(False, "result_not_a_dict", "recovery result was not a dict")
    wave_id = str(kw.get("wave_id") or "").strip()
    decision, findings = _bridge_decision_and_findings(result)
    # Fail-closed re-confirmation of the classification guard's contract: never
    # defer unless this really is a GO round whose findings are ALL deferrable.
    # Protects against a stale/learned route landing any structured or promoted
    # blocker here.
    if not _is_bridge_go_with_only_deferrable_findings(decision, findings):
        return _fix_result(
            False,
            "not_a_deferrable_go_round",
            "result is not a bridge GO with only deferrable findings",
        )

    deferrable = [
        {**finding, "disposition": "non_blocking"}
        for finding in findings
        if isinstance(finding, dict)
    ]
    try:
        packet_path = _write_recovery_deferred_non_blocking_packet(
            repo_root, wave_id, deferrable
        )
        packet_rel = packet_path.relative_to(repo_root).as_posix()
    except (OSError, ValueError) as exc:
        return _fix_result(
            False,
            "deferred_packet_write_failed",
            f"could not file deferred non-blockers: {exc}",
        )

    # Carry the deferred findings forward as non-blockers so the Phase B resume
    # treats them as already-deferred. They survive phase_b's convergence
    # re-check (_blocking_findings_in_deferred_convergence): an explicit
    # non_blocking disposition stays non_blocking at every severity.
    # _merge_result_candidates
    # reads the top-level result, so the resume seed below copies this list into
    # phase_b_state.json's all_non_blocking.
    existing = result.get("all_non_blocking")
    merged = list(existing) if isinstance(existing, list) else []
    merged.extend(deferrable)
    result["all_non_blocking"] = merged
    result["deferred_packet_path"] = packet_rel

    # Reuse the proven NEEDS_PHASE_B resume channel to seed phase_b_state.json +
    # the ROUTE_PHASE_B retry_record (task_id / state_sha / scope fingerprint).
    # It copies the result's all_non_blocking into the resume state, so the
    # re-dispatched Phase B resumes with the GO findings already deferred.
    resume = fix_post_reentry_needs_phase_b(repo_root, **kw)
    if resume.get("fixed"):
        detail = (
            f"deferred {len(deferrable)} GO non-blocker(s) to {packet_rel}; "
            "seeded Phase B resume so the GO'd wave proceeds to commit"
        )
    else:
        # No resolvable plan_path to seed a resume -- the deferral is still filed
        # and recorded, and the wave leaves the tier-3 strand path. The
        # dispatcher re-dispatch carries the deferred packet + all_non_blocking.
        detail = (
            f"deferred {len(deferrable)} GO non-blocker(s) to {packet_rel}; "
            f"no resume seed ({resume.get('action', 'unknown')})"
        )
    return _fix_result(True, "deferred_go_findings_and_proceed", detail)


def _phase_b_plan_required_path(result: dict[str, Any]) -> str:
    plan_path = str(result.get("plan_path") or "").strip()
    if plan_path:
        return plan_path

    candidates = [
        _summarize_result_reason(result),
        str(result.get("stdout") or ""),
        str(result.get("stderr") or ""),
        _summarize_json_value(_parse_json_object(result.get("stdout", ""))),
        _summarize_json_value(_parse_json_object(result.get("stderr", ""))),
    ]
    for text in candidates:
        match = re.search(r"\bUse\s+--plan\s+([^\s]+)", text or "", flags=re.IGNORECASE)
        if match:
            return match.group(1).strip().rstrip(".,;:")
    return ""


def fix_phase_b_plan_required(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Let dispatcher retry Phase B with --plan after a planless tracked-packet stop."""
    result = kw.get("result", {})
    plan_path = _phase_b_plan_required_path(result)
    if not plan_path:
        try:
            plan_path = _routing_plan_path(
                _resolve_routing_record(repo_root, _active_bus_dir())
            )
        except Exception:
            plan_path = ""
    if not plan_path:
        return _fix_result(
            False,
            "missing_plan_path",
            "phase_b plan-required recovery could not resolve a tracked packet path",
        )
    resolved = repo_root / plan_path
    if not resolved.exists():
        return _fix_result(
            False,
            "missing_plan_file",
            f"tracked packet {plan_path} does not exist for dispatcher retry",
        )
    recovery_wave_raw = str(kw.get("wave_id") or "").strip()
    recovery_wave = normalize_wave_id(recovery_wave_raw) if recovery_wave_raw else ""
    if not recovery_wave or recovery_wave == "wave-unknown":
        plan_wave = normalize_wave_id(Path(plan_path).stem)
        if plan_wave != "wave-unknown":
            recovery_wave = plan_wave
    if not recovery_wave or recovery_wave == "wave-unknown":
        os.environ.pop(PHASE_B_RECOVERY_PLAN_ENV, None)
        os.environ.pop(PHASE_B_RECOVERY_PLAN_WAVE_ENV, None)
        return _fix_result(
            False,
            "missing_wave_id",
            "phase_b plan-required recovery could not bind retry to a real wave_id",
        )
    os.environ[PHASE_B_RECOVERY_PLAN_ENV] = plan_path
    os.environ[PHASE_B_RECOVERY_PLAN_WAVE_ENV] = recovery_wave
    return _fix_result(
        True,
        "retry_phase_b_with_plan",
        f"dispatcher retry will relaunch Phase B with --plan {plan_path}",
    )


def fix_phase_b_wave_class_package_gap(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Retry a Phase B package-truth failure only after source support exists."""
    phase_b_path = repo_root / "mu" / "tools" / "executors" / "phase_b_executor.py"
    meta_path = repo_root / "mu" / "tools" / "agents" / "meta_bridge_supervisor.py"
    result = kw.get("result", {})
    try:
        phase_b_text = phase_b_path.read_text(encoding="utf-8")
        meta_text = meta_path.read_text(encoding="utf-8")
    except OSError as exc:
        return _fix_result(
            False,
            "wave_class_package_source_missing",
            f"could not verify Phase B wave_class propagation source: {exc}",
        )

    phase_b_ready = all(
        snippet in phase_b_text
        for snippet in (
            '"wave_class": wave_class',
            "_resolve_phase_b_wave_class",
            "_parse_plan_wave_class",
            "_collect_commit_bound_files",
            "_collect_fenced_dirty_files",
        )
    )
    result_candidates = _extract_result_candidates(result) if isinstance(result, dict) else []
    result_signal = " ".join(
        part
        for part in (
            _summarize_result_reason(result) if isinstance(result, dict) else "",
            *(_summarize_json_value(candidate) for candidate in result_candidates),
        )
        if part
    ).lower()
    needs_structural_override_filter = (
        "founder_override_token requires wave_class" in result_signal
    )
    phase_b_structural_override_ready = all(
        snippet in phase_b_text
        for snippet in (
            "_supervisor_package_founder_override_token",
            "pre_supervisor_raw_founder_override_token",
            "reentry_pre_supervisor_raw_founder_override_token",
        )
    )
    meta_ready = (
        '"--wave-class"' in meta_text
        and '"--wave-id"' in meta_text
        and "enforce_l4_execution_contract.py" in meta_text
    )
    if (
        not (phase_b_ready and meta_ready)
        or (needs_structural_override_filter and not phase_b_structural_override_ready)
    ):
        return _fix_result(
            False,
            "wave_class_package_fix_missing",
            "Phase B/meta-bridge source does not yet propagate package wave_class, "
            "commit-bound staged scope, wave_id, and structural override-token suppression "
            "into the supervisor gates",
        )
    if needs_structural_override_filter:
        return _fix_result(
            True,
            "retry_phase_b_after_structural_override_package_fix",
            "Phase B now suppresses founder_override_token for L4_STRUCTURAL supervisor packages; retry Phase B",
        )
    return _fix_result(
        True,
        "retry_phase_b_after_wave_class_package_fix",
        "Phase B/meta-bridge source now propagates package wave_class, commit-bound staged scope, and wave_id; retry Phase B",
    )


def fix_commit_supervisor_structural_override_package_gap(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Retry commit supervisor after structural packages stop carrying override tokens."""
    package_path = repo_root / ".scratch" / "auto_supervisor_package.json"
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _fix_result(
            False,
            "commit_supervisor_package_missing",
            f"could not inspect failed commit supervisor package at {package_path}: {exc}",
        )
    if (
        str(package.get("wave_class") or "").strip() != "L4_STRUCTURAL"
        or not str(package.get("founder_override_token") or "").strip()
    ):
        return _fix_result(
            False,
            "commit_supervisor_package_not_structural_override_gap",
            "failed commit supervisor package does not show L4_STRUCTURAL plus a non-empty founder_override_token",
        )

    commit_path = repo_root / "mu" / "tools" / "executors" / "commit_executor.py"
    try:
        commit_text = commit_path.read_text(encoding="utf-8")
    except OSError as exc:
        return _fix_result(
            False,
            "commit_executor_source_missing",
            f"could not verify commit_executor source: {exc}",
        )
    source_ready = all(
        snippet in commit_text
        for snippet in (
            "_wave_class_allows_founder_override",
            "supervisor_founder_override_token",
            '"founder_override_token": supervisor_founder_override_token',
        )
    )
    if not source_ready:
        return _fix_result(
            False,
            "structural_override_package_fix_missing",
            "commit_executor does not yet suppress founder_override_token for L4_STRUCTURAL supervisor packages",
        )
    return _fix_result(
        True,
        "retry_commit_after_structural_override_package_fix",
        "commit_executor now suppresses founder_override_token for L4_STRUCTURAL supervisor packages; retry commit path",
    )


def fix_phase_b_l4_structural_tracker_note_gap(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Retry Phase B after its structural tracker-note generator is contract-complete."""
    phase_b_path = repo_root / "mu" / "tools" / "executors" / "phase_b_executor.py"
    try:
        phase_b_text = phase_b_path.read_text(encoding="utf-8")
    except OSError as exc:
        return _fix_result(
            False,
            "phase_b_source_missing",
            f"could not verify Phase B tracker-note source: {exc}",
        )
    required_snippets = (
        "_infer_structural_workload_target",
        "_summarize_structural_artifacts",
        "_build_structural_post_gate_sweep",
        '"host_semantics_delta_before"',
        '"host_semantics_delta_after"',
        '"structural_artifact_ref"',
        '"workload_target"',
    )
    if not all(snippet in phase_b_text for snippet in required_snippets):
        return _fix_result(
            False,
            "l4_structural_tracker_note_fix_missing",
            "Phase B tracker-note generator does not yet emit complete L4_STRUCTURAL proof fields",
        )
    return _fix_result(
        True,
        "retry_phase_b_after_l4_structural_tracker_note_fix",
        "Phase B tracker-note generator now emits L4_STRUCTURAL host semantics, structural artifact, "
        "workload target, and non-gate sweep fields; retry Phase B",
    )


def _resolve_active_recovery_wave_id(result: dict[str, Any], wave_id: Any) -> str:
    candidates: list[Any] = [wave_id]
    for candidate in _extract_result_candidates(result):
        candidates.append(candidate.get("wave_id"))
        candidates.append(candidate.get("wave_name"))
    for raw in candidates:
        normalized = normalize_wave_id(str(raw or "").strip())
        if normalized and normalized != "wave-unknown":
            return normalized
    return ""


def _tracker_wave_token(line: str) -> str:
    match = _TASKS_TRACKER_WAVE_RE.match(line)
    if not match:
        return ""
    fields = [part.strip() for part in match.group("meta").split(",")]
    if len(fields) < 2:
        return ""
    token = fields[1].strip().strip("`'\"")
    normalized = normalize_wave_id(token)
    return "" if normalized == "wave-unknown" else normalized


def _parse_staged_tasks_tracker_additions(
    diff_text: str,
    active_wave_id: str,
) -> tuple[list[_TasksTrackerAddition], list[str]]:
    removals: list[_TasksTrackerAddition] = []
    errors: list[str] = []
    current_new_line: int | None = None
    current_old_count = 0
    current_hunk_has_deletion = False
    current_hunk_removals: list[_TasksTrackerAddition] = []

    def flush_hunk() -> None:
        nonlocal current_hunk_removals
        if current_hunk_removals and (current_hunk_has_deletion or current_old_count != 0):
            for removal in current_hunk_removals:
                errors.append(
                    "staged TASKS.md tracker addition at line "
                    f"{removal.line_number} is in a replacement/deletion hunk; "
                    "refusing to remove existing tracker history"
                )
        else:
            removals.extend(current_hunk_removals)
        current_hunk_removals = []

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("@@"):
            flush_hunk()
            match = _DIFF_HUNK_RE.match(raw_line)
            if not match:
                current_new_line = None
                current_old_count = 0
                current_hunk_has_deletion = False
                errors.append(f"could not parse TASKS.md staged diff hunk header: {raw_line}")
                continue
            current_new_line = int(match.group("start"))
            current_old_count = int(match.group("old_count") or "1")
            current_hunk_has_deletion = False
            continue
        if raw_line.startswith("+++ ") or raw_line.startswith("--- "):
            continue
        if raw_line.startswith("\\ No newline"):
            continue
        if raw_line.startswith("+"):
            added_text = raw_line[1:]
            line_number = current_new_line
            if current_new_line is not None:
                current_new_line += 1
            if not _TASKS_TRACKER_LINE_RE.match(added_text):
                continue
            if line_number is None:
                errors.append(
                    "staged TASKS.md tracker addition has no provable new-file line number"
                )
                continue
            tracker_wave = _tracker_wave_token(added_text)
            if not tracker_wave:
                errors.append(
                    f"staged TASKS.md tracker addition at line {line_number} lacks an explicit wave token"
                )
                continue
            if tracker_wave != active_wave_id:
                current_hunk_removals.append(
                    _TasksTrackerAddition(
                        line_number=line_number,
                        text=added_text,
                        wave_id=tracker_wave,
                    )
                )
            continue
        if raw_line.startswith("-"):
            current_hunk_has_deletion = True
            continue
        if current_new_line is not None:
            current_new_line += 1
    flush_hunk()
    return removals, errors


def fix_commit_supervisor_out_of_wave_tasks_tracker_note(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Remove only proven out-of-wave staged TASKS.md tracker additions.

    With ``detect_only=True`` the function performs the SAME staged-diff
    classification but makes NO changes (no TASKS.md rewrite, no restage, no
    Phase-B re-entry arming).  ``attempt_recovery`` uses this side-effect-free
    probe to decide -- BEFORE recovery-status framing and the attempt-budget
    exhaustion guard -- whether an incidental-text tracker-note classification
    is really a genuine NEEDS_PHASE_B no-op that must re-route to Phase B
    re-entry.  The default (``detect_only=False``) path is unchanged: a proven
    out-of-wave addition is removed+restaged exactly as before.
    """
    result = kw.get("result", {})
    if not isinstance(result, dict):
        result = {}
    detect_only = bool(kw.get("detect_only", False))
    authority, authority_error = _commit_supervisor_failure_context(result)
    if authority_error or authority is None:
        return _fix_result(False, "tracker_repair_not_authorized", "missing or conflicting supervisor failure authority")
    active_wave_id = _resolve_active_recovery_wave_id(authority, kw.get("wave_id"))
    if authority.get("wave_id") and normalize_wave_id(authority["wave_id"]) != active_wave_id:
        return _fix_result(False, "tracker_repair_not_authorized", "supervisor failure belongs to another recovery wave")
    if not active_wave_id:
        return _fix_result(
            False,
            "missing_active_wave_id",
            "out-of-wave TASKS.md tracker-note recovery could not resolve the active recovery wave_id",
        )

    tasks_path = repo_root / "TASKS.md"
    if not tasks_path.exists():
        return _fix_result(False, "tasks_missing", "TASKS.md is missing")

    unstaged = subprocess.run(
        ["git", "diff", "--quiet", "--", "TASKS.md"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if unstaged.returncode == 1:
        return _fix_result(
            False,
            "unstaged_tasks_changes",
            "TASKS.md has unstaged changes; refusing deterministic staged-diff repair",
        )
    if unstaged.returncode != 0:
        return _fix_result(
            False,
            "tasks_unstaged_check_failed",
            f"could not check unstaged TASKS.md changes: {unstaged.stderr.strip()}",
        )

    diff = subprocess.run(
        ["git", "diff", "--cached", "--unified=0", "--", "TASKS.md"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if diff.returncode != 0:
        return _fix_result(
            False,
            "tasks_staged_diff_failed",
            f"could not inspect staged TASKS.md diff: {diff.stderr.strip()}",
        )
    removals, parse_errors = _parse_staged_tasks_tracker_additions(
        diff.stdout,
        active_wave_id,
    )
    if parse_errors:
        return _fix_result(False, "unproven_tasks_tracker_diff", "; ".join(parse_errors))
    if not removals:
        # Nothing to remove: the staged TASKS.md note is the correct same-wave
        # one (the favorable-NEEDS_PHASE_B case the classifier may still route
        # here). Instead of failing closed -- which wastes a full
        # Phase-A->B->commit cycle -- degrade to Phase-B re-entry through the
        # same proven resume channel fix_post_reentry_needs_phase_b uses, but
        # only when a re-entry target (plan_path) is resolvable from the same
        # result the classifier consumed. Without a target, re-entry cannot be
        # armed, so keep the explicit fail-closed no-op as the fallback.
        has_reentry_target = bool(_extract_plan_path(authority))
        if detect_only:
            # Side-effect-free probe outcome. Only the true no-op (no resolvable
            # re-entry target) is the strand attempt_recovery re-routes to
            # NEEDS_PHASE_B; the plan_path degrade is already a clean Phase-B
            # re-entry handled by the normal Tier 2 call, so it reports a
            # distinct, non-reroute action.
            return _fix_result(
                False,
                "no_out_of_wave_tasks_tracker_addition"
                if not has_reentry_target
                else "out_of_wave_tracker_reentry_degrade_pending",
                "detect-only probe: staged TASKS.md diff has no proven "
                "out-of-wave tracker-note additions"
                + (
                    ""
                    if not has_reentry_target
                    else "; plan_path re-entry target resolvable"
                ),
            )
        if has_reentry_target:
            # Forward the recovery-supplied wave_id so the degrade resume seeds the
            # SAME single-date wave_id the Tier-1 entry does -- the delegate would
            # otherwise fall back to the doubled-date plan stem (bridge round 3).
            return fix_post_reentry_needs_phase_b(
                repo_root, wave_id=kw.get("wave_id", ""), result=authority
            )
        return _fix_result(
            False,
            "no_out_of_wave_tasks_tracker_addition",
            "staged TASKS.md diff contains no proven out-of-wave tracker-note additions",
        )

    if not _looks_like_commit_supervisor_out_of_wave_tasks_tracker_note(result):
        return _fix_result(False, "tracker_repair_not_authorized", "current supervisor failure does not request tracker repair")

    if detect_only:
        # Proven out-of-wave additions exist -- the normal Tier 2 auto-fix will
        # remove+restage them; report removal-pending so attempt_recovery keeps
        # the tracker-note class (no re-route) WITHOUT performing the removal in
        # this probe.
        return _fix_result(
            False,
            "out_of_wave_tracker_removal_pending",
            f"detect-only probe: {len(removals)} proven out-of-wave staged "
            "TASKS.md tracker addition(s) pending removal",
        )

    lines = tasks_path.read_text(encoding="utf-8").splitlines(keepends=True)
    for removal in removals:
        if removal.line_number < 1 or removal.line_number > len(lines):
            return _fix_result(
                False,
                "tasks_tracker_line_number_unproven",
                f"staged TASKS.md tracker addition line {removal.line_number} is outside the working file",
            )
        working_text = lines[removal.line_number - 1].rstrip("\r\n")
        if working_text != removal.text:
            return _fix_result(
                False,
                "tasks_tracker_line_mismatch",
                f"working TASKS.md line {removal.line_number} no longer matches the staged tracker addition",
            )

    original_text = "".join(lines)
    removal_lines = {removal.line_number for removal in removals}
    repaired_text = "".join(
        line for line_number, line in enumerate(lines, start=1)
        if line_number not in removal_lines
    )
    tasks_path.write_text(repaired_text, encoding="utf-8")
    restage = subprocess.run(
        ["git", "add", "TASKS.md"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if restage.returncode != 0:
        tasks_path.write_text(original_text, encoding="utf-8")
        return _fix_result(
            False,
            "tasks_restage_failed",
            "git add TASKS.md failed after local rewrite; restored TASKS.md "
            f"to its pre-repair content: {restage.stderr.strip()}",
        )

    removed_waves = sorted({removal.wave_id for removal in removals})
    return _fix_result(
        True,
        "remove_out_of_wave_tasks_tracker_note",
        "removed "
        f"{len(removals)} out-of-wave staged TASKS.md tracker addition(s) "
        f"for {removed_waves}; active wave_id={active_wave_id}",
    )


_TIER1_FIXES: dict[FailureClass, Any] = {
    FailureClass.STALE_BRIDGE_LOCK: lambda root, **kw: fix_stale_bridge_lock(root),
    # STALE_GIT_INDEX_LOCK demoted to Tier 2: no sound ownership check exists
    # to prove the lock is stale vs held by a live git process. See Codex
    # review 2026-03-31 for the pgrep-evasion proof.
    FailureClass.STALE_EXECUTOR_STATE: lambda root, **kw: fix_stale_executor_state(
        root, wave_id=kw.get("wave_id", "")),
    FailureClass.STALE_CONTINUATION: lambda root, **kw: fix_stale_executor_state(
        root, wave_id=kw.get("wave_id", "")),
    FailureClass.MIXED_STAGING: lambda root, **kw: fix_mixed_staging(root),
    FailureClass.TRACKER_NOTE_CONTRACT: fix_tracker_note_contract,
    FailureClass.FEATURE_BRANCH_MISMATCH: fix_feature_branch_mismatch,
    FailureClass.MISSING_BRIDGE_CONFIG: lambda root, **kw: fix_missing_bridge_config(root),
    FailureClass.POST_REENTRY_NEEDS_PHASE_B: fix_post_reentry_needs_phase_b,
    FailureClass.PHASE_B_PLAN_REQUIRED: fix_phase_b_plan_required,
    FailureClass.MISSING_PHASE_A_LOCK: fix_missing_phase_a_lock,
    FailureClass.MISSING_PLAN_TASK_HEADER: fix_missing_plan_task_header,
    FailureClass.MISMATCHED_PLAN_TASK_HEADER: fix_mismatched_plan_task_header,
    FailureClass.PHASE_A_PLAN_NAME_NORMALIZATION: fix_phase_a_plan_name_normalization,
    FailureClass.PHASE_A_STRICT_L4_SCOPE_AUTHORITY: fix_phase_a_strict_l4_scope_authority,
    FailureClass.PHASE_A_PACKET_LINE_REF_CLEANUP: fix_phase_a_packet_line_ref_cleanup,
    FailureClass.STAGE_PATH_SYMLINK_ALIAS: fix_stage_path_symlink_alias,
    FailureClass.BRIDGE_GO_DEFERRABLE_FINDINGS: fix_bridge_go_deferrable_findings,
}


# ---------------------------------------------------------------------------
# Tier 2 auto-retry with adjustment (zero tokens)
# ---------------------------------------------------------------------------

_CONFIG_PATH_REL = Path("mu") / "tools" / "executors" / "executor_config.json"


def _load_config_timeouts(repo_root: Path) -> dict[str, Any]:
    """Load effective timeouts without mutating executor_config.json."""
    config_path = repo_root / _CONFIG_PATH_REL
    try:
        return dict(load_executor_config(repo_root).get("timeouts", {}))
    except Exception:
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            return cfg.get("timeouts", {})
        except (json.JSONDecodeError, OSError):
            return {}


def _load_config_bridge_turn_timeouts(repo_root: Path) -> dict[str, Any]:
    """Load effective bridge turn timeouts without mutating executor_config.json."""
    config_path = repo_root / _CONFIG_PATH_REL
    try:
        return dict(load_executor_config(repo_root).get("bridge_turn_timeouts", {}))
    except Exception:
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            return cfg.get("bridge_turn_timeouts", {})
        except (json.JSONDecodeError, OSError):
            return {}


def _probe_bridge_lock_unheld(lock_path: Path) -> bool:
    """Probe whether bridge.lock's flock is held by a live process.

    Returns True if the lock file does not exist or exists but no process
    holds the flock (safe to unlink).  Returns False if a live process
    holds the flock.

    **WARNING:** Do NOT use this function in a probe-then-act pattern
    (probe → unlink).  The gap between probe return and unlink is a TOCTOU
    window — another process can acquire the flock after the probe releases
    it, and unlinking a held flock creates a new inode (Bridge R3 Finding).
    Use ``_claim_and_remove_bridge_lock`` instead for atomic probe+remove.

    Probe pattern mirrors bridge_supervisor.py health-check (lines 2196-2199):
    non-blocking LOCK_EX succeeds iff no process holds the flock.
    """
    if not lock_path.exists():
        return True
    try:
        fd = os.open(str(lock_path), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
        except (IOError, OSError):
            # A live process holds the flock — NOT safe to unlink.
            return False
        finally:
            os.close(fd)
    except OSError:
        # File disappeared between exists() and open() — treat as unheld.
        return True


def _claim_and_remove_bridge_lock(lock_path: Path) -> bool:
    """Atomically probe and remove bridge.lock — closes the TOCTOU window.

    Opens the lock file, acquires LOCK_EX|LOCK_NB, and — while still holding
    the exclusive lock — verifies the path still refers to the same inode,
    then unlinks.  This eliminates the race window in the probe-then-unlink
    pattern (Bridge R3 Finding: between probe return and unlink, another
    process can acquire the flock on the same inode, and unlinking then
    creates a new inode that allows parallel bridge acquisition).

    Inode identity check: after acquiring LOCK_EX, ``fstat(fd)`` is compared
    with ``stat(lock_path)``.  If the inodes differ, the path was replaced
    between ``open()`` and ``flock()`` — we must NOT unlink the replacement
    (it may belong to a legitimate bridge supervisor).

    Returns True if the lock file was removed (or did not exist).
    Returns False if a live process holds the flock, or the path was replaced.
    """
    if not lock_path.exists():
        return True
    try:
        fd = os.open(str(lock_path), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # We hold the exclusive lock on this inode — no other process
            # can hold LOCK_EX on it concurrently.
            removed = False
            try:
                fd_stat = os.fstat(fd)
                path_stat = os.stat(str(lock_path))
                if (fd_stat.st_ino == path_stat.st_ino
                        and fd_stat.st_dev == path_stat.st_dev):
                    # Path still refers to the inode we locked — safe to unlink.
                    lock_path.unlink(missing_ok=True)
                    removed = True
                # else: path was replaced — do NOT unlink the replacement.
            except OSError:
                # Path disappeared after our open — already removed by someone.
                removed = True
            fcntl.flock(fd, fcntl.LOCK_UN)
            return removed
        except (IOError, OSError):
            # A live process holds the flock — NOT safe to remove.
            return False
        finally:
            os.close(fd)
    except OSError:
        # File disappeared between exists() and open() — treat as removed.
        return True


def fix_process_timeout(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Increase timeout by 50% (capped at 2x original) via env var override.

    Step-aware: reads the executor name from kw['result'] to target the
    correct timeout key (e.g. commit_executor, phase_a_executor).
    Falls back to 'phase_b_executor' if not available.

    The 2x cap is against the *original* baseline (before any recovery
    bumps), not the current effective timeout. Dispatcher leaves tracked
    executor_config.json read-only and propagates overrides through the
    environment; the effective config loader materializes the prior override
    so sequential recovery still increases from the last attempted value.

    Also clears the bridge lock when the bridge-owning executor
    (phase_b_executor) timed out AND the lock can be atomically claimed and
    removed — a timeout during a bridge review round leaves the lock held by
    a dead process, and the re-launched executor would immediately fail on
    the stale lock.  The lock is NOT cleared for other executors (e.g.
    commit_executor) because they do not own the bridge lock, and is NOT
    cleared even for phase_b_executor if a live process holds the flock.

    Bridge R3 fix: the lock is now claimed and removed atomically via
    ``_claim_and_remove_bridge_lock`` (LOCK_EX held across unlink + inode
    identity check).  The prior probe-then-unlink pattern had a TOCTOU
    window where another process could acquire the flock between the probe
    return and the unlink, creating a new inode at the same path and
    breaking mutual exclusion.
    """
    # An admitted invocation has an original clock and keyed allocation.
    # Increasing a scalar timeout here would mint time or change the wrong leaf.
    if "RCX_NATIVE_STAGE_BUDGET" in os.environ or "RCX_VALIDATION_SCHEDULE" in os.environ:
        return _fix_result(False, "validation_budget_hold",
                           "HOLD: admitted validation budgets cannot be reset or increased by recovery")
    timeouts = _load_config_timeouts(repo_root)
    bridge_turn_timeouts = _load_config_bridge_turn_timeouts(repo_root)
    # Determine which executor timed out from the result
    result = kw.get("result", {})
    executor = result.get("executor", "phase_b_executor")
    timeout_key = executor if executor in timeouts else "phase_b_executor"
    step = _effective_result_step(result).lower()
    bridge_turn_key = "phase_b" if step in ("bridge_subprocess", "reentry_bridge_subprocess") else ""

    # Clear stale bridge lock ONLY when the bridge-owning executor timed out.
    # phase_b_executor drives bridge review; its timeout leaves bridge.lock
    # held by a dead PID.  Other executors (commit_executor, phase_a_executor)
    # never hold the bridge lock, so clearing it would violate the
    # control-plane mutual-exclusion invariant.
    #
    # Bridge R3 fix: uses _claim_and_remove_bridge_lock for atomic
    # probe+remove (LOCK_EX held across unlink + inode identity check).
    # The prior probe-then-unlink pattern had a TOCTOU window.
    lock_path = _bus_path(repo_root, "bridge.lock")
    lock_cleared = False
    if executor == "phase_b_executor" and lock_path.exists():
        lock_cleared = _claim_and_remove_bridge_lock(lock_path)
    if bridge_turn_key:
        current = int(bridge_turn_timeouts.get(bridge_turn_key, 300))
        baseline_env_key = (
            f"RCX_RECOVERY_ORIGINAL_BRIDGE_TURN_TIMEOUT_{bridge_turn_key}"
        )
        stored_baseline = os.environ.get(baseline_env_key)
        if stored_baseline is not None:
            baseline = int(stored_baseline)
        else:
            baseline = current
            os.environ[baseline_env_key] = str(baseline)
        new_timeout = min(int(current * 1.5), baseline * 2)
        os.environ["RCX_RECOVERY_BRIDGE_TURN_TIMEOUT_OVERRIDE"] = str(new_timeout)
        os.environ["RCX_RECOVERY_BRIDGE_TURN_TIMEOUT_KEY"] = bridge_turn_key
        target_label = f"bridge_turn_timeouts.{bridge_turn_key}"
        override_label = "RCX_RECOVERY_BRIDGE_TURN_TIMEOUT_OVERRIDE"
    else:
        current = int(timeouts.get(timeout_key, 3600))
        # Track original baseline across sequential recoveries.  On the first
        # call the env var is absent so we seed it from the (still-original)
        # config value.  Subsequent calls read the stored original.
        baseline_env_key = f"RCX_RECOVERY_ORIGINAL_TIMEOUT_{timeout_key}"
        stored_baseline = os.environ.get(baseline_env_key)
        if stored_baseline is not None:
            baseline = int(stored_baseline)
        else:
            baseline = current
            os.environ[baseline_env_key] = str(baseline)
        new_timeout = min(int(current * 1.5), baseline * 2)
        os.environ["RCX_RECOVERY_TIMEOUT_OVERRIDE"] = str(new_timeout)
        os.environ["RCX_RECOVERY_TIMEOUT_KEY"] = timeout_key
        target_label = timeout_key
        override_label = "RCX_RECOVERY_TIMEOUT_OVERRIDE"
    lock_msg = " + bridge.lock cleared" if lock_cleared else ""
    return _fix_result(True, "increase_timeout",
                       f"timeout for {target_label} increased from {current}s "
                       f"to {new_timeout}s (capped at 2x original {baseline}s) "
                       f"via {override_label}{lock_msg}")


def fix_transient_kill(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """No-op fix — marks as retryable. Dispatcher already retries."""
    return _fix_result(True, "retryable",
                       "transient kill — safe to retry with same parameters")


def _rate_limit_now() -> datetime:
    """Return wall-clock now (naive local) for reset math. Patchable in tests."""
    return datetime.now()


def _rate_limit_sleep(seconds: float) -> None:
    """Perform the bounded back-off sleep. Patchable in tests to avoid real waits."""
    time.sleep(seconds)


def fix_transient_rate_limit(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Bounded, reset-aware back-off for a transient adapter rate/session limit.

    Unlike fix_transient_kill (a NO-OP that lets the dispatcher retry
    IMMEDIATELY), this performs a REAL WAIT before the retry: when the limit
    message carries a reset time (e.g. "resets 3:50am") it waits until that
    time, clamped to RATE_LIMIT_BACKOFF_MAX_S; otherwise it applies a fixed
    bounded back-off. The wait is realized HERE because the dispatcher's
    recovered->retry path continues immediately with no sleep, and it is ALWAYS
    bounded (hard cap — never an unbounded loop/sleep). The now/sleep seams are
    module-level so the regression asserts the back-off via an injected sleep,
    without a real multi-second wait.
    """
    result = kw.get("result")
    if not isinstance(result, dict):
        result = {}
    envelope_text = _rate_limit_envelope_text(result)
    now = _rate_limit_now()
    reset_dt = _parse_rate_limit_reset(envelope_text, now)
    delay_seconds = _compute_rate_limit_backoff_seconds(reset_dt, now)
    _rate_limit_sleep(delay_seconds)
    if reset_dt is not None:
        detail = (
            "transient adapter rate/session limit — waited "
            f"{delay_seconds:.0f}s (reset-aware, until ~{reset_dt.strftime('%H:%M')}, "
            f"capped at {RATE_LIMIT_BACKOFF_MAX_S:.0f}s) before retry"
        )
    else:
        detail = (
            "transient adapter rate/session limit — waited "
            f"{delay_seconds:.0f}s (fixed bounded back-off) before retry"
        )
    return _fix_result(True, "rate_limit_backoff", detail)


def fix_upstream_connectivity(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Mark external Codex/network failures as retryable without Tier 3."""
    os.environ["RCX_RECOVERY_UPSTREAM_CONNECTIVITY_RETRY"] = "1"
    return _fix_result(
        True,
        "retry_upstream_connectivity",
        "upstream Codex connectivity failed — retrying the failed pipeline step without invoking Tier 3 recovery",
    )


def fix_aggregation_hang(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Clear bridge lock (after flock probe) and mark stale bridge DB jobs as failed.

    Does NOT delete bridge.db — it is the shared job/transcript SQLite bus
    used by bridge_supervisor.py. Only the lock file is removed (atomically
    claimed and unlinked while LOCK_EX is held, with inode identity check)
    and in-progress/pending jobs for the CURRENT WAVE are marked as failed.
    Jobs belonging to other waves (identified by scope_hint) are untouched.

    Bridge R3 fix: uses _claim_and_remove_bridge_lock for atomic
    probe+remove.  The prior probe-then-unlink pattern had a TOCTOU window
    where another process could acquire the flock between the probe return
    and the unlink.
    """
    wave_id = kw.get("wave_id", "")
    cleared: list[str] = []
    # Clear bridge.lock — atomic claim+remove (LOCK_EX held across unlink).
    # Bridge R3 fix: closes the TOCTOU window from the prior
    # probe-then-unlink pattern.
    lock_path = _bus_path(repo_root, "bridge.lock")
    if lock_path.exists() and _claim_and_remove_bridge_lock(lock_path):
        cleared.append(str(lock_path.relative_to(repo_root)))
    # Mark stale/stuck jobs in bridge.db as failed (preserve the DB itself).
    # Wave-scoped: only mark jobs whose scope_hint matches this wave EXACTLY.
    # NULL/empty scope_hint rows are left untouched — they may belong to
    # other waves that didn't set scope_hint (Bridge R7 fix: NULL-scoped
    # rows must not be treated as current-wave work).
    bridge_db = _bus_path(repo_root, "bridge.db")
    if bridge_db.exists():
        try:
            conn = sqlite3.connect(str(bridge_db), timeout=5)
            try:
                if wave_id:
                    cursor = conn.execute(
                        "UPDATE jobs SET status = 'failed', "
                        "terminal_decision = 'recovery_aggregation_hang' "
                        "WHERE status IN ('pending', 'in_progress') "
                        "AND scope_hint = ?",
                        (wave_id,))
                else:
                    cursor = conn.execute(
                        "UPDATE jobs SET status = 'failed', "
                        "terminal_decision = 'recovery_aggregation_hang' "
                        "WHERE status IN ('pending', 'in_progress')")
                stale_count = cursor.rowcount
                conn.commit()
            finally:
                conn.close()
            if stale_count > 0:
                cleared.append(
                    f"bridge.db: marked {stale_count} stale job(s) as failed")
        except (sqlite3.Error, OSError):
            pass  # DB inaccessible — still safe to retry
    if not cleared:
        return _fix_result(True, "no_stale_state",
                           "no bridge state files to clear — safe to retry")
    return _fix_result(True, "clear_bridge_state",
                       f"cleared bridge state: {cleared}")


def fix_implementer_stale(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Increase stale timeout by 50% (capped at 2x original) via env var override."""
    timeouts = _load_config_timeouts(repo_root)
    timeout_key = "phase_b_implementer_stale"
    current = timeouts.get(timeout_key, 300)
    # Same original-baseline tracking as fix_process_timeout — prevent
    # compounding when the dispatcher writes bumped values to disk.
    baseline_env_key = f"RCX_RECOVERY_ORIGINAL_TIMEOUT_{timeout_key}"
    stored_baseline = os.environ.get(baseline_env_key)
    if stored_baseline is not None:
        baseline = int(stored_baseline)
    else:
        baseline = current
        os.environ[baseline_env_key] = str(baseline)
    new_timeout = min(int(current * 1.5), baseline * 2)
    os.environ["RCX_RECOVERY_STALE_TIMEOUT_OVERRIDE"] = str(new_timeout)
    return _fix_result(True, "increase_stale_timeout",
                       f"stale timeout increased from {current}s to {new_timeout}s "
                       f"(capped at 2x original {baseline}s) "
                       f"via RCX_RECOVERY_STALE_TIMEOUT_OVERRIDE")


def _extract_result_pr_number(result: dict[str, Any]) -> str:
    for candidate in (
        result,
        _parse_json_object(result.get("stdout", "")),
        _parse_json_object(result.get("stderr", "")),
    ):
        if not isinstance(candidate, dict):
            continue
        pr_number = candidate.get("pr_number")
        if isinstance(pr_number, (str, int)):
            normalized = str(pr_number).strip()
            if normalized:
                return normalized
    return ""


def fix_pr_merge_conflict(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Sync the feature branch with the PR base branch when mergeability drifted."""
    result = kw.get("result", {})
    pr_number = _extract_result_pr_number(result)
    if not pr_number:
        return _fix_result(False, "missing_pr_number", "could not determine PR number")

    try:
        status_proc = subprocess.run(
            ["git", "status", "--short"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "status_failed", f"git status failed: {exc}")
    if status_proc.returncode != 0:
        return _fix_result(False, "status_failed", f"git status returned {status_proc.returncode}")
    if status_proc.stdout.strip():
        return _fix_result(False, "dirty_worktree", "worktree is not clean enough for auto-sync")

    try:
        pr_view = subprocess.run(
            ["gh", "pr", "view", pr_number, "--json", "baseRefName,mergeStateStatus"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "pr_view_failed", f"gh pr view failed: {exc}")
    if pr_view.returncode != 0:
        detail = (pr_view.stderr or pr_view.stdout or "").strip()
        return _fix_result(False, "pr_view_failed", detail or f"gh pr view returned {pr_view.returncode}")

    try:
        pr_payload = json.loads(pr_view.stdout or "{}")
    except json.JSONDecodeError as exc:
        return _fix_result(False, "pr_view_invalid_json", f"gh pr view returned invalid JSON: {exc}")
    if not isinstance(pr_payload, dict):
        return _fix_result(False, "pr_view_invalid_json", "gh pr view payload was not an object")

    base_branch = str(pr_payload.get("baseRefName", "")).strip()
    merge_state = str(pr_payload.get("mergeStateStatus", "")).strip()
    if not base_branch:
        return _fix_result(False, "missing_base_branch", f"PR #{pr_number} has no baseRefName")

    try:
        fetch_proc = subprocess.run(
            ["git", "fetch", "origin", base_branch],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "fetch_failed", f"git fetch origin {base_branch} failed: {exc}")
    if fetch_proc.returncode != 0:
        detail = (fetch_proc.stderr or fetch_proc.stdout or "").strip()
        return _fix_result(False, "fetch_failed", detail or f"git fetch returned {fetch_proc.returncode}")

    try:
        merge_proc = subprocess.run(
            ["git", "merge", "--no-edit", f"origin/{base_branch}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "merge_failed", f"git merge origin/{base_branch} failed: {exc}")
    if merge_proc.returncode != 0:
        subprocess.run(
            ["git", "merge", "--abort"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        detail = (merge_proc.stderr or merge_proc.stdout or "").strip()
        return _fix_result(
            False,
            "merge_base_branch_failed",
            detail or f"git merge returned {merge_proc.returncode}",
        )

    try:
        push_proc = subprocess.run(
            ["git", "push", "origin", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fix_result(False, "push_failed", f"git push origin HEAD failed: {exc}")
    if push_proc.returncode != 0:
        detail = (push_proc.stderr or push_proc.stdout or "").strip()
        return _fix_result(False, "push_failed", detail or f"git push returned {push_proc.returncode}")

    merge_detail = f"merged origin/{base_branch} into the feature branch for PR #{pr_number}"
    if merge_state:
        merge_detail += f" (prior GitHub merge state: {merge_state})"
    merge_detail += " and pushed the sync commit"
    return _fix_result(True, "merge_base_branch_and_push", merge_detail)


def _extract_branch_context_field(result: dict[str, Any], field: str) -> str:
    for candidate in (
        result,
        _parse_json_object(result.get("stdout", "")),
        _parse_json_object(result.get("stderr", "")),
    ):
        if not isinstance(candidate, dict):
            continue
        value = candidate.get(field)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return ""


def fix_pr_conflicting(repo_root: Path, **kw: Any) -> dict[str, Any]:
    """Delegate to commit_executor._try_auto_resolve_pr_conflict on stale-base PRs.

    Widens the Step 14 auto-resolve recipe beyond its original call site so
    any recovery-gate path can reach it. Preconditions (clean worktree +
    resolved branch context) fail-close before the mutating helper runs.
    """
    result = kw.get("result", {})
    pr_number = _extract_result_pr_number(result)
    if not pr_number:
        return _fix_result(False, "missing_pr_number", "could not determine PR number")

    try:
        status_proc = subprocess.run(
            ["git", "status", "--short"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return _fix_result(False, "status_failed", f"git status failed: {exc}")
    if status_proc.returncode != 0:
        return _fix_result(False, "status_failed", f"git status returned {status_proc.returncode}")
    if status_proc.stdout.strip():
        return _fix_result(
            False, "dirty_worktree", "worktree is not clean enough for auto-resolve"
        )

    base_branch = _extract_branch_context_field(result, "base_branch")
    branch_name = _extract_branch_context_field(result, "branch_name")
    if not (base_branch and branch_name):
        try:
            pr_view = subprocess.run(
                ["gh", "pr", "view", pr_number, "--json", "baseRefName,headRefName"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            return _fix_result(False, "pr_view_failed", f"gh pr view failed: {exc}")
        if pr_view.returncode != 0:
            detail = (pr_view.stderr or pr_view.stdout or "").strip()
            return _fix_result(
                False, "pr_view_failed",
                detail or f"gh pr view returned {pr_view.returncode}",
            )
        try:
            pr_payload = json.loads(pr_view.stdout or "{}")
        except json.JSONDecodeError as exc:
            return _fix_result(False, "pr_view_failed", f"gh pr view returned invalid JSON: {exc}")
        if not isinstance(pr_payload, dict):
            return _fix_result(False, "pr_view_failed", "gh pr view payload was not an object")
        if not base_branch:
            base_branch = str(pr_payload.get("baseRefName", "")).strip()
        if not branch_name:
            branch_name = str(pr_payload.get("headRefName", "")).strip()

    if not (base_branch and branch_name):
        return _fix_result(
            False, "missing_branch_context",
            f"PR #{pr_number} missing baseRefName or headRefName",
        )

    # HEAD-matches-branch_name guard. The helper at
    # commit_executor._try_auto_resolve_pr_conflict merges origin/<base_branch>
    # into implicit HEAD, then pushes `branch_name` explicitly. If HEAD is on a
    # different branch, the merge commit lands on the wrong branch while the
    # push reports success on the unchanged branch_name — a wrong-branch
    # mutation with success-reporting. The Step 14 call site is safe because
    # the pipeline has just pushed the feature branch, so HEAD is implicitly
    # aligned. Any widened recovery entrypoint must prove HEAD == branch_name
    # before delegating.
    try:
        head_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return _fix_result(
            False, "current_branch_failed", f"git rev-parse HEAD failed: {exc}"
        )
    if head_proc.returncode != 0:
        detail = (head_proc.stderr or head_proc.stdout or "").strip()
        return _fix_result(
            False, "current_branch_failed",
            detail or f"git rev-parse HEAD returned {head_proc.returncode}",
        )
    current_branch = head_proc.stdout.strip()
    if current_branch != branch_name:
        return _fix_result(
            False, "branch_mismatch",
            f"HEAD on {current_branch!r}, expected PR head {branch_name!r}; "
            "refusing to auto-resolve on the wrong branch",
        )

    try:
        commit_mod = _load_executor_module_from_repo(repo_root, "commit_executor")
    except Exception as exc:
        return _fix_result(False, "module_load_failed", f"could not load commit_executor: {exc}")

    helper = commit_mod._try_auto_resolve_pr_conflict(
        repo_root,
        pr_number=pr_number,
        base_branch=base_branch,
        branch_name=branch_name,
        log=None,
    )
    return _fix_result(
        fixed=bool(helper.get("resolved")),
        action=str(helper.get("action", "unknown")),
        detail=str(helper.get("detail", "")),
    )


_TIER2_FIXES: dict[FailureClass, Any] = {
    FailureClass.STALE_GIT_INDEX_LOCK: lambda root, **kw: fix_stale_git_index_lock(root),
    FailureClass.PROCESS_TIMEOUT: fix_process_timeout,
    FailureClass.TRANSIENT_KILL: fix_transient_kill,
    FailureClass.UPSTREAM_CONNECTIVITY: fix_upstream_connectivity,
    FailureClass.TRANSIENT_RATE_LIMIT: fix_transient_rate_limit,
    FailureClass.AGGREGATION_HANG: fix_aggregation_hang,
    FailureClass.IMPLEMENTER_STALE: fix_implementer_stale,
    FailureClass.PR_MERGE_CONFLICT: fix_pr_merge_conflict,
    FailureClass.PR_CONFLICTING: fix_pr_conflicting,
    FailureClass.STALE_ACTIVE_ITEMS: fix_stale_active_items,
    FailureClass.HANDOFF_RECEIPT_BUILDER_REFRESH: fix_handoff_receipt_builder_refresh,
    FailureClass.PHASE_B_WAVE_CLASS_PACKAGE_GAP: fix_phase_b_wave_class_package_gap,
    FailureClass.COMMIT_SUPERVISOR_STRUCTURAL_OVERRIDE_PACKAGE_GAP: fix_commit_supervisor_structural_override_package_gap,
    FailureClass.PHASE_B_L4_STRUCTURAL_TRACKER_NOTE_GAP: fix_phase_b_l4_structural_tracker_note_gap,
    FailureClass.COMMIT_SUPERVISOR_OUT_OF_WAVE_TASKS_TRACKER_NOTE: fix_commit_supervisor_out_of_wave_tasks_tracker_note,
}


# ---------------------------------------------------------------------------
# Tier 3 LLM recovery loop (small focused prompt via configured recovery agent)
# ---------------------------------------------------------------------------

_DANGEROUS_COMMANDS = frozenset({
    "rm -rf", "rm -r ", "git push", "git reset --hard",
    "git push --force", "git checkout .", "git restore .",
    "git clean -f", "dd if=", "mkfs.", "chmod 777",
    "> /dev/sd", ":(){ :|:& };:",
})

# Pattern-based denylist: catch subcommand variations that exact strings miss.
# In Tier 3 recovery, git reset/checkout/restore/push/clean are never
# appropriate — even "soft" variants can destabilize the pipeline working tree.
# The global-option group handles flags (e.g. --no-pager, -C <path>,
# -c key=val) that appear between ``git`` and the subcommand.
_GIT_GLOBAL_OPT = r"(?:\s+-[^\s]*(?:\s+[^-\s][^\s]*)?)*"
_DANGEROUS_GIT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+reset\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+checkout\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+restore\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+push\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+clean\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+config\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+fetch\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+pull\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+clone\b"),
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+stash\b"),
    # Layer 3b: git -c key=val allows config injection on ANY subcommand
    # (e.g. git -c core.pager=evil diff, git -c credential.helper=!sh status).
    # Block all git -c forms — Tier 3 recovery never needs runtime config.
    # Uses _GIT_GLOBAL_OPT to catch -c after preceding global options
    # (e.g. git --no-pager -c alias.status=!sh status).
    re.compile(rf"\bgit{_GIT_GLOBAL_OPT}\s+-c\b"),
]

# Layer 1: Shell metacharacters that enable command chaining, piping, subshells,
# or redirection. Tier 3 recovery commands must be simple single commands.
_SHELL_METACHAR_PATTERN = re.compile(
    r"[;|&`]"
    r"|>\s*>"
    r"|[<>]"
    r"|\$\("
    r"|\$\{"
    r"|\$[A-Za-z_]"
    r"|\\."
    r"|[\n\r]"
)

# Layer 7: Interpreter code-execution flags — python/node/ruby/perl with -c/-e
# allow arbitrary code that can bypass every other denylist check.
# Match only exact -c/-e/-p flags (not -E, --norc, etc.)
_INTERPRETER_CODE_EXEC_PATTERN = re.compile(
    r"\b(?:python[23]?(?:\.\d+)?|node|ruby|perl|lua)\s+"
    r"(?:-[^\s]*\s+)*"
    r"-[cep](?:\s|$)"
)

# Layer 6: Shell wrapper detection — sh/bash/zsh/dash/ksh with -c allow
# arbitrary command execution that bypasses every other denylist.
# Match only exact -c flag (not --norc, --rcfile, etc.)
_SHELL_WRAPPER_PATTERN = re.compile(
    r"\b(?:sh|bash|zsh|dash|ksh|csh|tcsh)\s+"
    r"(?:-[^\s]*\s+)*"
    r"-c(?:\s|$)"
)

# Layer 4: Network egress commands — recovery should never reach the network.
_DANGEROUS_NETWORK_COMMANDS: frozenset[str] = frozenset({
    "curl", "wget", "nc", "ncat", "nmap", "socat",
    "ssh", "scp", "rsync", "ftp", "sftp", "telnet",
})

# Layer 8: Package-manager commands — direct installer CLIs are network egress +
# supply-chain risk.
_DANGEROUS_PACKAGE_MANAGERS: frozenset[str] = frozenset({
    "pip", "pip3", "npm", "npx", "yarn", "pnpm",
    "gem", "cargo", "composer", "brew", "apt", "apt-get", "yum", "dnf",
    "apk", "pacman", "conda", "mamba", "pipx", "poetry", "uv",
})

# Layer 8b: Python stdlib modules that either reach the network or
# execute arbitrary host code when invoked via ``python -m``.  Bridge R3
# Finding 2: ``python3 -m trace --trace script.py`` and ``python3 -m pdb
# script.py`` executed the target script unchecked because Layer 11's
# ``-m`` short-circuit delegated module safety to this denylist, yet
# ``trace``/``pdb`` and their execution-capable siblings were absent.
# The denylist now covers:
#   - Network modules (http/smtp/ftp/xmlrpc/urllib)
#   - Package managers (pip/ensurepip)
#   - Script-execution stdlib modules: ``trace``, ``pdb``, ``runpy``,
#     ``zipapp``, ``timeit``, ``cProfile``/``profile``, ``py_compile``,
#     ``compileall``, ``venv``.  All of these accept a script/module
#     argument and execute it (``cProfile``/``trace``/``pdb``/``profile``
#     wrap the target in an instrumented runner; ``runpy`` runs a file
#     or module as ``__main__``; ``timeit`` parses a code string;
#     ``zipapp`` can bundle arbitrary sources into an executable archive;
#     ``py_compile``/``compileall`` write bytecode files; ``venv``
#     writes a virtualenv tree with activators).
# Module names are lowercased so entries must match the lowercased form.
_DANGEROUS_PYTHON_MODULES: frozenset[str] = frozenset({
    # Network / package-manager modules
    "http.server", "http.client", "smtplib", "ftplib",
    "urllib", "urllib.request", "xmlrpc.server", "xmlrpc.client",
    "simplehttpserver", "pip", "ensurepip",
    # Script-execution stdlib modules (Bridge R3 Finding 2)
    "trace", "pdb", "runpy", "zipapp",
    "timeit", "cprofile", "profile",
    "py_compile", "compileall", "venv",
})

# ``-m\s*`` (zero-or-more whitespace) catches both the canonical
# ``python3 -m trace`` and the short-flag-glued ``python3 -mtrace``
# form (Python accepts both; the latter would otherwise bypass Layer 8b
# because the prior ``-m\s+`` regex required at least one space).
_PYTHON_MODULE_RUN_PATTERN = re.compile(
    r"\b(?:python[23]?(?:\.\d+)?)\s+"
    r"(?:-[^\s]*\s+)*"
    r"-m\s*(\S+)"
)

# Layer 5: Sensitive host paths that should never be read/written by recovery.
# Uses prefix matching (e.g. /etc/pass) to catch shell globs (/etc/pass*).
# Covers absolute home paths (/root/.ssh, /home/<user>/.ssh) in addition to
# tilde and $HOME references.
_SENSITIVE_PATH_PATTERN = re.compile(
    r"/etc/(?:pass|shad|sudoer|ssh)"
    r"|/proc\b"
    r"|/dev/(?!null|urandom)"
    r"|(?:~|\$HOME|\$\{HOME\}|/root|/home/[^\s/]+)/\.(?:ssh|gnupg|aws)\b"
)

# Command-position prefix commands (sudo, env, nohup, etc.).
#
# Bridge R5 Finding 1 / Finding 2: ``command``, ``exec``, and ``eval`` are
# shell dispatch/re-parse builtins that consume their own flags and then
# run whatever follows as the real command.  They share the same
# semantics as ``sudo``/``env``/``nohup`` from the denylist's point of
# view: the token at position 0 is NOT the executed command, the token
# after the prefix's flags IS.  Prior to this fix the resolver returned
# ``command``/``exec`` as the basename (so ``command curl evil`` / ``exec
# curl evil`` bypassed Layer 4) and did not know ``eval`` at all (so
# ``eval curl evil``, after ``_strip_shell_quotes``, bypassed every
# layer).  Adding them here routes every downstream layer (Layer 4
# network, Layer 10 rm, Layer 11 shell/interpreter, Layer 12 cp/mv/kill,
# Layer 13 sudo -s / env -S) through the token that actually runs.
#
# - ``command [-pvV] COMMAND [args...]`` — bash/POSIX builtin that runs
#   COMMAND while bypassing function/alias lookup.  All three flags
#   (``-p`` default PATH, ``-v``/``-V`` print type) are switches with no
#   argument, so the default prefix-stripping loop correctly skips them
#   before reaching COMMAND.
# - ``exec [-cl] [-a NAME] COMMAND [args...]`` — bash builtin that
#   replaces the current shell with COMMAND.  ``-c`` / ``-l`` are
#   switches; ``-a NAME`` consumes the following argv0 token, so it
#   MUST appear in ``_PREFIX_FLAGS_WITH_ARG[\"exec\"]`` below — otherwise
#   ``exec -a good curl evil`` would resolve to ``good`` (attacker-
#   chosen string) as the command basename and bypass every layer.
#   Redirection-only forms (``exec > file``, ``exec 2>&1``) are caught
#   by Layer 1's metacharacter check.
# - ``eval [arguments]`` — bash/POSIX builtin that concatenates
#   arguments into a string and parses the result as a shell command
#   line.  After ``_strip_shell_quotes`` normalisation, ``eval 'curl
#   evil'`` and ``eval curl evil`` tokenize identically, so treating
#   ``eval`` as a prefix routes the downstream layers through the
#   re-parsed command.  ``eval`` has no standard flags, so no
#   ``_PREFIX_FLAGS_WITH_ARG`` entry is needed.
_COMMAND_PREFIXES: frozenset[str] = frozenset({
    "sudo", "env", "nice", "nohup", "time", "timeout",
    "strace", "ltrace", "ionice",
    # Bridge R5: shell dispatch / re-parse builtins
    "command", "exec", "eval",
})

# Per-prefix flags that consume the *next* token as their argument.
# Used by _get_command_basename to skip both the flag and its value so
# the actual command token is found.  Example: sudo -u root curl →
# -u is matched here, "root" is skipped, "curl" is returned.
# NOTE: All short flags are LOWERCASED because all callers of
# _get_command_basename pass lowercased tokens.
_PREFIX_FLAGS_WITH_ARG: dict[str, frozenset[str]] = {
    "sudo": frozenset({
        "-u", "--user", "-g", "--group", "-c", "--close-from",
        "-d", "--chdir", "-h", "--host", "-p", "--prompt",
        "-r", "--chroot", "-t", "--command-timeout", "--other-user",
    }),
    "env": frozenset({
        "-c", "--chdir", "-u", "--unset",
    }),
    "timeout": frozenset({
        "-s", "--signal", "-k", "--kill-after",
    }),
    "nice": frozenset({"-n", "--adjustment"}),
    "strace": frozenset({
        "-e", "--trace", "-o", "--output", "-p", "--attach",
        "-s", "--string-limit",
    }),
    "ltrace": frozenset({"-e", "-o", "-p", "-s", "-n", "-f"}),
    "ionice": frozenset({
        "-c", "--class", "-n", "--classdata", "-p", "--pid",
    }),
    # Bridge R5 Finding 1: ``exec -a NAME COMMAND`` sets argv[0] for
    # COMMAND.  The resolver must skip both ``-a`` and the NAME token so
    # the basename lookup reaches COMMAND itself — otherwise
    # ``exec -a good curl http://evil.com`` resolves to ``good`` and
    # every downstream layer (Layer 4 network in particular) is
    # bypassed.  ``command`` and ``eval`` have no arg-consuming flags
    # in their POSIX/bash forms so no entries are needed for them.
    "exec": frozenset({"-a"}),
}

# Layer 13: Prefix-native exec-mode flags.  Bridge R3 Finding 1: the
# prefix-stripping resolver assumed every prefix flag was either a bare
# switch or a ``--flag VALUE`` pair whose value was inert (``sudo -u
# root``, ``env -u VAR``).  Several prefix flags actually spawn a shell
# or re-parse a string as a full command line, so the resolver loses
# the real executable instead of reaching it:
#
# - ``sudo -s/--shell`` / ``sudo -i/--login`` — run the target user's
#   shell.  The shell itself IS the executed command; nothing else in
#   argv is needed to reach a PID.
# - ``env -S/--split-string STRING`` — env parses STRING as a shell
#   command line and execs the result.  The command is inside STRING,
#   not at token position, so Layer 4 / Layer 11 never see it.
# - ``env -P/--path PATH`` — BSD env resolves the following utility
#   against a caller-supplied PATH, so basename lookup is meaningless
#   (the PATH may point at a malicious directory).
#
# All four modes execute code that no other layer can inspect.  Tier 3
# recovery has no legitimate need for any of them; block unconditionally.
_DANGEROUS_PREFIX_EXEC_FLAGS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-s", "--shell", "-i", "--login"}),
    "env":  frozenset({"-s", "--split-string", "-p", "--path"}),
}

# Layer 9: Command-composition utilities that execute subcommands.
# xargs/watch/parallel run arbitrary programs; find -exec/-execdir/-ok/
# -okdir all run arbitrary commands against matched paths.  Bridge R3
# Finding 3: ``-execdir`` and ``-okdir`` (GNU find) were not covered by
# the prior ``-exec``-only regex, so ``find . -execdir curl {} +`` and
# ``find . -okdir curl {} +`` reached the Tier 3 shell executor.  None
# of the four forms have legitimate use in Tier 3 recovery.
_COMMAND_COMPOSITION_PATTERN = re.compile(
    r"\bxargs\b"
    r"|\bwatch\s"
    r"|\bparallel\b"
    r"|\bfind\b.*\s-(?:exec|ok)(?:dir)?\b"
)

# Layer 10: Destructive file-system commands — any rm/rmdir/unlink/shred at
# command position (with or without flags) is blocked.  Tier 3 recovery
# should never delete files.
_DANGEROUS_DESTRUCTIVE_COMMANDS: frozenset[str] = frozenset({
    "rm", "rmdir", "unlink", "shred",
})

# Layer 11: Shell / interpreter execution — the shell wrapper (Layer 6) and
# code-exec flag (Layer 7) rules only block ``-c/-e/-p`` forms.  Script-file
# invocations (``bash poc.sh``, ``python3 poc.py``) and dot-source builtins
# (``. poc.sh``, ``source poc.sh``) execute arbitrary code without those
# flags and previously bypassed the denylist (Bridge R1 Finding 2).
#
# This layer blocks at command position (after prefix stripping):
# - Any shell basename (sh, bash, zsh, dash, ksh, csh, tcsh, ...) with or
#   without arguments.  Tier 3 recovery has no legitimate need to spawn a
#   shell; even bare ``bash`` is suspicious.
# - The dot-source builtin tokens ``.`` and ``source``.
# - Any code interpreter (python/python3, node, ruby, perl, lua, php, ...)
#   invoked with a positional (non-flag) argument.  ``-m <module>`` pairs
#   are allowed at this layer because Layer 8b already enforces the
#   dangerous-module denylist.
_SHELL_INTERPRETER_BASENAMES: frozenset[str] = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh",
    "ash", "mksh", "yash", "fish", "rbash",
})

_CODE_INTERPRETER_BASENAMES: frozenset[str] = frozenset({
    "node", "nodejs", "ruby", "perl", "lua", "php", "tclsh",
    "awk", "gawk", "mawk",
})

# Dot-source builtins match on the raw token (``.`` has no filesystem
# basename form); ``source`` is a bash/zsh alias for the same builtin.
_DOT_BUILTIN_TOKENS: frozenset[str] = frozenset({".", "source"})

# Matches python, python2, python3, python2.7, python3.10, python3.11, etc.
_PYTHON_BASENAME_PATTERN = re.compile(r"^python(?:[23](?:\.\d+)?)?$")

# Layer 12: File-data movement (cp/mv) and process-signalling (kill/pkill/
# killall) commands.  Bridge R2 Finding: the prior denylist let
# ``cp .env /tmp/leak``, ``mv recovery_gate.py /tmp/recovery_gate.py``,
# ``kill 12345``, and ``pkill -f claude`` reach the Tier 3 shell executor
# because Layer 10 only covered destructive filesystem commands
# (rm/rmdir/unlink/shred), not data-exfiltration moves or process kills.
# Tier 3 recovery has no legitimate need to copy or move repo files, nor
# to signal other processes — the pipeline supervisor owns process
# lifecycle and git owns file restoration.  Matching is at command
# position (prefix-aware) so ``sudo cp``, ``env mv``, ``sudo kill`` are
# also blocked.
_DANGEROUS_COPY_MOVE_KILL_COMMANDS: frozenset[str] = frozenset({
    "cp", "mv",
    "kill", "pkill", "killall",
})

MAX_RECOVERY_ITERATIONS = 3
_RECOVERY_AGENT_PROMPT_MAX_CHARS = 200_000
_RECOVERY_AGENT_PROMPT_MAX_LINE_CHARS = 2_000
_RECOVERY_DIAGNOSTIC_MAX_COMMANDS = 4
_SHELL_TIMEOUT = 30
_TRIVIAL_EXCERPTS = frozenset({"{", "}", "[", "]", ",", '"', '",', "{}", "[]"})
_HYBRID_SCOPE_PATTERNS: tuple[str, ...] = (
    "mu/tools/executors/**/*.py",
    "mu/tests/tools/test_*.py",
    "reports/deferred/**/*.md",
    "reports/control_plane/**/*.md",
)
_HYBRID_HARD_DENY_PREFIXES: tuple[str, ...] = (
    "mu/host/",
    "rcx_pi/",
    ".git/",
    ".agent_bus/",
    ".agent_bus-",
    ".claude/",
    "archive/",
)
_HYBRID_BOOTSTRAP_SURFACES: frozenset[str] = frozenset({
    "mu/tools/executors/phase_b_implementer.py",
    ".agent_bus/bridge_config.json",
})
_HYBRID_TOP_LEVEL_KEYS: frozenset[str] = frozenset({
    "action",
    "commands",
    "explanation",
})
_HYBRID_COMMAND_KEYS: frozenset[str] = frozenset({
    "summary",
    "files_in_scope",
    "validation_spec",
    "why_not_shell_edit",
})
_HYBRID_VALIDATION_KEYS: frozenset[str] = frozenset({
    "validator",
    "targets",
})
_ANTI_THEATER_PYTEST_ID_RE = re.compile(
    r"\b(?:mu/)?tests/[A-Za-z0-9_./-]+\.py::"
    r"(?:[A-Za-z_][A-Za-z0-9_]*|<module>)::"
    r"[A-Za-z_][A-Za-z0-9_]*\b"
)
_ANTI_THEATER_ALLOWLIST_AUTHORIZATION_TOKENS: tuple[str, ...] = (
    "founder_authorizes_anti_theater_allowlist_expansion",
    "founder-authorizes-anti-theater-allowlist-expansion",
    "user_authorizes_anti_theater_allowlist_expansion",
    "user-authorizes-anti-theater-allowlist-expansion",
    "explicit founder directive authorizes anti-theater allowlist expansion",
    "explicit user directive authorizes anti-theater allowlist expansion",
)
_ANTI_THEATER_ALLOWLIST_AUTHORIZATION_FIELDS: tuple[str, ...] = (
    "anti_theater_allowlist_authorized",
    "anti_theater_allowlist_authorization",
    "founder_authorizes_anti_theater_allowlist_expansion",
    "user_authorizes_anti_theater_allowlist_expansion",
)
_ANTI_THEATER_ALLOWLIST_AUTHORIZATION_CONTAINERS: tuple[str, ...] = (
    "recovery",
    "metadata",
)
_ANTI_THEATER_ALLOWLIST_PATH_FRAGMENTS: tuple[str, ...] = (
    "tools/checks/theater_allowlist.json",
    "theater_allowlist.json",
    "--update-allowlist",
)
_ANTI_THEATER_ALLOWLIST_ACTION_RE = re.compile(
    r"\b(?:add|append|edit|expand|modify|normalize|update|write)\b.{0,80}\ballowlist\b"
    r"|\ballowlist\b.{0,80}\b(?:add|append|edit|expand|modify|normalize|update|write)\b",
    re.IGNORECASE,
)
_ANTI_THEATER_ALLOWLIST_NEGATION_RE = re.compile(
    r"\b(?:avoid|block|blocked|do\s+not|don't|must\s+not|reject|rejected|without)\b"
    r".{0,80}(?:\ballowlist\b|theater_allowlist\.json|--update-allowlist)",
    re.IGNORECASE,
)


def _is_hybrid_test_tool_path(rel_path: str) -> bool:
    prefix = "mu/tests/tools/"
    if not rel_path.startswith(prefix):
        return False
    leaf = rel_path[len(prefix):]
    return "/" not in leaf and leaf.startswith("test_") and leaf.endswith(".py")


def _is_hybrid_allowed_scope_path(rel_path: str) -> bool:
    return (
        (rel_path.startswith("mu/tools/executors/") and rel_path.endswith(".py"))
        or _is_hybrid_test_tool_path(rel_path)
        or (rel_path.startswith("reports/deferred/") and rel_path.endswith(".md"))
        or (rel_path.startswith("reports/control_plane/") and rel_path.endswith(".md"))
    )


def _has_hybrid_glob_meta(rel_path: str) -> bool:
    return any(ch in rel_path for ch in "*?[")


def _is_hybrid_allowed_scope_pattern(rel_path: str) -> bool:
    if rel_path in _HYBRID_SCOPE_PATTERNS:
        return True
    if not _has_hybrid_glob_meta(rel_path):
        return False
    return (
        (rel_path.startswith("reports/control_plane/") and rel_path.endswith(".md"))
        or (rel_path.startswith("reports/deferred/") and rel_path.endswith(".md"))
    )


def _hybrid_scope_pattern_matches(rel_path: str, pattern: str) -> bool:
    if fnmatch.fnmatchcase(rel_path, pattern):
        return True
    if "/**/" in pattern:
        return fnmatch.fnmatchcase(rel_path, pattern.replace("/**/", "/"))
    return False


def _hybrid_scope_matches(rel_path: str, files_in_scope: list[str]) -> bool:
    if rel_path in files_in_scope:
        return True
    if (
        any(rel_path.startswith(prefix) for prefix in _HYBRID_HARD_DENY_PREFIXES)
        or rel_path in _HYBRID_BOOTSTRAP_SURFACES
    ):
        return False
    return any(
        _is_hybrid_allowed_scope_pattern(scope)
        and _hybrid_scope_pattern_matches(rel_path, scope)
        for scope in files_in_scope
    )


def _is_hybrid_validator_target(rel_path: str) -> bool:
    return _is_hybrid_test_tool_path(rel_path)


def _join_bounded_head(texts: list[str], budget: int) -> str:
    parts: list[str] = []
    remaining = budget
    for text in texts:
        if remaining <= 0:
            break
        if parts:
            parts.append("\n")
            remaining -= 1
            if remaining <= 0:
                break
        if len(text) > remaining:
            parts.append(text[:remaining])
            break
        parts.append(text)
        remaining -= len(text)
    return "".join(parts)


def _join_bounded_tail(texts: list[str], budget: int) -> str:
    parts: list[str] = []
    remaining = budget
    for text in reversed(texts):
        if remaining <= 0:
            break
        if parts:
            parts.append("\n")
            remaining -= 1
            if remaining <= 0:
                break
        if len(text) > remaining:
            parts.append(text[-remaining:])
            break
        parts.append(text)
        remaining -= len(text)
    return "".join(reversed(parts))


def _bounded_result_text(result: dict[str, Any], *, max_chars: int = 200_000) -> str:
    texts = [str(text) for text in _iter_text_values(result) if text]
    if not texts:
        return ""
    total_len = sum(len(text) for text in texts) + max(0, len(texts) - 1)
    if total_len <= max_chars:
        return "\n".join(texts)
    marker = "\n[bounded result middle omitted]\n"
    budget = max_chars - len(marker)
    if budget <= 0:
        return marker[:max_chars]
    head_budget = budget // 2
    tail_budget = budget - head_budget
    head = _join_bounded_head(texts, head_budget)
    tail = _join_bounded_tail(texts, tail_budget)
    return f"{head.rstrip()}{marker}{tail.lstrip()}"


def _extract_anti_theater_pytest_ids(text: str) -> list[str]:
    seen: set[str] = set()
    ids: list[str] = []
    for match in _ANTI_THEATER_PYTEST_ID_RE.finditer(text):
        pytest_id = match.group(0).lstrip("./")
        if pytest_id not in seen:
            seen.add(pytest_id)
            ids.append(pytest_id)
        if len(ids) >= 5:
            break
    return ids


def _trusted_anti_theater_allowlist_authorization_values(
    result: dict[str, Any],
) -> list[Any]:
    values: list[Any] = []
    for key in _ANTI_THEATER_ALLOWLIST_AUTHORIZATION_FIELDS:
        if key in result:
            values.append(result[key])
    for container_key in _ANTI_THEATER_ALLOWLIST_AUTHORIZATION_CONTAINERS:
        container = result.get(container_key)
        if not isinstance(container, dict):
            continue
        for key in _ANTI_THEATER_ALLOWLIST_AUTHORIZATION_FIELDS:
            if key in container:
                values.append(container[key])
    return values


def _anti_theater_allowlist_authorization_value(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        signal = value.lower()
        return any(token in signal for token in _ANTI_THEATER_ALLOWLIST_AUTHORIZATION_TOKENS)
    if isinstance(value, dict):
        return any(_anti_theater_allowlist_authorization_value(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_anti_theater_allowlist_authorization_value(item) for item in value)
    return False


def _anti_theater_allowlist_authorized(result: dict[str, Any]) -> bool:
    # stdout/stderr are command-controlled. Authorization must come only from
    # executor-populated fields, never from arbitrary bounded failure text.
    return any(
        _anti_theater_allowlist_authorization_value(value)
        for value in _trusted_anti_theater_allowlist_authorization_values(result)
    )


def _anti_theater_ratchet_context(
    result: dict[str, Any],
) -> dict[str, Any] | None:
    signal = _bounded_result_text(result)
    lowered = signal.lower()
    detected = (
        "anti-theater ratchet" in lowered
        or (
            "unallowlisted" in lowered
            and "pytest" in lowered
            and "ratchet" in lowered
        )
        or (
            "tools/checks/theater_allowlist.json" in lowered
            and "unallowlisted" in lowered
        )
    )
    if not detected:
        return None
    return {
        "pytest_ids": _extract_anti_theater_pytest_ids(signal),
        "allowlist_authorized": _anti_theater_allowlist_authorized(result),
    }


def _build_anti_theater_ratchet_prompt_context(
    result: dict[str, Any],
) -> str:
    context = _anti_theater_ratchet_context(result)
    if context is None:
        return ""
    pytest_ids = context["pytest_ids"] or ["(pytest method not extracted from bounded failure evidence)"]
    pytest_lines = "\n".join(f"  - {pytest_id}" for pytest_id in pytest_ids)
    return f"""
Anti-Theater Ratchet Diagnostic Context:
- Detected gate shape: Anti-Theater Ratchet Check / new unallowlisted pytest method.
- Failing pytest method(s):
{pytest_lines}
- Recovery policy: this must not be repaired by allowlist expansion unless trusted result metadata contains an explicit founder/user directive authorizing anti-theater allowlist expansion.
- Default direction: perform proof-quality behavioral test repair, or escalate clearly if the needed repair is outside bounded recovery scope.
- Delegate scope rule: if delegate_implementer is used, files_in_scope must name existing bounded recovery tooling/tests/control-plane files; do not invent reports/deferred/<wave>.md or use broad deferred globs for this failure shape.
""".strip()


def _text_proposes_anti_theater_allowlist_expansion(text: str) -> bool:
    lowered = text.lower()
    if not lowered:
        return False
    segments = re.split(r"[\n\r;]+|(?<=[.!?])\s+", text)
    for segment in segments:
        lowered_segment = segment.lower()
        if not lowered_segment:
            continue
        if _ANTI_THEATER_ALLOWLIST_NEGATION_RE.search(segment):
            continue
        if any(fragment in lowered_segment for fragment in _ANTI_THEATER_ALLOWLIST_PATH_FRAGMENTS):
            return True
        if _ANTI_THEATER_ALLOWLIST_ACTION_RE.search(segment):
            return True
    return False


def _recovery_response_targets_anti_theater_allowlist(response: dict[str, Any]) -> bool:
    action = response.get("action")
    commands = response.get("commands", [])
    texts: list[str] = []
    if action == "shell":
        texts.extend(cmd for cmd in commands if isinstance(cmd, str))
    elif action == "edit":
        for edit in commands:
            if not isinstance(edit, dict):
                continue
            texts.extend(
                str(edit.get(key, "") or "")
                for key in ("file_path", "old_text", "new_text")
            )
    elif action == "delegate_implementer":
        texts.append(json.dumps(response, sort_keys=True))
    else:
        return False
    texts.append(str(response.get("explanation", "") or ""))
    return any(_text_proposes_anti_theater_allowlist_expansion(text) for text in texts)


def _anti_theater_response_policy_rejection(
    result: dict[str, Any],
    response: dict[str, Any],
) -> str:
    context = _anti_theater_ratchet_context(result)
    if context is None or context.get("allowlist_authorized"):
        return ""
    if not _recovery_response_targets_anti_theater_allowlist(response):
        return ""
    return (
        "anti-theater ratchet recovery policy blocks allowlist-first repair; "
        "repair the behavioral test/proof quality or escalate for founder review"
    )


def _anti_theater_delegate_scope_rejection(
    repo_root: Path,
    result: dict[str, Any],
    delegate_payload: dict[str, Any],
) -> str:
    context = _anti_theater_ratchet_context(result)
    if context is None:
        return ""
    for rel_path in delegate_payload["files_in_scope"]:
        if _has_hybrid_glob_meta(rel_path):
            return (
                "anti-theater ratchet delegate scope must name existing concrete "
                f"files, not patterns: {rel_path}"
            )
        if rel_path.startswith("reports/deferred/") and not (repo_root / rel_path).is_file():
            return f"anti-theater ratchet delegate scope references missing deferred path: {rel_path}"
        if not (repo_root / rel_path).is_file():
            return f"anti-theater ratchet delegate scope references missing path: {rel_path}"
    return ""


def _strip_shell_quotes(text: str) -> str:
    """Remove shell quoting characters so regex patterns can match regardless of quoting."""
    return text.replace('"', "").replace("'", "")


def _load_bridge_adapters_module(repo_root: Path) -> Any:
    """Load bridge_adapters lazily so recovery stays repo-config driven."""
    agents_dir = repo_root / "mu" / "tools" / "agents"
    if str(agents_dir) not in sys.path:
        sys.path.insert(0, str(agents_dir))
    try:
        import importlib
        return importlib.import_module("bridge_adapters")
    except ImportError:
        import importlib.util as _ilu
        module_path = agents_dir / "bridge_adapters.py"
        spec = _ilu.spec_from_file_location("bridge_adapters", str(module_path))
        module = _ilu.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module


def _resolve_recovery_agent_invocation(
    repo_root: Path,
    *,
    wave_id: str,
    step: str,
    iteration: int,
    prompt: str,
) -> dict[str, Any]:
    """Resolve the configured recovery agent command through bridge config."""
    config = load_executor_config(repo_root)
    backend = str(
        config.get("backends", {}).get("recovery_gate")
        or config.get("backends", {}).get("phase_b_executor")
        or "codex"
    ).strip() or "codex"

    bridge_adapters = _load_bridge_adapters_module(repo_root)
    bridge_config_path = _bus_path(repo_root, "bridge_config.json")
    bridge_config = bridge_adapters.load_bridge_config(bridge_config_path)
    spec = bridge_adapters.get_adapter(bridge_config, backend)

    scratch_dir = repo_root / ".scratch"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    prompt_token = normalize_wave_id(f"{wave_id}-{step}-{iteration + 1}")
    prompt_path = scratch_dir / f"recovery_agent_{prompt_token}.txt"
    prompt_path.write_text(prompt, encoding="utf-8")

    cmd, env = bridge_adapters._prepare_adapter_env(  # ANTICHEAT_OK: recovery must reuse bridge-config command expansion
        spec,
        {
            "prompt_file": str(prompt_path),
            "repo_root": str(repo_root),
            "bus_dir": str(_bus_relpath()),
            "job_id": f"recovery-{prompt_token}",
            "turn_id": f"tier3-{iteration + 1}",
            "agent_role": "recovery",
        },
    )
    command_label = " ".join(str(part) for part in cmd)
    return {
        "bridge_adapters": bridge_adapters,
        "spec": spec,
        "cmd": cmd,
        "env": env,
        "command_label": command_label,
        "prompt_input": prompt if spec.prompt_via_stdin else None,
        "prompt_path": prompt_path,
    }


# POSIX shell env-assignment pattern: variable name is
# ``[A-Za-z_][A-Za-z0-9_]*`` followed by ``=``.  POSIX shells allow zero
# or more ``NAME=value`` assignments at the start of a simple command,
# even without an explicit ``env``/``sudo`` prefix.  For example,
# ``FOO=1 curl http://x`` runs ``curl`` with ``FOO=1`` in its
# environment — ``FOO=1`` is NOT the command.  Bridge R4 Finding 1:
# the prefix-stripping resolver only recognised ``KEY=value`` tokens
# inside an active prefix zone, so bare leading assignments resolved
# to the assignment token itself as the command basename and bypassed
# every downstream denylist layer (network, shell, rm, cp, interpreter,
# etc.).  Matching a POSIX-valid identifier (not just any ``=``) avoids
# false positives on literal filenames or arguments that happen to
# contain ``=`` (e.g. ``./a=b``).
_ENV_ASSIGNMENT_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_env_assignment(token: str) -> bool:
    """Return True if ``token`` is a POSIX ``NAME=value`` env assignment.

    Used by the prefix-stripping state machines (``_resolve_command_start``
    and ``_uses_dangerous_prefix_exec_mode_normalized``) to consume leading
    env assignments — both bare (``FOO=1 curl ...``) and prefix-wrapped
    (``sudo FOO=1 curl ...``, ``env FOO=1 pip ...``) — so the resolver
    reaches the real command instead of stopping at the assignment.
    """
    return bool(_ENV_ASSIGNMENT_PATTERN.match(token))


def _resolve_command_start(tokens: list[str]) -> int:
    """Return the index of the first non-prefix command-position token.

    Encodes the prefix-stripping state machine shared by
    ``_get_command_basename`` and ``_get_command_body_tokens``.  Returns
    ``len(tokens)`` if every token is consumed by prefix handling (e.g.
    bare ``sudo`` with no trailing command).
    """
    i = 0
    current_prefix: str | None = None
    while i < len(tokens):
        token = tokens[i]
        # POSIX shell: leading ``NAME=value`` assignments precede the real
        # command (``FOO=1 curl ...`` runs ``curl``).  This check runs
        # BEFORE the prefix lookup so bare leading assignments (no
        # ``env``/``sudo`` prefix) are consumed the same way the shell
        # would consume them.  It also handles mid-zone sudo-style
        # assignments (``sudo FOO=1 curl ...``) that the prefix-zone
        # fallback previously caught via the broader ``"=" in token``
        # check.  Bridge R4 Finding 1: without this, bare leading
        # assignments resolved to the assignment token itself and every
        # downstream denylist layer (network/shell/rm/cp/interpreter)
        # was bypassed.
        if _is_env_assignment(token):
            i += 1
            continue
        basename = token.rsplit("/", 1)[-1]
        if basename in _COMMAND_PREFIXES:
            current_prefix = basename
            i += 1
            continue
        if current_prefix is not None:
            # Skip flags belonging to the prefix command itself
            if token.startswith("-"):
                if "=" not in token and i + 1 < len(tokens):
                    flags = _PREFIX_FLAGS_WITH_ARG.get(current_prefix, frozenset())
                    if token.startswith("--"):
                        consumes = token in flags
                    else:
                        # Bridge re-entry Finding 1: check EVERY char in a
                        # combined short-flag bundle, not just the last.
                        # A reordered bundle like ``sudo -un root curl``
                        # puts the arg-consuming ``-u`` BEFORE the boolean
                        # ``-n``; checking only the trailing char (``-n``)
                        # treated the bundle as non-consuming, leaving the
                        # next token (the user value ``root``) in place
                        # and routing it to the command position while
                        # ``curl`` silently bypassed the denylist.  The
                        # existing ``-nu`` (u at end) form already matched
                        # because the last-char check caught ``-u``; any-
                        # char iteration makes both orderings symmetric,
                        # aligning with the intent documented in the
                        # ``test_get_command_basename_flag_arguments``
                        # ``-nu`` case (``-n`` standalone then ``-u``
                        # takes arg).  This mirrors the Layer 13
                        # dangerous-flag iterator pattern at line 1316 ff.
                        consumes = len(token) >= 2 and any(
                            f"-{ch}" in flags for ch in token[1:]
                        )
                    if consumes:
                        i += 2  # Skip flag and its argument
                        continue
                i += 1
                continue
            # Skip numeric positional args (e.g., timeout 5, nice -10)
            try:
                float(token)
                i += 1
                continue
            except ValueError:
                pass
            current_prefix = None
        return i
    return len(tokens)


def _get_command_basename(tokens: list[str]) -> str:
    """Return the basename of the first command-position token.

    Skips known prefix commands (sudo, env, nohup, etc.) and their own
    flags (``-i``, ``-n``, etc.), flag arguments (``-u root``,
    ``--user root``), env assignments (``FOO=1``), and numeric positional
    args (``timeout 5``).  Flag-argument skipping uses the per-prefix
    ``_PREFIX_FLAGS_WITH_ARG`` map to avoid heuristic parsing.
    """
    if not tokens:
        return ""
    start = _resolve_command_start(tokens)
    if start >= len(tokens):
        # Prefix-handling exhausted every token (e.g. ``sudo -u root`` with
        # no trailing command).  Fall back to the last token's basename so
        # downstream basename lookups stay bounded.
        return tokens[-1].rsplit("/", 1)[-1]
    return tokens[start].rsplit("/", 1)[-1]


def _get_command_body_tokens(tokens: list[str]) -> list[str]:
    """Return the token slice starting at the resolved command position.

    Parallel to ``_get_command_basename`` but preserves the full remaining
    argv so callers can inspect the command AND its arguments after prefix
    stripping.  ``env bash -c 'foo'`` returns ``['bash', '-c', "'foo'"]``,
    ``sudo -u root python3 poc.py`` returns ``['python3', 'poc.py']``.

    Used by the prefix-aware shell-wrapper / script-file detectors (Bridge
    R1 Findings 1 & 2: prefix commands and script-file invocations must
    not hide shell/interpreter execution from the denylist).
    """
    if not tokens:
        return []
    start = _resolve_command_start(tokens)
    if start >= len(tokens):
        return []
    return tokens[start:]


def _targets_git_internals(text: str) -> bool:
    """Check if text references .git/ internal paths.

    Strips shell quotes first so that ``cat ".git"/config`` is still caught.
    """
    normalized = _strip_shell_quotes(text)
    return ".git/" in normalized or ".git\\" in normalized


def _has_shell_metacharacters(cmd: str) -> bool:
    """Return True if cmd contains shell metacharacters (chaining/redirect)."""
    return bool(_SHELL_METACHAR_PATTERN.search(cmd))


def _is_command_lookup_only_normalized(cmd_lower: str) -> bool:
    """Return True for inert shell ``command -v/-V NAME`` lookups.

    ``command curl`` and ``command -p curl`` execute the target and must keep
    flowing through the denylist.  The lookup forms only ask the shell to
    describe/resolve command names, so checking whether a dangerous tool exists
    must not be treated as executing that tool.
    """
    tokens = cmd_lower.split()
    if not tokens:
        return False
    i = 0
    while i < len(tokens) and _is_env_assignment(tokens[i]):
        i += 1
    if i >= len(tokens) or tokens[i].rsplit("/", 1)[-1] != "command":
        return False
    i += 1
    saw_lookup_flag = False
    while i < len(tokens):
        token = tokens[i]
        if token == "-v":
            saw_lookup_flag = True
            i += 1
            continue
        if token in {"-p", "--"} or token.startswith("-"):
            return False
        return saw_lookup_flag
    return False


def _uses_network_command_normalized(cmd_lower: str) -> bool:
    """Return True if pre-lowered cmd invokes a network egress tool."""
    tokens = cmd_lower.split()
    if not tokens:
        return False
    basename = _get_command_basename(tokens)
    return basename in _DANGEROUS_NETWORK_COMMANDS


def _uses_shell_wrapper_normalized(cmd_lower: str) -> bool:
    """Return True if the command at command position is a shell with -c.

    Resolves the command position via ``_get_command_body_tokens`` so that
    prefix commands (``env bash -c 'foo'``, ``sudo bash -c 'foo'``,
    ``sudo -u root bash -c 'foo'``) cannot hide the shell wrapper behind
    the prefix.  Without the prefix strip the previous ``match`` at string
    start matched ``bash`` at position 0 only and every prefix-wrapped form
    bypassed the check (Bridge R1 Finding 1).

    The stripped body is re-joined before regex matching so that the
    existing ``_SHELL_WRAPPER_PATTERN`` (which requires ``-c`` after the
    shell name) still works, and so that ``echo "bash -c"`` is still NOT
    matched — ``echo`` has no prefix-strip semantics, its body starts at
    ``echo``, and the shell regex does not match there.
    """
    tokens = cmd_lower.split()
    body = _get_command_body_tokens(tokens)
    if not body:
        return False
    body_str = " ".join(body)
    return bool(_SHELL_WRAPPER_PATTERN.match(body_str))


def _is_python_basename(basename: str) -> bool:
    """Return True if the basename is any python interpreter variant."""
    return bool(_PYTHON_BASENAME_PATTERN.match(basename))


def _uses_shell_or_interpreter_execution_normalized(cmd_lower: str) -> bool:
    """Return True if the command invokes a shell, dot-source builtin, or
    code interpreter at command position (Layer 11, Bridge R1 Finding 2).

    Catches execution paths that Layers 6 and 7 miss:

    - ``bash poc.sh`` / ``sh poc.sh`` — shell with a script-file argument
      (Layer 6 only checks ``-c``).
    - ``. poc.sh`` / ``source poc.sh`` — dot-source builtin that reads a
      script file into the current shell context.
    - ``python3 poc.py`` / ``node index.js`` — interpreter with a script
      file argument (Layer 7 only checks ``-c/-e/-p``).

    Command-position resolution runs through ``_get_command_body_tokens``
    so prefix commands (``env bash poc.sh``, ``sudo python3 poc.py``) are
    covered too.

    Interpreter + ``-m <module>`` is NOT blocked by this layer — the
    dangerous-module denylist in ``_uses_dangerous_python_module_normalized``
    (Layer 8b) enforces the module scope.  Bare flag-only forms like
    ``python3 --version`` remain allowed.
    """
    tokens = cmd_lower.split()
    body = _get_command_body_tokens(tokens)
    if not body:
        return False

    first = body[0]

    # Dot-source builtin — raw-token equality (``.`` has no basename form).
    if first in _DOT_BUILTIN_TOKENS:
        return True

    basename = first.rsplit("/", 1)[-1]

    # Shell basename at command position is always blocked in Tier 3 —
    # bare ``bash``, ``bash poc.sh``, ``bash -c ...``, ``sh script.sh``.
    if basename in _SHELL_INTERPRETER_BASENAMES:
        return True

    # Code interpreter at command position with a non-flag positional
    # argument.  ``-m <module>`` and ``-m<module>`` (glued) forms hand off
    # to module invocation mode (module denylist enforced separately by
    # Layer 8b).  Pure-flag forms (``python3 --version``, ``python3 -h``)
    # and bare ``python3`` are allowed.
    if basename in _CODE_INTERPRETER_BASENAMES or _is_python_basename(basename):
        idx = 1
        while idx < len(body):
            arg = body[idx]
            if arg == "-m" or (arg.startswith("-m") and len(arg) > 2):
                # ``-m <module> [args...]`` or the short-flag-glued
                # ``-m<module> [args...]`` form is module invocation, not
                # a script-file invocation.  Python accepts both spellings
                # (``python3 -mjson.tool data.json`` is equivalent to
                # ``python3 -m json.tool data.json``), and Layer 8b's
                # ``_PYTHON_MODULE_RUN_PATTERN`` already handles both via
                # its ``-m\s*(\S+)`` regex — so dangerous glued forms like
                # ``python3 -mpip install evil`` and ``python3 -mtrace
                # script.py`` remain blocked upstream by the dangerous-
                # module denylist.  Everything after the ``-m`` (or glued
                # module name) is the module's own argv — Layer 11 must
                # not re-parse it as a script positional, otherwise safe
                # invocations like ``python3 -m pytest tests/``,
                # ``python3 -mpytest tests/`` or ``python3 -mjson.tool
                # data.json`` would be blocked.
                return False
            if arg.startswith("-"):
                idx += 1
                continue
            # Non-flag positional argument — script file or similar.
            return True
    return False


def _uses_interpreter_code_exec_normalized(cmd_raw: str) -> bool:
    """Return True if cmd invokes interpreter with lowercase -c/-e/-p.

    Accepts RAW (non-lowered) input so -E (ignore env) is not confused
    with -e (execute). The regex is compiled with re.IGNORECASE for the
    interpreter name but the flag character [cep] is lowercase-only
    since IGNORECASE would also match -C/-E/-P which are NOT code exec.
    """
    # Two-step: find interpreter name case-insensitively, then check
    # if a lowercase -c/-e/-p flag follows
    interp_match = re.search(
        r"\b(?:python[23]?(?:\.\d+)?|node|ruby|perl|lua)\s+",
        cmd_raw, re.IGNORECASE,
    )
    if not interp_match:
        return False
    after_interp = cmd_raw[interp_match.end():]
    # Match optional preceding flags, then exactly -c, -e, or -p (lowercase only)
    return bool(re.match(r"(?:-[^\s]*\s+)*-[cep](?:\s|$)", after_interp))


def _uses_package_manager_normalized(cmd_lower: str) -> bool:
    """Return True if pre-lowered cmd invokes a standalone package manager."""
    tokens = cmd_lower.split()
    if not tokens:
        return False
    basename = _get_command_basename(tokens)
    return basename in _DANGEROUS_PACKAGE_MANAGERS


def _uses_dangerous_python_module_normalized(cmd_lower: str) -> bool:
    """Return True if pre-lowered cmd runs a network-capable Python module via -m."""
    m = _PYTHON_MODULE_RUN_PATTERN.search(cmd_lower)
    if not m:
        return False
    module = m.group(1)
    return module in _DANGEROUS_PYTHON_MODULES or module.rsplit(".", 1)[0] in _DANGEROUS_PYTHON_MODULES


def _targets_sensitive_paths(cmd: str) -> bool:
    """Return True if cmd references sensitive host paths."""
    return bool(_SENSITIVE_PATH_PATTERN.search(cmd))


def _uses_command_composition_normalized(cmd_lower: str) -> bool:
    """Return True if cmd uses xargs/watch/parallel/find-exec composition."""
    return bool(_COMMAND_COMPOSITION_PATTERN.search(cmd_lower))


def _uses_destructive_command_normalized(cmd_lower: str) -> bool:
    """Return True if the command-position basename is a destructive FS command."""
    tokens = cmd_lower.split()
    if not tokens:
        return False
    basename = _get_command_basename(tokens)
    return basename in _DANGEROUS_DESTRUCTIVE_COMMANDS


def _uses_copy_move_kill_normalized(cmd_lower: str) -> bool:
    """Return True if the command-position basename is cp/mv/kill/pkill/killall.

    Layer 12: Tier 3 recovery must not move or copy repo files (exfiltration
    of secrets, relocation of source files) and must not signal other
    processes (supervisor/agent disruption).  Prefix-aware via
    ``_get_command_basename`` so ``sudo cp``, ``env mv``, ``nohup kill``
    are all caught.
    """
    tokens = cmd_lower.split()
    if not tokens:
        return False
    basename = _get_command_basename(tokens)
    return basename in _DANGEROUS_COPY_MOVE_KILL_COMMANDS


def _uses_dangerous_prefix_exec_mode_normalized(cmd_lower: str) -> bool:
    """Return True if a prefix command uses an exec-mode flag (Layer 13).

    Bridge R3 Finding 1: ``sudo -s``, ``sudo -i``, ``env -S STRING`` and
    ``env -P PATH`` all execute code that the command-position basename
    resolver cannot reach — the "command" is either the prefix tool
    itself running a shell (``sudo -s``) or encoded in a flag argument
    that the resolver treats as an inert value (``env -S "curl evil"``).
    Layer 13 scans every token in the prefix zone (before the first
    non-flag, non-argument command-position token) and blocks the
    command outright if any token matches a per-prefix dangerous-flag
    set.

    Handles four token shapes:
      - Long option: ``--shell`` / ``--split-string`` / ``--path``
      - Long option with value: ``--split-string=curl`` / ``--path=/tmp``
      - Short option: ``-s``, ``-i``, ``-p``
      - Combined / glued short option: ``-ns`` (= ``-n -s``), ``-Scurl``
        (= ``-S curl``).  Every letter after the leading dash is checked
        against the dangerous-flag set, so both combination forms are
        caught.

    Prefix-stripping semantics mirror ``_resolve_command_start`` so that
    flag-with-arg pairs (``sudo -u user``, ``env -c /tmp``) are skipped
    correctly and chained prefixes (``sudo env -S ...``) are scanned
    end-to-end.
    """
    tokens = cmd_lower.split()
    if not tokens:
        return False
    i = 0
    current_prefix: str | None = None
    while i < len(tokens):
        token = tokens[i]

        # POSIX shell: leading ``NAME=value`` assignments precede the
        # real command (``FOO=1 sudo -s`` still invokes sudo).  Consume
        # them unconditionally so the state machine reaches the prefix
        # lookup below.  Without this, a bare leading assignment would
        # trigger the ``current_prefix is None`` early return and
        # Layer 13 would miss dangerous exec-mode flags entirely
        # (``FOO=1 sudo -s`` → bypass).  Matches both before the first
        # prefix AND sudo-style mid-zone assignments (``sudo FOO=1 -s``),
        # replacing the later ``if "=" in token`` fallback with a single
        # POSIX-strict identifier check.
        if _is_env_assignment(token):
            i += 1
            continue

        basename = token.rsplit("/", 1)[-1]

        # Enter (or re-enter) the prefix zone when a prefix basename
        # appears — chained prefixes like ``sudo env nohup ...`` all
        # contribute their own dangerous-flag sets.
        if basename in _COMMAND_PREFIXES:
            current_prefix = basename
            i += 1
            continue

        if current_prefix is None:
            return False

        dangerous = _DANGEROUS_PREFIX_EXEC_FLAGS.get(current_prefix, frozenset())

        # Long option: --flag or --flag=value
        if token.startswith("--"):
            bare = token.split("=", 1)[0]
            if bare in dangerous:
                return True
            if "=" not in token and i + 1 < len(tokens):
                flags = _PREFIX_FLAGS_WITH_ARG.get(current_prefix, frozenset())
                if token in flags:
                    i += 2
                    continue
            i += 1
            continue

        # Short option: -s, -si (combined), -Scurl (glued value).
        # Check every character after the leading dash so combined and
        # glued forms both route to the dangerous-flag set.
        if token.startswith("-") and len(token) >= 2:
            for ch in token[1:]:
                if f"-{ch}" in dangerous:
                    return True
            if "=" not in token and i + 1 < len(tokens):
                flags = _PREFIX_FLAGS_WITH_ARG.get(current_prefix, frozenset())
                # Bridge re-entry Finding 1: same any-char-in-bundle
                # check as ``_resolve_command_start``.  A reordered bundle
                # like ``sudo -un root -s`` needed the flag-arg pair
                # ``-u root`` skipped to reach the trailing dangerous
                # ``-s``; with the old ``f"-{token[-1]}" in flags`` check
                # only the last char (``-n``) was inspected, the pair was
                # NOT skipped, and Layer 13 returned False on the
                # intervening ``root`` positional — bypassing the shell-
                # flag block.  Matching any arg-consuming flag in the
                # bundle mirrors the dangerous-flag iterator above and
                # routes Layer 13 through the real exec-mode flag.
                if any(f"-{ch}" in flags for ch in token[1:]):
                    i += 2
                    continue
            i += 1
            continue

        # env KEY=VALUE assignment — stays in the prefix zone.
        if "=" in token:
            i += 1
            continue

        # Numeric positional (``timeout 30``, ``nice -5``) — still in
        # the prefix zone; the next non-numeric token is the command.
        try:
            float(token)
            i += 1
            continue
        except ValueError:
            pass

        # Non-flag, non-numeric, non-assignment token → command position
        # reached.  Layer 13 has nothing more to check; downstream layers
        # (Layer 4, Layer 11, Layer 12) inspect the command itself.
        return False

    return False


def _is_dangerous_command(cmd: str) -> bool:
    """Check if a shell command matches the 13 denylist layers.

    All pattern/token checks run against a quote-stripped normalisation so
    that ``"sh" -c "..."`` or ``"git" push`` cannot bypass word-boundary matching.
    Note: ``_has_shell_metacharacters`` runs on the RAW command because quotes
    don't neutralise metacharacters when ``shell=True``.
    """
    # Layer 1: metacharacter check on raw text
    if _has_shell_metacharacters(cmd):
        return True

    # Quote-stripped text for remaining checks
    normalized_raw = _strip_shell_quotes(cmd).strip()
    normalized_lower = normalized_raw.lower()

    # Query-only ``command -v/-V`` probes are inert even when the queried name
    # is otherwise denylisted.  This must run before substring/pattern layers
    # so lookups like ``command -v rm`` do not trip execution-oriented rules.
    if _is_command_lookup_only_normalized(normalized_lower):
        return False

    # Layer 2: exact-match denylist
    for denied in _DANGEROUS_COMMANDS:
        if denied in normalized_lower:
            return True
    # Layer 3: git subcommand patterns with global-option awareness
    for pattern in _DANGEROUS_GIT_PATTERNS:
        if pattern.search(normalized_lower):
            return True
    # Layer 13: prefix-native exec-mode flags (sudo -s/-i, env -S/-P).
    # Runs EARLY so prefix-encoded execution modes are caught before the
    # command-basename resolver would have to trust a synthetic target.
    if _uses_dangerous_prefix_exec_mode_normalized(normalized_lower):
        return True
    # Layer 4: network egress commands (command-position only)
    if _uses_network_command_normalized(normalized_lower):
        return True
    # Layer 5: sensitive host paths (case-sensitive for $HOME)
    if _targets_sensitive_paths(normalized_raw):
        return True
    # Layer 6: shell wrappers (sh -c, bash -c)
    if _uses_shell_wrapper_normalized(normalized_lower):
        return True
    # Layer 7: interpreter code execution (python -c, node -e)
    # Use raw (non-lowered) text because -E is NOT code exec, only -c/-e/-p are
    if _uses_interpreter_code_exec_normalized(normalized_raw):
        return True
    # Layer 8: package managers + dangerous Python modules
    if _uses_package_manager_normalized(normalized_lower):
        return True
    if _uses_dangerous_python_module_normalized(normalized_lower):
        return True
    # Layer 9: command-composition utilities (xargs, find -exec, watch, parallel)
    if _uses_command_composition_normalized(normalized_lower):
        return True
    # Layer 10: destructive file-system commands (rm, rmdir, unlink, shred)
    if _uses_destructive_command_normalized(normalized_lower):
        return True
    # Layer 11: shell / interpreter execution paths that bypass Layer 6/7
    # (bash poc.sh, python3 poc.py, . poc.sh, source poc.sh)
    if _uses_shell_or_interpreter_execution_normalized(normalized_lower):
        return True
    # Layer 12: file-data movement (cp/mv) and process-signalling
    # (kill/pkill/killall) — Bridge R2 Finding: these flowed through the
    # Tier 3 shell executor unblocked.
    if _uses_copy_move_kill_normalized(normalized_lower):
        return True
    return False


_EMBEDDED_JSON_CONTEXT_KEYS = (
    "aggregated_output",
    "stdout",
    "stderr",
    "error",
    "errors",
    "message",
    "detail",
    "reason",
    "output",
    "text",
    "content",
)
_EMBEDDED_JSON_METADATA_KEYS = frozenset({
    "type",
    "subtype",
    "stop_reason",
    "role",
    "id",
    "event_id",
    "created_at",
    "updated_at",
})


def _iter_embedded_json_objects(value: Any) -> list[dict[str, Any]]:
    """Return JSON objects embedded in a stream or JSONL-ish text value."""
    if not isinstance(value, str):
        return []
    objects: list[dict[str, Any]] = []
    first = _parse_json_object(value)
    if first:
        objects.append(first)
    for line in value.splitlines():
        stripped = line.strip()
        if "{" not in stripped:
            continue
        parsed = _parse_json_object(stripped)
        if parsed:
            objects.append(parsed)
    return objects


def _embedded_json_context_texts(value: Any, *, max_texts: int = 8) -> list[str]:
    """Extract bounded actionable text from adapter JSON wrappers."""
    texts: list[str] = []
    seen: set[str] = set()

    def add_text(raw: Any) -> None:
        if len(texts) >= max_texts:
            return
        text = str(raw or "").strip()
        if not text or text in _TRIVIAL_EXCERPTS or text in seen:
            return
        seen.add(text)
        texts.append(text)

    def visit(node: Any, *, actionable: bool = False) -> None:
        if len(texts) >= max_texts:
            return
        if isinstance(node, dict):
            for key in _EMBEDDED_JSON_CONTEXT_KEYS:
                if key in node:
                    visit(node[key], actionable=True)
            for key, item in node.items():
                if key in _EMBEDDED_JSON_CONTEXT_KEYS or key in _EMBEDDED_JSON_METADATA_KEYS:
                    continue
                visit(item, actionable=actionable)
            return
        if isinstance(node, list):
            for item in node:
                visit(item, actionable=actionable)
            return
        if not isinstance(node, str):
            return
        lowered = node.lower()
        if actionable or any(
            hint in lowered
            for hint in (
                "pre-push-fast failed",
                "failed ",
                "failure",
                "error",
                "timed out",
                "timeout",
                "pytest",
                "traceback",
            )
        ):
            add_text(node)

    for embedded in _iter_embedded_json_objects(value):
        visit(embedded)
        if len(texts) >= max_texts:
            break
    return texts


def _embedded_json_context_lines(value: Any, *, line_limit: int) -> list[str]:
    lines: list[str] = []
    for text in _embedded_json_context_texts(value):
        lines.extend(_tail_recovery_prompt_lines(text, line_limit))
    return lines[-line_limit:]


def _structured_recovery_context_lines(result: dict[str, Any]) -> list[str]:
    """Render structured executor result fields that are not stdout/stderr."""
    lines: list[str] = []
    reason = _summarize_result_reason(result)
    if reason:
        lines.append("summary:")
        lines.extend(_tail_recovery_prompt_lines(reason, 20))
    for key in ("errors", "ci_failures", "ci_checks_output"):
        value = result.get(key)
        if value in (None, "", [], {}):
            continue
        try:
            rendered = (
                json.dumps(value, indent=2, sort_keys=True)
                if isinstance(value, (dict, list))
                else str(value)
            )
        except (TypeError, ValueError):
            rendered = str(value)
        lines.append(f"{key}:")
        lines.extend(_tail_recovery_prompt_lines(rendered, 40))
    for key, label in (("stdout", "embedded_stdout_context"), ("stderr", "embedded_stderr_context")):
        embedded_lines = _embedded_json_context_lines(result.get(key), line_limit=40)
        if not embedded_lines:
            continue
        lines.append(f"{label}:")
        lines.extend(embedded_lines)
    return lines or ["(none)"]


def _bounded_text_ends(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = f"\n[truncated output of {len(text)} chars; middle omitted]\n"
    remaining = limit - len(marker)
    head = remaining // 2
    return text[:head] + marker + text[-(remaining - head):]


def _bounded_command_output(value: Any, limit: int = 6000) -> str:
    """Retain assertion context as well as the ends of noisy command output."""
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")
    if len(text) <= limit:
        return text
    lines = text.splitlines()
    selected: set[int] = set()
    for index, line in enumerate(lines):
        if re.search(r"^E\s+|^FAILED\b|^ERROR\b|\b(?:AssertionError|\w*Error|\w*Exception):", line):
            selected.update(range(max(0, index - 1), min(len(lines), index + 3)))
    if not selected:
        return _bounded_text_ends(text, limit)
    # Reserve half the budget for failure lines and their immediate context.
    # A long warning/captured-output trailer must not evict the named assertion.
    quarter = (limit - 200) // 4
    context = _bounded_text_ends("\n".join(lines[i] for i in sorted(selected)), 2 * quarter)
    return (f"[truncated output of {len(text)} chars; head, failure context, tail follow]\n"
            + text[:quarter] + "\n[failure context]\n" + context
            + "\n[tail]\n" + text[-quarter:])


def recovery_command_diagnostic(
    command: str | list[str], *, outcome: str, exit_code: int | None = None,
    stdout: Any = "", stderr: Any = "", reason: str = "",
) -> dict[str, Any]:
    """Bound command evidence for transport; it grants no retry/success authority."""
    identity = command if isinstance(command, str) else shlex.join(command)
    return {
        "command": _bounded_text_ends(identity, 1000),
        "command_sha256": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        "outcome": outcome,
        "exit_code": exit_code,
        "reason": _bounded_text_ends(reason, 1000),
        "stdout": _bounded_command_output(stdout),
        "stderr": _bounded_command_output(stderr),
    }


def _build_diagnosis_prompt(
    result: dict[str, Any], wave_id: str, iteration: int,
    repo_root: Path,
    *,
    repair_list: _RepairList | None = None,
    prior_refusal: str = "",
) -> str:
    """Build a ~2K token diagnosis prompt for the configured recovery agent.

    For a wave with a candidate allowlist the prompt states the list (or that
    it cannot be read) and any refusal of the previous iteration's repair.
    Capping such a prompt never cuts that section, the fixed instructions or
    the response format; only the diagnostics are trimmed. When that section
    and the fixed text alone do not fit the cap, ``_RecoveryPromptOverCap`` is
    raised and no prompt is returned.
    """
    fc = result.get("failure_class", result.get("recovery", {}).get("failure_class", "unknown"))
    tier = result.get("tier", result.get("recovery", {}).get("tier", 3))
    step = _effective_result_step(result)
    stderr = result.get("stderr", "")
    stdout = result.get("stdout", "")
    # Truncate by line count and line length. Adapter JSONL can contain a
    # single megabyte-scale aggregated_output line; line-count truncation alone
    # is not enough to keep Codex recovery prompts under the input ceiling.
    stderr_lines = _tail_recovery_prompt_lines(stderr, 100)
    stdout_lines = _tail_recovery_prompt_lines(stdout, 50)
    structured_context_lines = _structured_recovery_context_lines(result)
    command_context = []
    for key, label in (
        ("last_recovery_diagnostics", "Latest recovery command diagnostics (separate from original failure; nonzero exit is NOT recovery success)"),
        ("failure_command", "Original failure command evidence"),
    ):
        if isinstance(result.get(key), dict):
            command_context.append(label + ":\n" + _bounded_text_ends(
                json.dumps(result[key], indent=2, sort_keys=True), 60_000))
    # Get git status
    try:
        git_proc = subprocess.run(
            ["git", "status", "--short"], cwd=repo_root,
            capture_output=True, text=True, timeout=10)
        git_status = git_proc.stdout[:500] if git_proc.returncode == 0 else "(unavailable)"
    except (subprocess.TimeoutExpired, OSError):
        git_status = "(unavailable)"
    anti_theater_context = _build_anti_theater_ratchet_prompt_context(result)
    anti_theater_section = (
        f"\n\n{anti_theater_context}\n"
        if anti_theater_context
        else "\n"
    )
    repair_list_context = _repair_list_prompt_section(repair_list, prior_refusal)
    repair_list_section = f"\n{repair_list_context}\n" if repair_list_context else ""

    # PIPELINE-FIX-34 (2026-06-20): align the advertised action menu with the
    # tier-3 bot_findings_pending gate, which requires a DURABLE structured edit.
    # That gate (failure_class == BOT_FINDINGS_PENDING branch in
    # _run_tier3_recovery_loop) dispatches BEFORE the generic shell/edit handlers,
    # so a "shell" fix never executes and is recorded as the no_durable_edits
    # hard-fail terminal. Advertising "shell" in the menu would let a COMPLIANT
    # agent follow the prompt straight into that terminal. So for this class the
    # menu is edit-only: drop "shell" and state the durable-edit contract.
    # skip/escalate/delegate_implementer stay valid -- they are handled ABOVE the
    # gate (deliberate-skip severity split, code-writing delegate path) and are
    # left untouched.
    bot_findings_pending = fc in (
        FailureClass.BOT_FINDINGS_PENDING,
        FailureClass.BOT_FINDINGS_PENDING.value,
    )
    if bot_findings_pending:
        action_menu = """Respond with ONLY a JSON object (no markdown, no explanation outside JSON):
{"action": "edit"|"delegate_implementer"|"skip"|"escalate", "commands": [...], "explanation": "why"}

This is a bot-finding remediation -- it is fixed ONLY by a durable file change.
Return "edit" with the structured file edits (preferred), or
"delegate_implementer" for a bounded code-writing repair. Do NOT return "shell":
a passing shell command is indicator-only theater for a bot finding, not durable
remediation, and the shell action is rejected as a no-durable-edit hard failure.

- "edit": apply file edits (commands = [{"file_path": "...", "old_text": "...", "new_text": "..."}])
- "delegate_implementer": request the existing phase_b_implementer code-writing actor for a bounded control-surface repair
- "skip": cannot fix, return failure
- "escalate": need human intervention"""
    else:
        action_menu = """Respond with ONLY a JSON object (no markdown, no explanation outside JSON):
{"action": "shell"|"edit"|"delegate_implementer"|"skip"|"escalate", "commands": [...], "explanation": "why"}

- "shell": run shell commands to fix the issue
- "edit": apply file edits (commands = [{"file_path": "...", "old_text": "...", "new_text": "..."}])
- "delegate_implementer": request the existing phase_b_implementer code-writing actor for a bounded control-surface repair
- "skip": cannot fix, return failure
- "escalate": need human intervention"""

    # The prompt is these three parts, in order. For a prompt that states the
    # wave's list, capping trims only the middle one, the failure's
    # diagnostics; see _cap_listed_recovery_prompt.
    header = f"""You are a pipeline recovery agent. A pipeline step has failed and you must diagnose and fix it.

Failure class: {fc}
Tier: {tier}
Step: {step}
Iteration: {iteration + 1}/{MAX_RECOVERY_ITERATIONS}
Wave: {wave_id}

"""
    diagnostics = f"""{chr(10).join(command_context)}

Structured failure context:
{chr(10).join(structured_context_lines)}

STDERR (last 100 lines):
{chr(10).join(stderr_lines)}

STDOUT (last 50 lines):
{chr(10).join(stdout_lines)}

Git status:
{git_status}"""
    instructions = f"""
{anti_theater_section}
Do not run tools or shell commands yourself during this diagnosis turn.
Use only the evidence above, decide the smallest honest next action, and
return the JSON plan immediately.

{action_menu}

For "delegate_implementer", "commands" must contain exactly one object:
{{
  "summary": "...",
  "files_in_scope": ["mu/tools/executors/recovery_gate.py"],
  "validation_spec": [
    {{
      "validator": "pytest_targeted",
      "targets": ["mu/tests/tools/test_recovery_gate.py"]
    }}
  ],
  "why_not_shell_edit": "requires coordinated code change"
}}

delegate_implementer rules:
- files_in_scope may include ONLY these bounded control-surface patterns:
  - mu/tools/executors/**/*.py
  - mu/tests/tools/test_*.py
  - reports/deferred/**/*.md
  - reports/control_plane/**/*.md
- files_in_scope must still avoid host/runtime/bootstrap/config surfaces.
- Do NOT target bridge / adapter / implementer bootstrap surfaces.
- Do NOT return raw validation shell, validation_commands, args, or unsupported fields.
- validation_spec may use ONLY pytest_targeted with targets matching:
  - mu/tests/tools/test_*.py
{repair_list_section}
Safety: no rm -rf, no git push, no git reset --hard. Max 30s per command."""
    if repair_list_context:
        return _cap_listed_recovery_prompt(header, diagnostics, instructions)
    return _cap_recovery_agent_prompt(header + diagnostics + instructions)


def _truncate_recovery_prompt_line(line: str) -> str:
    if len(line) <= _RECOVERY_AGENT_PROMPT_MAX_LINE_CHARS:
        return line
    keep = _RECOVERY_AGENT_PROMPT_MAX_LINE_CHARS
    head_len = keep // 2
    tail_len = keep - head_len
    omitted = len(line) - keep
    return (
        f"{line[:head_len].rstrip()} ... "
        f"[truncated {omitted} chars] ... "
        f"{line[-tail_len:].lstrip()}"
    )


def _tail_recovery_prompt_lines(text: Any, line_limit: int) -> list[str]:
    if text is None:
        return []
    lines = str(text).strip().splitlines()[-line_limit:]
    return [_truncate_recovery_prompt_line(line) for line in lines]


_RECOVERY_PROMPT_CUT_MARKER = (
    "\n\n[recovery prompt truncated to fit agent input limit; "
    "middle omitted]\n\n"
)
_RECOVERY_PROMPT_LIST_OVER_CAP_REASON = (
    "escalated before the diagnosis: the wave's candidate allowlist section and "
    "the fixed instructions of the recovery prompt do not fit the recovery "
    "agent's input limit, and recovery never delivers a prompt with part of the list"
)


class _RecoveryPromptOverCap(ValueError):
    """A prompt that states the wave's list cannot fit the cap without cutting it."""


def _omit_recovery_prompt_middle(text: str, limit: int) -> str:
    """Cut ``text``, which is longer than ``limit``, to at most ``limit`` characters.

    A third of the budget beside the marker comes from the start of ``text``
    and the rest from its end. ``limit`` is at least the marker's length.
    """
    budget = limit - len(_RECOVERY_PROMPT_CUT_MARKER)
    head_len = budget // 3
    tail_len = budget - head_len
    return (
        text[:head_len].rstrip()
        + _RECOVERY_PROMPT_CUT_MARKER
        + text[len(text) - tail_len:].lstrip()
    )


def _cap_recovery_agent_prompt(prompt: str) -> str:
    if len(prompt) <= _RECOVERY_AGENT_PROMPT_MAX_CHARS:
        return prompt
    return _omit_recovery_prompt_middle(prompt, _RECOVERY_AGENT_PROMPT_MAX_CHARS)


def _cap_listed_recovery_prompt(header: str, diagnostics: str, instructions: str) -> str:
    """Cap a prompt that states the wave's list, cutting only its diagnostics.

    ``header`` and ``instructions`` hold the fixed instructions, the response
    format and the whole list section, and are never cut. A prompt within the
    cap is returned unchanged. Otherwise the middle of ``diagnostics`` is
    omitted, and marked, as ``_cap_recovery_agent_prompt`` cuts a prompt, so
    that the prompt fits the cap. When ``header``, ``instructions`` and that
    marker alone exceed the cap, no prompt with the whole list fits:
    ``_RecoveryPromptOverCap`` is raised with a fixed reason instead.
    """
    prompt = header + diagnostics + instructions
    if len(prompt) <= _RECOVERY_AGENT_PROMPT_MAX_CHARS:
        return prompt
    room = _RECOVERY_AGENT_PROMPT_MAX_CHARS - len(header) - len(instructions)
    if room < len(_RECOVERY_PROMPT_CUT_MARKER):
        raise _RecoveryPromptOverCap(_RECOVERY_PROMPT_LIST_OVER_CAP_REASON)
    return header + _omit_recovery_prompt_middle(diagnostics, room) + instructions


_RECOVERY_AGENT_ACTIONS = frozenset({
    "shell",
    "edit",
    "delegate_implementer",
    "skip",
    "escalate",
})


def _looks_like_recovery_agent_response(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and str(value.get("action", "")).strip() in _RECOVERY_AGENT_ACTIONS
    )


def _strip_json_markdown_fences(text: str) -> str:
    cleaned = text.strip()
    if not cleaned.startswith("```"):
        return cleaned
    lines = [
        line for line in cleaned.splitlines()
        if not line.strip().startswith("```")
    ]
    return "\n".join(lines).strip()


def _iter_recovery_agent_message_texts(text: str) -> list[str]:
    messages: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if not isinstance(entry, dict):
            continue
        item = entry.get("item")
        if (
            entry.get("type") == "item.completed"
            and isinstance(item, dict)
            and item.get("type") == "agent_message"
        ):
            message_text = item.get("text")
            if isinstance(message_text, str) and message_text.strip():
                messages.append(message_text)
            continue
        if entry.get("type") == "agent_message":
            message_text = entry.get("text") or entry.get("message")
            if isinstance(message_text, str) and message_text.strip():
                messages.append(message_text)
    return messages


def _parse_recovery_agent_response(raw_response: str) -> dict[str, Any] | None:
    candidates = [
        *_iter_recovery_agent_message_texts(raw_response),
        raw_response,
    ]
    decoder = json.JSONDecoder()
    for candidate in candidates:
        cleaned = _strip_json_markdown_fences(candidate)
        if not cleaned:
            continue
        try:
            parsed = json.loads(cleaned)
        except (json.JSONDecodeError, ValueError, TypeError):
            parsed = None
        if _looks_like_recovery_agent_response(parsed):
            return parsed

        parsed = _parse_json_object(cleaned)
        if _looks_like_recovery_agent_response(parsed):
            return parsed

        for start in [idx for idx, ch in enumerate(cleaned) if ch == "{"]:
            try:
                parsed, _end = decoder.raw_decode(cleaned[start:])
            except (json.JSONDecodeError, ValueError, TypeError):
                continue
            if _looks_like_recovery_agent_response(parsed):
                return parsed
    return None


def _terminate_process_tree(proc: Any) -> None:
    """Best-effort kill for a timed-out subprocess plus its descendants."""
    if proc is None:
        return
    pid = int(getattr(proc, "pid", 0) or 0)
    killed_group = False
    if pid > 0:
        try:
            os.killpg(pid, signal.SIGKILL)
            killed_group = True
        except OSError:
            killed_group = False
    if not killed_group:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.communicate(timeout=1)
    except TypeError:
        try:
            proc.communicate()
        except Exception:
            pass
    except Exception:
        pass


def _apply_edit(edit: dict[str, Any], repo_root: Path) -> tuple[bool, str]:
    """Apply a single file edit from the LLM response.

    Safety: file_path must resolve to within repo_root (no symlink escape).
    """
    raw_path = edit.get("file_path", "")
    file_path = (repo_root / raw_path).resolve()
    repo_resolved = repo_root.resolve()
    if not str(file_path).startswith(str(repo_resolved) + os.sep) and file_path != repo_resolved:
        return False, f"repo-escape blocked: {raw_path} resolves outside repo root"
    git_dir = repo_resolved / ".git"
    if str(file_path).startswith(str(git_dir) + os.sep) or file_path == git_dir:
        return False, f"sensitive-path blocked: {raw_path} targets .git/ internals"
    old_text = edit.get("old_text", "")
    new_text = edit.get("new_text", "")
    if not file_path.exists():
        return False, f"file not found: {file_path}"
    try:
        content = file_path.read_text(encoding="utf-8")
        if old_text not in content:
            return False, f"old_text not found in {file_path}"
        content = content.replace(old_text, new_text, 1)
        file_path.write_text(content, encoding="utf-8")
        return True, f"edited {file_path}"
    except OSError as exc:
        return False, f"edit failed: {exc}"


def _apply_edits_atomically(
    commands: list[Any], repo_root: Path
) -> tuple[bool, list[str]]:
    """Apply a batch of structured edits ALL-OR-NOTHING.

    Unlike calling ``_apply_edit`` per command -- which writes each edit to disk
    immediately and so can leave PARTIAL durable edits when a later edit fails
    (e.g. its ``old_text`` is absent) -- this validates every edit against an
    in-memory working copy first and only commits to disk once EVERY edit
    succeeds. A later edit targeting a file an earlier edit already changed sees
    that earlier change (the in-memory copy is threaded forward), so sequential
    same-file edits compose correctly.

    A "durable" edit must actually change bytes on disk: an empty/missing
    ``old_text`` (which would make ``str.replace`` a degenerate prepend/no-op),
    a no-op edit whose ``new_text`` equals the matched text, and a batch whose
    edits net back to the original content are all rejected fail-closed -- so a
    content-free or no-op response can never be miscounted as remediation
    (PIPELINE-FIX-34 bridge round-3 finding). A malformed ``commands`` payload
    (non-list / JSON null) is likewise rejected rather than crashing.

    Disk writes use the atomic temp-file+``os.replace`` primitive, so a failure
    mid-write never leaves a target partially written; files already durably
    replaced are rolled back to their pristine originals. A failed multi-edit
    response can thus never report ``no_durable_edits`` while having durably
    mutated a file, nor leave an in-flight partial write behind.

    Returns ``(applied, results)`` where ``applied`` is True only if at least
    one edit was provided, every edit was applied, AND the net on-disk effect is
    a real change. Path-safety (repo containment, ``.git`` rejection) mirrors
    ``_apply_edit`` exactly.
    """
    results: list[str] = []
    staged: dict[Path, str] = {}     # resolved path -> post-edit content
    originals: dict[Path, str] = {}  # resolved path -> pristine content
    repo_resolved = repo_root.resolve()
    git_dir = repo_resolved / ".git"
    edit_count = 0
    # Fail CLOSED on a malformed ``commands`` payload (an explicit JSON null or a
    # non-list) instead of crashing on iteration with a TypeError (bridge round-3
    # finding): the caller treats ``(False, ...)`` as no_durable_edits.
    if not isinstance(commands, list):
        results.append("commands must be a list of structured edits")
        return False, results
    for edit in commands:
        if not isinstance(edit, dict):
            results.append("rejected non-dict edit entry")
            return False, results
        edit_count += 1
        raw_path = edit.get("file_path", "")
        file_path = (repo_root / raw_path).resolve()
        if (
            not str(file_path).startswith(str(repo_resolved) + os.sep)
            and file_path != repo_resolved
        ):
            results.append(
                f"repo-escape blocked: {raw_path} resolves outside repo root"
            )
            return False, results
        if str(file_path).startswith(str(git_dir) + os.sep) or file_path == git_dir:
            results.append(f"sensitive-path blocked: {raw_path} targets .git/ internals")
            return False, results
        old_text = edit.get("old_text", "")
        new_text = edit.get("new_text", "")
        # A durable structured edit MUST name a non-empty anchor to replace. An
        # empty/missing old_text makes ``old_text in content`` trivially true and
        # ``str.replace("", ...)`` a degenerate prepend/no-op, so a content-free
        # command (e.g. ``{"file_path": ...}`` only) would otherwise be counted
        # as durable remediation (bridge round-3 finding). Reject it fail-closed.
        if not isinstance(old_text, str) or old_text == "":
            results.append(
                f"empty/invalid old_text: edit for {raw_path} names no text to replace"
            )
            return False, results
        if not isinstance(new_text, str):
            results.append(f"invalid new_text for {raw_path}: must be a string")
            return False, results
        if file_path not in staged:
            if not file_path.exists():
                results.append(f"file not found: {file_path}")
                return False, results
            try:
                pristine = file_path.read_text(encoding="utf-8")
            except OSError as exc:
                results.append(f"edit failed: {exc}")
                return False, results
            staged[file_path] = pristine
            originals[file_path] = pristine
        content = staged[file_path]
        if old_text not in content:
            results.append(f"old_text not found in {file_path}")
            return False, results
        new_content = content.replace(old_text, new_text, 1)
        # A no-op edit (new_text identical to the matched old_text) changes
        # nothing on disk and is therefore not durable remediation (bridge
        # round-3 finding). Reject it rather than report it as a durable edit.
        if new_content == content:
            results.append(
                f"no-op edit for {raw_path}: new_text equals the replaced text"
            )
            return False, results
        staged[file_path] = new_content
        results.append(f"validated edit for {raw_path}")
    if edit_count == 0:
        results.append("no structured edits provided")
        return False, results
    # Net-change guard: at least one file's fully-edited content must differ from
    # its pristine original. Catches a batch whose individual edits each mutate
    # but cancel out (e.g. A->B then B->A on the same file), which would write
    # byte-identical content and be miscounted as durable remediation.
    if not any(staged[p] != originals[p] for p in staged):
        results.append("no durable change: edits net to the original content")
        return False, results
    # Every edit validated against in-memory copies -- commit to disk via the
    # atomic temp-file+os.replace primitive so a failure mid-write NEVER leaves a
    # target partially written: the original stays intact until the atomic
    # replace, and a failed replace leaves it untouched (no in-flight partial to
    # roll back). Files already durably replaced are restored to their pristine
    # originals, so the batch is all-or-nothing on disk even across multiple
    # files. (Bridge round-3 finding: the prior plain ``write_text`` loop left
    # the in-flight file partially mutated because it was not yet tracked for
    # rollback -- the atomic write removes that partial-write window entirely.)
    written: list[Path] = []
    for file_path, content in staged.items():
        try:
            _atomic_write_text(file_path, content)
            written.append(file_path)
        except OSError as exc:
            rolled_back = 0
            for done in written:
                try:
                    _atomic_write_text(done, originals[done])
                    rolled_back += 1
                except OSError:
                    pass
            results.append(
                f"edit write failed, rolled back {rolled_back} file(s): {exc}"
            )
            return False, results
    results.append(f"applied {len(staged)} file edit(s)")
    return True, results


def _normalize_hybrid_repo_relative(raw_path: Any) -> str | None:
    """Normalize a repo-relative path token for the hybrid recovery contract."""
    if not isinstance(raw_path, str):
        return None
    candidate = raw_path.strip().replace("\\", "/")
    if not candidate:
        return None
    if candidate.startswith("./"):
        candidate = candidate[2:]
    if candidate.startswith("/"):
        return None
    parts = []
    for part in PurePosixPath(candidate).parts:
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    return PurePosixPath(*parts).as_posix()


def _normalize_recovery_prompt_exception_path(raw_path: Any) -> str | None:
    """Normalize the active recovery-agent prompt path for hybrid checkpoints."""
    normalized = _normalize_hybrid_repo_relative(raw_path)
    if normalized is None:
        return None
    path = PurePosixPath(normalized)
    if path.parent.as_posix() != ".scratch":
        return None
    if not path.name.startswith("recovery_agent_") or not path.name.endswith(".txt"):
        return None
    return normalized


def _recovery_prompt_lineage_token(raw_path: Any) -> str | None:
    normalized = _normalize_recovery_prompt_exception_path(raw_path)
    if normalized is None:
        return None
    token = PurePosixPath(normalized).stem[len("recovery_agent_"):]
    prefix, sep, suffix = token.rpartition("-")
    if sep and suffix.isdigit():
        return prefix
    return token


def _allowed_recovery_prompt_lineages(
    exception_paths: frozenset[str],
) -> frozenset[str]:
    prefixes = {
        prefix
        for item in exception_paths
        for prefix in [_recovery_prompt_lineage_token(item)]
        if prefix
    }
    return frozenset(prefixes)


def _is_allowed_hybrid_exception_path(
    rel_path: str,
    *,
    exception_paths: frozenset[str],
) -> bool:
    if rel_path in exception_paths:
        return True
    lineage = _recovery_prompt_lineage_token(rel_path)
    if lineage is None:
        return False
    return lineage in _allowed_recovery_prompt_lineages(exception_paths)


def _hybrid_exception_paths(
    job_id: str | None = None,
    *,
    recovery_prompt_relpath: str | None = None,
    result_exception_paths: list[str] | tuple[str, ...] | None = None,
) -> frozenset[str]:
    """Return the exact admitted .scratch nodes for the hybrid branch."""
    paths = {
        ".scratch",
        ".scratch/phase_b_implementer_prompt.md",
    }
    recovery_prompt = _normalize_recovery_prompt_exception_path(
        recovery_prompt_relpath
    )
    if recovery_prompt:
        paths.add(recovery_prompt)
    if job_id:
        paths.add(f".scratch/phase_b_implementer_output_{job_id}.txt")
    if result_exception_paths:
        for rel_path in result_exception_paths:
            normalized = _normalize_hybrid_repo_relative(rel_path)
            if normalized and normalized.startswith(".scratch/"):
                paths.add(normalized)
    return frozenset(paths)


def _result_scratch_exception_paths(result: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in (
        "agent_review_stdout_path",
        "agent_review_stderr_path",
        "bridge_stdout_path",
        "bridge_stderr_path",
        "stdout_path",
        "stderr_path",
    ):
        value = str(result.get(key) or "").strip()
        if value:
            paths.append(value)
    return paths


def _hybrid_scope_contract(files_in_scope: list[str], validation_spec: list[dict[str, Any]]) -> str:
    """Render the advisory scope contract passed to the implementer prompt."""
    validation_lines = [
        f"- {item['validator']}: {', '.join(item['targets'])}"
        for item in validation_spec
    ]
    return "\n".join([
        "This is the bounded hybrid Tier 3 recovery branch.",
        "Prompt-level scope is advisory only; recovery will audit surviving drift and local git-control state after the run.",
        "Allowed product writes:",
        *[f"- {path}" for path in files_in_scope],
        "Allowed transient executor byproducts (exact paths; no new pytest subtree):",
        "- .scratch/ (directory itself)",
        "- .scratch/recovery_agent_<token>.txt",
        "- .scratch/phase_b_implementer_prompt.md",
        "- .scratch/phase_b_implementer_output_<job>.txt",
        "Do not modify validator modules unless they are explicitly listed in the allowed product writes above.",
        "Do not modify executor config, bridge config, implementer bootstrap files, .git state, or any other path.",
        "Validators recovery will run after your change:",
        *validation_lines,
    ])


def _fingerprint_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _fingerprint_file(path: Path) -> str | None:
    try:
        return _fingerprint_bytes(path.read_bytes())
    except OSError:
        return None


def _absolute_path_snapshot(path: Path) -> dict[str, Any]:
    """Capture existence, type, link target, realpath, and content fingerprint."""
    snapshot: dict[str, Any] = {
        "exists": False,
        "type": "missing",
        "realpath": str(path.resolve(strict=False)),
        "readlink": None,
        "fingerprint": None,
    }
    try:
        st = path.lstat()
    except FileNotFoundError:
        return snapshot
    snapshot["exists"] = True
    mode = st.st_mode
    if stat.S_ISLNK(mode):
        snapshot["type"] = "symlink"
        snapshot["readlink"] = os.readlink(path)
    elif stat.S_ISDIR(mode):
        snapshot["type"] = "directory"
    elif stat.S_ISREG(mode):
        snapshot["type"] = "file"
        snapshot["fingerprint"] = _fingerprint_file(path)
    else:
        snapshot["type"] = "other"
    try:
        snapshot["realpath"] = str(path.resolve(strict=True))
    except FileNotFoundError:
        snapshot["realpath"] = str(path.resolve(strict=False))
    return snapshot


def _collect_hybrid_inventory(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Inventory every path in the worktree except .git, descending into .scratch."""
    inventory: dict[str, dict[str, Any]] = {}

    def walk(directory: Path, rel_prefix: str = "") -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except FileNotFoundError:
            return
        for entry in entries:
            rel_path = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if rel_path == ".git" or rel_path.startswith(".git/"):
                continue
            path = Path(entry.path)
            snapshot = _absolute_path_snapshot(path)
            inventory[rel_path] = {
                "exists": snapshot["exists"],
                "type": snapshot["type"],
                "readlink": snapshot["readlink"],
            }
            if snapshot["type"] == "directory":
                walk(path, rel_path)

    walk(repo_root)
    return inventory


def _collect_hybrid_manifest(
    repo_root: Path,
    *,
    exception_paths: frozenset[str],
) -> dict[str, dict[str, Any]]:
    """Capture every pre-existing non-directory path outside .git and exact exceptions."""
    manifest: dict[str, dict[str, Any]] = {}
    inventory = _collect_hybrid_inventory(repo_root)
    for rel_path, meta in inventory.items():
        if _is_ignored_hybrid_scratch_cache_path(rel_path):
            continue
        if _is_allowed_hybrid_exception_path(
            rel_path,
            exception_paths=exception_paths,
        ):
            continue
        if meta["type"] == "directory":
            continue
        path = repo_root / rel_path
        snapshot = _absolute_path_snapshot(path)
        if not snapshot["exists"]:
            continue
        manifest[rel_path] = snapshot
    return manifest


def _validate_hybrid_scope_file(repo_root: Path, rel_path: str) -> tuple[bool, str]:
    path = repo_root / rel_path
    snapshot = _absolute_path_snapshot(path)
    expected_realpath = str((repo_root / rel_path).resolve(strict=False))
    if not snapshot["exists"]:
        return False, f"declared scope path missing: {rel_path}"
    if snapshot["type"] != "file":
        return False, f"declared scope path must stay a regular file: {rel_path}"
    if snapshot["realpath"] != expected_realpath:
        return False, f"declared scope path escaped stable realpath: {rel_path}"
    return True, ""


def _validate_hybrid_scratch_state(
    repo_root: Path,
    *,
    exception_paths: frozenset[str],
) -> tuple[bool, str]:
    scratch_path = repo_root / ".scratch"
    scratch_snapshot = _absolute_path_snapshot(scratch_path)
    expected_scratch_realpath = str(scratch_path.resolve(strict=False))
    if scratch_snapshot["exists"]:
        if scratch_snapshot["type"] != "directory":
            return False, ".scratch must remain a directory at repo root"
        if scratch_snapshot["realpath"] != expected_scratch_realpath:
            return False, ".scratch escaped its stable repo-root realpath"
    for rel_path in sorted(exception_paths):
        if rel_path == ".scratch":
            continue
        path = repo_root / rel_path
        snapshot = _absolute_path_snapshot(path)
        expected_realpath = str(path.resolve(strict=False))
        if not snapshot["exists"]:
            continue
        if snapshot["type"] != "file":
            return False, f"hybrid .scratch exception must remain a regular file: {rel_path}"
        if snapshot["realpath"] != expected_realpath:
            return False, f"hybrid .scratch exception escaped its stable realpath: {rel_path}"
    return True, ""


def _is_ignored_hybrid_scratch_cache_path(rel_path: str) -> bool:
    if rel_path == ".scratch/__pycache__":
        return True
    prefix = ".scratch/__pycache__/"
    nested_marker = "/.scratch/__pycache__/"
    if rel_path.startswith(prefix):
        cache_name = rel_path[len(prefix):]
    elif rel_path.startswith(".scratch/") and nested_marker in rel_path:
        cache_name = rel_path.rsplit(nested_marker, 1)[1]
    else:
        return False
    if not cache_name or "/" in cache_name:
        return False
    return re.fullmatch(
        r"[^/]+\.cpython-\d+(?:\.opt-\d+)?(?:-[A-Za-z0-9_.-]+)?\.pyc",
        cache_name,
    ) is not None


def _is_ignored_pycache_bytecode_path(rel_path: str) -> bool:
    """True for a gitignored CPython bytecode cache regenerated anywhere in the
    repo: the ``__pycache__`` directory itself or a
    ``__pycache__/<mod>.cpython-NNN[.opt-N][-tag].pyc`` bytecode file at any
    depth. The repo .gitignore ignores ``__pycache__/`` and ``*.pyc``; any
    pytest run a Step-15/tier-3 recovery iteration uses to verify its fix
    regenerates this bytecode (e.g. under mu/tests/), so it must not be judged
    "hybrid observed drift escaped declared scope" (which loops the
    diagnose<->delegate recovery, recovered=False). Generalizes the narrow
    ``.scratch/__pycache__`` precedent (_is_ignored_hybrid_scratch_cache_path)
    to every location while staying strictly bytecode-only: real ``.py`` sources
    and any non-bytecode path -- inside or outside ``__pycache__`` -- are NOT
    matched and still fail closed.

    This is a path-STRING test only. Whether the on-disk object is genuinely a
    repo-local cache (vs. a ``__pycache__``/``.pyc`` symlink escaping the
    worktree) is enforced separately by _validate_ignored_pycache_bytecode_path,
    mirroring the _is_ignored.../_validate_ignored... split used for .scratch.
    """
    return (
        re.fullmatch(r"(?:.*/)?__pycache__", rel_path) is not None
        or re.fullmatch(
            r"(?:.*/)?__pycache__/[^/]+\.cpython-\d+(?:\.opt-\d+)?(?:-[A-Za-z0-9_.-]+)?\.pyc",
            rel_path,
        ) is not None
    )


def _validate_ignored_pycache_bytecode_path(
    repo_root: Path,
    rel_path: str,
) -> bool:
    """Confirm a pycache-shaped ``rel_path`` is genuine repo-local bytecode and
    not a scope escape wearing a bytecode name. ``_is_ignored_pycache_bytecode_path``
    matches the path STRING only; a ``__pycache__`` directory or a ``*.pyc`` file
    can still be a symlink whose target lives OUTSIDE the worktree. Such a symlink
    must stay observed drift and fail closed, so only a real ``__pycache__``
    directory or a real ``.pyc`` regular file is exempted -- a symlink (or any
    other inode type) is not. A path that no longer exists is benign bytecode
    churn (nothing on disk can escape), matching the ``.scratch`` cache precedent
    in _validate_ignored_hybrid_scratch_cache_path.
    """
    path = repo_root / rel_path
    snapshot = _absolute_path_snapshot(path)
    if not snapshot["exists"]:
        return True
    expected_realpath = str(path.resolve(strict=False))
    if re.fullmatch(r"(?:.*/)?__pycache__", rel_path) is not None:
        if snapshot["type"] != "directory":
            return False
    elif snapshot["type"] != "file":
        return False
    return snapshot["realpath"] == expected_realpath


def _is_hybrid_support_state_content_path(rel_path: str) -> bool:
    """True for repo-local support-state files whose content may change while
    recovery delegates run.

    These paths are not product edits. The hybrid audit should still fail closed
    on creation/deletion/type/readlink drift through the inventory check, but a
    Codex pager, bridge-config sync, or shared-learning hook can legitimately
    rewrite the regular-file content while the delegate is validating.
    """
    return (
        re.fullmatch(r"\.agent_bus(?:-[^/]+)?/bridge_config\.json", rel_path)
        is not None
        or re.fullmatch(
            r"\.agent_bus(?:-[^/]+)?/recovery/learned_patterns\.json",
            rel_path,
        )
        is not None
    )


def _is_hybrid_transient_observability_state_path(rel_path: str) -> bool:
    """True for exact agent-bus observability files that live operators update.

    These paths are runtime support state for pager/autoping visibility, not
    product edits. They may be created, deleted, or rewritten while a recovery
    delegate validates a patch. Symlinks and non-file/non-directory surprises
    remain fail-closed through live path validation.
    """
    bus = r"\.agent_bus(?:-[^/]+)?"
    receiver = bus + r"/observability/claude_pager_receiver"
    return (
        re.fullmatch(
            receiver
            + r"/(?:active_drainer\.json|delivered\.jsonl|delivery\.lock|"
            r"drainer\.lock|queue\.lock|drain_spawn\.log)",
            rel_path,
        )
        is not None
        or re.fullmatch(receiver + r"/delivery_logs", rel_path) is not None
        or re.fullmatch(receiver + r"/delivery_logs/[^/]+\.log", rel_path)
        is not None
        or re.fullmatch(
            bus
            + r"/observability/(?:pipeline_agent_delivery_receipts\.jsonl|"
            r"pipeline_agent_events\.jsonl|pipeline_agent_pager_state\.json|"
            r"pipeline_agent_pager\.lock)",
            rel_path,
        )
        is not None
    )


def _hybrid_support_state_expected_realpath(repo_root: Path, rel_path: str) -> str:
    return str(repo_root.resolve() / PurePosixPath(rel_path))


def _support_state_snapshot_allows_content_exemption(
    repo_root: Path,
    rel_path: str,
    snapshot: dict[str, Any],
) -> bool:
    return (
        snapshot.get("exists") is True
        and snapshot.get("type") == "file"
        and snapshot.get("readlink") is None
        and snapshot.get("realpath") == _hybrid_support_state_expected_realpath(repo_root, rel_path)
    )


def _live_support_state_path_allows_content_exemption(
    repo_root: Path,
    rel_path: str,
) -> bool:
    snapshot = _absolute_path_snapshot(repo_root / rel_path)
    return _support_state_snapshot_allows_content_exemption(
        repo_root,
        rel_path,
        snapshot,
    )


def _validate_hybrid_support_state_content_path(
    repo_root: Path,
    rel_path: str,
) -> tuple[bool, str]:
    path = repo_root / rel_path
    snapshot = _absolute_path_snapshot(path)
    if not snapshot["exists"]:
        return True, ""
    if snapshot["realpath"] != _hybrid_support_state_expected_realpath(repo_root, rel_path):
        return False, f"hybrid support-state content path escaped its stable realpath: {rel_path}"
    if snapshot["type"] != "file":
        return False, f"hybrid support-state content path must remain a regular file: {rel_path}"
    return True, ""


def _validate_hybrid_transient_observability_state_path(
    repo_root: Path,
    rel_path: str,
) -> tuple[bool, str]:
    path = repo_root / rel_path
    snapshot = _absolute_path_snapshot(path)
    if not snapshot["exists"]:
        return True, ""
    if snapshot["realpath"] != _hybrid_support_state_expected_realpath(repo_root, rel_path):
        return False, f"hybrid transient observability path escaped its stable realpath: {rel_path}"
    if rel_path.endswith("/delivery_logs"):
        if snapshot["type"] != "directory":
            return False, f"hybrid transient observability path must remain a directory: {rel_path}"
    elif snapshot["type"] != "file":
        return False, f"hybrid transient observability path must remain a regular file: {rel_path}"
    return True, ""


def _ensure_hybrid_support_state_content_paths_allowed(
    repo_root: Path,
    inventory: dict[str, dict[str, Any]],
) -> tuple[bool, str]:
    for rel_path in sorted(inventory):
        if not _is_hybrid_support_state_content_path(rel_path):
            continue
        ok, detail = _validate_hybrid_support_state_content_path(repo_root, rel_path)
        if not ok:
            return False, detail
    for rel_path in sorted(inventory):
        if not _is_hybrid_transient_observability_state_path(rel_path):
            continue
        ok, detail = _validate_hybrid_transient_observability_state_path(repo_root, rel_path)
        if not ok:
            return False, detail
    return True, ""


def _support_state_fingerprint_change_is_exempt(
    repo_root: Path,
    rel_path: str,
    before: dict[str, Any],
    after: dict[str, Any],
) -> bool:
    return (
        _is_hybrid_support_state_content_path(rel_path)
        and _support_state_snapshot_allows_content_exemption(repo_root, rel_path, before)
        and _support_state_snapshot_allows_content_exemption(repo_root, rel_path, after)
        and _live_support_state_path_allows_content_exemption(repo_root, rel_path)
    )


def _transient_observability_manifest_change_is_exempt(
    repo_root: Path,
    rel_path: str,
    before: dict[str, Any],
    after: dict[str, Any],
) -> bool:
    if not _is_hybrid_transient_observability_state_path(rel_path):
        return False
    before_type = before.get("type")
    after_exists = after.get("exists") is True
    after_type = after.get("type")
    if before_type == "directory" or after_type == "directory":
        return rel_path.endswith("/delivery_logs")
    if before_type != "file":
        return False
    if not after_exists:
        return True
    ok, _detail = _validate_hybrid_transient_observability_state_path(repo_root, rel_path)
    return ok and after_type == "file" and after.get("readlink") is None


def _validate_ignored_hybrid_scratch_cache_path(
    repo_root: Path,
    rel_path: str,
) -> tuple[bool, str]:
    path = repo_root / rel_path
    snapshot = _absolute_path_snapshot(path)
    expected_realpath = str(path.resolve(strict=False))
    if not snapshot["exists"]:
        return True, ""
    nested_cache = rel_path.startswith(".scratch/") and "/.scratch/__pycache__/" in rel_path
    if nested_cache and snapshot["type"] == "symlink":
        target = Path(str(snapshot["realpath"]))
        allowed_temp_roots = {
            Path("/tmp").resolve(strict=False),
            Path(tempfile.gettempdir()).resolve(strict=False),
        }
        if target not in allowed_temp_roots or not target.is_dir():
            return False, f"hybrid nested .scratch cache symlink must point at a temp directory root: {rel_path}"
        return True, ""
    if nested_cache:
        if snapshot["type"] != "file":
            return False, f"hybrid nested .scratch cache exception must remain a regular file: {rel_path}"
        if snapshot["realpath"] != expected_realpath:
            return False, f"hybrid nested .scratch cache exception escaped its stable realpath: {rel_path}"
        return True, ""
    if rel_path == ".scratch/__pycache__":
        if snapshot["type"] != "directory":
            return False, ".scratch/__pycache__ must remain a directory at repo root"
    elif snapshot["type"] != "file":
        return False, f"hybrid .scratch cache exception must remain a regular file: {rel_path}"
    if snapshot["realpath"] != expected_realpath:
        return False, f"hybrid .scratch cache exception escaped its stable realpath: {rel_path}"
    return True, ""


def _validate_baselined_hybrid_scratch_path(
    repo_root: Path,
    rel_path: str,
) -> tuple[bool, str]:
    path = repo_root / rel_path
    snapshot = _absolute_path_snapshot(path)
    expected_realpath = str(path.resolve(strict=False))
    if not snapshot["exists"]:
        return True, ""
    if snapshot["type"] == "symlink":
        target = Path(str(snapshot["realpath"]))
        scratch_root = (repo_root / ".scratch").resolve(strict=False)
        try:
            target.relative_to(scratch_root)
        except ValueError:
            return False, f"baselined .scratch symlink escaped its stable realpath: {rel_path}"
        # Pytest's retained native transaction backups may contain dangling
        # relative links. Capture their exact readlink/realpath as inert
        # evidence; the baseline inventory and manifest still reject creation,
        # deletion, retargeting and changed evidence on every subsequent audit.
        # Only true absence inside scratch qualifies, never an unreadable or
        # special target. New scratch links have no baseline authority.
        try:
            target_mode = target.stat().st_mode
        except FileNotFoundError:
            target_mode = None
        except OSError as exc:
            return False, f"cannot inspect baselined .scratch symlink target: {rel_path}: {exc}"
        if target_mode is not None and not (stat.S_ISREG(target_mode) or stat.S_ISDIR(target_mode)):
            return False, f"baselined .scratch symlink target must remain a regular file or directory: {rel_path}"
    elif snapshot["type"] not in {"directory", "file"}:
        return False, f"baselined .scratch path must remain a regular file or directory: {rel_path}"
    if snapshot["realpath"] != expected_realpath:
        return False, f"baselined .scratch path escaped its stable realpath: {rel_path}"
    return True, ""


def _ensure_hybrid_scratch_inventory_allowed(
    repo_root: Path,
    inventory: dict[str, dict[str, Any]],
    *,
    exception_paths: frozenset[str],
    baseline_inventory: dict[str, dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    for rel_path in sorted(inventory):
        if not rel_path.startswith(".scratch/"):
            continue
        if _is_ignored_hybrid_scratch_cache_path(rel_path):
            ok, detail = _validate_ignored_hybrid_scratch_cache_path(repo_root, rel_path)
            if not ok:
                return False, detail
            continue
        if baseline_inventory is not None and rel_path in baseline_inventory:
            ok, detail = _validate_baselined_hybrid_scratch_path(repo_root, rel_path)
            if not ok:
                return False, detail
            continue
        if not _is_allowed_hybrid_exception_path(
            rel_path,
            exception_paths=exception_paths,
        ):
            continue
        path = repo_root / rel_path
        snapshot = _absolute_path_snapshot(path)
        expected_realpath = str(path.resolve(strict=False))
        if snapshot["exists"] and snapshot["type"] != "file":
            return False, f"hybrid .scratch exception must remain a regular file: {rel_path}"
        if snapshot["exists"] and snapshot["realpath"] != expected_realpath:
            return False, f"hybrid .scratch exception escaped its stable realpath: {rel_path}"
    extra_paths = sorted(
        path for path in inventory
        if path.startswith(".scratch/")
        and not _is_ignored_hybrid_scratch_cache_path(path)
        and not (baseline_inventory is not None and path in baseline_inventory)
        and not _is_allowed_hybrid_exception_path(
            path,
            exception_paths=exception_paths,
        )
    )
    if extra_paths:
        return False, f"unexpected .scratch descendant outside exact exception set: {extra_paths[0]}"
    return True, ""


def _capture_hybrid_git_control_tuple(repo_root: Path) -> dict[str, Any]:
    """Capture repo-local git-control state for fail-closed equality checks."""
    def git_output(args: list[str], *, allow_nonzero: bool = False) -> tuple[int, str, str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 and not allow_nonzero:
            raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def git_path(name: str) -> Path:
        _, stdout, _ = git_output(["rev-parse", "--git-path", name])
        path = Path(stdout)
        if not path.is_absolute():
            path = repo_root / path
        return path

    head_code, head_oid, head_err = git_output(["rev-parse", "HEAD"], allow_nonzero=True)
    symref_code, symref, symref_err = git_output(["symbolic-ref", "-q", "HEAD"], allow_nonzero=True)
    _, refs_stdout, _ = git_output(
        ["for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)"],
        allow_nonzero=True,
    )
    _, remote_stdout, _ = git_output(
        ["config", "--get-regexp", "^remote\\."],
        allow_nonzero=True,
    )
    index_snapshot = _absolute_path_snapshot(git_path("index"))
    head_snapshot = _absolute_path_snapshot(git_path("HEAD"))
    config_snapshot = _absolute_path_snapshot(git_path("config"))
    refs_lines = refs_stdout.splitlines()
    remote_fingerprint = _fingerprint_bytes(remote_stdout.encode("utf-8"))
    return {
        "head": {
            "oid": head_oid,
            "oid_returncode": head_code,
            "oid_stderr": head_err,
            "symref": symref,
            "symref_returncode": symref_code,
            "symref_stderr": symref_err,
            "path_snapshot": head_snapshot,
        },
        "index": index_snapshot,
        "refs": {
            "lines": refs_lines,
            "fingerprint": _fingerprint_bytes("\n".join(refs_lines).encode("utf-8")),
        },
        "remote_config": {
            "lines": remote_stdout.splitlines(),
            "fingerprint": remote_fingerprint,
            "path_snapshot": config_snapshot,
        },
    }


def _diff_hybrid_manifest(
    repo_root: Path,
    baseline: dict[str, dict[str, Any]],
    current: dict[str, dict[str, Any]],
) -> dict[str, str]:
    reasons: dict[str, str] = {}
    for rel_path, before in baseline.items():
        if _is_ignored_hybrid_scratch_cache_path(rel_path):
            continue
        after = current.get(rel_path, {"exists": False, "type": "missing", "realpath": before["realpath"], "readlink": None, "fingerprint": None})
        for field in ("exists", "type", "realpath", "readlink"):
            if before.get(field) != after.get(field):
                if not _transient_observability_manifest_change_is_exempt(
                    repo_root,
                    rel_path,
                    before,
                    after,
                ):
                    reasons[rel_path] = f"manifest_{field}_changed"
                break
        else:
            if before.get("fingerprint") != after.get("fingerprint") and not (
                _support_state_fingerprint_change_is_exempt(repo_root, rel_path, before, after)
                or _transient_observability_manifest_change_is_exempt(
                    repo_root,
                    rel_path,
                    before,
                    after,
                )
            ):
                reasons[rel_path] = "manifest_fingerprint_changed"
    return reasons


def _diff_hybrid_inventory(
    repo_root: Path,
    baseline: dict[str, dict[str, Any]],
    current: dict[str, dict[str, Any]],
    *,
    exception_paths: frozenset[str],
) -> dict[str, str]:
    reasons: dict[str, str] = {}
    for rel_path in sorted(set(baseline) | set(current)):
        if _is_ignored_hybrid_scratch_cache_path(rel_path):
            continue
        before = baseline.get(rel_path)
        after = current.get(rel_path)
        if _is_hybrid_transient_observability_state_path(rel_path):
            if after is not None:
                ok, detail = _validate_hybrid_transient_observability_state_path(
                    repo_root,
                    rel_path,
                )
                if not ok:
                    reasons[rel_path] = detail
                    continue
            if before is None or after is None:
                continue
            if before.get("type") != after.get("type") or before.get("readlink") != after.get("readlink"):
                reasons[rel_path] = "inventory_transient_observability_shape_changed"
            continue
        # Same-lineage recovery prompt siblings are tolerated only when they
        # were already present at checkpoint time. Newly created siblings must
        # still fail closed unless they are an exact admitted exception path.
        if rel_path in exception_paths:
            continue
        if before is not None and _is_allowed_hybrid_exception_path(
            rel_path,
            exception_paths=exception_paths,
        ):
            continue
        if before is None:
            reasons[rel_path] = "inventory_created"
            continue
        if after is None:
            reasons[rel_path] = "inventory_deleted"
            continue
        if before.get("type") != after.get("type"):
            reasons[rel_path] = "inventory_type_changed"
            continue
        if before.get("readlink") != after.get("readlink"):
            reasons[rel_path] = "inventory_readlink_changed"
    return reasons


def _capture_hybrid_checkpoint(
    repo_root: Path,
    *,
    files_in_scope: list[str],
    exception_paths: frozenset[str],
    baseline_inventory: dict[str, dict[str, Any]] | None = None,
) -> tuple[bool, dict[str, Any]]:
    for rel_path in files_in_scope:
        if _is_hybrid_allowed_scope_pattern(rel_path):
            continue
        ok, detail = _validate_hybrid_scope_file(repo_root, rel_path)
        if not ok:
            return False, {"detail": detail}
    ok, detail = _validate_hybrid_scratch_state(
        repo_root,
        exception_paths=exception_paths,
    )
    if not ok:
        return False, {"detail": detail}
    inventory = _collect_hybrid_inventory(repo_root)
    ok, detail = _ensure_hybrid_scratch_inventory_allowed(
        repo_root,
        inventory,
        exception_paths=exception_paths,
        baseline_inventory=inventory if baseline_inventory is None else baseline_inventory,
    )
    if not ok:
        return False, {"detail": detail}
    ok, detail = _ensure_hybrid_support_state_content_paths_allowed(
        repo_root,
        inventory,
    )
    if not ok:
        return False, {"detail": detail}
    try:
        git_control = _capture_hybrid_git_control_tuple(repo_root)
    except Exception as exc:
        return False, {"detail": f"hybrid git-control baseline failed: {exc}"}
    manifest = _collect_hybrid_manifest(
        repo_root,
        exception_paths=exception_paths,
    )
    return True, {
        "manifest": manifest,
        "inventory": inventory,
        "git_control": git_control,
        "exception_paths": exception_paths,
    }


def _audit_hybrid_checkpoint(
    repo_root: Path,
    *,
    baseline: dict[str, Any],
    files_in_scope: list[str],
    exception_paths: frozenset[str],
) -> tuple[bool, dict[str, Any]]:
    ok, current = _capture_hybrid_checkpoint(
        repo_root,
        files_in_scope=files_in_scope,
        exception_paths=exception_paths,
        baseline_inventory=baseline["inventory"],
    )
    if not ok:
        return False, current
    if current["git_control"] != baseline["git_control"]:
        return False, {"detail": "hybrid git-control tuple drifted from baseline"}
    manifest_reasons = _diff_hybrid_manifest(repo_root, baseline["manifest"], current["manifest"])
    inventory_reasons = _diff_hybrid_inventory(
        repo_root,
        baseline["inventory"],
        current["inventory"],
        exception_paths=exception_paths,
    )
    observed_drift = sorted(set(manifest_reasons) | set(inventory_reasons))
    out_of_scope = sorted(
        path for path in observed_drift
        if not _hybrid_scope_matches(path, files_in_scope)
        and not (
            _is_ignored_pycache_bytecode_path(path)
            and _validate_ignored_pycache_bytecode_path(repo_root, path)
        )
    )
    if out_of_scope:
        return False, {
            "detail": f"hybrid observed drift escaped declared scope: {out_of_scope[0]}",
            "observed_drift": observed_drift,
            "manifest_reasons": manifest_reasons,
            "inventory_reasons": inventory_reasons,
        }
    return True, {
        "observed_drift": observed_drift,
        "manifest_reasons": manifest_reasons,
        "inventory_reasons": inventory_reasons,
        "git_control": current["git_control"],
    }


def _load_phase_b_implementer_module(repo_root: Path) -> Any:
    executors_dir = repo_root / "mu" / "tools" / "executors"
    if str(executors_dir) not in sys.path:
        sys.path.insert(0, str(executors_dir))
    # Keep the lazy import outside the observed-drift contract by suppressing
    # repo-local .pyc writes during module load.
    prior_dont_write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        try:
            import importlib
            return importlib.import_module("phase_b_implementer")
        except ImportError:
            import importlib.util as _ilu
            module_path = executors_dir / "phase_b_implementer.py"
            spec = _ilu.spec_from_file_location("phase_b_implementer", str(module_path))
            module = _ilu.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(module)
            return module
    finally:
        sys.dont_write_bytecode = prior_dont_write_bytecode


class _HybridTrailingEnvelope(NamedTuple):
    prefix: str
    source_start: int
    terminal: dict[str, Any]


_HYBRID_BOOTSTRAP_ERROR_PHRASE_FRAGMENTS = (
    "bridge adapter config error",
    "cannot import bridge_adapters",
    "adapter invocation/bootstrap",
    "adapter selection",
    "bridge config not found",
    "bridge config is not valid json",
    "bridge config must be a json object",
)
_HYBRID_BOOTSTRAP_OUTER_DIAGNOSTIC_KEYS = (
    "step",
    "executor",
    "stderr",
    "error",
    "errors",
    "detail",
    "message",
    "reason",
)
_HYBRID_BOOTSTRAP_TERMINAL_DIAGNOSTIC_KEYS = (
    "step",
    "executor",
    "stderr",
    "stdout",
    "error",
    "errors",
    "detail",
    "message",
    "reason",
    "ci_checks_output",
)
_HYBRID_BOOTSTRAP_ERROR_CHANNEL_KEYS = ("step", "stderr", "executor")


def _parse_hybrid_trailing_envelope(stdout: Any) -> _HybridTrailingEnvelope | None:
    if not isinstance(stdout, str):
        return None
    decoder = json.JSONDecoder()
    for start in reversed([idx for idx, ch in enumerate(stdout) if ch == "{"]):
        try:
            parsed, end = decoder.raw_decode(stdout, start)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if stdout[end:].strip():
            continue
        if not isinstance(parsed, dict):
            continue
        prefix = stdout[:start]
        if not prefix.strip():
            return None
        return _HybridTrailingEnvelope(prefix=prefix, source_start=start, terminal=parsed)
    return None


def _hybrid_scalar_diagnostic_text(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, int, float, bool)):
        return [str(value)]
    if isinstance(value, (list, tuple)):
        return [
            str(item)
            for item in value
            if isinstance(item, (str, int, float, bool))
        ]
    return []


def _hybrid_bootstrap_text_from_keys(envelope: dict[str, Any], keys: tuple[str, ...]) -> str:
    parts: list[str] = []
    for key in keys:
        parts.extend(_hybrid_scalar_diagnostic_text(envelope.get(key)))
    return " ".join(parts).lower()


def _coherent_hybrid_terminal_envelope(result: dict[str, Any]) -> dict[str, Any] | None:
    trailing = _parse_hybrid_trailing_envelope(result.get("stdout"))
    if trailing is None:
        return None
    terminal = trailing.terminal
    if result.get("status") != "failed":
        return None
    if result.get("executor") != "commit_executor":
        return None
    if result.get("step"):
        return None
    failure_class = result.get("failure_class")
    if failure_class == FailureClass.BOT_FINDINGS_PENDING.value:
        if terminal.get("status") != "bot_findings_pending":
            return None
        if terminal.get("step") or terminal.get("executor"):
            return None
        return terminal
    if failure_class == FailureClass.TEST_FAILURE.value:
        if terminal.get("status") not in {"error", "failed"}:
            return None
        if terminal.get("step") not in {"run_pre_push_script", "wait_ci"}:
            return None
        if (terminal.get("step") == "wait_ci"
                and terminal.get("failure_class") != failure_class):
            return None
        terminal_executor = terminal.get("executor")
        if terminal_executor not in (None, "", "commit_executor"):
            return None
        return terminal
    return None


def _hybrid_bootstrap_diagnostic_haystacks(result: dict[str, Any]) -> tuple[str, str]:
    terminal = _coherent_hybrid_terminal_envelope(result)
    if terminal is None:
        full_haystack = " ".join(
            str(result.get(key, "") or "")
            for key in ("step", "stderr", "stdout", "executor")
        ).lower()
        error_channel_haystack = " ".join(
            str(result.get(key, "") or "")
            for key in ("step", "stderr", "executor")
        ).lower()
        return full_haystack, error_channel_haystack

    diagnostic_haystack = " ".join((
        _hybrid_bootstrap_text_from_keys(
            result,
            _HYBRID_BOOTSTRAP_OUTER_DIAGNOSTIC_KEYS,
        ),
        _hybrid_bootstrap_text_from_keys(
            terminal,
            _HYBRID_BOOTSTRAP_TERMINAL_DIAGNOSTIC_KEYS,
        ),
    )).lower()
    if terminal.get("step") == "wait_ci":
        # These are current failed-check diagnostics, unlike the successful
        # review transcript preceding the native commit terminal JSON.
        failures = terminal.get("ci_failures", [])
        if isinstance(failures, list):
            diagnostic_haystack += " " + " ".join(
                _hybrid_bootstrap_text_from_keys(failure, ("excerpt",))
                for failure in failures if isinstance(failure, dict)
            )
    error_channel_haystack = " ".join((
        _hybrid_bootstrap_text_from_keys(
            result,
            _HYBRID_BOOTSTRAP_ERROR_CHANNEL_KEYS,
        ),
        _hybrid_bootstrap_text_from_keys(
            terminal,
            _HYBRID_BOOTSTRAP_ERROR_CHANNEL_KEYS,
        ),
    )).lower()
    return diagnostic_haystack, error_channel_haystack


def _hybrid_bootstrap_fault_detected(
    result: dict[str, Any],
    files_in_scope: list[str],
) -> tuple[bool, str]:
    for rel_path in files_in_scope:
        if rel_path in _HYBRID_BOOTSTRAP_SURFACES:
            return True, f"hybrid delegation may not target bootstrap surface: {rel_path}"
    # Adapter/bootstrap error PHRASES carry error semantics on their own. Legacy
    # direct/unstructured failures still scan captured stdout exactly as before,
    # because a real supervisor or phase step can print a bridge-adapter load
    # fault there. Only mechanically coherent commit dispatcher aggregates narrow
    # stdout authority: their proven transcript prefix is historical text, while
    # explicit outer diagnostics and terminal top-level diagnostics, including
    # terminal stdout, remain authoritative.
    #
    # The load_bridge_config BridgeAdapterError load-fault messages ("Bridge config
    # not found at '...'", "Bridge config is not valid JSON", "Bridge config must be
    # a JSON object") are the same class. The provenance selector below keeps
    # direct/unstructured load faults fail-closed without letting a proven aggregate
    # transcript prefix impersonate a live bootstrap fault.
    full_haystack, error_channel_haystack = _hybrid_bootstrap_diagnostic_haystacks(result)
    for fragment in _HYBRID_BOOTSTRAP_ERROR_PHRASE_FRAGMENTS:
        if fragment in full_haystack:
            return True, f"hybrid delegation blocked for bootstrap/adapter fault: {fragment}"
    # A bare ".agent_bus/bridge_config.json" PATH mention -- one that carries no
    # load-error phrase caught above -- is only a real bootstrap fault when it
    # surfaces in an ERROR channel (the failed step name, its stderr, or the
    # executor id). A broad validation child -- e.g. a run_pre_push_script pytest
    # sweep -- routinely prints that path to stdout from unrelated bus-resolving
    # tests; classifying that incidental stdout text as an adapter fault wrongly
    # rejects an otherwise valid bounded recovery delegate (the pipeline-fix-37b
    # recovery context that stranded after Step 11). A real load fault that names
    # the path always carries a load-error phrase (BridgeAdapterError "Bridge config
    # not found at '...'", etc.), which is now caught above wherever it surfaces
    # (stdout included, e.g. a verbose dispatcher run of commit_executor); this
    # residual check only fail-closes on a phrase-less path mention in an error
    # channel, so an incidental stdout-only path stays safe.
    config_path_fragment = ".agent_bus/bridge_config.json"
    if config_path_fragment in error_channel_haystack:
        return True, (
            "hybrid delegation blocked for bootstrap/adapter fault: "
            f"{config_path_fragment}"
        )
    return False, ""


def _validate_hybrid_validation_spec(spec: Any) -> tuple[bool, list[dict[str, Any]] | None, str]:
    if not isinstance(spec, list) or not spec:
        return False, None, "delegate_implementer validation_spec must be a non-empty list"
    validated: list[dict[str, Any]] = []
    for item in spec:
        if not isinstance(item, dict):
            return False, None, "delegate_implementer validation_spec items must be objects"
        extra = sorted(set(item) - _HYBRID_VALIDATION_KEYS)
        if extra:
            return False, None, f"delegate_implementer validation_spec has unsupported fields: {extra}"
        if item.get("validator") != "pytest_targeted":
            return False, None, f"unsupported hybrid validator: {item.get('validator')!r}"
        targets = item.get("targets")
        if not isinstance(targets, list) or not targets:
            return False, None, "pytest_targeted requires a non-empty targets list"
        normalized_targets: list[str] = []
        for raw_target in targets:
            normalized = _normalize_hybrid_repo_relative(raw_target)
            if normalized is None:
                return False, None, f"invalid validator target: {raw_target!r}"
            if not _is_hybrid_validator_target(normalized):
                return False, None, f"validator target outside hybrid allowlist: {normalized}"
            normalized_targets.append(normalized)
        if len(set(normalized_targets)) != len(normalized_targets):
            return False, None, "pytest_targeted targets must be unique"
        validated.append({
            "validator": "pytest_targeted",
            "targets": normalized_targets,
        })
    return True, validated, ""


def _validate_delegate_implementer_payload(
    response: dict[str, Any],
) -> tuple[bool, dict[str, Any] | None, str]:
    extra_top_level = sorted(set(response) - _HYBRID_TOP_LEVEL_KEYS)
    if extra_top_level:
        return False, None, f"delegate_implementer response has unsupported top-level fields: {extra_top_level}"
    if "validation_commands" in response:
        return False, None, "delegate_implementer rejects raw validation_commands"
    commands = response.get("commands")
    if not isinstance(commands, list):
        return False, None, "delegate_implementer commands must be a singleton list"
    if len(commands) != 1:
        return False, None, "delegate_implementer commands must contain exactly one object"
    command = commands[0]
    if not isinstance(command, dict):
        return False, None, "delegate_implementer command entry must be an object"
    extra_command_fields = sorted(set(command) - _HYBRID_COMMAND_KEYS)
    if extra_command_fields:
        return False, None, f"delegate_implementer command has unsupported fields: {extra_command_fields}"
    if "args" in command:
        return False, None, "delegate_implementer rejects args"
    files_in_scope_raw = command.get("files_in_scope")
    if not isinstance(files_in_scope_raw, list) or not files_in_scope_raw:
        return False, None, "delegate_implementer files_in_scope must be a non-empty list"
    files_in_scope: list[str] = []
    for raw_path in files_in_scope_raw:
        normalized = _normalize_hybrid_repo_relative(raw_path)
        if normalized is None:
            return False, None, f"invalid files_in_scope entry: {raw_path!r}"
        if any(normalized.startswith(prefix) for prefix in _HYBRID_HARD_DENY_PREFIXES):
            return False, None, f"hybrid files_in_scope targets denied prefix: {normalized}"
        if normalized in _HYBRID_BOOTSTRAP_SURFACES:
            return False, None, f"hybrid files_in_scope targets bootstrap surface: {normalized}"
        if _has_hybrid_glob_meta(normalized):
            if not _is_hybrid_allowed_scope_pattern(normalized):
                return False, None, f"hybrid files_in_scope pattern is outside the bounded control-surface allowlist: {normalized}"
            files_in_scope.append(normalized)
            continue
        if not _is_hybrid_allowed_scope_path(normalized):
            return False, None, f"hybrid files_in_scope is outside the bounded control-surface allowlist: {normalized}"
        files_in_scope.append(normalized)
    if len(set(files_in_scope)) != len(files_in_scope):
        return False, None, "delegate_implementer files_in_scope entries must be unique"
    ok, validation_spec, detail = _validate_hybrid_validation_spec(command.get("validation_spec"))
    if not ok:
        return False, None, detail
    return True, {
        "summary": str(command.get("summary", "") or "").strip(),
        "why_not_shell_edit": str(command.get("why_not_shell_edit", "") or "").strip(),
        "files_in_scope": files_in_scope,
        "validation_spec": validation_spec,
    }, ""


def hybrid_validation_seconds(validation_spec: list[dict[str, Any]], timeout: int) -> tuple[int, ...]:
    """Retain existing per-target allowances, with one finite sequential ceiling."""
    from validation_execution import common

    common._budget_positive_int(timeout, "hybrid validator timeout")
    if not isinstance(validation_spec, list) or not validation_spec:
        raise common.ValidationBudgetError("HOLD: hybrid validation requires selected tests")
    seconds = []
    for item in validation_spec:
        if (not isinstance(item, dict) or set(item) != {"validator", "targets"} or item["validator"] != "pytest_targeted"
                or not isinstance(item["targets"], list) or not item["targets"]):
            raise common.ValidationBudgetError("HOLD: malformed hybrid validation specification")
        targets = item["targets"]
        # Preserve the earlier exact full-fleet allocation; no other module
        # receives a scalar increase from this scheduling change.
        seconds.append(max(timeout, 900 + 240 * (len(targets) - 1))
                       if "mu/tests/tools/test_workingrcx_fleet_apply.py" in targets else timeout)
    if sum(seconds) > common.VALIDATION_CEILING_SECONDS:
        raise common.ValidationBudgetError("HOLD: sequential hybrid validation exceeds the 7200s ceiling")
    return tuple(seconds)


def run_hybrid_validation(
    repo_root: Path, *, validation_spec: list[dict[str, Any]], timeout: int, workers: int = 4,
) -> dict[str, Any]:
    """Execute the existing ordered validators through shared bounded policy.

    Outer receipts and child-created validation evidence are retained outside
    the candidate. The unchanged final scope audit still rejects every other
    undeclared write. One source/command-bound enclosing clock covers all leaves;
    subsequent leaves cannot borrow their sequential reserve or restart it.
    """
    import xml.etree.ElementTree as ET
    from validation_execution import common, pytest_command, run_validation

    repo_root = Path(repo_root).resolve()
    requested = os.environ.get("RCX_VALIDATION_LOG_DIR")
    log_root = Path(requested).resolve() if requested else None
    if log_root is None or log_root.is_relative_to(repo_root):
        log_root = Path(tempfile.mkdtemp(prefix="rcx-hybrid-validation-", dir="/tmp"))
    run_root = log_root / ("hybrid-" + uuid.uuid4().hex)
    run_root.mkdir(parents=True, exist_ok=False)
    receipt = run_root / "result.json"
    started = datetime.now(timezone.utc).isoformat()
    start_ns = time.monotonic_ns()
    results: list[dict[str, Any]] = []
    temporary_roots: list[Path] = []
    result: dict[str, Any] = {}
    try:
        seconds = hybrid_validation_seconds(validation_spec, timeout)
        # Inspect every selection/worker prerequisite and the complete parent
        # allocation before admitting the first expensive child.
        base_env = common.validation_child_environment()
        base_env.update(PYTHONHASHSEED="0", PYTHONDONTWRITEBYTECODE="1",
                        RCX_VALIDATION_LOG_DIR=str(run_root / "children"))
        commands, environments, junit_paths = [], [], []
        for index, item in enumerate(validation_spec):
            command = pytest_command(item["targets"], profile="full", workers=workers,
                                     env=base_env, repo_root=repo_root)
            # Provider guards encode paths in NODE_OPTIONS. Keep temporary
            # execution paths free of volume-name spaces; durable evidence can
            # still reside on the explicitly selected recovery volume.
            scratch = Path(tempfile.mkdtemp(prefix="rcx-recovery-tmp-", dir="/tmp"))
            cache = Path(tempfile.mkdtemp(prefix="rcx-recovery-cache-", dir="/tmp"))
            temporary_roots.extend((scratch, cache))
            junit = run_root / f"validator-{index}.junit.xml"
            command += ["--basetemp", str(scratch / "pytest"), "--junitxml", str(junit)]
            commands.append(command)
            environments.append({**base_env, "TMPDIR": str(scratch), "TMP": str(scratch),
                                 "TEMP": str(scratch), "XDG_CACHE_HOME": str(cache)})
            junit_paths.append(junit)
        common.validation_parent_remaining(repo_root, seconds=sum(seconds), key="pytest_full")
        enclosing = common.admit_stage_budget(
            repo_root, key="pytest_full", command=[arg for cmd in commands for arg in cmd],
            baseline=sum(seconds), seconds=sum(seconds), ceiling=common.VALIDATION_CEILING_SECONDS,
            allocations=tuple((f"validator_{i}", value) for i, value in enumerate(seconds)), env=base_env,
        )
        for index, item in enumerate(validation_spec):
            result = run_validation(repo_root, commands[index], timeout=seconds[index], profile="full",
                key="pytest_full", env=environments[index], log_dir=run_root,
                enclosing_budget=enclosing, reserve_seconds=sum(seconds[index + 1:]))
            result.update(validator="pytest_targeted", targets=list(item["targets"]),
                          junit_path=str(junit_paths[index]))
            if result.get("ownership_hold") or result.get("interrupted"):
                result["validation_budget_hold"] = True
            if junit_paths[index].is_file():
                xml = junit_paths[index].read_bytes()
                result["junit_sha256"] = hashlib.sha256(xml).hexdigest()
                result["identities"] = sorted(
                    (case.get("classname", ""), case.get("name", ""),
                     sorted(node.tag for node in case if node.tag in {"failure", "error", "skipped"}))
                    for case in ET.fromstring(xml).iter("testcase"))
                result["executed_count"] = len(result["identities"])
            elif result["passed"]:
                result.update(passed=False, exit_code=125, status="validation_budget_hold",
                              validation_budget_hold=True, diagnostic="HOLD: successful pytest omitted its identities")
            Path(result["receipt_path"]).write_text(json.dumps(result, indent=2) + "\n")
            results.append(result)
            if not result["passed"]:
                break
    except (common.ValidationBudgetError, OSError, ValueError, TypeError, ET.ParseError) as exc:
        result = {**result, "validator": "pytest_targeted", "passed": False, "exit_code": 125,
                  "status": "validation_budget_hold", "validation_budget_hold": True,
                  "stdout": result.get("stdout", ""),
                  "stderr": result.get("stderr", "") + "\n" + str(exc),
                  "timed_out": result.get("timed_out", False), "rcx_process_released": False,
                  "targets": [target for item in (validation_spec if isinstance(validation_spec, list) else [])
                              if isinstance(item, dict) and isinstance(item.get("targets"), list)
                              for target in item["targets"]]}
    finally:
        # Uncertain writers retain scratch and provider guards as well as logs.
        # Cleanup here never constitutes process-tree release evidence.
        if not result.get("ownership_hold") and not result.get("interrupted"):
            for path in temporary_roots:
                shutil.rmtree(path)
    result = {**result, "validation_spec": validation_spec, "results": results,
              "hybrid_receipt_path": str(receipt), "started_at": started,
              "temporary_roots": [str(path) for path in temporary_roots],
              "finished_at": datetime.now(timezone.utc).isoformat(),
              "hybrid_elapsed_seconds": (time.monotonic_ns() - start_ns) / 1_000_000_000}
    receipt.write_text(json.dumps(result, indent=2) + "\n")
    return result


def _run_pytest_targeted_validator(
    repo_root: Path, *, targets: list[str], timeout: int,
) -> dict[str, Any]:
    return run_hybrid_validation(repo_root, validation_spec=[
        {"validator": "pytest_targeted", "targets": targets}], timeout=timeout)


def _run_hybrid_validation_spec(
    repo_root: Path, *, validation_spec: list[dict[str, Any]], timeout: int,
) -> dict[str, Any]:
    return run_hybrid_validation(repo_root, validation_spec=validation_spec, timeout=timeout)


def _build_delegate_implementer_prompt(
    repo_root: Path,
    *,
    wave_id: str,
    step: str,
    explanation: str,
    delegate_payload: dict[str, Any],
    module: Any,
) -> str:
    files_in_scope = delegate_payload["files_in_scope"]
    validation_spec = delegate_payload["validation_spec"]
    learning_context = load_relevant_learnings(
        "implementer",
        files_in_scope,
        repo_root,
    )
    locked_plan = "\n".join([
        "# Hybrid Recovery Repair",
        "",
        f"- Failure step: {step}",
        f"- Recovery explanation: {explanation or '(none provided)'}",
        f"- Delegate summary: {delegate_payload.get('summary') or '(none provided)'}",
        f"- Why not shell/edit: {delegate_payload.get('why_not_shell_edit') or '(not provided)'}",
        "",
        "## Writable Scope",
        *[f"- {path}" for path in files_in_scope],
        "",
        "## Recovery-Owned Verification",
        *[
            f"- {item['validator']}: {', '.join(item['targets'])}"
            for item in validation_spec
        ],
        "",
        "Do not modify any file outside the writable scope above.",
        "Do not modify validator modules unless explicitly listed in writable scope.",
        "Do not modify executor config, bridge config, implementer bootstrap files, or .git state.",
        "Recovery owns verification: return the code edits without running pytest or creating test scratch.",
        "The native validator runs the declared targets in its own temporary directory after your return.",
        "Recovery will audit surviving drift and local git-control immutability after your run.",
    ])
    return module.build_implementation_prompt(
        locked_plan,
        repo_root=repo_root,
        wave_id=wave_id,
        scope_hint=f"Hybrid recovery delegate for {step}",
        scope_contract=_hybrid_scope_contract(files_in_scope, validation_spec),
        learning_context=learning_context,
    )


def _run_delegate_implementer_action(
    repo_root: Path,
    *,
    result: dict[str, Any],
    wave_id: str,
    step: str,
    response: dict[str, Any],
    explanation: str,
    recovery_prompt_path: Any = None,
    verbose: bool = False,
    repair_list: _RepairList | None = None,
) -> dict[str, Any]:
    # The wave's list is checked first, before any status, baseline, helper
    # process or validation, so a refused plan leaves the lane exactly as it
    # was. Every delegated plan is checked, so one that is refused for another
    # reason as well still names each file off the list.
    if repair_list is None:
        repair_list = _load_repair_list(repo_root, wave_id)
    list_refusal = _delegate_repair_list_refusal(repo_root, repair_list, _delegate_plan_files(response))
    config = load_executor_config(repo_root)
    if not bool(config.get("hybrid_recovery_enabled", False)):
        return _delegate_refusal(
            list_refusal, "hybrid_recovery_enabled is false; delegate_implementer is disabled",
        )
    ok, delegate_payload, detail = _validate_delegate_implementer_payload(response)
    if not ok or delegate_payload is None:
        return _delegate_refusal(list_refusal, detail)
    if list_refusal:
        return _delegate_refusal(list_refusal, "")
    detail = _anti_theater_delegate_scope_rejection(repo_root, result, delegate_payload)
    if detail:
        return {"ok": False, "detail": detail, "result_update": None}
    blocked, blocked_detail = _hybrid_bootstrap_fault_detected(result, delegate_payload["files_in_scope"])
    if blocked:
        return {"ok": False, "detail": blocked_detail, "result_update": None}
    _update_recovery_status(
        repo_root,
        state="tier3_delegate_scope_validation",
        current_command="delegate_implementer scope validation",
        detail=_excerpt(explanation),
    )
    recovery_prompt_relpath = None
    if recovery_prompt_path is not None:
        prompt_path = Path(recovery_prompt_path)
        if prompt_path.is_absolute():
            try:
                prompt_path = prompt_path.relative_to(repo_root)
            except ValueError:
                prompt_path = Path()
        recovery_prompt_relpath = _normalize_hybrid_repo_relative(
            prompt_path.as_posix()
        )
    baseline_ok, baseline = _capture_hybrid_checkpoint(
        repo_root,
        files_in_scope=delegate_payload["files_in_scope"],
        exception_paths=_hybrid_exception_paths(
            recovery_prompt_relpath=recovery_prompt_relpath,
            result_exception_paths=_result_scratch_exception_paths(result),
        ),
    )
    if not baseline_ok:
        return {"ok": False, "detail": baseline["detail"], "result_update": None}
    from validation_execution import common, pytest_command

    implementer_timeout = int(
        config.get("timeouts", {}).get("recovery_implementer")
        or config.get("timeouts", {}).get("phase_b_executor", 1200)
    )
    validator_timeout = min(max(60, implementer_timeout), 300)
    try:
        seconds = hybrid_validation_seconds(delegate_payload["validation_spec"], validator_timeout)
        for item in delegate_payload["validation_spec"]:
            pytest_command(item["targets"], profile="full", workers=4, repo_root=repo_root,
                           env=common.validation_child_environment())
        remaining = common.validation_parent_remaining(repo_root, seconds=sum(seconds), key="pytest_full")
        if remaining is not None:
            parent = common.decode_stage_budget(os.environ[common.NATIVE_STAGE_BUDGET_ENV], repo_root)
            position = [name for name, _ in parent.allocations].index("pytest_full")
            reserve = sum(value for _, value in parent.allocations[position + 1:])
            if implementer_timeout + sum(seconds) + reserve > remaining:
                raise common.ValidationBudgetError("HOLD: hybrid implementer/validation cannot fit remaining parent and sequential reserve")
    except common.ValidationBudgetError as exc:
        held = common.validation_hold_result({"validation_budget_hold": True, "stderr": str(exc)},
                                             step="hybrid_validation_admission")
        return {"ok": False, "detail": str(exc), "result_update": held, **held}
    try:
        module = _load_phase_b_implementer_module(repo_root)
    except Exception as exc:
        return {
            "ok": False,
            "detail": f"could not load phase_b_implementer for hybrid recovery: {exc}",
            "result_update": None,
        }
    prompt = _build_delegate_implementer_prompt(
        repo_root,
        wave_id=wave_id,
        step=step,
        explanation=explanation,
        delegate_payload=delegate_payload,
        module=module,
    )
    implementer_result = module.invoke_implementer(
        repo_root,
        prompt,
        backend=str(
            config.get("backends", {}).get("phase_b_executor") or "codex"
        ),
        model_override=config.get("model_overrides", {}).get("phase_b_executor"),
        timeout=implementer_timeout,
        verbose=verbose,
        bus_dir=_active_bus_dir(),
    )
    exception_paths = _hybrid_exception_paths(
        implementer_result.get("job_id") or None,
        recovery_prompt_relpath=recovery_prompt_relpath,
        result_exception_paths=_result_scratch_exception_paths(result),
    )
    pre_validation_ok, pre_validation_audit = _audit_hybrid_checkpoint(
        repo_root,
        baseline=baseline,
        files_in_scope=delegate_payload["files_in_scope"],
        exception_paths=exception_paths,
    )
    if not pre_validation_ok:
        return {
            "ok": False,
            "detail": pre_validation_audit["detail"],
            "result_update": None,
            "implementer_result": implementer_result,
        }
    if implementer_result.get("status") != "success":
        return {
            "ok": False,
            "detail": (
                "delegate_implementer returned "
                f"{implementer_result.get('status')} (exit={implementer_result.get('exit_code')})"
            ),
            "result_update": {
                "stdout": implementer_result.get("output", ""),
                "stderr": implementer_result.get("stderr", ""),
            },
            "implementer_result": implementer_result,
            "pre_validation_audit": pre_validation_audit,
        }
    validator_targets = [
        target
        for item in delegate_payload["validation_spec"]
        for target in item["targets"]
    ]
    try:
        validator_result = _run_hybrid_validation_spec(
            repo_root,
            validation_spec=delegate_payload["validation_spec"],
            timeout=validator_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        command = exc.cmd if isinstance(exc.cmd, list) else [str(exc.cmd)]
        validator_result = {
            "validator": "pytest_targeted",
            "command": command,
            "targets": validator_targets,
            # TimeoutExpired may retain bytes even with text=True. Preserve
            # bounded progress/failure evidence for the next diagnosis turn.
            "stdout": _bounded_command_output(exc.stdout),
            "stderr": "\n".join(part for part in (
                f"hybrid validator timed out after {exc.timeout}s",
                _bounded_command_output(exc.stderr),
            ) if part),
            "exit_code": 124,
            "passed": False,
            "timed_out": True,
        }
    final_ok, final_audit = _audit_hybrid_checkpoint(
        repo_root,
        baseline=baseline,
        files_in_scope=delegate_payload["files_in_scope"],
        exception_paths=exception_paths,
    )
    hold = common.validation_hold_result(validator_result, step="hybrid_validation")
    if not final_ok:
        return {
            "ok": False,
            "detail": final_audit["detail"],
            "result_update": hold,
            **(hold or {}),
            "implementer_result": implementer_result,
            "validator_result": validator_result,
            "pre_validation_audit": pre_validation_audit,
            "final_audit": final_audit,
        }
    if not validator_result["passed"]:
        return {
            "ok": False,
            "detail": "hybrid validator failed",
            "result_update": {
                "stdout": validator_result["stdout"],
                "stderr": validator_result["stderr"],
                **(hold or {}),
            },
            **(hold or {}),
            "implementer_result": implementer_result,
            "validator_result": validator_result,
            "pre_validation_audit": pre_validation_audit,
            "final_audit": final_audit,
        }
    return {
        "ok": True,
        "detail": explanation or f"delegate_implementer applied; retrying {_retry_target(result, step)}",
        "implementer_result": implementer_result,
        "validator_result": validator_result,
        "pre_validation_audit": pre_validation_audit,
        "final_audit": final_audit,
    }


def _log_tier3_attempt(
    repo_root: Path, wave_id: str, step: str, failure_class: str,
    iteration: int, action: str, outcome: str, duration_s: float,
    detail: str = "", invocation_id: str = "",
    command_diagnostics: dict[str, Any] | None = None,
) -> None:
    """Persist a single Tier 3 recovery iteration to recovery_log.json."""
    attempts = _load_recovery_log(repo_root)
    attempt = RecoveryAttempt(
        timestamp=datetime.now(timezone.utc).isoformat(),
        wave_id=wave_id, step=step, failure_class=failure_class, tier=3,
        action=f"tier3_iter{iteration}_{action}", outcome=outcome,
        duration_s=duration_s, tokens_used=0, detail=detail,
        invocation_id=invocation_id,
    )
    record = asdict(attempt)
    if command_diagnostics is not None:
        record["command_diagnostics"] = command_diagnostics
    attempts.append(record)
    _save_recovery_log(repo_root, attempts)


def _bot_findings_no_durable_edits_terminal(
    repo_root: Path,
    *,
    wave_id: str,
    step: str,
    fc: str,
    iteration: int,
    action: str,
    detail: str,
    explanation: str,
    duration_s: float,
    invocation_id: str,
    loop_log: list[dict[str, Any]],
) -> dict[str, Any]:
    """Record the DISTINCT, fail-CLOSED terminal for a ``bot_findings_pending``
    iteration that produced no durable structured edit.

    ``recovered=False`` + ``exhausted=True`` so the existing ``exhausted=True``
    branch of ``_finish_recovery_status`` fires the ``pipeline_hard_fail`` pager
    event (INV_TYPED_FAIL_CLOSED_OUTCOMES); the ``no_durable_edits`` outcome and
    ``tier3_no_durable_edits`` state are DISTINCT from the generic, silent
    ``tier3_exhausted`` budget-burn so the no-durable-edits failure is
    actionable rather than indistinguishable from iteration exhaustion.

    Reuses this iteration's existing ``loop_log`` entry when present (one entry
    per iteration, matching the retry/verify paths) else appends a fresh one.
    """
    if loop_log and loop_log[-1].get("iteration") == iteration:
        loop_log[-1]["no_durable_edits"] = True
        loop_log[-1]["explanation"] = explanation
        loop_log[-1]["detail"] = detail
    else:
        loop_log.append({
            "iteration": iteration,
            "action": action,
            "detail": detail,
            "explanation": explanation,
            "duration_s": duration_s,
            "no_durable_edits": True,
        })
    _log_tier3_attempt(
        repo_root, wave_id, step, fc, iteration,
        action, "no_durable_edits", duration_s, detail,
        invocation_id=invocation_id,
    )
    _finish_recovery_status(
        repo_root,
        recovered=False,
        exhausted=True,
        outcome="no_durable_edits",
        action=action,
        detail=detail,
        state="tier3_no_durable_edits",
    )
    return {
        "recovered": False,
        "exhausted": True,
        "iterations": iteration,
        "log": loop_log,
    }


def _tier3_escalated_terminal(
    repo_root: Path,
    *,
    wave_id: str,
    step: str,
    fc: str,
    iteration: int,
    detail: str,
    duration_s: float,
    invocation_id: str,
    loop_log: list[dict[str, Any]],
) -> dict[str, Any]:
    """Record the ``escalated`` terminal: recovery needs human intervention.

    An agent's ``escalate`` ends here, and so does an iteration whose prompt
    cannot state the wave's list whole (``_RecoveryPromptOverCap``).
    """
    loop_log.append({
        "iteration": iteration, "action": "escalate",
        "detail": detail, "duration_s": duration_s})
    _log_tier3_attempt(repo_root, wave_id, step, fc, iteration,
                       "escalate", "escalated", duration_s, detail,
                       invocation_id=invocation_id)
    _finish_recovery_status(
        repo_root,
        recovered=False,
        exhausted=True,
        outcome="escalated",
        action="escalate",
        detail=detail,
        state="tier3_escalated",
    )
    return {"recovered": False, "exhausted": True,
            "iterations": iteration, "log": loop_log}


def _is_nonretryable_recovery_agent_failure(detail: str) -> bool:
    lowered = str(detail or "").lower()
    if not lowered:
        return False
    if "401 unauthorized" in lowered:
        return True
    if (
        "fatal error: codex cannot access session files" in lowered
        or ("thread/start failed" in lowered and "session files" in lowered)
        or ("thread/resume failed" in lowered and "session files" in lowered)
    ):
        return True
    if "failed to initialize rollout recorder" in lowered and "operation not permitted" in lowered:
        return True
    return False


def run_recovery_loop(
    repo_root: Path, result: dict[str, Any], wave_id: str,
    max_iterations: int = MAX_RECOVERY_ITERATIONS,
    verify_command: list[str] | None = None,
    invocation_id: str = "",
    bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Tier 3 LLM recovery loop: diagnose → fix → verify.

    Returns dict with: recovered, exhausted, iterations, log.
    All iterations are durably logged to recovery_log.json.
    """
    if bus_dir is not None:
        resolve_agent_bus_dir(repo_root, bus_dir)
        token = _ACTIVE_BUS_DIR.set(agent_bus_relpath(bus_dir))
        try:
            return run_recovery_loop(
                repo_root,
                result,
                wave_id,
                max_iterations=max_iterations,
                verify_command=verify_command,
                invocation_id=invocation_id,
            )
        finally:
            _ACTIVE_BUS_DIR.reset(token)
    loop_log: list[dict[str, Any]] = []
    fc = result.get("failure_class", result.get("recovery", {}).get("failure_class", "unknown"))
    step = _effective_result_step(result)
    failure_class = (
        FailureClass(fc)
        if fc in FailureClass._value2member_map_
        else FailureClass.UNKNOWN_ERROR
    )
    if not invocation_id:
        invocation_id = _new_invocation_id(wave_id, step, str(fc))
    current_status = _load_recovery_status(repo_root)
    if current_status.get("invocation_id") != invocation_id or not current_status.get("active"):
        attempts = _load_recovery_log(repo_root)
        _begin_recovery_status(
            repo_root,
            attempts=attempts,
            result=result,
            wave_id=wave_id,
            step=step,
            failure_class=failure_class,
            tier=3,
            prior_attempts=0,
            invocation_id=invocation_id,
        )
        _update_recovery_status(repo_root, max_iterations=max_iterations)

    # Read once, before any agent runs, so a repair this loop proposes is
    # checked against the list as launch bound it.
    repair_list = _load_repair_list(repo_root, wave_id)
    prior_refusal = ""
    for i in range(max_iterations):
        iteration_t0 = time.monotonic()
        iteration_diagnostics = None
        try:
            prompt = _build_diagnosis_prompt(
                result, wave_id, i, repo_root,
                repair_list=repair_list, prior_refusal=prior_refusal,
            )
        except _RecoveryPromptOverCap as exc:
            # The wave's list and the fixed instructions do not fit the agent's
            # input limit. No agent gets part of the list: recovery escalates
            # before this iteration's diagnosis, as an agent's escalate does.
            return _tier3_escalated_terminal(
                repo_root, wave_id=wave_id, step=step, fc=fc, iteration=i + 1,
                detail=str(exc), duration_s=round(time.monotonic() - iteration_t0, 3),
                invocation_id=invocation_id, loop_log=loop_log,
            )
        prior_refusal = ""
        try:
            agent_invocation = _resolve_recovery_agent_invocation(
                repo_root,
                wave_id=wave_id,
                step=step,
                iteration=i,
                prompt=prompt,
            )
        except Exception as exc:
            dur = round(time.monotonic() - iteration_t0, 3)
            detail = f"recovery agent setup failed: {exc}"
            loop_log.append({
                "iteration": i + 1,
                "action": "error",
                "detail": detail,
                "duration_s": dur,
            })
            _log_tier3_attempt(
                repo_root, wave_id, step, fc, i + 1,
                "error", "failed", dur, detail,
                invocation_id=invocation_id,
            )
            _update_recovery_status(
                repo_root,
                state="tier3_error",
                current_iteration=i + 1,
                child_pid=0,
                child_role="",
                current_command="",
                last_action="error",
                detail=_excerpt(detail),
            )
            continue

        command_label = _excerpt(agent_invocation["command_label"])
        _update_recovery_status(
            repo_root,
            state="tier3_waiting_on_agent",
            current_iteration=i + 1,
            last_action="diagnose",
            child_pid=0,
            child_role="",
            current_command=command_label,
            detail=_excerpt(_summarize_result_reason(result)),
        )

        # Call the configured recovery agent through the same bridge-config path
        # used by the rest of the pipeline surfaces.
        recovery_proc = None
        spec = agent_invocation["spec"]
        bridge_adapters = agent_invocation["bridge_adapters"]
        try:
            recovery_proc = subprocess.Popen(
                agent_invocation["cmd"],
                stdin=subprocess.PIPE if spec.prompt_via_stdin else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=repo_root,
                env=agent_invocation["env"],
                start_new_session=True,
            )
            _update_recovery_status(
                repo_root,
                child_pid=recovery_proc.pid,
                child_role=spec.name,
            )
            prompt_input = agent_invocation["prompt_input"] if spec.prompt_via_stdin else None
            stdout, stderr = recovery_proc.communicate(
                input=prompt_input,
                timeout=spec.timeout_s,
            )
            raw_response = bridge_adapters._normalize_stdout_for_adapter(  # ANTICHEAT_OK: recovery must parse the configured adapter's wrapped stdout
                spec,
                agent_invocation["cmd"],
                stdout,
            ).strip()
            stderr_response = bridge_adapters._normalize_stdout_for_adapter(  # ANTICHEAT_OK: codex may place authoritative output on stderr
                spec,
                agent_invocation["cmd"],
                stderr,
            ).strip()
            if stderr_response:
                if not raw_response:
                    raw_response = stderr_response
                else:
                    raw_response = f"{raw_response}\n[stderr]\n{stderr_response}".strip()
            if recovery_proc.returncode != 0:
                tail = _excerpt(raw_response or stderr_response or stderr or stdout)
                raise RuntimeError(
                    f"recovery agent '{spec.name}' exited {recovery_proc.returncode}: {tail}"
                )
        except subprocess.TimeoutExpired:
            _terminate_process_tree(recovery_proc)
            dur = round(time.monotonic() - iteration_t0, 3)
            detail = f"recovery agent '{spec.name}' timed out after {spec.timeout_s}s"
            loop_log.append({
                "iteration": i + 1, "action": "timeout",
                "detail": detail,
                "duration_s": dur})
            _log_tier3_attempt(repo_root, wave_id, step, fc, i + 1,
                               "timeout", "failed", dur, detail,
                               invocation_id=invocation_id)
            _update_recovery_status(
                repo_root,
                state="tier3_timeout",
                child_pid=0,
                child_role="",
                current_command="",
                last_action="timeout",
                detail=_excerpt(detail),
            )
            continue
        except Exception as exc:
            dur = round(time.monotonic() - iteration_t0, 3)
            detail = f"recovery agent invocation failed: {exc}"
            loop_log.append({
                "iteration": i + 1, "action": "error",
                "detail": detail,
                "duration_s": dur})
            _log_tier3_attempt(
                repo_root, wave_id, step, fc, i + 1,
                "error", "failed", dur, detail,
                invocation_id=invocation_id,
            )
            if _looks_like_upstream_connectivity_failure(detail):
                _finish_recovery_status(
                    repo_root,
                    recovered=True,
                    exhausted=False,
                    outcome="success",
                    action="retryable_upstream_connectivity",
                    detail=detail,
                    state="tier3_upstream_connectivity_retryable",
                )
                return {
                    "recovered": True,
                    "exhausted": False,
                    "iterations": i + 1,
                    "log": loop_log,
                }
            if _is_nonretryable_recovery_agent_failure(detail):
                _finish_recovery_status(
                    repo_root,
                    recovered=False,
                    exhausted=True,
                    outcome="exhausted",
                    action="exhausted",
                    detail=detail,
                    state="tier3_exhausted",
                )
                return {
                    "recovered": False,
                    "exhausted": True,
                    "iterations": i + 1,
                    "log": loop_log,
                }
            _update_recovery_status(
                repo_root,
                state="tier3_error",
                child_pid=0,
                child_role="",
                current_command="",
                last_action="error",
                detail=_excerpt(detail),
            )
            continue

        response = _parse_recovery_agent_response(raw_response)
        if response is None:
            dur = round(time.monotonic() - iteration_t0, 3)
            # PIPELINE-FIX-34 (2026-06-20): for bot_findings_pending a
            # non-actionable / meta-envelope-only response (e.g. a populated
            # `explanation` with no valid `action`, which _looks_like_recovery_
            # agent_response rejects so parsing returns None) yields NO durable
            # edit. Re-prompting the same agent burned the iteration budget into
            # the generic, silent `tier3_exhausted` terminal with indicator-only
            # evidence (bridge round-2 finding). Fail CLOSED on the DISTINCT
            # no_durable_edits terminal instead so pipeline_hard_fail fires.
            # Scoped to this class; every other class keeps the parse_error
            # retry below.
            if failure_class == FailureClass.BOT_FINDINGS_PENDING:
                detail = (
                    f"tier-3 bot_findings_pending iter {i + 1} returned a "
                    f"non-actionable/meta-envelope-only response with no durable "
                    f"structured edit: {raw_response[:160]}"
                )
                return _bot_findings_no_durable_edits_terminal(
                    repo_root, wave_id=wave_id, step=step, fc=fc,
                    iteration=i + 1, action="meta_envelope_only", detail=detail,
                    explanation="", duration_s=dur, invocation_id=invocation_id,
                    loop_log=loop_log,
                )
            loop_log.append({
                "iteration": i + 1, "action": "parse_error",
                "detail": f"could not parse response: {raw_response[:200]}",
                "duration_s": dur})
            _log_tier3_attempt(repo_root, wave_id, step, fc, i + 1,
                               "parse_error", "failed", dur,
                               f"could not parse response: {raw_response[:200]}",
                               invocation_id=invocation_id)
            _update_recovery_status(
                repo_root,
                state="tier3_parse_error",
                child_pid=0,
                child_role="",
                current_command="",
                last_action="parse_error",
                detail=_excerpt(raw_response[:200]),
            )
            continue
        if not isinstance(response, dict):
            dur = round(time.monotonic() - iteration_t0, 3)
            detail = "recovery agent response must be a JSON object"
            # Same fail-closed requirement for bot_findings_pending (defensive:
            # _parse_recovery_agent_response only yields a dict or None today).
            if failure_class == FailureClass.BOT_FINDINGS_PENDING:
                return _bot_findings_no_durable_edits_terminal(
                    repo_root, wave_id=wave_id, step=step, fc=fc,
                    iteration=i + 1, action="meta_envelope_only", detail=detail,
                    explanation="", duration_s=dur, invocation_id=invocation_id,
                    loop_log=loop_log,
                )
            loop_log.append({
                "iteration": i + 1,
                "action": "parse_error",
                "detail": detail,
                "duration_s": dur,
            })
            _log_tier3_attempt(
                repo_root, wave_id, step, fc, i + 1,
                "parse_error", "failed", dur, detail,
                invocation_id=invocation_id,
            )
            _update_recovery_status(
                repo_root,
                state="tier3_parse_error",
                child_pid=0,
                child_role="",
                current_command="",
                last_action="parse_error",
                detail=detail,
            )
            continue

        action = response.get("action", "skip")
        commands = response.get("commands", [])
        explanation = response.get("explanation", "")
        policy_rejection = _anti_theater_response_policy_rejection(result, response)
        if policy_rejection:
            # The policy ends recovery before any dispatch, but an edit or
            # delegated plan it blocks is still checked against the wave's
            # list: the recorded reason names each file off the list (or says
            # that the list cannot be read) first, and then the policy's reason.
            if action == "edit":
                list_refusal = _repair_list_refusal(
                    repo_root, repair_list, _edit_plan_paths(commands), repair="edit",
                )
            elif action == "delegate_implementer":
                list_refusal = _delegate_repair_list_refusal(
                    repo_root, repair_list, _delegate_plan_files(response),
                )
            else:
                list_refusal = ""
            if list_refusal:
                policy_rejection = f"{list_refusal}; and {policy_rejection}"
            dur = round(time.monotonic() - iteration_t0, 3)
            loop_log.append({
                "iteration": i + 1,
                "action": "policy_blocked",
                "detail": policy_rejection,
                "requested_action": action,
                "explanation": explanation,
                "duration_s": dur,
            })
            _log_tier3_attempt(
                repo_root, wave_id, step, fc, i + 1,
                "policy_blocked", "blocked", dur, policy_rejection,
                invocation_id=invocation_id,
            )
            _finish_recovery_status(
                repo_root,
                recovered=False,
                exhausted=True,
                outcome="policy_blocked",
                action="policy_blocked",
                detail=policy_rejection,
                state="tier3_policy_blocked",
            )
            return {
                "recovered": False,
                "exhausted": True,
                "iterations": i + 1,
                "log": loop_log,
            }
        _update_recovery_status(
            repo_root,
            child_pid=0,
            child_role="",
            current_command="",
            last_action=action,
            explanation=_excerpt(explanation),
            detail=_excerpt(explanation),
        )

        # Tier-3 short-circuit: if the recovery agent explicitly returns a
        # non-actionable action (skip/escalate) while more iterations remain,
        # subsequent iterations would burn equivalent codex invocations for the
        # same conclusion. Collapse to a single terminal record instead.
        #
        # Bot P1 fix (2026-04-17, PR #791 follow-up): exhausted must stay
        # False on deliberate non-actionable skip. `_finish_recovery_status`
        # emits `pipeline_hard_fail` pager events when exhausted=True, which
        # is INCORRECT operational severity for a deliberate agent skip.
        # Match the semantics of the existing non-short-circuit `skip` path
        # (line ~3510 in this file) which is explicitly non-exhausted.
        # An `escalate` action implies human-intervention-needed (matches
        # the existing `escalate` return path below which also keeps
        # exhausted=False). Setting exhausted=True here would trigger false
        # hard_fail alerts for cases the agent intentionally chose not to
        # auto-remediate.
        if action in {"skip", "escalate"} and i < max_iterations - 1:
            dur = round(time.monotonic() - iteration_t0, 3)
            detail = (
                f"tier-3 iter {i + 1} returned non-actionable action={action}; "
                f"short-circuiting remaining iterations"
            )
            loop_log.append({
                "iteration": i + 1,
                "action": action,
                "detail": detail,
                "explanation": explanation,
                "duration_s": dur,
                "short_circuited": True,
            })
            _log_tier3_attempt(
                repo_root, wave_id, step, fc, i + 1,
                action, "short_circuited", dur, detail,
                invocation_id=invocation_id,
            )
            # Bot P1 fix (PR #792 2nd-round finding): differentiate skip vs
            # escalate severity on short-circuit.
            #   - action="skip"     → agent can't fix but issue isn't
            #                         critical. NOT exhausted. No hard_fail
            #                         pager event.
            #   - action="escalate" → agent believes human intervention is
            #                         required. Genuine exhausted terminal
            #                         state. pipeline_hard_fail pager event
            #                         is the CORRECT severity.
            # Collapsing both into exhausted=False (Wave G initial fix)
            # hid legitimate escalate-hard-fail signal. Restore it.
            is_skip = (action == "skip")
            exhausted_flag = not is_skip  # False for skip, True for escalate
            _finish_recovery_status(
                repo_root,
                recovered=False,
                exhausted=exhausted_flag,
                outcome="short_circuited_non_actionable",
                action=action,
                detail=detail,
                state="tier3_short_circuited",
            )
            return {
                "recovered": False,
                "exhausted": exhausted_flag,
                "iterations": i + 1,
                "log": loop_log,
            }

        if action == "escalate":
            return _tier3_escalated_terminal(
                repo_root, wave_id=wave_id, step=step, fc=fc, iteration=i + 1,
                detail=explanation, duration_s=round(time.monotonic() - iteration_t0, 3),
                invocation_id=invocation_id, loop_log=loop_log,
            )

        if action == "skip":
            dur = round(time.monotonic() - iteration_t0, 3)
            loop_log.append({
                "iteration": i + 1, "action": "skip",
                "detail": explanation, "duration_s": dur})
            _log_tier3_attempt(repo_root, wave_id, step, fc, i + 1,
                               "skip", "skipped", dur, explanation,
                               invocation_id=invocation_id)
            _finish_recovery_status(
                repo_root,
                recovered=False,
                exhausted=False,
                outcome="skipped",
                action="skip",
                detail=explanation,
                state="tier3_skipped",
            )
            return {"recovered": False, "exhausted": False,
                    "iterations": i + 1, "log": loop_log}

        if action == "delegate_implementer":
            delegate_result = _run_delegate_implementer_action(
                repo_root,
                result=result,
                wave_id=wave_id,
                step=step,
                response=response,
                explanation=explanation,
                recovery_prompt_path=agent_invocation.get("prompt_path"),
                repair_list=repair_list,
            )
            if delegate_result.get("repair_list_refused"):
                prior_refusal = delegate_result["detail"]
            dur = round(time.monotonic() - iteration_t0, 3)
            loop_log.append({
                "iteration": i + 1,
                "action": "delegate_implementer",
                "detail": delegate_result["detail"],
                "duration_s": dur,
                "implementer_status": (
                    delegate_result.get("implementer_result", {}) or {}
                ).get("status"),
                "pre_validation_drift": (
                    delegate_result.get("pre_validation_audit", {}) or {}
                ).get("observed_drift", []),
                "final_drift": (
                    delegate_result.get("final_audit", {}) or {}
                ).get("observed_drift", []),
            })
            if delegate_result.get("ok"):
                retry_target = _retry_target(result, step)
                detail = delegate_result["detail"] or f"delegate_implementer applied; retrying {retry_target}"
                _log_tier3_attempt(
                    repo_root, wave_id, step, fc, i + 1,
                    "delegate_implementer", "retry_requested", dur, detail,
                    invocation_id=invocation_id,
                )
                _finish_recovery_status(
                    repo_root,
                    recovered=True,
                    exhausted=False,
                    outcome="retry_requested",
                    action="delegate_implementer",
                    detail=detail,
                    state="tier3_retry_requested",
                )
                return {
                    "recovered": True,
                    "exhausted": False,
                    "iterations": i + 1,
                    "log": loop_log,
                }
            result_update = delegate_result.get("result_update")
            if delegate_result.get("validation_budget_hold") is True:
                detail = delegate_result["detail"]
                _log_tier3_attempt(repo_root, wave_id, step, fc, i + 1,
                    "delegate_implementer", "validation_budget_hold", dur, detail,
                    invocation_id=invocation_id)
                _finish_recovery_status(repo_root, recovered=False, exhausted=True,
                    outcome="validation_budget_hold", action="delegate_implementer", detail=detail,
                    state="tier3_validation_hold")
                return {"recovered": False, "exhausted": True, "iterations": i + 1,
                        "log": loop_log, "status": "validation_budget_hold",
                        "validation_budget_hold": True, "failure_class": FailureClass.TERMINAL_POLICY.value,
                        "validation": delegate_result}
            if isinstance(result_update, dict):
                result = dict(result)
                if "stderr" in result_update:
                    result["stderr"] = result_update["stderr"]
                if "stdout" in result_update:
                    result["stdout"] = result_update["stdout"]
                _update_recovery_status(
                    repo_root,
                    state="tier3_verify_failed",
                    detail=_excerpt(_summarize_result_reason(result)),
                )
            else:
                _update_recovery_status(
                    repo_root,
                    state="tier3_delegate_failed",
                    detail=_excerpt(delegate_result["detail"]),
                )
            _log_tier3_attempt(
                repo_root, wave_id, step, fc, i + 1,
                "delegate_implementer", "failed", dur, delegate_result["detail"],
                invocation_id=invocation_id,
            )
            continue

        # PIPELINE-FIX-34 (2026-06-20): bot_findings_pending REQUIRES a durable
        # structured edit. A bot P1 finding is only remediated by changing files
        # (action="edit" with commands=[{file_path, old_text, new_text}]). This
        # gate dispatches BEFORE the generic shell/edit handlers so a non-edit
        # "fix" -- e.g. a shell command -- NEVER executes and mutates the tree
        # (bridge round-2 D2): a passing shell command is indicator-only theater
        # for a bot finding, not durable remediation. Edits are applied
        # ALL-OR-NOTHING via _apply_edits_atomically so a failed multi-edit can
        # never leave a partial durable edit behind while reporting failure
        # (bridge round-2 D3). When no durable edit results (non-edit action, or
        # an edit with empty/failed commands), record the DISTINCT, fail-CLOSED
        # no_durable_edits terminal -- recovered=False + exhausted=True so the
        # existing exhausted=True branch fires pipeline_hard_fail -- instead of
        # silently burning the iteration budget into the generic tier3_exhausted
        # (INV_TYPED_FAIL_CLOSED_OUTCOMES).
        #
        # Scoped to this class only; every other failure class keeps the generic
        # shell/edit dispatch below unchanged. The deliberate `skip`
        # (exhausted=False) / `escalate` (exhausted=True) split severity (Bot P1
        # fix, PR #792), the anti-theater policy rejection, and the
        # `delegate_implementer` code-writing path all short-circuit and
        # return/continue ABOVE this point, so those legitimate non-edit recovery
        # paths are left untouched.
        if failure_class == FailureClass.BOT_FINDINGS_PENDING:
            refusal = (
                _repair_list_refusal(
                    repo_root, repair_list, _edit_plan_paths(commands), repair="edit",
                )
                if action == "edit"
                else ""
            )
            if refusal:
                # Refused as a whole before any write; the dev terminal follows.
                action_applied = False
                loop_log.append({
                    "iteration": i + 1, "action": "edit",
                    "results": [refusal], "detail": explanation,
                    "duration_s": round(time.monotonic() - iteration_t0, 3)})
            elif action == "edit":
                _update_recovery_status(
                    repo_root,
                    state="tier3_applying_edit",
                )
                action_applied, edit_results = _apply_edits_atomically(
                    commands, repo_root
                )
                loop_log.append({
                    "iteration": i + 1, "action": "edit",
                    "results": edit_results, "detail": explanation,
                    "duration_s": round(time.monotonic() - iteration_t0, 3)})
            else:
                # Non-edit action: do NOT execute it (no shell mutation, etc.).
                action_applied = False
            if not action_applied:
                dur = round(time.monotonic() - iteration_t0, 3)
                if refusal:
                    detail = (
                        f"tier-3 bot_findings_pending iter {i + 1}: action=\"edit\" "
                        f"applied no durable structured edit ({refusal})"
                    )
                elif action == "edit":
                    detail = (
                        f"tier-3 bot_findings_pending iter {i + 1}: action=\"edit\" "
                        f"applied no durable structured edit (empty or failed "
                        f"commands)"
                    )
                else:
                    detail = (
                        f"tier-3 bot_findings_pending iter {i + 1} returned non-edit "
                        f"action={action!r}; bot remediation requires a durable "
                        f"structured edit (action=\"edit\")"
                    )
                return _bot_findings_no_durable_edits_terminal(
                    repo_root, wave_id=wave_id, step=step, fc=fc,
                    iteration=i + 1, action=action, detail=detail,
                    explanation=explanation, duration_s=dur,
                    invocation_id=invocation_id, loop_log=loop_log,
                )
            # action == "edit" and applied -- fall through to verify/retry below.
        elif action == "shell":
            cmd_results = []
            command_evidence = []
            command_count = 0
            blocked = False
            executed = 0
            all_ok = True
            _update_recovery_status(
                repo_root,
                state="tier3_running_shell",
                current_command=_excerpt(commands[0] if commands else ""),
            )
            for command_index, cmd in enumerate(commands):
                if not isinstance(cmd, str):
                    continue
                command_count += 1
                if _is_dangerous_command(cmd):
                    cmd_results.append(f"BLOCKED: {_bounded_text_ends(cmd, 1000)}")
                    blocked = True
                    all_ok = False
                    evidence = recovery_command_diagnostic(cmd, outcome="blocked", reason="dangerous command blocked")
                elif _targets_git_internals(cmd):
                    cmd_results.append(f"BLOCKED (sensitive path): {_bounded_text_ends(cmd, 1000)}")
                    blocked = True
                    all_ok = False
                    evidence = recovery_command_diagnostic(cmd, outcome="blocked", reason="sensitive path blocked")
                else:
                    try:
                        cmd_proc = subprocess.run(
                            cmd, shell=True, capture_output=True, text=True,
                            timeout=_SHELL_TIMEOUT, cwd=repo_root)
                        executed += 1
                        if cmd_proc.returncode != 0:
                            all_ok = False
                        evidence = recovery_command_diagnostic(cmd,
                            outcome="passed" if cmd_proc.returncode == 0 else "failed",
                            exit_code=cmd_proc.returncode, stdout=cmd_proc.stdout, stderr=cmd_proc.stderr)
                        cmd_results.append(f"exit={cmd_proc.returncode}: {evidence['stdout'][:200]}")
                    except subprocess.TimeoutExpired as exc:
                        all_ok = False
                        evidence = recovery_command_diagnostic(cmd, outcome="timeout",
                            stdout=exc.stdout, stderr=exc.stderr, reason=f"command timed out after {_SHELL_TIMEOUT}s")
                        cmd_results.append(f"TIMEOUT: {evidence['command']}")
                    except OSError as exc:
                        all_ok = False
                        evidence = recovery_command_diagnostic(cmd, outcome="error", reason=str(exc))
                        cmd_results.append(f"ERROR: {evidence['reason']}")
                command_evidence.append({"command_index": command_index + 1, **evidence})
                command_evidence = command_evidence[-_RECOVERY_DIAGNOSTIC_MAX_COMMANDS:]
                cmd_results = cmd_results[-_RECOVERY_DIAGNOSTIC_MAX_COMMANDS:]
            iteration_diagnostics = {"iteration": i + 1, "commands": command_evidence,
                                     "omitted_commands": command_count - len(command_evidence)}
            result = {**result, "last_recovery_diagnostics": iteration_diagnostics}
            loop_log.append({
                "iteration": i + 1, "action": "shell",
                "commands": [entry["command"] for entry in command_evidence], "results": cmd_results,
                "command_diagnostics": iteration_diagnostics,
                "blocked": blocked, "detail": explanation,
                "duration_s": round(time.monotonic() - iteration_t0, 3)})
            action_applied = executed > 0 and all_ok and not blocked

        elif action == "edit":
            refusal = _repair_list_refusal(
                repo_root, repair_list, _edit_plan_paths(commands), repair="edit",
            )
            if refusal:
                # Every file is checked before the first write, so a plan
                # naming one other file leaves every file as it was.
                dur = round(time.monotonic() - iteration_t0, 3)
                loop_log.append({
                    "iteration": i + 1, "action": "edit", "refused": True,
                    "results": [refusal], "detail": refusal,
                    "explanation": explanation, "duration_s": dur})
                _log_tier3_attempt(
                    repo_root, wave_id, step, fc, i + 1,
                    "edit", "failed", dur, refusal,
                    invocation_id=invocation_id,
                )
                _update_recovery_status(
                    repo_root,
                    state="tier3_repair_refused",
                    detail=_excerpt(refusal),
                )
                prior_refusal = refusal
                continue
            edit_results = []
            edit_successes = 0
            edit_failures = 0
            _update_recovery_status(
                repo_root,
                state="tier3_applying_edit",
            )
            for edit in commands:
                if isinstance(edit, dict):
                    ok, msg = _apply_edit(edit, repo_root)
                    edit_results.append(msg)
                    if ok:
                        edit_successes += 1
                    else:
                        edit_failures += 1
            loop_log.append({
                "iteration": i + 1, "action": "edit",
                "results": edit_results, "detail": explanation,
                "duration_s": round(time.monotonic() - iteration_t0, 3)})
            action_applied = edit_successes > 0 and edit_failures == 0
        else:
            action_applied = False

        # Verify: re-run the failed gate/check if a verify command is provided
        if verify_command:
            try:
                _update_recovery_status(
                    repo_root,
                    state="tier3_verifying",
                    current_command=_excerpt(" ".join(verify_command)),
                )
                verify_proc = subprocess.run(
                    verify_command, capture_output=True, text=True,
                    timeout=_SHELL_TIMEOUT, cwd=repo_root)
                if verify_proc.returncode == 0:
                    dur = round(time.monotonic() - iteration_t0, 3)
                    loop_log.append({
                        "iteration": i + 1, "action": "verify_pass",
                        "detail": "verification passed"})
                    _log_tier3_attempt(repo_root, wave_id, step, fc, i + 1,
                                       action, "success", dur, "verification passed",
                                       invocation_id=invocation_id, command_diagnostics=iteration_diagnostics)
                    _finish_recovery_status(
                        repo_root,
                        recovered=True,
                        exhausted=False,
                        outcome="success",
                        action=action,
                        detail="verification passed",
                        state="tier3_verify_pass",
                    )
                    return {"recovered": True, "exhausted": False,
                            "iterations": i + 1, "log": loop_log}
                # Update result with new error for next iteration
                result = dict(result)
                result["stderr"] = verify_proc.stderr
                result["stdout"] = verify_proc.stdout
                _update_recovery_status(
                    repo_root,
                    state="tier3_verify_failed",
                    detail=_excerpt(_summarize_result_reason(result)),
                )
            except (subprocess.TimeoutExpired, OSError):
                pass
        elif action in {"shell", "edit"} and action_applied:
            dur = round(time.monotonic() - iteration_t0, 3)
            retry_target = _retry_target(result, step)
            detail = explanation or f"{action} applied; retrying {retry_target}"
            _log_tier3_attempt(
                repo_root, wave_id, step, fc, i + 1,
                action, "retry_requested", dur, detail,
                invocation_id=invocation_id,
                command_diagnostics=iteration_diagnostics,
            )
            _finish_recovery_status(
                repo_root,
                recovered=True,
                exhausted=False,
                outcome="retry_requested",
                action=action,
                detail=detail,
                state="tier3_retry_requested",
            )
            return {
                "recovered": True,
                "exhausted": False,
                "iterations": i + 1,
                "log": loop_log,
            }
        # Log iteration outcome (verify failed or no verify command)
        dur = round(time.monotonic() - iteration_t0, 3)
        _log_tier3_attempt(repo_root, wave_id, step, fc, i + 1,
                           action, "failed", dur, explanation,
                           invocation_id=invocation_id, command_diagnostics=iteration_diagnostics)

    _finish_recovery_status(
        repo_root,
        recovered=False,
        exhausted=True,
        outcome="exhausted",
        action="exhausted",
        detail=f"max {max_iterations} Tier 3 iterations exhausted",
        state="tier3_exhausted",
    )
    return {"recovered": False, "exhausted": True,
            "iterations": max_iterations, "log": loop_log}


# ---------------------------------------------------------------------------
# Recovery log
# ---------------------------------------------------------------------------

MAX_LOG_ENTRIES = 500

# ---------------------------------------------------------------------------
# Learning store -- persistent pattern promotion/demotion (Tier B)
# Design doc: mu/docs/agents/PipelineRecovery.v0.md lines 156-251
# ---------------------------------------------------------------------------

LEARNED_PATTERNS_FILE = ".agent_bus/recovery/learned_patterns.json"
# Durable dead-letter directory for deferred syncs that could not acquire
# the main-repo lock within the finite flush timeout.  Each pending store
# snapshot is written as a uniquely-named JSON file so the write does NOT
# require the main-repo lock (per-file atomicity only).  The next successful
# _sync_to_main_repo drains these files under the lock, folding them into
# the merged output before the atomic rename, then deletes them.  This is
# the mechanism that satisfies the Tier B persistence contract (design doc
# line 172) when the in-memory _pending_main_repo_syncs list would otherwise
# die with the process — Bridge R9 re-entry Finding 1.
LEARNED_PATTERNS_INBOX_DIR = ".agent_bus/recovery/learned_patterns.inbox"
PROMOTION_THRESHOLD = 3        # success count required for promotion
PROMOTION_WAVE_THRESHOLD = 2   # distinct wave_ids required for promotion
DEMOTION_LOCK_THRESHOLD = 3    # permanent Tier 3 lock after this many demotions
EXPIRY_DAYS = 30               # pattern expiry (days since last success)
CLEANUP_DAYS = 90              # pattern cleanup (days since last update)
LOCK_TIMEOUT_S = 5             # max wait for main-repo file lock
FLUSH_LOCK_TIMEOUT_S = 30      # max wait for lock at process exit (atexit flush)
MIN_FINGERPRINT_LENGTH = 16    # minimum normalized fingerprint length for promotion

# Module-level state for deferred main-repo syncs (lock-timeout fallback).
# Best-effort in-memory retry between recovery events.  For at-exit
# durability (when the process cannot wait for the main-repo lock), see
# LEARNED_PATTERNS_INBOX_DIR and _inbox_write_snapshot().
_pending_main_repo_syncs: list[tuple[Path, dict]] = []


class LearnedMatch(NamedTuple):
    """Result from check_learned_patterns when a promoted pattern matches."""
    failure_class: FailureClass
    tier: int
    pattern_id: str
    action: str


def _normalize_fingerprint(raw: str) -> str:
    """Strip whitespace and collapse consecutive whitespace to single spaces.

    Applied at both observation (storage/hashing) and lookup (matching) time
    to ensure consistent fingerprint comparison.
    """
    return " ".join(raw.split())


def _extract_classifier_signal(result: dict[str, Any]) -> str:
    """Replicate classify_failure's signal extraction without classification.

    Extracts stderr, stdout, parses embedded JSON via _parse_json_object,
    extracts embedded_reason via _summarize_json_value, and returns combined
    text. This is the same processed signal that classify_failure() inspects
    at its combined_text variable (lines 122-124).
    """
    try:
        stderr = result.get("stderr", "")
        stdout = result.get("stdout", "")
        embedded_stdout = _parse_json_object(stdout)
        embedded_stderr = _parse_json_object(stderr)
        embedded_reason = " ".join(
            part
            for part in (
                _summarize_json_value(embedded_stdout),
                _summarize_json_value(embedded_stderr),
            )
            if part
        )
        combined_text = " ".join(
            part for part in (stderr, stdout, embedded_reason)
            if isinstance(part, str) and part
        )
        reason_text = _summarize_result_reason(result)
        step = _effective_result_step(result)
        if reason_text:
            prefix = f"{step}: {reason_text}" if step else reason_text
            if combined_text:
                normalized_prefix = _normalize_fingerprint(prefix)
                normalized_combined = _normalize_fingerprint(combined_text)
                if normalized_prefix in normalized_combined:
                    return combined_text
                return f"{prefix} {combined_text}"
            return prefix
        return combined_text
    except Exception:
        return result.get("stderr", "")


def _has_avx_support() -> bool:
    """Check if the CPU supports AVX instructions.

    Returns True on non-x86 platforms (AVX is x86-specific).
    """
    import platform
    machine = platform.machine().lower()
    if machine not in ("x86_64", "amd64", "i386", "i686"):
        return True  # non-x86, AVX not applicable
    if sys.platform == "linux":
        try:
            with open("/proc/cpuinfo", "r") as f:
                cpuinfo = f.read()
            return "avx" in cpuinfo.lower()
        except OSError:
            return True  # can't check, assume present
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["sysctl", "-n", "hw.optional.avx1_0"],
                capture_output=True, text=True, timeout=5)
            return proc.stdout.strip() == "1"
        except (subprocess.TimeoutExpired, OSError):
            return True  # can't check, assume present
    return True  # unknown platform, assume present


def _environment_tags() -> list[str]:
    """Capture the current machine's environment context.

    Returns a sorted list of tags: [sys.platform] plus optional capability
    tags ("no-avx", "no-claude-cli") per design doc lines 288-294.
    """
    try:
        tags = [sys.platform]
        if not _has_avx_support():
            tags.append("no-avx")
        if shutil.which("claude") is None:
            tags.append("no-claude-cli")
        return sorted(tags)
    except Exception:
        return [sys.platform]


def _environment_matches(pattern_tags: list[str] | None) -> bool:
    """Check if the current environment matches a pattern's recorded tags.

    Returns True if pattern_tags is empty/None (backwards compatibility).
    Returns True on exact set equality with current _environment_tags().
    Fail-closed: returns False on any exception.
    """
    try:
        if not pattern_tags:
            return True  # backwards compat: pre-environment patterns are universal
        current = _environment_tags()
        return sorted(pattern_tags) == sorted(current)
    except Exception:
        return False


def _resolve_main_repo_root(repo_root: Path) -> Path:
    """Return the main repo root for merge-on-sync persistence.

    Uses git rev-parse --git-common-dir to find the common git dir.
    If repo_root is already the main repo, returns repo_root unchanged.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse",
             "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            return repo_root
        common_dir = Path(proc.stdout.strip())
        # The main repo working tree is the parent of .git
        main_root = common_dir.parent
        if main_root == repo_root:
            return repo_root  # already main repo
        if main_root.is_dir():
            return main_root
        return repo_root
    except (subprocess.TimeoutExpired, OSError):
        return repo_root


def _merge_stores(base: dict, incoming: dict) -> dict:
    """Pure-function union merge per design doc line 251.

    All pattern_ids from both inputs are unioned. Same-id conflicts use
    per-field merge:

    - When both records share the same ``environment_tags`` (or either is
      empty for backwards compatibility), higher ``success_count`` wins
      and ties are broken by more recent ``updated_at``.  This is the
      same-environment cross-worktree case — pooling evidence is safe.

    - When the two records have DIFFERENT non-empty ``environment_tags``,
      the more recent ``updated_at`` wins regardless of ``success_count``.
      Environment change is a counter-reset event (design doc lifecycle
      diagram lines 210–214: "different machine" / "env change" → "Reset
      counter"), so the latest observation represents the pattern's
      current era.  Using ``success_count`` as the tiebreaker would
      resurrect the stale old-environment snapshot with its (higher)
      pre-reset counter and silently drop the reset that
      ``observe_outcome`` just performed (Bridge R1 Finding 3).

    ``distinct_wave_ids`` is set-unioned only when both records share the
    same environment_tags; when environments differ, it is taken from the
    winning record only (no cross-environment union).
    """
    base_patterns = base.get("patterns", {})
    incoming_patterns = incoming.get("patterns", {})
    merged_patterns: dict[str, dict] = {}

    all_ids = set(base_patterns.keys()) | set(incoming_patterns.keys())
    for pid in all_ids:
        b_rec = base_patterns.get(pid)
        i_rec = incoming_patterns.get(pid)
        if b_rec is None:
            merged_patterns[pid] = dict(i_rec)
            continue
        if i_rec is None:
            merged_patterns[pid] = dict(b_rec)
            continue
        # Both exist — per-field merge.
        b_sc = b_rec.get("success_count", 0)
        i_sc = i_rec.get("success_count", 0)
        b_env = b_rec.get("environment_tags", []) or []
        i_env = i_rec.get("environment_tags", []) or []
        # "Environments match" covers exact equality plus the backwards
        # compat case where either side predates environment tagging.
        envs_match_or_empty = (
            sorted(b_env) == sorted(i_env) or not b_env or not i_env
        )
        if not envs_match_or_empty:
            # Cross-environment conflict — updated_at is the authoritative
            # "era" marker.  Deterministic tiebreak on equal timestamps:
            # incoming wins (treat incoming as the newer-arriving writer).
            b_ts = b_rec.get("updated_at", "")
            i_ts = i_rec.get("updated_at", "")
            if i_ts > b_ts:
                winner, loser = i_rec, b_rec
            elif b_ts > i_ts:
                winner, loser = b_rec, i_rec
            else:
                winner, loser = i_rec, b_rec
        elif b_sc > i_sc:
            winner, loser = b_rec, i_rec
        elif i_sc > b_sc:
            winner, loser = i_rec, b_rec
        else:
            # Same-environment tie: break by more recent updated_at.
            b_ts = b_rec.get("updated_at", "")
            i_ts = i_rec.get("updated_at", "")
            if i_ts > b_ts:
                winner, loser = i_rec, b_rec
            else:
                winner, loser = b_rec, i_rec
        merged_rec = dict(winner)
        # Safety ratchet fields: always take the strictest value from
        # BOTH records to prevent a stale high-success snapshot from
        # resurrecting a demoted or permanently-locked pattern.
        merged_demotion = max(
            winner.get("demotion_count", 0),
            loser.get("demotion_count", 0),
        )
        merged_locked = (
            winner.get("permanently_locked", False)
            or loser.get("permanently_locked", False)
        )
        merged_rec["demotion_count"] = merged_demotion
        merged_rec["permanently_locked"] = merged_locked
        if merged_locked:
            merged_rec["promoted_tier"] = 3
        elif merged_demotion > 0:
            # Demotion ratchet: when either record has demotion history,
            # take the worst (highest-numbered / most-demoted) tier to
            # prevent a stale high-success snapshot from resurrecting a
            # demoted pattern back to a lower tier number.
            w_tier = winner.get("promoted_tier")
            l_tier = loser.get("promoted_tier")
            # Treat None as "not promoted" (no tier to ratchet)
            if w_tier is not None and l_tier is not None:
                merged_rec["promoted_tier"] = max(w_tier, l_tier)
            elif l_tier is not None:
                merged_rec["promoted_tier"] = l_tier
            # else: winner's tier stands (loser has no tier)
        # distinct_wave_ids merge is environment-aware
        w_env = winner.get("environment_tags", [])
        l_env = loser.get("environment_tags", [])
        w_waves = winner.get("distinct_wave_ids", [])
        l_waves = loser.get("distinct_wave_ids", [])
        if sorted(w_env) == sorted(l_env) or not w_env or not l_env:
            # Same environment (or backwards-compat empty): set-union
            merged_rec["distinct_wave_ids"] = sorted(
                set(w_waves) | set(l_waves)
            )
        else:
            # Different environments: take winner's only
            merged_rec["distinct_wave_ids"] = list(w_waves)
        merged_patterns[pid] = merged_rec

    # Metadata: use more recent last_modified
    base_meta = base.get("metadata", {})
    incoming_meta = incoming.get("metadata", {})
    if incoming_meta.get("last_modified", "") > base_meta.get("last_modified", ""):
        merged_meta = dict(incoming_meta)
    else:
        merged_meta = dict(base_meta)

    return {"patterns": merged_patterns, "metadata": merged_meta}


def _overlay_ratchet_record(base: dict, incoming: dict) -> dict:
    """Overlay ``incoming`` record on top of ``base`` with a safety ratchet.

    Same-repo overlay semantics: the incoming (caller's authoritative)
    snapshot wins for normal scalar fields such as ``action``,
    ``success_count``, ``failure_count``, ``last_success``, and
    ``updated_at``.  However, the monotonically-growing safety triad —
    ``demotion_count``, ``permanently_locked``, and (conditionally)
    ``promoted_tier`` — must survive stale concurrent writers.

    Field-level rules:

    - ``demotion_count``: always ``max(base, incoming)``.  ``dc`` is
      append-only in the live code (``observe_outcome`` only
      increments it); any decrease in the incoming view is stale.

    - ``permanently_locked``: always ``base OR incoming``.  Once a
      pattern is permanently locked, no stale writer may unlock it.

    - ``promoted_tier``: tricky.  Unlike ``dc`` and ``locked``, tier is
      NOT monotonic — ``observe_outcome`` legitimately re-promotes a
      demoted pattern back to tier 1 after enough fresh successes, and
      legitimately demotes it back later.  Unconditional ``max`` would
      freeze the tier at the worst value ever seen and block every
      re-promotion, which breaks the live failure-recovery loop.

      We only pin the tier when the caller's view is provably stale on
      demotion state — i.e. when ``incoming.dc < base.dc``.  Because
      ``dc`` is append-only, this inequality uniquely identifies a
      writer that failed to observe a demotion already on disk.  For
      ``incoming.dc == base.dc`` (same demotion view, legitimate
      re-promotion or concurrent writer that agrees) and for
      ``incoming.dc > base.dc`` (caller is demoting further, strictly
      ahead of disk), the caller's tier is authoritative.

      When the merged record ends up ``permanently_locked``, the tier
      is forced to 3 regardless of staleness — a locked pattern must
      not be addressable.

    Reason: repairs Bridge R5 Finding 12 / R9 re-entry Finding 1 (same
    ``pattern_id`` stale concurrent overlay erasing a recorded
    demotion) without regressing ``observe_outcome``'s single-writer
    re-promotion loop, which the earlier unconditional-``max`` ratchet
    broke (see ``test_permanent_lock_after_3_demotions``).  The
    cross-worktree ``_merge_stores`` path uses a different policy (it
    has environment tags and an updated_at tie-break and is re-entered
    only on linked-worktree sync) — do not conflate the two.
    """
    merged = dict(incoming)
    base_dc = base.get("demotion_count", 0)
    incoming_dc = incoming.get("demotion_count", 0)
    merged_dem = max(base_dc, incoming_dc)
    merged_locked = (
        base.get("permanently_locked", False)
        or incoming.get("permanently_locked", False)
    )
    merged["demotion_count"] = merged_dem
    merged["permanently_locked"] = merged_locked
    # distinct_wave_ids: environment-aware merge, mirroring
    # ``_merge_stores`` semantics exactly.
    #
    # - Same environment (or either side empty for backwards compat):
    #   set-union, so concurrent same-pattern writers with different
    #   wave attributions each contribute to the cumulative set.
    #   Without this union, the later overlay save drops the prior
    #   writer's wave evidence (Bridge R8 Finding 2: same-repo
    #   overlay merge drops same-ID success and wave evidence under
    #   stale concurrent writers).
    #
    # - Different non-empty environments: take ``incoming`` only
    #   (already set by ``merged = dict(incoming)`` above).  This is
    #   the counter-reset path — ``observe_outcome`` resets the
    #   pattern when the environment changes (see
    #   ``test_environment_change_resets_counters``), so the base
    #   record on disk is from a prior "era" whose wave attributions
    #   do NOT carry forward.  Unconditional union would resurrect
    #   the stale old-environment wave list and silently invert the
    #   reset.
    base_env = base.get("environment_tags", []) or []
    incoming_env = incoming.get("environment_tags", []) or []
    envs_match_or_empty = (
        sorted(base_env) == sorted(incoming_env) or not base_env or not incoming_env
    )
    if envs_match_or_empty:
        base_waves = base.get("distinct_wave_ids", []) or []
        incoming_waves = incoming.get("distinct_wave_ids", []) or []
        merged["distinct_wave_ids"] = sorted(set(base_waves) | set(incoming_waves))
    # else: merged["distinct_wave_ids"] already holds incoming's list
    # from the ``merged = dict(incoming)`` at the top of the function.
    if merged_locked:
        # Locked pattern: force lowest (strictest) tier so it never
        # exits the permanently_locked state via a stale caller.
        merged["promoted_tier"] = 3
    elif incoming_dc < base_dc:
        # Stale-writer detection: caller observed a dc lower than disk,
        # which is only possible if they missed a demotion already
        # recorded.  Treat their tier as untrusted and keep the
        # on-disk tier to prevent resurrection.  Treat None as "no
        # tier to ratchet".
        b_tier = base.get("promoted_tier")
        if b_tier is not None:
            merged["promoted_tier"] = b_tier
        # else: base has no tier — incoming's tier (already in merged)
        # stands; there's nothing to ratchet against.
    # else: incoming_dc >= base_dc — caller saw at least as many
    # demotions as disk, so their tier change (either demoting further
    # or re-promoting after enough successes) is authoritative and the
    # incoming tier (already in merged) stands unchanged.
    return merged


def _validate_pattern_record(record: dict) -> bool:
    """Check that a pattern record has required fields."""
    if not isinstance(record, dict):
        return False
    if not isinstance(record.get("pattern_id"), str):
        return False
    if not isinstance(record.get("fingerprint"), str):
        return False
    if not isinstance(record.get("failure_class"), str):
        return False
    return True


def _empty_store() -> dict:
    """Return an empty learning store with metadata."""
    return {
        "patterns": {},
        "metadata": {"last_modified": datetime.now(timezone.utc).isoformat()},
    }


def _load_learning_store(repo_root: Path) -> dict:
    """Load learned_patterns.json with merge-on-sync from main repo.

    Reads worktree copy, and if in a linked worktree also reads the main
    repo copy, merging via _merge_stores(). Returns empty store on any error.
    """
    def _read_store(path: Path) -> dict | None:
        try:
            if not path.exists():
                return None
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                return None
            if not isinstance(data.get("patterns"), dict):
                return None
            # Validate and filter individual records
            valid_patterns = {}
            for pid, rec in data["patterns"].items():
                if not _validate_pattern_record(rec):
                    continue
                # Defaults for backwards compatibility
                if "environment_tags" not in rec:
                    rec["environment_tags"] = []
                if "distinct_wave_ids" not in rec:
                    rec["distinct_wave_ids"] = []
                valid_patterns[pid] = rec
            data["patterns"] = valid_patterns
            if "metadata" not in data:
                data["metadata"] = {"last_modified": ""}
            return data
        except (json.JSONDecodeError, ValueError, KeyError, OSError) as exc:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to read learning store at %s: %s", path, exc)
            return None

    worktree_path = repo_root / LEARNED_PATTERNS_FILE
    worktree_store = _read_store(worktree_path)

    main_root = _resolve_main_repo_root(repo_root)
    main_store = None
    if main_root != repo_root:
        main_path = main_root / LEARNED_PATTERNS_FILE
        main_store = _read_store(main_path)

    if worktree_store is None and main_store is None:
        return _empty_store()
    if worktree_store is None:
        return main_store  # type: ignore[return-value]
    if main_store is None:
        return worktree_store
    return _merge_stores(worktree_store, main_store)


def _save_learning_store(repo_root: Path, store: dict) -> None:
    """Write learned_patterns.json with merge-on-sync to main repo.

    Uses atomic temp-file-plus-os.rename(). Main repo write is serialized
    via fcntl.flock(). On lock timeout, defers sync to _pending_main_repo_syncs.

    Durability contract (Bridge Round 1 Finding — same-repo lock-timeout
    in-memory-only loss window).  When the caller is operating directly
    on the main repo (``main_root == repo_root``) there is no separate
    worktree copy to serve as a durable fallback, so a failed
    ``_sync_to_main_repo`` (lock-open failure, lock acquisition timeout,
    or mid-critical-section OSError) would leave the snapshot only in
    the in-memory ``_pending_main_repo_syncs`` list.  That list dies
    with the process on crash/SIGKILL before the ``atexit`` flush
    runs, silently losing the learned pattern and violating the
    Tier B persistence contract (design doc line 172: "synced to main
    repo before worktree teardown").

    Fix: on the same-repo path, whenever the normal sync fails, write
    a durable dead-letter inbox snapshot via ``_inbox_write_snapshot``.
    The inbox file is a uniquely-named JSON blob under
    ``LEARNED_PATTERNS_INBOX_DIR`` and requires NO main-repo lock (each
    file is independent, collision-free via ``uuid4()``), so the
    fallback cannot itself deadlock on the lock-timeout path.  The
    next successful ``_sync_to_main_repo`` from any process drains the
    inbox under the lock, folds every snapshot into the merged output
    via ``_overlay_ratchet_record`` (which is idempotent when the
    inbox snapshot and the caller store contain the same record), and
    deletes the drained files after the atomic rename.  A process
    crash between the inbox write and the next sync leaves the
    snapshot durably on disk for the following process to recover.

    The linked-worktree branch (``main_root != repo_root``) already
    writes the worktree copy atomically BEFORE calling
    ``_sync_to_main_repo``, so that worktree copy is the durable
    fallback — no inbox pre-write is required on that branch.  Adding
    one would be redundant because the worktree path is a
    per-worktree single-writer file that cannot race and is already
    recoverable via the next load/sync cycle.
    """
    global _pending_main_repo_syncs
    store.setdefault("metadata", {})["last_modified"] = datetime.now(timezone.utc).isoformat()

    def _atomic_write(path: Path, data: dict) -> None:
        os.makedirs(path.parent, exist_ok=True)
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(data, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.rename(str(tmp_path), str(path))

    # Determine main repo root before any writes — needed to decide
    # whether the worktree path IS the shared main path.
    main_root = _resolve_main_repo_root(repo_root)

    if main_root != repo_root:
        # Linked worktree: write local copy (single-writer safe), then
        # sync to main repo with lock-serialized read-merge-write.
        try:
            worktree_path = repo_root / LEARNED_PATTERNS_FILE
            _atomic_write(worktree_path, store)
        except OSError as exc:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to write learning store (worktree): %s", exc)
            return

    # Sync to main repo (or same repo) with lock-serialized write.
    # For linked worktrees: full _merge_stores so cross-worktree patterns are
    # preserved with conflict resolution (higher success_count wins).
    # For same-repo: overlay merge — incoming patterns overwrite same-ID
    # existing patterns (the caller's modifications are authoritative), but
    # patterns only in existing (from concurrent writers) are preserved.
    # Full _merge_stores would be wrong here: it picks the record with higher
    # success_count, which undoes intentional resets (e.g., env-change counter
    # reset in observe_outcome where success_count drops from 2 to 1).
    overlay = (main_root == repo_root)
    synced = _sync_to_main_repo(
        main_root, store, blocking=False, overlay=overlay,
    )

    # Same-repo durability fallback: the normal sync deferred (lock
    # timeout / open failure / mid-critical-section OSError) and there
    # is no worktree-side copy on this branch, so the only remaining
    # copy would be ``_pending_main_repo_syncs`` — which is in-memory
    # only.  Write a durable dead-letter inbox snapshot now so a crash
    # before the next sync or the ``atexit`` flush cannot lose the
    # observation.  The inbox write is best-effort: if it also fails
    # (e.g., directory unwriteable) the learning store gracefully
    # degrades to best-effort in-memory retry — recovery is
    # non-load-bearing and must never crash the pipeline.
    if not synced and main_root == repo_root:
        _inbox_write_snapshot(main_root, store)


# ---------------------------------------------------------------------------
# Durable dead-letter inbox (Bridge R9 re-entry Finding 1)
# ---------------------------------------------------------------------------
# Problem: ``_flush_pending_syncs`` is the at-process-exit last-resort sync.
# If the main-repo lock is held past ``FLUSH_LOCK_TIMEOUT_S``, the previous
# design re-enqueued the pending store to the in-memory
# ``_pending_main_repo_syncs`` list and returned.  The process then exited
# with the list still populated, so the Tier B learned patterns were never
# persisted to disk — the data died with the process despite having a
# perfectly good worktree copy in scope at flush time.  This broke the
# Tier B persistence contract (design doc line 172: "synced to main repo
# before worktree teardown").
#
# Fix: a durable on-disk dead-letter inbox.  When the flush-path lock
# attempt fails, each pending store snapshot is written as a uniquely-named
# JSON file in ``{main_root}/.agent_bus/recovery/learned_patterns.inbox/``.
# Writing a uniquely-named file does NOT require the main-repo lock (each
# file is independent), so the inbox write cannot deadlock and is atomic
# via temp-file-plus-``os.rename()``.  The next successful
# ``_sync_to_main_repo`` call — from any process in any worktree — drains
# the inbox under the lock, folds every snapshot into the merged output
# before the atomic rename, then deletes the drained inbox files.  Data is
# durably on disk between flush and the next sync, so a process exit after
# flush-timeout does not lose learned patterns.

def _inbox_dir(main_root: Path) -> Path:
    """Return the dead-letter inbox directory under ``main_root``."""
    return main_root / LEARNED_PATTERNS_INBOX_DIR


def _inbox_write_snapshot(main_root: Path, store: dict) -> bool:
    """Atomically write ``store`` as a uniquely-named inbox snapshot file.

    No lock required: each call produces a unique filename via ``uuid4()``,
    so concurrent writers cannot collide.  The write is atomic (temp-file
    plus ``os.rename()``) so a crash mid-write cannot leave a truncated
    snapshot for the drain path to choke on.

    Returns True on success, False on OSError.  Caller should treat failure
    as a best-effort degradation — the learning store cannot crash the
    recovery path.
    """
    try:
        inbox = _inbox_dir(main_root)
        os.makedirs(str(inbox), exist_ok=True)
        # Monotonic-ish prefix for drain ordering + uuid4 for uniqueness.
        # Use perf_counter_ns for tight ordering across multiple deferrals
        # in the same process; uuid4 keeps cross-process collisions away.
        name = f"{time.time_ns():020d}-{uuid.uuid4().hex}.json"
        final_path = inbox / name
        tmp_path = inbox / f".{name}.tmp"
        tmp_path.write_text(
            json.dumps(store, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.rename(str(tmp_path), str(final_path))
        return True
    except (OSError, TypeError, ValueError) as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Failed to write learning-store inbox snapshot at %s: %s",
            main_root, exc)
        return False


def _inbox_read_snapshots(main_root: Path) -> list[tuple[Path, dict]]:
    """Read all inbox snapshot files for ``main_root``.

    Returns a list of ``(path, store)`` tuples.  Files that are corrupt,
    truncated, partially-written, or have unexpected schema are skipped —
    the drain path must never crash the sync.  Caller is responsible for
    deleting the files after the merged output has been successfully
    written.

    Ordered by filename (which embeds ``time.time_ns()``) so older
    snapshots are merged first — the per-field merge in ``_merge_stores``
    is associative, but ordering gives deterministic behavior on equal
    timestamps.
    """
    inbox = _inbox_dir(main_root)
    try:
        if not inbox.is_dir():
            return []
        entries = sorted(inbox.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    snapshots: list[tuple[Path, dict]] = []
    for path in entries:
        # Skip the in-flight temp files from atomic writes.
        name = path.name
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError, ValueError):
            # Truncated or not-yet-complete write — skip this cycle;
            # the next drain will retry.  Do NOT delete: the file may
            # still be in the middle of an atomic rename from another
            # process.
            continue
        if not isinstance(data, dict) or not isinstance(
            data.get("patterns"), dict
        ):
            # Malformed — the file is valid JSON but not a store shape.
            # Delete so it doesn't re-poison every subsequent drain.
            try:
                path.unlink()
            except OSError:
                pass
            continue
        snapshots.append((path, data))
    return snapshots


def _inbox_delete_snapshots(paths: list[Path]) -> None:
    """Delete a batch of inbox snapshot files after successful drain.

    Tolerates concurrent deletion (another drain may have already removed
    the file) and other per-file errors — the goal is best-effort cleanup.
    Orphaned inbox files are harmless: they will be re-merged on the next
    drain and eventually cleaned up then.
    """
    for path in paths:
        try:
            path.unlink()
        except OSError:
            pass


def _sync_to_main_repo(
    main_root: Path, store: dict, *, blocking: bool = False,
    overlay: bool = False,
) -> bool:
    """Sync learning store to main repo with file-lock serialization.

    When overlay=False (default, for cross-worktree sync), uses full
    _merge_stores with conflict resolution.  When overlay=True (for
    same-repo sync), incoming patterns overwrite same-ID existing patterns
    while preserving patterns only in the existing store.

    Returns True on success, False on failure/timeout.
    """
    global _pending_main_repo_syncs
    main_path = main_root / LEARNED_PATTERNS_FILE
    lock_path = Path(str(main_path) + ".lock")

    try:
        os.makedirs(main_path.parent, exist_ok=True)
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    except OSError as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Failed to open lockfile %s: %s", lock_path, exc)
        _pending_main_repo_syncs.append((main_root, dict(store)))
        return False

    acquired = False
    try:
        if blocking:
            # Use a finite timeout even for "blocking" calls to prevent
            # indefinite hangs at process exit (Bridge R3 Finding 3).
            deadline = time.monotonic() + FLUSH_LOCK_TIMEOUT_S
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except (IOError, OSError):
                    time.sleep(0.1)
        else:
            # Non-blocking retry loop with timeout
            deadline = time.monotonic() + LOCK_TIMEOUT_S
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except (IOError, OSError):
                    time.sleep(0.1)

        if not acquired:
            import logging
            timeout_used = FLUSH_LOCK_TIMEOUT_S if blocking else LOCK_TIMEOUT_S
            logging.getLogger(__name__).warning(
                "Lock timeout (%ds) for main-repo sync at %s; deferring",
                timeout_used, main_path)
            _pending_main_repo_syncs.append((main_root, dict(store)))
            return False

        # Read current main repo copy, merge, write
        existing = None
        try:
            if main_path.exists():
                raw = main_path.read_text(encoding="utf-8")
                data = json.loads(raw)
                if isinstance(data, dict) and isinstance(data.get("patterns"), dict):
                    existing = data
        except (json.JSONDecodeError, ValueError, OSError):
            existing = None

        # Drain pending snapshots for this main_root BEFORE computing the
        # merged output.  Bridge R4 Finding 2: previously the pending list
        # was filtered post-write without being applied, so a same-repo
        # save that timed out and appended a snapshot to
        # ``_pending_main_repo_syncs`` would have that snapshot silently
        # dropped on the next successful save — any patterns unique to
        # the deferred snapshot (not present in the caller's later
        # ``store``) were permanently lost.  Folding the pending
        # snapshots in here ensures the post-write filter is honest: it
        # only removes entries that are actually represented in the
        # merged output that just went to disk.
        pending_for_root = [
            (r, s) for r, s in _pending_main_repo_syncs
            if r == main_root
        ]

        # Drain the durable dead-letter inbox for this main_root.  Any
        # snapshots that a previous flush-path lock timeout pushed to
        # disk (Bridge R9 re-entry Finding 1) are folded into the merged
        # output alongside the in-memory pending entries.  We read them
        # BEFORE the merge and delete them AFTER the atomic rename — if
        # the write fails, the files stay on disk and the next drain
        # retries.  Ordered by filename (monotonic ns prefix) so
        # deterministic on equal-timestamp conflicts.
        inbox_snapshots = _inbox_read_snapshots(main_root)

        if overlay:
            # Same-repo overlay order (oldest → newest): inbox snapshots
            # (durable carry-over from previous flush timeouts) are the
            # oldest, then in-memory pending snapshots (deferred from
            # earlier saves in THIS process), then any on-disk state
            # from concurrent/prior successful writes, and finally the
            # caller's current ``store`` — the authoritative latest
            # snapshot, which wins on pattern_id conflicts for scalar
            # fields (action, counters, timestamps).
            #
            # Safety ratchet (Bridge R5 Finding 12 / R9 re-entry
            # Finding 1): for every same-ID conflict we pass the pair
            # through ``_overlay_ratchet_record`` so that
            # ``demotion_count``, ``permanently_locked``, and
            # ``promoted_tier`` take the strictest value across both
            # sides.  Without this ratchet, a stale writer running
            # after an earlier demotion or permanent lock would
            # overwrite those fields via ``dict.update`` and resurrect
            # the pattern to a higher-trust tier — exactly the defect
            # reproduced by the Phase B R9 re-entry repro script.
            merged_patterns: dict[str, Any] = {}
            sources: list[dict[str, Any]] = []
            for _ipath, inbox_store in inbox_snapshots:
                sources.append(inbox_store.get("patterns", {}))
            for _r, pending_store in pending_for_root:
                sources.append(pending_store.get("patterns", {}))
            if existing is not None:
                sources.append(existing.get("patterns", {}))
            sources.append(store.get("patterns", {}))
            for source in sources:
                for pid, rec in source.items():
                    if pid in merged_patterns:
                        merged_patterns[pid] = _overlay_ratchet_record(
                            merged_patterns[pid], rec,
                        )
                    else:
                        merged_patterns[pid] = dict(rec)
            fallback_meta = (
                existing.get("metadata", {}) if existing is not None else {}
            )
            merged = {
                "patterns": merged_patterns,
                "metadata": store.get("metadata", fallback_meta),
            }
        else:
            # Cross-worktree: full field-level union via _merge_stores.
            # Associative, so fold-left over (existing, store, *pending,
            # *inbox) produces a deterministic merged result regardless
            # of insertion order.
            if existing is not None:
                merged = _merge_stores(existing, store)
            else:
                merged = dict(store)
            for _r, pending_store in pending_for_root:
                merged = _merge_stores(merged, pending_store)
            for _ipath, inbox_store in inbox_snapshots:
                merged = _merge_stores(merged, inbox_store)

        merged.setdefault("metadata", {})["last_modified"] = (
            datetime.now(timezone.utc).isoformat()
        )

        # Atomic write
        tmp_path = main_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(merged, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.rename(str(tmp_path), str(main_path))

        # Atomic rename succeeded — NOW it is safe to delete the inbox
        # files we folded in.  If deletion fails for some entries, they
        # will be re-merged harmlessly on the next drain.
        _inbox_delete_snapshots([p for p, _s in inbox_snapshots])

        # Successful sync — remove the pending entries we just absorbed
        # into the merged output.  Safe now because ``pending_for_root``
        # was folded into ``merged`` above; post-write filter no longer
        # silently discards data.
        _pending_main_repo_syncs = [
            (r, s) for r, s in _pending_main_repo_syncs
            if r != main_root
        ]
        return True

    except OSError as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Failed to sync learning store to main repo: %s", exc)
        if not blocking:
            _pending_main_repo_syncs.append((main_root, dict(store)))
        return False
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _flush_pending_syncs() -> None:
    """Drain _pending_main_repo_syncs at process exit (atexit handler).

    Pre-merges all deferred stores for the same main_root before syncing
    once per root. This prevents earlier entries from being dropped when
    _sync_to_main_repo removes all matching entries on success.

    Uses a bounded blocking lock (``FLUSH_LOCK_TIMEOUT_S``) to prevent
    indefinite hangs at process exit (Bridge R3 Finding 3).  When the
    lock cannot be acquired within that bound, the deferred store is
    written to the durable dead-letter inbox
    (``LEARNED_PATTERNS_INBOX_DIR``) via ``_inbox_write_snapshot`` — the
    next successful ``_sync_to_main_repo`` call from any process drains
    the inbox under the lock and folds every snapshot into the merged
    output before the atomic rename.  This is what satisfies the Tier B
    persistence contract (design doc line 172) when the in-memory
    ``_pending_main_repo_syncs`` list would otherwise die with the
    process — Bridge R9 re-entry Finding 1.
    """
    global _pending_main_repo_syncs
    try:
        # Group and pre-merge all pending stores by main_root so a single
        # sync per root contains all deferred patterns.
        grouped: dict[str, tuple[Path, dict]] = {}
        for main_root, store in _pending_main_repo_syncs:
            key = str(main_root)
            if key in grouped:
                _, existing = grouped[key]
                grouped[key] = (main_root, _merge_stores(existing, store))
            else:
                grouped[key] = (main_root, dict(store))

        # Clear the pending list before syncing — _sync_to_main_repo will
        # not find (or remove) stale entries.
        _pending_main_repo_syncs = []

        for _key, (main_root, merged_store) in grouped.items():
            if _sync_to_main_repo(
                main_root, merged_store, blocking=True,
            ):
                continue
            # Sync failed (lock timeout or OSError).  ``_sync_to_main_repo``
            # may have re-appended this main_root's store to
            # ``_pending_main_repo_syncs`` on the lock-timeout path — that
            # re-enqueue is an in-memory best-effort that dies with the
            # process and does NOT satisfy the Tier B persistence
            # contract.  Durably persist to the dead-letter inbox so the
            # next successful ``_sync_to_main_repo`` (from any process in
            # any worktree) merges the snapshot into the main repo store.
            if _inbox_write_snapshot(main_root, merged_store):
                # The on-disk copy is the durable source of truth now.
                # Remove any in-memory re-enqueue ``_sync_to_main_repo``
                # just added for this root — keeping both would double-
                # merge the same data on the next sync (harmless but
                # wasteful) and would also cause the subsequent re-flush
                # to re-write an already-persisted snapshot.
                _pending_main_repo_syncs = [
                    (r, s) for r, s in _pending_main_repo_syncs
                    if r != main_root
                ]
            else:
                # Inbox write also failed — best-effort degradation, keep
                # the in-memory re-enqueue (if any) so a later in-process
                # event can retry.  Do NOT raise: the learning store is
                # a best-effort optimization layer, not a load-bearing
                # dependency.  If the re-enqueue was not performed by
                # ``_sync_to_main_repo`` (OSError path with
                # ``blocking=True``), re-append here ourselves so the
                # flush-side guarantee "nothing silently vanishes"
                # still holds.
                already_enqueued = any(
                    r == main_root for r, _s in _pending_main_repo_syncs
                )
                if not already_enqueued:
                    _pending_main_repo_syncs.append(
                        (main_root, merged_store),
                    )
    except Exception:
        pass  # Never mask other exit behavior


atexit.register(_flush_pending_syncs)


# ---------------------------------------------------------------------------
# Cross-pollination: learning.md ↔ learning store
# ---------------------------------------------------------------------------

LEARNING_MD_REL = Path(".claude") / "rules" / "learning.md"


def _escape_backtick_field(s: str) -> str:
    """Escape backticks and backslashes for backtick-delimited wire format.

    Used by _export_to_learning_md (write path) and should be used when
    authoring FIXED entries with backtick-bearing fingerprints or actions.
    Order matters: escape backslashes first, then backticks.
    """
    return s.replace("\\", "\\\\").replace("`", "\\`")


def _unescape_backtick_field(s: str) -> str:
    r"""Unescape a backtick-delimited wire format field.

    Reverses _escape_backtick_field: \` → `, \\ → \.
    Uses regex to process escape sequences left-to-right without overlap.
    """
    # Only unescape the two sequences produced by _escape_backtick_field:
    #   \` → `   and   \\ → \
    # Other backslash sequences (e.g. \t, \n, path\to\file) are preserved
    # so manually authored fingerprints with literal backslashes are not corrupted.
    return re.sub(r"\\([`\\])", r"\1", s)


# Regex supports backslash-escaped backticks within the delimited fields:
#   (?:[^`\\]|\\.)+ = one or more of: (non-backtick-non-backslash) | (backslash + any char)
_FIXED_ENTRY_RE = re.compile(
    r"^-\s*\[.*?\]\s*FIXED\s*\|\s*fingerprint:\s*`((?:[^`\\]|\\.)+)`\s*\|\s*action:\s*`((?:[^`\\]|\\.)+)`",
)

# Regex for ALL learning.md entries (not just FIXED).
# Format: - [DATE] CATEGORY | fingerprint: `text` | ...
# Captures: date, category, fingerprint.  Description is the multi-line
# body that follows (handled by _load_learning_md_entries below).
_LEARNING_MD_ENTRY_RE = re.compile(
    r"^-\s*\[(\d{4}-\d{2}-\d{2})\]\s*([A-Z]+)\s*\|\s*fingerprint:\s*`((?:[^`\\]|\\.)+)`"
)

# Map agent names to relevant learning.md categories.
# None = unfiltered (receives all categories).
# Agents that work on pipeline infrastructure see PIPELINE/HOOK/WORKTREE/DISPATCH.
# Agents that review code quality see broader categories.
_AGENT_CATEGORY_MAP: dict[str, list[str] | None] = {
    "implementer": ["PIPELINE", "HOOK", "WORKTREE", "DISPATCH", "BRIDGE"],
    "grounding": ["PIPELINE", "HOOK", "DEBUG"],
    "fuzzer": ["PIPELINE", "DEBUG"],
    "verifier": None,       # unfiltered — sees all
    "adversary": None,      # unfiltered — sees all
    "expert": None,         # unfiltered — sees all
    "structural-proof": None,
    "translator": None,
    "visualizer": None,
    "advisor": None,
}


def _export_to_learning_md(record: dict, repo_root: Path) -> None:
    """Append a promoted pattern to .claude/rules/learning.md.

    Append-only: opens file in "a" mode — never reads or rewrites existing
    content.  Uses fcntl advisory lock for concurrent safety (same pattern
    as _save_learning_store).  Gracefully no-ops on any error.
    """
    try:
        md_path = repo_root / LEARNING_MD_REL
        os.makedirs(md_path.parent, exist_ok=True)
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        fingerprint = _escape_backtick_field(record.get("fingerprint", ""))
        success_count = record.get("success_count", 0)
        entry = (
            f"- [{date_str}] PIPELINE | fingerprint: `{fingerprint}` "
            f"| refs: {success_count}\n"
        )
        lock_path = Path(str(md_path) + ".lock")
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        try:
            deadline = time.monotonic() + LOCK_TIMEOUT_S
            acquired = False
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except (IOError, OSError):
                    time.sleep(0.1)
            if not acquired:
                return  # graceful no-op on lock timeout
            with open(md_path, "a", encoding="utf-8") as f:
                f.write(entry)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except (IOError, OSError):
                pass
            os.close(lock_fd)
    except (OSError, TypeError, ValueError) as exc:
        import logging
        logging.getLogger(__name__).warning(
            "_export_to_learning_md failed (non-fatal): %s", exc)


def _load_session_fixed_entries(repo_root: Path) -> list[dict]:
    """Parse FIXED entries from .claude/rules/learning.md.

    FIXED entry grammar:
        - [DATE] FIXED | fingerprint: `<text>` | action: `<fix description>`

    Returns list of dicts with keys: fingerprint, action.
    Returns empty list if file absent or on any error.
    """
    try:
        md_path = repo_root / LEARNING_MD_REL
        if not md_path.exists():
            return []
        entries: list[dict] = []
        for line in md_path.read_text(encoding="utf-8").splitlines():
            m = _FIXED_ENTRY_RE.match(line.strip())
            if m:
                entries.append({
                    "fingerprint": _unescape_backtick_field(m.group(1)),
                    "action": _unescape_backtick_field(m.group(2)),
                })
        return entries
    except (OSError, TypeError, ValueError) as exc:
        import logging
        logging.getLogger(__name__).warning(
            "_load_session_fixed_entries failed (non-fatal): %s", exc)
        return []


def _load_learning_md_entries(repo_root: Path) -> list[dict]:
    """Parse ALL learning.md entries into structured dicts.

    Reads every entry matching ``- [DATE] CATEGORY | fingerprint: `text` ...``
    and extracts the multi-line description body that follows (indented lines
    until the next top-level entry or EOF).

    Returns list of dicts with keys: date, category, fingerprint, body.
    Skips entries marked SUPERSEDED.  Returns empty list on any error.
    """
    try:
        md_path = repo_root / LEARNING_MD_REL
        if not md_path.exists():
            return []
        lines = md_path.read_text(encoding="utf-8").splitlines()
        entries: list[dict] = []
        current: dict | None = None
        body_lines: list[str] = []

        for line in lines:
            m = _LEARNING_MD_ENTRY_RE.match(line.strip())
            if m:
                # Save previous entry
                if current is not None:
                    current["body"] = " ".join(body_lines).strip()[:500]
                    entries.append(current)
                # Check for SUPERSEDED
                if "SUPERSEDED BY:" in line:
                    current = None
                    body_lines = []
                    continue
                current = {
                    "date": m.group(1),
                    "category": m.group(2),
                    "fingerprint": _unescape_backtick_field(m.group(3)),
                }
                body_lines = []
            elif current is not None and line.startswith("  "):
                body_lines.append(line.strip())
        # Final entry
        if current is not None:
            current["body"] = " ".join(body_lines).strip()[:500]
            entries.append(current)
        return entries
    except (OSError, TypeError, ValueError) as exc:
        import logging
        logging.getLogger(__name__).warning(
            "_load_learning_md_entries failed (non-fatal): %s", exc)
        return []


def check_learned_patterns(
    repo_root: Path, result: dict[str, Any],
) -> Optional[LearnedMatch]:
    """Pre-classification override from the learning store.

    Matches promoted patterns against the first 80 chars of the classifier's
    extracted signal (not raw stderr). Requires step match + fingerprint
    substring match + environment match. Returns None on no match or error
    (fail-closed to static classifier).
    """
    try:
        store = _load_learning_store(repo_root)
        lookup_signal = _normalize_fingerprint(
            _extract_classifier_signal(result)[:80]
        )
        # Use executor name as fallback when step is missing — prevents
        # distinct executor surfaces from collapsing into the same scope.
        # Final fallback must match ``attempt_recovery`` at line 3519 (and
        # the parallel sites at :1590 and :3505) which all use ``"unknown"``
        # for the no-step/no-executor case; any other literal here silently
        # breaks the learned-override lookup because recorded patterns are
        # keyed off ``step="unknown"`` but would be looked up with ``""``.
        # (Bot review PR #751 Comment 2 — P2: align missing-step fallback
        # with attempt_recovery scope key.)
        result_step = _effective_result_step(result)
        now = datetime.now(timezone.utc)

        # Collect all matching patterns, then select the strongest match
        # (longest fingerprint = most specific, then highest success_count).
        best_match: Optional[LearnedMatch] = None
        best_fp_len = -1
        best_success = -1

        for pid, pattern in store.get("patterns", {}).items():
            # Skip non-promoted patterns (tier > 1 means not promoted to Tier 1)
            promoted_tier = pattern.get("promoted_tier")
            if promoted_tier is None or promoted_tier > 2:
                continue
            # Skip permanently locked patterns
            if pattern.get("permanently_locked", False):
                continue
            # Check expiry
            last_success = pattern.get("last_success", "")
            if last_success:
                try:
                    ls_dt = datetime.fromisoformat(last_success)
                    if ls_dt.tzinfo is None:
                        ls_dt = ls_dt.replace(tzinfo=timezone.utc)
                    if (now - ls_dt).days > EXPIRY_DAYS:
                        continue
                except (ValueError, TypeError):
                    continue
            # Condition 1: step match
            if pattern.get("step", "") != result_step:
                continue
            # Condition 2: fingerprint substring match
            stored_fp = _normalize_fingerprint(pattern.get("fingerprint", ""))
            if not stored_fp or stored_fp not in lookup_signal:
                continue
            # Condition 3: environment match
            if not _environment_matches(pattern.get("environment_tags")):
                continue

            # All conditions met — candidate match
            try:
                fc = FailureClass(pattern["failure_class"])
            except (ValueError, KeyError):
                continue

            fp_len = len(stored_fp)
            success_count = pattern.get("success_count", 0)
            if (fp_len > best_fp_len) or (
                fp_len == best_fp_len and success_count > best_success
            ):
                best_match = LearnedMatch(
                    failure_class=fc,
                    tier=promoted_tier,
                    pattern_id=pid,
                    action=pattern.get("action", ""),
                )
                best_fp_len = fp_len
                best_success = success_count

        return best_match
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "check_learned_patterns failed (fail-closed to static): %s", exc)
        return None


def observe_outcome(
    repo_root: Path,
    failure_class: FailureClass,
    action: str,
    fingerprint: str,
    outcome: str,
    wave_id: str,
    step: str,
    result: dict[str, Any],
) -> None:
    """Record recovery outcome with environment tags, check promotion/demotion.

    Fingerprint is derived from _extract_classifier_signal(result)[:80] by the
    caller. Environment tags are captured at observation time.
    """
    try:
        store = _load_learning_store(repo_root)
        normalized_fp = _normalize_fingerprint(fingerprint[:80])
        pattern_id = hashlib.sha256(
            f"{failure_class.value}:{action}:{step}:{normalized_fp}".encode()
        ).hexdigest()[:12]

        now_iso = datetime.now(timezone.utc).isoformat()
        current_env = _environment_tags()

        patterns = store.get("patterns", {})
        record = patterns.get(pattern_id)

        if record is None:
            record = {
                "pattern_id": pattern_id,
                "fingerprint": normalized_fp,
                "failure_class": failure_class.value,
                "action": action,
                "step": step,
                "environment_tags": current_env,
                "success_count": 0,
                "failure_count": 0,
                "demotion_count": 0,
                "promoted_tier": None,
                "permanently_locked": False,
                "distinct_wave_ids": [],
                "last_success": None,
                "updated_at": now_iso,
                "created_at": now_iso,
            }
        else:
            # Environment-change counter reset (design doc lines 210-214)
            stored_env = record.get("environment_tags", [])
            if stored_env and sorted(stored_env) != sorted(current_env):
                record["success_count"] = 0
                record["distinct_wave_ids"] = []
                # Clear promoted_tier so the pattern must re-earn promotion
                # on the new environment (an already-promoted pattern must not
                # be auto-applied on an environment where it hasn't proven itself)
                record["promoted_tier"] = None
            record["environment_tags"] = current_env

        record["updated_at"] = now_iso

        if outcome == "success":
            record["success_count"] = record.get("success_count", 0) + 1
            record["last_success"] = now_iso
            # Append wave_id (deduplicated)
            wave_ids = record.get("distinct_wave_ids", [])
            if wave_id not in wave_ids:
                wave_ids.append(wave_id)
            record["distinct_wave_ids"] = wave_ids

            # Promotion gate
            prev_tier = record.get("promoted_tier")
            sc = record["success_count"]
            n_waves = len(record["distinct_wave_ids"])
            fp_len = len(normalized_fp)
            if (
                sc >= PROMOTION_THRESHOLD
                and n_waves >= PROMOTION_WAVE_THRESHOLD
                and fp_len >= MIN_FINGERPRINT_LENGTH
                and not record.get("permanently_locked", False)
            ):
                record["promoted_tier"] = 1
                # Export on first promotion transition only
                if prev_tier != 1:
                    _export_to_learning_md(record, repo_root)
        else:
            record["failure_count"] = record.get("failure_count", 0) + 1
            # Demotion: if currently promoted, demote one tier
            current_tier = record.get("promoted_tier")
            if current_tier is not None and current_tier <= 2:
                if current_tier == 1:
                    record["promoted_tier"] = 2
                elif current_tier == 2:
                    record["promoted_tier"] = 3
                record["demotion_count"] = record.get("demotion_count", 0) + 1
                record["failure_count"] = 0  # reset on demotion
                # Permanent lock check
                if record["demotion_count"] >= DEMOTION_LOCK_THRESHOLD:
                    record["promoted_tier"] = 3
                    record["permanently_locked"] = True

        patterns[pattern_id] = record
        store["patterns"] = patterns
        _save_learning_store(repo_root, store)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "observe_outcome failed (non-fatal): %s", exc)


@dataclass
class RecoveryAttempt:
    """Single recovery attempt record."""
    timestamp: str
    wave_id: str
    step: str
    failure_class: str
    tier: int
    action: str
    outcome: str
    duration_s: float
    tokens_used: int = 0
    detail: str = ""
    invocation_id: str = ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _excerpt(value: Any, limit: int = 160) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r", "\n").strip()
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    excerpt = ""
    for candidate in reversed(lines):
        if candidate not in _TRIVIAL_EXCERPTS:
            excerpt = candidate
            break
    if not excerpt:
        excerpt = lines[-1] if lines else text
    if len(excerpt) <= limit:
        return excerpt
    return excerpt[: limit - 3].rstrip() + "..."


def _parse_json_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, str):
        return {}
    text = value.strip()
    if not text:
        return {}
    candidates: list[str] = []
    if text.startswith("{"):
        candidates.append(text)
    json_start = text.find("{")
    json_end = text.rfind("}")
    if json_start != -1 and json_end > json_start:
        candidates.append(text[json_start:json_end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    decoder = json.JSONDecoder()
    brace_positions = [idx for idx, ch in enumerate(text) if ch == "{"]
    for start in reversed(brace_positions):
        try:
            parsed, end = decoder.raw_decode(text[start:])
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if text[start + end:].strip():
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _summarize_json_value(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("error", "errors", "message", "detail", "reason", "stderr", "stdout"):
            excerpt = _summarize_json_value(value.get(key))
            if excerpt:
                return excerpt
        for nested in value.values():
            excerpt = _summarize_json_value(nested)
            if excerpt:
                return excerpt
        return ""
    if isinstance(value, list):
        for item in value:
            excerpt = _summarize_json_value(item)
            if excerpt:
                return excerpt
        return ""
    excerpt = _excerpt(value)
    return excerpt if excerpt not in _TRIVIAL_EXCERPTS else ""


def _summarize_result_reason(result: dict[str, Any]) -> str:
    def _usable_excerpt(value: Any) -> str:
        if isinstance(value, (list, dict)):
            excerpt = _summarize_json_value(value)
            if excerpt:
                return excerpt
        excerpt = _excerpt(value)
        if not excerpt:
            return ""
        if re.fullmatch(r"[\d,\s]+", excerpt):
            return ""
        return excerpt

    for key in ("error", "errors", "stderr", "detail", "message"):
        excerpt = _usable_excerpt(result.get(key, ""))
        if excerpt:
            return excerpt
    for key in ("stdout", "stderr"):
        excerpt = _summarize_json_value(_parse_json_object(result.get(key, "")))
        if excerpt:
            return excerpt
    excerpt = _usable_excerpt(result.get("stdout", ""))
    if excerpt:
        return excerpt
    status = _excerpt(result.get("status", ""))
    step = _excerpt(result.get("step") or result.get("executor", ""))
    if status and step:
        return f"{step}: {status}"
    return status or step or "recovery invoked"


def _load_recovery_status(repo_root: Path) -> dict[str, Any]:
    status_path = _recovery_path(repo_root, "recovery_status.json")
    if not status_path.exists():
        return {}
    try:
        data = json.loads(status_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Preserve the destination's existing mode (e.g. an executable script's +x
    # bit) across the temp-file+replace so an atomic edit never silently narrows
    # permissions or drops the executable bit. A brand-new file keeps mkstemp's
    # default 0600.
    preserve_mode: Optional[int] = None
    try:
        preserve_mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        preserve_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        if preserve_mode is not None:
            os.chmod(tmp_name, preserve_mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _save_recovery_status(repo_root: Path, status: dict[str, Any]) -> None:
    status_path = _recovery_path(repo_root, "recovery_status.json")
    _atomic_write_text(status_path, json.dumps(status, indent=2) + "\n")


def _snapshot_recovery_status(repo_root: Path) -> tuple[bool, str]:
    status_path = _recovery_path(repo_root, "recovery_status.json")
    if not status_path.exists():
        return False, ""
    return True, status_path.read_text(encoding="utf-8")


def _restore_recovery_status(repo_root: Path, *, existed: bool, raw_text: str) -> None:
    status_path = _recovery_path(repo_root, "recovery_status.json")
    if existed:
        _atomic_write_text(status_path, raw_text)
        return
    try:
        status_path.unlink()
    except FileNotFoundError:
        return


def _commit_recovery_status(
    repo_root: Path,
    status: dict[str, Any],
    *,
    event_actions: list[Callable[[], Any]] | None = None,
) -> dict[str, Any]:
    existed, raw_text = _snapshot_recovery_status(repo_root)
    _save_recovery_status(repo_root, status)
    try:
        for action in event_actions or []:
            action()
    except Exception:
        _restore_recovery_status(repo_root, existed=existed, raw_text=raw_text)
        raise
    return status


def _count_wave_invocations(attempts: list[dict[str, Any]], wave_id: str) -> int:
    invocation_ids: set[str] = set()
    fallback = 0
    for entry in attempts:
        if entry.get("wave_id") != wave_id:
            continue
        invocation_id = entry.get("invocation_id", "")
        if invocation_id:
            invocation_ids.add(invocation_id)
        else:
            fallback += 1
    return len(invocation_ids) + fallback


def _new_invocation_id(wave_id: str, step: str, failure_class: str) -> str:
    base = normalize_wave_id(wave_id or "wave")[:40]
    step_part = normalize_wave_id(step or "step")[:20]
    class_part = normalize_wave_id(failure_class or "failure")[:24]
    return f"{base}-{step_part}-{class_part}-{uuid.uuid4().hex[:8]}"


def _retry_target(result: dict[str, Any], step: str) -> str:
    target = result.get("executor") or step or result.get("step", "")
    return str(target).strip()


def _routing_plan_path(record: dict[str, Any]) -> str:
    plan_path = str(record.get("plan_path") or record.get("tracked_packet") or "").strip()
    if plan_path:
        return plan_path
    scope_items = record.get("scope_items")
    if isinstance(scope_items, list):
        for item in scope_items:
            text = str(item or "").strip()
            if text.endswith(".md"):
                return text
    next_candidates = record.get("next_candidates")
    if isinstance(next_candidates, list):
        for candidate in next_candidates:
            if not isinstance(candidate, dict):
                continue
            tracked_packet = str(candidate.get("tracked_packet") or "").strip()
            if tracked_packet:
                return tracked_packet
    return ""


def _recovery_event_context(
    repo_root: Path,
    *,
    result: dict[str, Any] | None = None,
    status: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    result = result or {}
    status = status or {}
    task_id = str(
        result.get("task_id")
        or status.get("task_id")
        or ""
    ).strip()
    plan_path = str(
        result.get("plan_path")
        or status.get("plan_path")
        or ""
    ).strip()
    if not task_id or not plan_path:
        try:
            routing_record = _resolve_routing_record(repo_root, _active_bus_dir())
        except Exception:
            routing_record = {}
        if not task_id:
            task_id = str(routing_record.get("task_id") or "").strip()
        if not plan_path:
            plan_path = _routing_plan_path(routing_record)
    return task_id or "[PIPELINE-RECOVERY]", plan_path or None


def _emit_recovery_event(
    repo_root: Path,
    *,
    status: dict[str, Any],
    event_type: str,
    state: str,
    transition_key: str,
    summary: str,
    reason: str,
    artifact_paths: dict[str, str] | None = None,
) -> None:
    task_id, plan_path = _recovery_event_context(repo_root, status=status)
    route = _recovery_pager_route(repo_root, status=status)
    # Normalize the wave_id so an empty/missing status wave_id cannot raise
    # PipelineAgentPagerError("wave_id is required") once the pager is enabled
    # (now the factory default). normalize_wave_id("") -> "wave-unknown", matching
    # every other wave_id boundary in this module; keeps recovery emission resilient.
    emit_pipeline_agent_event(
        repo_root,
        bus_dir=_active_bus_dir(),
        event_type=event_type,
        wave_id=normalize_wave_id(str(status.get("wave_id") or "").strip()),
        task_id=task_id,
        plan_path=plan_path,
        phase="recovery_gate",
        state=state,
        transition_key=transition_key,
        summary=summary,
        reason=reason,
        artifact_paths=artifact_paths,
        route=route,
    )


def _recovery_pager_route(repo_root: Path, *, status: dict[str, Any]) -> str | None:
    route = str(status.get("pager_route") or "").strip()
    if route:
        return route
    try:
        routing_record = _resolve_routing_record(repo_root, _active_bus_dir())
    except Exception:
        routing_record = {}
    route = str(routing_record.get("pager_route") or "").strip()
    return route or None


def _begin_recovery_status(
    repo_root: Path,
    *,
    attempts: list[dict[str, Any]],
    result: dict[str, Any],
    wave_id: str,
    step: str,
    failure_class: FailureClass,
    tier: int,
    prior_attempts: int,
    invocation_id: str,
) -> dict[str, Any]:
    now = _now_iso()
    task_id, plan_path = _recovery_event_context(repo_root, result=result)
    status = {
        "active": True,
        "invocation_id": invocation_id,
        "wave_id": wave_id,
        "task_id": task_id,
        "plan_path": plan_path or "",
        "step": step,
        "failure_class": failure_class.value,
        "tier": tier,
        "tuple_attempt_index": prior_attempts + 1,
        "wave_invocation_count": _count_wave_invocations(attempts, wave_id) + 1,
        "started_at": now,
        "updated_at": now,
        "finished_at": "",
        "owner_pid": os.getpid(),
        "child_pid": 0,
        "child_role": "",
        "state": f"tier{tier}_starting",
        "reason": _summarize_result_reason(result),
        "retry_target": _retry_target(result, step),
        "current_iteration": 0,
        "max_iterations": MAX_RECOVERY_ITERATIONS if tier == 3 else 0,
        "last_action": "",
        "current_command": "",
        "explanation": "",
        "detail": "",
        "recovered": False,
        "exhausted": False,
        "outcome": "",
    }
    pager_route = _recovery_pager_route(repo_root, status={})
    if pager_route:
        status["pager_route"] = pager_route
    return _commit_recovery_status(
        repo_root,
        status,
        event_actions=[
            lambda status=status, invocation_id=invocation_id, wave_id=wave_id: _emit_recovery_event(
                repo_root,
                status=status,
                event_type="recovery_started",
                state=str(status.get("state") or "recovery_started"),
                transition_key=f"{invocation_id}:recovery_started",
                summary=f"Recovery started for {wave_id}",
                reason=str(status.get("reason") or "recovery started"),
                artifact_paths={"recovery_status": str(_recovery_relpath("recovery_status.json"))},
            )
        ],
    )


def _update_recovery_status(repo_root: Path, **updates: Any) -> dict[str, Any]:
    status = _load_recovery_status(repo_root)
    if (
        status
        and not bool(status.get("active", False))
        and "active" not in updates
        and "invocation_id" not in updates
        and "started_at" not in updates
    ):
        return status
    prior_state = str(status.get("state") or "")
    status.update(updates)
    status["updated_at"] = _now_iso()
    new_state = str(status.get("state") or "")
    event_actions: list[Callable[[], Any]] = []
    if new_state and new_state != prior_state:
        transition_key = (
            f"{status.get('invocation_id', 'recovery')}:"
            f"{new_state}:{status.get('current_iteration', 0)}"
        )
        event_actions.append(
            lambda status=status, new_state=new_state, transition_key=transition_key: _emit_recovery_event(
                repo_root,
                status=status,
                event_type="recovery_state_changed",
                state=new_state,
                transition_key=transition_key,
                summary=f"Recovery state changed to {new_state}",
                reason=str(status.get("detail") or status.get("reason") or new_state),
                artifact_paths={"recovery_status": str(_recovery_relpath("recovery_status.json"))},
            )
        )
        if new_state == "resolved_by_later_success":
            event_actions.append(
                lambda status=status, new_state=new_state, transition_key=transition_key: _emit_recovery_event(
                    repo_root,
                    status=status,
                    event_type="recovery_returned",
                    state=new_state,
                    transition_key=(
                        f"{status.get('invocation_id', 'recovery')}:"
                        "recovery_returned"
                    ),
                    summary="Recovery returned to normal pipeline execution",
                    reason=str(status.get("detail") or status.get("reason") or new_state),
                    artifact_paths={"recovery_status": str(_recovery_relpath("recovery_status.json"))},
                )
            )
    return _commit_recovery_status(repo_root, status, event_actions=event_actions)


def _finish_recovery_status(
    repo_root: Path,
    *,
    recovered: bool,
    exhausted: bool,
    outcome: str,
    action: str,
    detail: str,
    state: str,
) -> dict[str, Any]:
    status = _load_recovery_status(repo_root)
    prior_state = str(status.get("state") or "")
    status.update(
        active=False,
        recovered=recovered,
        exhausted=exhausted,
        outcome=outcome,
        state=state,
        last_action=action,
        detail=_excerpt(detail),
        child_pid=0,
        child_role="",
        current_command="",
        finished_at=_now_iso(),
    )
    status["updated_at"] = _now_iso()
    new_state = str(status.get("state") or "")
    event_actions: list[Callable[[], Any]] = []
    if new_state and new_state != prior_state:
        transition_key = (
            f"{status.get('invocation_id', 'recovery')}:"
            f"{new_state}:{status.get('current_iteration', 0)}"
        )
        event_actions.append(
            lambda status=status, new_state=new_state, transition_key=transition_key: _emit_recovery_event(
                repo_root,
                status=status,
                event_type="recovery_state_changed",
                state=new_state,
                transition_key=transition_key,
                summary=f"Recovery state changed to {new_state}",
                reason=str(status.get("detail") or status.get("reason") or new_state),
                artifact_paths={"recovery_status": str(_recovery_relpath("recovery_status.json"))},
            )
        )
    if not recovered:
        transition_key = (
            f"{status.get('invocation_id', 'recovery')}:"
            f"recovery_failed:{outcome or state}"
        )
        event_actions.append(
            lambda status=status, state=state, outcome=outcome, detail=detail, transition_key=transition_key: _emit_recovery_event(
                repo_root,
                status=status,
                event_type="recovery_failed",
                state=str(status.get("state") or state),
                transition_key=transition_key,
                summary=f"Recovery failed with outcome {outcome or state}",
                reason=_excerpt(detail),
                artifact_paths={"recovery_status": str(_recovery_relpath("recovery_status.json"))},
                )
            )
        if outcome == "escalated" or "escalated" in state:
            event_actions.append(
                lambda status=status, state=state, outcome=outcome, detail=detail: _emit_recovery_event(
                    repo_root,
                    status=status,
                    event_type="recovery_escalated",
                    state=str(status.get("state") or state),
                    transition_key=(
                        f"{status.get('invocation_id', 'recovery')}:"
                        f"recovery_escalated:{outcome or state}"
                    ),
                    summary=f"Recovery escalated with outcome {outcome or state}",
                    reason=_excerpt(detail),
                    artifact_paths={"recovery_status": str(_recovery_relpath("recovery_status.json"))},
                )
            )
        if exhausted:
            event_actions.append(
                lambda status=status, state=state, outcome=outcome, detail=detail: _emit_recovery_event(
                    repo_root,
                    status=status,
                    event_type="pipeline_hard_fail",
                    state="hard_fail",
                    transition_key=(
                        f"{status.get('invocation_id', 'recovery')}:"
                        f"pipeline_hard_fail:{outcome or state}"
                    ),
                    summary=f"Pipeline hard-failed after recovery {outcome or state}",
                    reason=_excerpt(detail),
                    artifact_paths={"recovery_status": str(_recovery_relpath("recovery_status.json"))},
                )
            )
    else:
        transition_key = (
            f"{status.get('invocation_id', 'recovery')}:"
            f"recovery_succeeded:{outcome or state}"
        )
        event_actions.append(
            lambda status=status, state=state, outcome=outcome, detail=detail, transition_key=transition_key: _emit_recovery_event(
                repo_root,
                status=status,
                event_type="recovery_succeeded",
                state=str(status.get("state") or state),
                transition_key=transition_key,
                summary=f"Recovery succeeded with outcome {outcome or state}",
                reason=_excerpt(detail),
                artifact_paths={"recovery_status": str(_recovery_relpath("recovery_status.json"))},
            )
        )
    return _commit_recovery_status(repo_root, status, event_actions=event_actions)


def _human_recovery_target_label(target: str) -> str:
    cleaned = str(target or "").strip()
    mapping = {
        "phase_a_executor": "Phase A",
        "phase_a": "Phase A",
        "phase_b_executor": "Phase B",
        "phase_b": "Phase B",
        "commit_executor": "Commit",
        "commit": "Commit",
        "executor_dispatch": "Dispatch",
    }
    if cleaned in mapping:
        return mapping[cleaned]
    normalized = cleaned.replace("_executor", "").replace("_", " ").strip()
    return normalized or "pipeline step"


def clear_stale_recovery_status_on_success(
    repo_root: Path,
    *,
    wave_id: str = "",
    success_target: str = "",
    bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Mark an old inactive recovery record as cleared by a later success.

    This keeps the pane honest after a retry eventually works. Without this,
    observability keeps showing the last exhausted recovery tuple even though
    the pipeline has already moved on and succeeded.
    """
    if bus_dir is not None:
        resolve_agent_bus_dir(repo_root, bus_dir)
        token = _ACTIVE_BUS_DIR.set(agent_bus_relpath(bus_dir))
        try:
            return clear_stale_recovery_status_on_success(
                repo_root,
                wave_id=wave_id,
                success_target=success_target,
            )
        finally:
            _ACTIVE_BUS_DIR.reset(token)
    status = _load_recovery_status(repo_root)
    if not status or bool(status.get("active")):
        return status

    status_wave = str(status.get("wave_id", "")).strip()
    if wave_id and status_wave and status_wave != wave_id:
        return status

    step = str(status.get("step", "")).strip()
    retry_target = str(status.get("retry_target", "")).strip()
    normalized_target = str(success_target or "").strip()
    if normalized_target and normalized_target not in {step, retry_target}:
        return status

    if (
        bool(status.get("recovered"))
        and str(status.get("outcome", "")).strip().lower() == "cleared"
        and str(status.get("state", "")).strip() == "resolved_by_later_success"
    ):
        return status

    target_label = _human_recovery_target_label(normalized_target or retry_target or step)
    detail = (
        f"{target_label} later succeeded, so this older recovery record is "
        "historical only."
    )
    return _update_recovery_status(
        repo_root,
        active=False,
        recovered=True,
        exhausted=False,
        outcome="cleared",
        state="resolved_by_later_success",
        last_action="later_success",
        detail=_excerpt(detail),
        child_pid=0,
        child_role="",
        current_command="",
        finished_at=_now_iso(),
    )


def _load_recovery_log(repo_root: Path) -> list[dict[str, Any]]:
    """Load recovery log, returning empty list on missing/corrupt file."""
    log_path = _recovery_path(repo_root, "recovery_log.json")
    if not log_path.exists():
        return []
    try:
        data = json.loads(log_path.read_text(encoding="utf-8"))
        return data.get("attempts", []) if isinstance(data, dict) else []
    except (json.JSONDecodeError, OSError):
        return []


def _save_recovery_log(repo_root: Path, attempts: list[dict[str, Any]]) -> None:
    """Save recovery log, capped at MAX_LOG_ENTRIES."""
    log_path = _recovery_path(repo_root, "recovery_log.json")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if len(attempts) > MAX_LOG_ENTRIES:
        attempts = attempts[-MAX_LOG_ENTRIES:]
    log_path.write_text(
        json.dumps({"attempts": attempts}, indent=2) + "\n", encoding="utf-8")


def _count_prior_attempts(
    attempts: list[dict[str, Any]], wave_id: str, step: str, failure_class: str,
) -> int:
    """Count prior recovery attempts for the same (wave_id, step, class) tuple."""
    count = 0
    seen_invocations: set[str] = set()
    for entry in attempts:
        if entry.get("wave_id") != wave_id:
            continue
        if entry.get("step") != step:
            continue
        if entry.get("failure_class") != failure_class:
            continue
        invocation_id = entry.get("invocation_id", "")
        if invocation_id:
            if invocation_id in seen_invocations:
                continue
            seen_invocations.add(invocation_id)
        count += 1
    return count


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

MAX_ATTEMPTS_PER_TUPLE = 2
MAX_UPSTREAM_CONNECTIVITY_ATTEMPTS_PER_TUPLE = 6
# A couple of bounded, reset-aware waits can span a longer limit-reset window
# (each wait is hard-capped by RATE_LIMIT_BACKOFF_MAX_S), so the rate-limit
# class gets the same higher-but-BOUNDED budget as UPSTREAM_CONNECTIVITY.
MAX_TRANSIENT_RATE_LIMIT_ATTEMPTS_PER_TUPLE = 6


def _max_attempts_for_failure(fc: FailureClass) -> int:
    if fc == FailureClass.UPSTREAM_CONNECTIVITY:
        return MAX_UPSTREAM_CONNECTIVITY_ATTEMPTS_PER_TUPLE
    if fc == FailureClass.TRANSIENT_RATE_LIMIT:
        return MAX_TRANSIENT_RATE_LIMIT_ATTEMPTS_PER_TUPLE
    return MAX_ATTEMPTS_PER_TUPLE


def _make_result(recovered: bool, action: str, tier: int,
                 fc: FailureClass, detail: str, exhausted: bool) -> dict[str, Any]:
    return {"recovered": recovered, "action": action, "tier": tier,
            "failure_class": fc.value, "detail": detail, "exhausted": exhausted}


def attempt_recovery(
    repo_root: Path, result: dict[str, Any], wave_id: str,
    bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Attempt recovery for a failed executor result.

    Returns dict with: recovered, action, tier, failure_class, detail, exhausted.
    """
    if bus_dir is not None:
        resolve_agent_bus_dir(repo_root, bus_dir)
        token = _ACTIVE_BUS_DIR.set(agent_bus_relpath(bus_dir))
        try:
            return attempt_recovery(repo_root, result, wave_id)
        finally:
            _ACTIVE_BUS_DIR.reset(token)
    t0 = time.monotonic()
    if local_review_terminal_payload(result) is not None:
        # No learning lookup, remediation, backoff, budget consumption or retry.
        return _make_result(False, "local_review_requires_correction", 4,
                            FailureClass.LOCAL_REVIEW_TERMINAL,
                            "Native local-review evidence is terminal for this candidate/request", False)
    # This exact structured terminal fence precedes learned matching.  A learned
    # incidental-text route (for example historical index.lock prose) cannot
    # authorize another attempt after the commit supervisor requests Phase A.
    terminal_needs_phase_a = _looks_like_structured_pre_commit_needs_phase_a(result)
    learned = (
        None
        if terminal_needs_phase_a
        else check_learned_patterns(repo_root, result)
    )
    if learned is not None:
        # Terminal-policy outcomes must NEVER be overridden by learned patterns.
        # classify_failure() is a pure dict-inspection function — safe to call.
        static_fc = classify_failure(result)
        static_tier = tier_for(static_fc)
        if static_tier >= 4:
            # Hard escalation — ignore learned override entirely.
            fc, tier = static_fc, static_tier
        else:
            fc, tier = learned.failure_class, learned.tier
            # Validate the promoted tier has a handler for this failure class.
            # Tier 3 always has a handler (recovery_loop). Tier 4 is escalation.
            # Tier 1/2 require registered fix functions — without one the pattern
            # strands at "no_fix_registered" and never demotes (Bridge R3 Finding 2).
            _has_handler = (
                tier >= 3
                or (tier == 1 and fc in _TIER1_FIXES)
                or (tier == 2 and fc in _TIER2_FIXES)
            )
            if not _has_handler:
                # Observe as failed to trigger demotion, then fall through.
                _step = _effective_result_step(result)
                observe_outcome(
                    repo_root, fc, learned.action,
                    _extract_classifier_signal(result)[:80],
                    "failed", wave_id, _step, result,
                )
                fc, tier = static_fc, static_tier
    else:
        fc = (
            FailureClass.NEEDS_PHASE_A
            if terminal_needs_phase_a
            else classify_failure(result)
        )
        tier = tier_for(fc)
        # FIXED-entry fallback: consult .claude/rules/learning.md for
        # manually curated Tier 1 candidates when no auto-observed match.
        # Auto-observed patterns take priority (richer matching semantics).
        if tier < 4:
            _fixed_entries = _load_session_fixed_entries(repo_root)
            if _fixed_entries:
                _lookup = _normalize_fingerprint(
                    _extract_classifier_signal(result)[:80]
                )
                for _fe in _fixed_entries:
                    _fe_fp = _normalize_fingerprint(_fe["fingerprint"])
                    if _fe_fp and _fe_fp in _lookup:
                        # Validate Tier 1 has a handler for this failure class
                        # before accepting the FIXED match.  Without this guard
                        # a FIXED entry for a Tier 2 failure (e.g. PROCESS_TIMEOUT)
                        # would force tier=1 where no handler exists, producing
                        # "no_fix_registered" and suppressing the working Tier 2
                        # recovery (Bridge R1 Finding 3).
                        if fc not in _TIER1_FIXES:
                            continue
                        learned = LearnedMatch(
                            failure_class=fc,
                            tier=1,
                            pattern_id="fixed_entry",
                            action=_fe["action"],
                        )
                        tier = 1
                        break
    # Use executor name as fallback when step is missing — prevents
    # distinct timeout sites (e.g. phase_b_executor vs commit_executor)
    # from collapsing into the same (wave_id, "unknown", class) bucket
    # (Bridge R6 Finding 1 fix).
    step = _effective_result_step(result)

    # A GENUINE supervisor NEEDS_PHASE_B can be captured by the incidental-text
    # out-of-wave tracker-note matcher: classify_failure() runs that matcher
    # (Tier 2) before the Tier 3 needs_phase_b check and -- being a pure,
    # repo-less function -- cannot inspect the staged TASKS.md diff that proves
    # which case it is. Probe the tracker-note auto-fix's classification here in
    # detect-only (side-effect-free) mode and re-frame the genuine class *before*
    # the recovery-status framing and the attempt-budget exhaustion guard, so
    # attempt budgeting, status, the guard, and dispatch all operate under that
    # class from the start, a spent tracker-note budget never strands the
    # re-route, and the persisted failure_class/tier match the returned value
    # (Bridge R2 Findings 1 & 2):
    #   * no_out_of_wave_tasks_tracker_addition -- no proven out-of-wave staged
    #     addition AND no resolvable plan_path re-entry target -- re-frames to
    #     NEEDS_PHASE_B (Tier 3 re-entry diagnoses the genuine finding).
    #   * out_of_wave_tracker_reentry_degrade_pending -- no proven out-of-wave
    #     staged addition BUT a resolvable plan_path target -- re-frames to
    #     POST_REENTRY_NEEDS_PHASE_B, whose Tier 1 fix is the same proven resume
    #     channel (fix_post_reentry_needs_phase_b) the Tier 2 degrade already
    #     delegates to; re-framing makes that deterministic Phase-B re-entry seed
    #     reachable under a fresh budget key even when the tracker-note budget is
    #     spent, instead of exhausting on the stale tracker-note key before the
    #     seed runs (Bridge R4 Finding).
    # A proven removal (removal-pending) keeps the tracker-note class and runs
    # through the Tier 2 fix unchanged.
    if (fc == FailureClass.COMMIT_SUPERVISOR_OUT_OF_WAVE_TASKS_TRACKER_NOTE
            and not _looks_like_commit_supervisor_out_of_wave_tasks_tracker_note(result)):
        # Learned routes remain useful, but cannot grant a destructive action
        # authority absent from this failure. The action checks again at entry.
        fc = classify_failure(result)
        tier = tier_for(fc)
        learned = None
    if fc == FailureClass.COMMIT_SUPERVISOR_OUT_OF_WAVE_TASKS_TRACKER_NOTE:
        _tracker_note_probe = fix_commit_supervisor_out_of_wave_tasks_tracker_note(
            repo_root, wave_id=wave_id, result=result, detect_only=True
        )
        _tracker_note_probe_action = _tracker_note_probe.get("action")
        if _tracker_note_probe_action == "no_out_of_wave_tasks_tracker_addition":
            fc = FailureClass.NEEDS_PHASE_B
            tier = tier_for(fc)
        elif _tracker_note_probe_action == "out_of_wave_tracker_reentry_degrade_pending":
            fc = FailureClass.POST_REENTRY_NEEDS_PHASE_B
            tier = tier_for(fc)

    attempts = _load_recovery_log(repo_root)
    prior = _count_prior_attempts(attempts, wave_id, step, fc.value)
    invocation_id = _new_invocation_id(wave_id, step, fc.value)
    _begin_recovery_status(
        repo_root,
        attempts=attempts,
        result=result,
        wave_id=wave_id,
        step=step,
        failure_class=fc,
        tier=tier,
        prior_attempts=prior,
        invocation_id=invocation_id,
    )

    max_attempts = _max_attempts_for_failure(fc)
    if prior >= max_attempts:
        detail = (
            f"max {max_attempts} attempts reached for "
            f"({wave_id}, {step}, {fc.value})"
        )
        _finish_recovery_status(
            repo_root,
            recovered=False,
            exhausted=True,
            outcome="exhausted",
            action="exhausted",
            detail=detail,
            state=f"tier{tier}_exhausted",
        )
        return _make_result(False, "exhausted", tier, fc, detail, True)
    if tier == 4:
        detail = f"tier 4 failure ({fc.value}) requires escalation"
        _finish_recovery_status(
            repo_root,
            recovered=False,
            exhausted=False,
            outcome="escalated",
            action="escalate",
            detail=detail,
            state="tier4_escalated",
        )
        return _make_result(False, "escalate", 4, fc, detail, False)
    if tier == 3:
        loop_result = run_recovery_loop(
            repo_root,
            {
                **result,
                "failure_class": fc.value,
            },
            wave_id,
            invocation_id=invocation_id,
        )
        detail = ""
        if loop_result.get("log"):
            detail = str(loop_result["log"][-1].get("detail", "")).strip()
        if not detail:
            detail = _load_recovery_status(repo_root).get("detail", "")
        if loop_result.get("validation_budget_hold") is True:
            return {**_make_result(False, "validation_budget_hold", 4,
                                  FailureClass.TERMINAL_POLICY, detail, True),
                    "status": "validation_budget_hold", "validation_budget_hold": True,
                    "validation": loop_result}
        # Observe outcome for learning store (Tier 3 exit)
        t3_outcome = "success" if loop_result.get("recovered") else "failed"
        observe_outcome(
            repo_root, fc, "recovery_loop",
            _extract_classifier_signal(result)[:80],
            t3_outcome, wave_id,
            step, result,
        )
        return _make_result(
            loop_result.get("recovered", False),
            "recovery_loop",
            tier,
            fc,
            detail,
            loop_result.get("exhausted", False),
        )

    # Tier 2: check _TIER2_FIXES before falling through
    if tier == 2:
        _update_recovery_status(repo_root, state="tier2_fixing")
        fix_fn = _TIER2_FIXES.get(fc)
        if fix_fn is not None:
            fix_result = fix_fn(repo_root, wave_id=wave_id, result=result)
            duration = time.monotonic() - t0
            attempt_rec = RecoveryAttempt(
                timestamp=datetime.now(timezone.utc).isoformat(),
                wave_id=wave_id, step=step, failure_class=fc.value, tier=tier,
                action=fix_result.get("action", "unknown"),
                outcome="success" if fix_result.get("fixed") else "failed",
                duration_s=round(duration, 3), tokens_used=0,
                detail=fix_result.get("detail", ""),
                invocation_id=invocation_id)
            attempts.append(asdict(attempt_rec))
            _save_recovery_log(repo_root, attempts)
            # Observe outcome for learning store (Tier 2 exit)
            t2_outcome = "success" if fix_result.get("fixed") else "failed"
            observe_outcome(
                repo_root, fc, fix_result.get("action", "unknown"),
                _extract_classifier_signal(result)[:80],
                t2_outcome, wave_id,
                step, result,
            )
            _finish_recovery_status(
                repo_root,
                recovered=fix_result.get("fixed", False),
                exhausted=False,
                outcome="success" if fix_result.get("fixed") else "failed",
                action=fix_result.get("action", "unknown"),
                detail=fix_result.get("detail", ""),
                state="tier2_fixed" if fix_result.get("fixed") else "tier2_failed",
            )
            return _make_result(fix_result.get("fixed", False),
                                fix_result.get("action", "unknown"), tier, fc,
                                fix_result.get("detail", ""), False)
        detail = f"no tier 2 fix registered for {fc.value}"
        _finish_recovery_status(
            repo_root,
            recovered=False,
            exhausted=False,
            outcome="failed",
            action="no_fix_registered",
            detail=detail,
            state="tier2_unhandled",
        )
        return _make_result(False, "no_fix_registered", tier, fc, detail, False)

    fix_fn = _TIER1_FIXES.get(fc)
    if fix_fn is None:
        detail = f"no tier 1 fix registered for {fc.value}"
        _finish_recovery_status(
            repo_root,
            recovered=False,
            exhausted=False,
            outcome="failed",
            action="no_fix_registered",
            detail=detail,
            state="tier1_unhandled",
        )
        return _make_result(False, "no_fix_registered", tier, fc, detail, False)

    _update_recovery_status(repo_root, state="tier1_fixing")
    fix_result = fix_fn(repo_root, wave_id=wave_id, result=result)
    duration = time.monotonic() - t0

    attempt = RecoveryAttempt(
        timestamp=datetime.now(timezone.utc).isoformat(),
        wave_id=wave_id, step=step, failure_class=fc.value, tier=tier,
        action=fix_result.get("action", "unknown"),
        outcome="success" if fix_result.get("fixed") else "failed",
        duration_s=round(duration, 3), tokens_used=0,
        detail=fix_result.get("detail", ""),
        invocation_id=invocation_id)
    attempts.append(asdict(attempt))
    _save_recovery_log(repo_root, attempts)
    # Observe outcome for learning store (Tier 1 exit)
    t1_outcome = "success" if fix_result.get("fixed") else "failed"
    observe_outcome(
        repo_root, fc, fix_result.get("action", "unknown"),
        _extract_classifier_signal(result)[:80],
        t1_outcome, wave_id,
        step, result,
    )
    _finish_recovery_status(
        repo_root,
        recovered=fix_result.get("fixed", False),
        exhausted=False,
        outcome="success" if fix_result.get("fixed") else "failed",
        action=fix_result.get("action", "unknown"),
        detail=fix_result.get("detail", ""),
        state="tier1_fixed" if fix_result.get("fixed") else "tier1_failed",
    )

    return _make_result(fix_result.get("fixed", False),
                        fix_result.get("action", "unknown"), tier, fc,
                        fix_result.get("detail", ""), False)


# ---------------------------------------------------------------------------
# Subagent warming: learning store → prompt injection
# ---------------------------------------------------------------------------

# Static mapping of agent names to relevant FailureClass values for filtering.
# None = unfiltered (all entries).  List = include only matching failure_class.
# SCOPE-DOWN: taxonomy has no domain-level categories (security, complexity, etc.)
# for non-pipeline agents; those receive unfiltered.  Deferred pending FailureClass
# taxonomy extension per PipelineRecovery.v0.md:280.
_AGENT_FAILURE_CLASS_MAP: dict[str, list[str] | None] = {
    # Implementation agents — pipeline-subset: only failure classes
    # that produce actionable learnings for build/test execution
    "implementer":      ["test_failure", "git_staging_conflict", "process_timeout",
                         "private_attr_test_integrity",
                         "implementer_stale", "needs_phase_b", "mixed_staging",
                         "max_turns_reached", "pre_push_failed", "stage_failed",
                         "implementer_error", "bridge_error",
                         "l4_contract_violation"],
    # Depth agents — pipeline-subset: test/edge-case execution focus
    "grounding":        ["test_failure", "needs_phase_b", "unknown_error"],
    "fuzzer":           ["test_failure", "unknown_error", "process_timeout"],
    # All other agents — unfiltered (SCOPE-DOWN)
    "verifier":         None,
    "adversary":        None,
    "expert":           None,
    "structural-proof": None,
    "translator":       None,
    "visualizer":       None,
    "advisor":          None,
}

# Confusable-character translation table for prompt-safety sanitization.
# Greek/Cyrillic visual lookalikes mapped to Latin equivalents.
# Same table as shared_agent_utils._KEYWORD_CONFUSABLE_TRANSLATION.
_LEARNING_CONFUSABLE_TRANSLATION = str.maketrans({
    "Α": "A", "А": "A",
    "Β": "B", "В": "B",
    "С": "C",
    "Ε": "E", "Е": "E",
    "Η": "H",
    "І": "I", "Ι": "I",
    "Κ": "K",
    "М": "M",
    "Ν": "N",
    "Ο": "O", "О": "O",
    "Ρ": "P", "Р": "P",
    "Ѕ": "S",
    "Τ": "T", "Т": "T",
    "Υ": "Y",
    "Χ": "X",
    "а": "a",
    "е": "e",
    "і": "i",
    "ј": "j",
    "ο": "o", "о": "o",
    "р": "p",
    "ѕ": "s",
    "с": "c",
    "х": "x",
    "у": "y",
})

_LEARNING_ZERO_WIDTH_RE = re.compile(
    r'[\u000b\u000c\u0085\u200b\u200c\u200d\u2028\u2029\u2060\ufeff]'
)


def _sanitize_learning_output(text: str, max_len: int = 4000) -> str:
    """Sanitize learning store output before prompt injection.

    Replicates the complete security-relevant measure set from
    shared_agent_utils.sanitize_for_prompt using only stdlib (re, unicodedata).
    This avoids importing tools.runners.shared_agent_utils into executor-side
    code (that module has import-time side effects: env clearing, SDK monkey-patching).

    Steps:
    1. NFKC Unicode normalization
    2. Confusable-character translation (Greek/Cyrillic → Latin)
    3. Zero-width/line-separator control character stripping
    4. Triple-backtick escaping
    5. Newline/CR replacement with space
    6. Instruction-like pattern redaction (word-bounded)
    7. Verdict-marker redaction (case-insensitive)
    8. Truncation to max_len AFTER sanitization
    """
    if not text:
        return ""

    # 1. NFKC normalization
    text = unicodedata.normalize('NFKC', text)

    # 2. Confusable-character translation
    text = text.translate(_LEARNING_CONFUSABLE_TRANSLATION)

    # 3. Strip zero-width characters
    text = _LEARNING_ZERO_WIDTH_RE.sub('', text)

    # 4. Escape triple backticks
    text = text.replace('```', '` ` `')

    # 5. Replace newlines/carriage returns
    text = text.replace('\n', ' ').replace('\r', ' ')

    # 6. Instruction-like pattern redaction (word-bounded)
    word_patterns = [
        r'ignore\s+previous',
        r'disregard',
        r'new\s+instructions',
        r'system\s+prompt',
        r'forget\s+everything',
        r'you\s+are\s+now',
        r'override\s+instructions',
    ]
    for pattern in word_patterns:
        text = re.sub(r'\b' + pattern + r'\b', '[REDACTED]', text, flags=re.IGNORECASE)

    # 7. Verdict-marker redaction
    verdict_patterns = [
        r'VERDICT\s*:',
        r'OVERALL_VERDICT\s*:',
    ]
    for pattern in verdict_patterns:
        text = re.sub(pattern, '[REDACTED]', text, flags=re.IGNORECASE)

    # 8. Truncate AFTER sanitization, at entry boundary (never mid-entry).
    # After step 5, newlines are spaces; entries are delimited by " - [".
    if len(text) > max_len:
        truncated = text[:max_len]
        # Find the last entry boundary so we don't split mid-record.
        last_boundary = truncated.rfind(' - [')
        if last_boundary > 0:
            text = truncated[:last_boundary]
        else:
            text = truncated

    return text


def load_relevant_learnings(
    agent_name: str,
    files: list[str],
    repo_root: Path,
) -> str:
    """Load learning store patterns relevant to an agent, sanitized for prompt injection.

    Reads three data sources (priority order):
    1. learned_patterns.json via _load_learning_store() — promoted patterns with
       full metadata (failure_class, action, fingerprint, success_count, etc.)
    2. FIXED entries from .claude/rules/learning.md via _load_session_fixed_entries()
       — session-captured fixes with fingerprint + action only.
    3. ALL learning.md entries via _load_learning_md_entries() — curated diagnostic
       knowledge with fingerprints, root causes, and structural fixes.  This is the
       richest source (46+ entries) and the primary channel for warming subagents with
       pipeline knowledge they cannot see from .claude/rules/ (separate sessions).

    Filters: JSON entries by failure_class (_AGENT_FAILURE_CLASS_MAP).
    Learning.md entries by category (_AGENT_CATEGORY_MAP).
    FIXED entries are included unfiltered (no metadata to filter on).

    Budget: 4000 characters total.  Store entries first (most validated),
    then learning.md entries (most numerous/rich), then FIXED entries.
    Truncates at entry boundaries.

    Returns sanitized formatted string, or empty string on no content/error.
    """
    try:
        store = _load_learning_store(repo_root)
        fixed_entries = _load_session_fixed_entries(repo_root)
        md_entries = _load_learning_md_entries(repo_root)
    except Exception:
        return ""

    # Collect JSON pattern entries (Tier 1: promoted, validated)
    patterns = store.get("patterns", {})
    allowed_classes = _AGENT_FAILURE_CLASS_MAP.get(agent_name)  # None = unfiltered

    json_entries: list[dict] = []
    for _pid, record in patterns.items():
        if not isinstance(record, dict):
            continue
        fc = record.get("failure_class", "")
        if allowed_classes is not None and fc not in allowed_classes:
            continue
        json_entries.append(record)

    json_entries.sort(key=lambda r: r.get("updated_at", ""), reverse=True)

    # Filter learning.md entries by category for this agent (Tier 2: curated)
    allowed_categories = _AGENT_CATEGORY_MAP.get(agent_name)  # None = unfiltered
    filtered_md: list[dict] = []
    for entry in md_entries:
        cat = entry.get("category", "")
        if allowed_categories is not None and cat not in allowed_categories:
            continue
        filtered_md.append(entry)
    # Sort by date descending — curated entries at the top of learning.md
    # are newest-first, but _export_to_learning_md() appends promoted entries
    # at EOF which would otherwise be consumed last under the budget cap.
    filtered_md.sort(key=lambda e: e.get("date", ""), reverse=True)

    # Format entries within budget
    MAX_LEN = 4000
    header = "## Learning Context\n\nKnown pipeline patterns and fixes:\n"
    parts: list[str] = []
    current_len = len(header)

    # JSON store entries first (most validated)
    for rec in json_entries:
        fp = rec.get("fingerprint", "")
        action = rec.get("action", "")
        fc = rec.get("failure_class", "")
        sc = rec.get("success_count", 0)
        entry = f"- [{fc}] {fp} → {action} (success:{sc})"
        entry_len = len(entry) + 1
        if current_len + entry_len > MAX_LEN:
            break
        parts.append(entry)
        current_len += entry_len

    # Learning.md entries second (curated diagnostic knowledge)
    for md_rec in filtered_md:
        fp = md_rec.get("fingerprint", "")
        cat = md_rec.get("category", "")
        body = md_rec.get("body", "")
        # Truncate body to first sentence or 120 chars for budget
        short_body = body[:120].split(". ")[0] if body else ""
        entry = f"- [{cat}] {fp}"
        if short_body:
            entry += f" — {short_body}"
        entry_len = len(entry) + 1
        if current_len + entry_len > MAX_LEN:
            break
        parts.append(entry)
        current_len += entry_len

    # FIXED entries last (session-captured, least metadata)
    for fix in reversed(fixed_entries):
        fp = fix.get("fingerprint", "")
        action = fix.get("action", "")
        entry = f"- [session-fix] {fp} → {action}"
        entry_len = len(entry) + 1
        if current_len + entry_len > MAX_LEN:
            break
        parts.append(entry)
        current_len += entry_len

    if not parts:
        return ""

    body = "\n".join(parts)
    raw_output = header + body

    return _sanitize_learning_output(raw_output, max_len=MAX_LEN)
