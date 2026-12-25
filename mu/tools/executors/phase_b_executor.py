#!/usr/bin/env python3
"""Phase B executor: implements a locked plan through bridge convergence loop.

Invoked by ROUTE_PHASE_B routing token from the post-merge supervisor.
Replaces Claude-as-workflow-engine for Phase B implementation waves.

Control flow:
1. Read locked plan packet + routing record
2. Invoke implementer agent (separate code-writing actor via bridge adapter)
3. Run SDK agent review ONCE — nonzero exit is fatal
4. Bridge convergence loop (implementer-fix → bridge-review per round):
   - GO: converged, proceed
   - REQUEST_CHANGES/NO_GO: re-invoke implementer with findings, then next round
   - QUESTION: fail closed (requires founder input)
5. Stage the final file set BEFORE supervisor (receipt binds to staged state)
6. Run pre-commit supervisor (receipt minted against staged state)
7. On COMMIT_GO: prepare handoff with exact per-invocation receipt path
8. On NEEDS_PHASE_B: re-invoke implementer with findings, then bridge review loop
9. On other decisions: report and stop

Most terminal exits clear persisted state to prevent stale resume on next
invocation. Founder-wait QUESTION verdicts that must block routine redispatch
are journaled as explicit terminal checkpoints.

See: reports/control_plane/executor_surfaces_plan_2026-03-22.md Section B.3
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from functools import wraps
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

SCRIPT_DIR = Path(__file__).resolve().parent

# Import canonical load_routing_record from shared module
try:
    from executor_common import (
        agent_bus_path,
        agent_bus_relpath,
        load_executor_config,
        DEFAULT_EXECUTOR_CONFIG,
        load_routing_record, ExecutorCommonError,
        BLOCKING_KEYWORDS, NON_BLOCKING_KEYWORDS,
        REPEAT_FINDING_CAP,
        MAX_WAVE_ID_LEN, WAVE_ID_RE,
        normalize_wave_id,
        process_descendants,
        executor_release_evidence_error,
        EXECUTOR_PROCESS_OWNER_ENV,
        artifact_size_mtime_ns,
        terminate_process_tree,
        ensure_not_agent_review_mode,
        run_bridge_subprocess,
        resolve_agent_bus_dir,
        emit_pipeline_agent_event,
        reviewer_launch_provenance,
        phase_b_pytest_timeout,
        validation_hold_result,
        PHASE_B_PYTEST_FLOOR_SECONDS,
        VALIDATION_CEILING_SECONDS,
    )
except ImportError:
    # Fallback for direct execution
    import importlib.util as _ilu
    _common_path = SCRIPT_DIR / "executor_common.py"
    _spec = _ilu.spec_from_file_location("executor_common", str(_common_path))
    _mod = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    agent_bus_path = _mod.agent_bus_path
    agent_bus_relpath = _mod.agent_bus_relpath
    load_executor_config = _mod.load_executor_config
    DEFAULT_EXECUTOR_CONFIG = _mod.DEFAULT_EXECUTOR_CONFIG
    load_routing_record = _mod.load_routing_record
    ExecutorCommonError = _mod.ExecutorCommonError
    BLOCKING_KEYWORDS = _mod.BLOCKING_KEYWORDS
    NON_BLOCKING_KEYWORDS = _mod.NON_BLOCKING_KEYWORDS
    REPEAT_FINDING_CAP = _mod.REPEAT_FINDING_CAP
    MAX_WAVE_ID_LEN = _mod.MAX_WAVE_ID_LEN
    WAVE_ID_RE = _mod.WAVE_ID_RE
    normalize_wave_id = _mod.normalize_wave_id
    process_descendants = _mod.process_descendants
    executor_release_evidence_error = _mod.executor_release_evidence_error
    EXECUTOR_PROCESS_OWNER_ENV = _mod.EXECUTOR_PROCESS_OWNER_ENV
    artifact_size_mtime_ns = _mod.artifact_size_mtime_ns
    terminate_process_tree = _mod.terminate_process_tree
    ensure_not_agent_review_mode = _mod.ensure_not_agent_review_mode
    run_bridge_subprocess = _mod.run_bridge_subprocess
    resolve_agent_bus_dir = _mod.resolve_agent_bus_dir
    emit_pipeline_agent_event = _mod.emit_pipeline_agent_event
    reviewer_launch_provenance = _mod.reviewer_launch_provenance
    phase_b_pytest_timeout = _mod.phase_b_pytest_timeout
    validation_hold_result = _mod.validation_hold_result
    PHASE_B_PYTEST_FLOOR_SECONDS = _mod.PHASE_B_PYTEST_FLOOR_SECONDS
    VALIDATION_CEILING_SECONDS = _mod.VALIDATION_CEILING_SECONDS

_ACTIVE_BUS_DIR: ContextVar[Path | None] = ContextVar("phase_b_executor_bus_dir", default=None)


def _active_bus_dir() -> Path | None:
    return _ACTIVE_BUS_DIR.get()

try:
    from tracker_sync_note import TrackerSyncNoteFields, render_tracker_sync_note
except ImportError:
    import importlib.util as _ilu
    _tracker_path = SCRIPT_DIR / "tracker_sync_note.py"
    _tracker_spec = _ilu.spec_from_file_location("tracker_sync_note", str(_tracker_path))
    _tracker_mod = _ilu.module_from_spec(_tracker_spec)
    assert _tracker_spec.loader is not None
    sys.modules["tracker_sync_note"] = _tracker_mod
    _tracker_spec.loader.exec_module(_tracker_mod)
    TrackerSyncNoteFields = _tracker_mod.TrackerSyncNoteFields
    render_tracker_sync_note = _tracker_mod.render_tracker_sync_note

try:
    import candidate_authority as _candidate_authority
except ImportError:
    import importlib.util as _ilu
    _candidate_authority_path = SCRIPT_DIR / "candidate_authority.py"
    _candidate_authority_spec = _ilu.spec_from_file_location(
        "candidate_authority",
        str(_candidate_authority_path),
    )
    _candidate_authority = _ilu.module_from_spec(_candidate_authority_spec)
    assert _candidate_authority_spec.loader is not None
    sys.modules["candidate_authority"] = _candidate_authority
    _candidate_authority_spec.loader.exec_module(_candidate_authority)


class PhaseBExecutorError(RuntimeError):
    """Raised when Phase B executor cannot proceed."""


class ImplementerOwnershipError(PhaseBExecutorError):
    """An owned invocation could not establish its durable outcome."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.result = {
            "status": "error", "step": "implementer_mutation", "authority_error": reason,
            "errors": [f"Implementer ownership rejected ({reason}): {detail}. Checkpoint preserved."],
        }


class LaunchTrackerRestoreError(PhaseBExecutorError):
    """Raised when launch-bound tracker restoration cannot proceed safely."""

    def __init__(self, authority_error: str, message: str):
        super().__init__(message)
        self.authority_error = authority_error


ALLOWED_FINDING_DISPOSITIONS = {"blocking", "non_blocking"}
BRIDGE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RECOGNIZED_BRIDGE_DECISIONS = {"GO", "REQUEST_CHANGES", "NO_GO", "QUESTION"}
BRIDGE_CORRECTION_CONTEXT_LIMIT = 4000
PHASE_B_BRIDGE_AUTHORITY_ROUND = "bridge_pre_review"
ALLOWED_REVIEW_DEPTHS = {"quick", "full", "founder", "all"}
BRIDGE_REVIEW_POLL_INTERVAL = 30.0
BRIDGE_REVIEW_POLL_SLEEP = 5.0
BRIDGE_REVIEW_STALE_TIMEOUT = 120.0
BRIDGE_REVIEW_AGGREGATION_HANG_TIMEOUT = 60.0
BRIDGE_PROCESS_OWNER_ENV = "RCX_PHASE_B_BRIDGE_OWNER"
DEFAULT_PYTEST_GATE_TIMEOUT_S = PHASE_B_PYTEST_FLOOR_SECONDS
# Structural/L4 gates can legitimately exceed 40 minutes under the Phase B
# final sweep. Keep a bounded cap while allowing the configured executor budget
# to cover a full evidence-sized pytest run.
MAX_PYTEST_GATE_TIMEOUT_S = VALIDATION_CEILING_SECONDS
_MAINTENANCE_FORBIDDEN_PREFIXES = (
    "mu/host/",
    "mu/substrate/",
    "mu/closures/",
    "mu/bridge/",
    "mu/programs/",
    "rcx_pi/selfhost/",
    "mu/tools/compilers/",
    "tools/compilers/",
)
_CONTROL_PLANE_TOOLING_PREFIXES = (
    ".github/workflows/",
    "tools/checks/",
    "mu/tools/agents/",
    "mu/tools/executors/",
    "mu/tools/checks/",
    "mu/tools/hooks/",
    "mu/tools/observability/",
    "mu/tools/recovery/",
)
_SUPERVISOR_OVERRIDE_WAVE_CLASSES = {"L4_ENABLER", "MAINTENANCE"}
PHASE_B_PRE_SUPERVISOR_PENDING_STATUS = (
    "Phase B (pre-supervisor pending, bridge-converged)"
)
PHASE_B_INDICATOR_SCOPE_REFRESH_START = "<!-- PHASE_B_INDICATOR_SCOPE_REFRESH:start -->"
PHASE_B_INDICATOR_SCOPE_REFRESH_END = "<!-- PHASE_B_INDICATOR_SCOPE_REFRESH:end -->"
PHASE_B_INDICATOR_SCOPE_BROAD_SNAPSHOT_MARKER = (
    "<!-- PHASE_B_INDICATOR_SCOPE_AUTHORITY:BROAD_PACKAGE_SNAPSHOT -->"
)


# ---------------------------------------------------------------------------
# Finding disposition helpers
# ---------------------------------------------------------------------------


def _is_go_bridge_decision(bridge_decision: str) -> bool:
    """Return whether a bridge decision authorizes deferral and convergence."""
    return bridge_decision == "GO"


def _shared_deferrable_on_go(finding: dict[str, Any]) -> bool:
    """Return recovery_gate's deferrability verdict for *finding* on a GO round.

    phase_b does NOT define its own deferrability predicate. It delegates to the
    single shared rule ``recovery_gate._finding_is_deferrable_on_go`` so the two
    executors can never diverge (the prior attempt was NO_GO'd for adding a
    second, divergent definition). The import is function-local to match the
    established executor idiom; recovery_gate imports phase_b_executor only inside
    a function, so this stays cycle-safe. The shared rule fail-closes (returns
    False / not deferrable) on a non-dict finding.
    """
    try:
        from recovery_gate import _finding_is_deferrable_on_go
    except ImportError:
        _rg_path = SCRIPT_DIR / "recovery_gate.py"
        _rg_spec = importlib.util.spec_from_file_location("recovery_gate", str(_rg_path))
        _rg_mod = importlib.util.module_from_spec(_rg_spec)
        assert _rg_spec.loader is not None
        sys.modules[_rg_spec.name] = _rg_mod
        _rg_spec.loader.exec_module(_rg_mod)
        _finding_is_deferrable_on_go = _rg_mod._finding_is_deferrable_on_go
    return _finding_is_deferrable_on_go(finding)


def _shared_mandatory_blocking_evidence(finding: dict[str, Any]) -> bool:
    """Return recovery_gate's exact mandatory-evidence promotion verdict."""
    try:
        from recovery_gate import _finding_has_mandatory_blocking_evidence
    except ImportError:
        _rg_path = SCRIPT_DIR / "recovery_gate.py"
        _rg_spec = importlib.util.spec_from_file_location("recovery_gate", str(_rg_path))
        _rg_mod = importlib.util.module_from_spec(_rg_spec)
        assert _rg_spec.loader is not None
        sys.modules[_rg_spec.name] = _rg_mod
        _rg_spec.loader.exec_module(_rg_mod)
        _finding_has_mandatory_blocking_evidence = (
            _rg_mod._finding_has_mandatory_blocking_evidence
        )
    return _finding_has_mandatory_blocking_evidence(finding)


def _disposition_for_finding(finding: dict[str, Any]) -> tuple[str, str]:
    """Derive effective disposition for a single finding.

    Returns (disposition, reason) tuple for logging/auditability.

    Priority:
    1. Exact mandatory evidence_result conjunction — promotion to blocking.
    2. Present 'disposition' field — canonical values are authoritative at
       every severity; invalid or ambiguous values fail closed.
    3. With disposition absent, severity 'critical'/'high' — blocking.
    4. Medium/low governance/doc-only findings — non-blocking by default.
    5. Medium/low severity — non-blocking UNLESS blocking keyword match.
    6. No severity — keyword match, then fail-closed blocking.
    """
    severity = str(finding.get("severity") or "").strip().lower()
    disposition = finding.get("disposition")
    finding_class = str(finding.get("class") or "").upper()

    # Exact mandatory impact is an independent promotion. It runs before every
    # structured/fallback branch so disposition=non_blocking cannot bypass it.
    if _shared_mandatory_blocking_evidence(finding):
        return "blocking", (
            "mandatory evidence_result promotion: declared hard-invariant "
            "violation with merge disposition blocking"
        )

    if "disposition" in finding:
        if (
            isinstance(disposition, str)
            and disposition in ALLOWED_FINDING_DISPOSITIONS
        ):
            # Delegate the structured decision to recovery_gate's one shared
            # authority. Canonical dispositions control at every severity once
            # exact mandatory-evidence promotion has been ruled out.
            if _shared_deferrable_on_go(finding):
                return "non_blocking", "explicit disposition field"
            return "blocking", "explicit disposition field"
        return "blocking", f"invalid disposition {disposition!r} (fail-closed)"

    # The existing severity floor applies only when the reviewer omitted the
    # structured disposition. This preserves fail-closed handling for absent
    # high/critical dispositions without relabeling explicit current impact.
    if severity == "critical":
        return "blocking", "critical severity with absent disposition"

    if severity == "high":
        return "blocking", "high severity with absent disposition"

    # Governance/doc-only findings: DOC_ACCURACY or POLICY_BOUND on governance
    # paths are editorial, not runtime risks. Downgrade to non-blocking for
    # medium/low severity only when the reviewer did not give an explicit
    # disposition — critical/high and explicit blocking are handled above.
    _GOV_CLASSES = {"POLICY_BOUND", "DOC_ACCURACY"}
    _GOV_PATH_PREFIXES = ("reports/", "TASKS.md", ".claude/", "CHANGELOG.md", "STATUS.md")
    finding_file = str(finding.get("file") or "")
    is_gov_path = any(finding_file.startswith(p) for p in _GOV_PATH_PREFIXES)
    is_governance = finding_class in _GOV_CLASSES and is_gov_path
    if is_governance:
        return "non_blocking", (
            f"{severity} {finding_class} on governance/doc path — "
            f"downgraded to non-blocking (file: {finding_file})"
        )

    # Build searchable text from title + summary
    text = " ".join(filter(None, [
        finding.get("title", ""),
        finding.get("summary", ""),
    ])).lower()

    # Check for keyword matches
    blocking_match = next((kw for kw in BLOCKING_KEYWORDS if kw in text), None)
    non_blocking_match = next((kw for kw in NON_BLOCKING_KEYWORDS if kw in text), None)

    # Low/medium doc-accuracy findings are documentation/editorial residue, not
    # behavioral blockers. Keep them non-blocking even if their title quotes a
    # blocking keyword while describing prior behavior (for example "crash").
    if severity in ("medium", "low") and finding_class == "DOC_ACCURACY":
        if non_blocking_match:
            return "non_blocking", f"{severity} DOC_ACCURACY + non-blocking keyword: '{non_blocking_match}'"
        if blocking_match:
            return "non_blocking", (
                f"{severity} DOC_ACCURACY remains non-blocking despite keyword: '{blocking_match}'"
            )
        return "non_blocking", f"{severity} DOC_ACCURACY finding"

    # Medium/low severity: non-blocking unless a blocking keyword match
    if severity in ("medium", "low"):
        if blocking_match:
            return "blocking", f"{severity} severity + blocking keyword: '{blocking_match}'"
        if non_blocking_match:
            return "non_blocking", f"{severity} severity + non-blocking keyword: '{non_blocking_match}'"
        return "non_blocking", f"{severity} severity, no keyword match"

    # No severity or unrecognized: check keywords, then fail-closed
    if blocking_match:
        return "blocking", f"blocking keyword match: '{blocking_match}'"
    if non_blocking_match:
        return "non_blocking", f"non-blocking keyword match: '{non_blocking_match}'"

    # Fail-closed default: anything unrecognized is blocking
    return "blocking", "fail-closed default (no disposition, no severity, no keyword match)"


def _finding_key(finding: dict[str, Any]) -> str:
    """Return a stable identity key for a finding (title + file).

    Used to track repeat appearances across bridge rounds.
    """
    title = (finding.get("title") or "").strip().lower()
    file = (finding.get("file") or "").strip()
    return f"{title}||{file}"


def _classify_findings(
    findings: list[dict[str, Any]],
    finding_history: dict[str, int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separate findings into blocking and non-blocking lists.

    Uses _disposition_for_finding to resolve each finding's effective
    disposition (mandatory promotion → explicit field → absent-disposition
    severity floor/fallback heuristics → fail-closed blocking). Logs the
    decision with reason for each finding.

    If *finding_history* is provided, it maps finding keys to the number of
    consecutive rounds they have appeared as blocking.  The dict is updated
    in-place.  Blocking findings are NEVER auto-downgraded — they stay blocking.
    The caller uses the repeat count for loop termination (hard failure).
    """
    blocking: list[dict[str, Any]] = []
    non_blocking: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for f in findings:
        disposition, reason = _disposition_for_finding(f)
        title = f.get("title", "<untitled>")
        key = _finding_key(f)
        seen_keys.add(key)

        # Track repeat counts for blocking findings (used for loop termination,
        # NOT for auto-downgrade — blocking findings stay blocking).
        if disposition == "blocking" and finding_history is not None:
            count = finding_history.get(key, 0) + 1
            finding_history[key] = count
        elif disposition != "blocking" and finding_history is not None:
            # Non-blocking findings reset the counter (resolved or already deferred)
            finding_history.pop(key, None)

        print(f"  [classify] '{title}' → {disposition} ({reason})", file=sys.stderr)
        if disposition == "non_blocking":
            non_blocking.append(f)
        else:
            blocking.append(f)

    # Prune stale keys from history (findings that disappeared this round)
    if finding_history is not None:
        stale = [k for k in finding_history if k not in seen_keys]
        for k in stale:
            del finding_history[k]

    return blocking, non_blocking


def _blocking_findings_in_deferred_convergence(
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return accumulated deferred findings whose effective disposition blocks.

    This intentionally reuses the normal Phase B finding disposition logic at
    the bridge-converged boundary so a stale or malformed saved state cannot
    resume into final pytest/supervisor with a blocker hidden in
    ``all_non_blocking``.
    """
    blocking: list[dict[str, Any]] = []
    for index, finding in enumerate(findings, start=1):
        if not isinstance(finding, dict):
            blocking.append({
                "title": f"Malformed deferred finding at index {index}",
                "severity": "critical",
                "disposition": "blocking",
                "detail": "all_non_blocking contained a non-object finding payload",
            })
            continue
        disposition, reason = _disposition_for_finding(finding)
        if disposition == "blocking":
            annotated = dict(finding)
            annotated["effective_disposition"] = disposition
            annotated["effective_disposition_reason"] = reason
            blocking.append(annotated)
    return blocking


def _control_packet_line_ref_checker_path(repo_root: Path) -> Path:
    """Return the existing control-packet line-ref checker path."""
    repo_candidate = repo_root / "tools" / "checks" / "check_control_packet_line_refs.py"
    if repo_candidate.exists():
        return repo_candidate
    source_candidate = SCRIPT_DIR.parents[2] / "tools" / "checks" / "check_control_packet_line_refs.py"
    return source_candidate


def _load_control_packet_line_ref_checker(repo_root: Path) -> Any:
    """Load tools/checks/check_control_packet_line_refs.py for callable reuse."""
    checker_path = _control_packet_line_ref_checker_path(repo_root)
    if not checker_path.exists():
        raise PhaseBExecutorError(
            f"control-packet line-ref checker not found: {checker_path}"
        )
    spec = importlib.util.spec_from_file_location(
        "phase_b_control_packet_line_ref_checker",
        str(checker_path),
    )
    if spec is None or spec.loader is None:
        raise PhaseBExecutorError(
            f"control-packet line-ref checker cannot be loaded: {checker_path}"
        )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _control_packet_paths(plan_path: str, changed_files: list[str]) -> list[str]:
    """Return sorted relative control-packet paths among ``plan_path`` + ``changed_files``.

    A control packet is a ``reports/control_plane/*.md`` file. Shared by the
    pre-finalization line-ref normalizer and the line-ref lint so both operate
    on exactly the same packet set by construction -- the normalizer cannot
    drift out of lockstep with what the lint inspects.
    """
    packet_paths: set[str] = set()
    for raw_path in [plan_path, *changed_files]:
        rel_path = str(raw_path or "").strip()
        if (
            rel_path
            and not rel_path.startswith("<")
            and rel_path.startswith("reports/control_plane/")
            and rel_path.endswith(".md")
        ):
            packet_paths.add(rel_path)
    return sorted(packet_paths)


def _normalize_control_packet_line_refs(
    repo_root: Path,
    *,
    plan_path: str,
    changed_files: list[str],
) -> None:
    """Strip extension-colon-digit line refs from changed control packets in place.

    phase_b is the PRODUCING executor of its own control packet, so rewriting the
    packet on disk here is not an external artifact edit. Every
    ``<name>.<ext>:<line>`` reference -- including the ``:<line>:<col>``,
    ``:<line>-<line>`` (range), and ``:<line>,<line>`` (list) tails -- is
    reduced to the compliant name-only ``<name>.<ext>`` form *before* the
    fail-closed line-ref lint runs, so an implementer-added line citation
    self-heals instead of stranding the wave (tier-3 recovery cannot remove it
    because control-plane artifacts are edit-gated). The extension set is taken
    from the checker's ``CODE_EXTENSIONS`` so the normalizer stays in lockstep
    with what the lint flags.

    Best-effort by design: the lint remains the post-normalization guard. If the
    checker cannot load, or a packet cannot be read or written, this returns
    without raising and the lint fails closed on the still-offending packet --
    normalization can only remove strands, never introduce a fail-open.
    """
    packet_paths = _control_packet_paths(plan_path, changed_files)
    if not packet_paths:
        return

    try:
        checker = _load_control_packet_line_ref_checker(repo_root)
    except PhaseBExecutorError:
        return

    extensions = getattr(checker, "CODE_EXTENSIONS", ())
    if not extensions:
        return
    # Longest-first alternation mirrors the checker so a prefix extension
    # (``js`` inside ``json``) cannot shadow the longer match. Capture the
    # ``.<ext>`` head, then consume the FULL numeric citation tail: a mandatory
    # ``:<digits>`` (the same anchor the lint flags) followed by any number of
    # ``[:,-]<digits>`` groups. That single greedy tail collapses every common
    # citation shape -- ``file:line``, ``file:line:col``, ``file:line-line``
    # (range), and ``file:line,line`` (list) -- to the bare name-only head in
    # one pass. Consuming only ``:<digits>`` groups (the earlier form) stripped
    # the ``:line`` of a range but left the ``-line`` behind as malformed
    # ``file.py-line`` residue; the lint then PASSED on it (no longer
    # ``.<ext>:<digit>``) and silently shipped a broken ref. Requiring a leading
    # ``:<digits>`` keeps host:port, clock times, and extension-less numeric
    # ranges untouched, exactly as the lint leaves them.
    ext_alternation = "|".join(sorted(extensions, key=len, reverse=True))
    normalize_re = re.compile(
        r"(\.(?:" + ext_alternation + r")):\d+(?:[:,-]\d+)*"
    )

    for rel_path in packet_paths:
        packet = repo_root / rel_path
        try:
            text = packet.read_text(encoding="utf-8")
        except OSError:
            continue
        normalized = normalize_re.sub(r"\1", text)
        if normalized != text:
            try:
                packet.write_text(normalized, encoding="utf-8")
            except OSError:
                continue


def _control_packet_line_ref_lint_error(
    repo_root: Path,
    *,
    plan_path: str,
    changed_files: list[str],
) -> str | None:
    """Return an error string when changed control packets cite code by line."""
    packet_paths = _control_packet_paths(plan_path, changed_files)
    if not packet_paths:
        return None

    try:
        checker = _load_control_packet_line_ref_checker(repo_root)
    except PhaseBExecutorError as exc:
        return str(exc)

    reports: list[str] = []
    for rel_path in packet_paths:
        packet = repo_root / rel_path
        try:
            offenses = checker.scan_path(packet)
        except OSError as exc:
            return f"{rel_path}: cannot read for control-packet line-ref lint: {exc}"
        if offenses:
            reports.append(checker.format_offenses(rel_path, offenses))
    if not reports:
        return None
    remediation = getattr(
        checker,
        "REMEDIATION",
        "Cite code by function name instead of file:line.",
    )
    return (
        "pre-finalization control-packet line-ref lint failed:\n"
        + "\n".join(reports)
        + f"\n\n{remediation}"
    )


def _write_deferred_packet(
    repo_root: Path,
    wave_id: str,
    non_blocking_findings: list[dict[str, Any]],
    *,
    wave_class: str = "",
    target_gate_id: str = "",
) -> Path:
    """Write or update a deferred non-blocking findings packet.

    Returns the path to the written packet.
    """
    deferred_dir = repo_root / "reports" / "deferred" / "non_blocking"
    deferred_dir.mkdir(parents=True, exist_ok=True)
    safe_wave = normalize_wave_id(wave_id)
    packet_path = deferred_dir / f"{safe_wave}_bridge_nonblockers.md"

    packet_path.write_text(_deferred_packet_text(wave_id, non_blocking_findings,
        wave_class=wave_class, target_gate_id=target_gate_id), encoding="utf-8")
    return packet_path


def _deferred_packet_text(wave_id, non_blocking_findings, *, wave_class="", target_gate_id=""):
    """Deterministic producer bytes, also bound before post-review mutation."""
    lines = [
        f"# Deferred Non-Blocking Findings: {wave_id}",
        "",
        f"Wave: {wave_id}",
        f"Class: {wave_class}" if wave_class else "Class: unknown",
        f"Target Gate: {target_gate_id}" if target_gate_id else "Target Gate: unknown",
        "Status: DEFERRED_NON_BLOCKING",
        f"Generated by Phase B executor. {len(non_blocking_findings)} finding(s).",
        "",
    ]
    for i, f in enumerate(non_blocking_findings, 1):
        lines.append(f"## {i}. {f.get('title', 'Untitled')}")
        lines.append(f"- **Class:** {f.get('class', 'unknown')}")
        lines.append(f"- **Severity:** {f.get('severity', 'unknown')}")
        lines.append(f"- **File:** {f.get('file', 'unknown')}")
        lines.append(f"- **Disposition:** non_blocking")
        if f.get("evidence_cmd"):
            lines.append(f"- **Evidence:** `{f['evidence_cmd']}`")
        lines.append("")

    return "\n".join(lines)


def _canonical_deferred_packet_relpath(wave_id: str) -> str:
    return (
        "reports/deferred/non_blocking/"
        f"{normalize_wave_id(wave_id)}_bridge_nonblockers.md"
    )


def _same_wave_closed_deferred_archive_path(repo_root: Path, wave_id: str) -> Path | None:
    safe_wave = normalize_wave_id(wave_id)
    if not safe_wave:
        return None
    archive_dir = repo_root / "reports" / "archive" / "deferred"
    if not archive_dir.is_dir():
        return None
    candidates = sorted(
        p for p in archive_dir.glob(f"{safe_wave}_bridge_nonblockers*.md")
        if "_closed-by-" in p.name
    )
    return candidates[0] if candidates else None


def _render_post_closure_non_blocking_block(
    wave_id: str,
    non_blocking_findings: list[dict[str, Any]],
) -> str:
    lines = [
        "<!-- PHASE_B_POST_CLOSURE_NONBLOCKING:start -->",
        "## Post-Closure Non-Blocking Review Notes",
        "",
        f"Wave: {wave_id}",
        "Status: RETAINED_OUTSIDE_ACTIVE_DEFERRED_LANE",
        f"Generated by Phase B executor. {len(non_blocking_findings)} finding(s).",
        "",
        "The same-wave generated bridge packet has already been archived closed, so",
        "these later non-blocking review notes are retained here instead of",
        "reopening `reports/deferred/non_blocking/` for the same wave.",
        "",
    ]
    for i, f in enumerate(non_blocking_findings, 1):
        lines.append(f"## Post-Closure {i}. {f.get('title', 'Untitled')}")
        lines.append(f"- **Class:** {f.get('class', 'unknown')}")
        lines.append(f"- **Severity:** {f.get('severity', 'unknown')}")
        lines.append(f"- **File:** {f.get('file', 'unknown')}")
        lines.append("- **Disposition:** non_blocking")
        if f.get("evidence_cmd"):
            lines.append(f"- **Evidence:** `{f['evidence_cmd']}`")
        lines.append("")
    lines.append("<!-- PHASE_B_POST_CLOSURE_NONBLOCKING:end -->")
    return "\n".join(lines)


def _replace_post_closure_non_blocking_block(packet_text: str, block: str) -> str:
    start_marker = "<!-- PHASE_B_POST_CLOSURE_NONBLOCKING:start -->"
    end_marker = "<!-- PHASE_B_POST_CLOSURE_NONBLOCKING:end -->"
    start = packet_text.find(start_marker)
    end = packet_text.find(end_marker)
    if start != -1 and end != -1 and end > start:
        end += len(end_marker)
        return (
            packet_text[:start].rstrip()
            + "\n\n"
            + block.rstrip()
            + "\n"
            + packet_text[end:].lstrip("\n")
        )
    if start != -1 or end != -1:
        raise PhaseBExecutorError("post-closure deferred block markers are unbalanced")
    return packet_text.rstrip() + "\n\n" + block.rstrip() + "\n"


def _remove_post_closure_non_blocking_block(packet_text: str) -> tuple[str, bool]:
    start_marker = "<!-- PHASE_B_POST_CLOSURE_NONBLOCKING:start -->"
    end_marker = "<!-- PHASE_B_POST_CLOSURE_NONBLOCKING:end -->"
    start = packet_text.find(start_marker)
    end = packet_text.find(end_marker)
    if start != -1 and end != -1 and end > start:
        end += len(end_marker)
        prefix = packet_text[:start].rstrip()
        suffix = packet_text[end:].lstrip("\n")
        if prefix and suffix:
            return prefix + "\n\n" + suffix, True
        if prefix:
            return prefix + "\n", True
        return suffix, True
    if start != -1 or end != -1:
        raise PhaseBExecutorError("post-closure deferred block markers are unbalanced")
    return packet_text, False


def _retain_non_blocking_findings_in_closed_archive(
    repo_root: Path,
    wave_id: str,
    archive_path: Path,
    non_blocking_findings: list[dict[str, Any]],
) -> None:
    packet_text = archive_path.read_text(encoding="utf-8")
    block = _render_post_closure_non_blocking_block(wave_id, non_blocking_findings)
    archive_path.write_text(
        _replace_post_closure_non_blocking_block(packet_text, block),
        encoding="utf-8",
    )


def _clear_non_blocking_findings_from_closed_archive(archive_path: Path) -> bool:
    packet_text = archive_path.read_text(encoding="utf-8")
    updated_text, changed = _remove_post_closure_non_blocking_block(packet_text)
    if changed:
        archive_path.write_text(updated_text, encoding="utf-8")
    return changed


def _clear_deferred_packet(repo_root: Path, wave_id: str) -> None:
    """Remove the canonical deferred packet for a wave when no findings remain."""
    packet_path = (
        repo_root
        / "reports"
        / "deferred"
        / "non_blocking"
        / f"{normalize_wave_id(wave_id)}_bridge_nonblockers.md"
    )
    try:
        packet_path.unlink()
    except FileNotFoundError:
        return


def _resolve_bridge_reviewer(config: dict[str, Any], phase_key: str, default: str = "codex") -> str:
    """Resolve bridge reviewer backend from executor config."""
    reviewer = config.get("bridge_reviewers", {}).get(phase_key, default)
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise PhaseBExecutorError(
            f"Invalid bridge reviewer {reviewer!r} for {phase_key}; expected non-empty string"
        )
    return reviewer.strip()


def _resolve_bridge_turn_timeout(config: dict[str, Any], phase_key: str, default: float) -> float:
    """Resolve bridge turn timeout budget from executor config."""
    timeout = config.get("bridge_turn_timeouts", {}).get(phase_key, default)
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        raise PhaseBExecutorError(
            f"Invalid bridge turn timeout {timeout!r} for {phase_key}; expected positive number"
        )
    return float(timeout)


def _record_non_blocking_findings(
    repo_root: Path,
    wave_id: str,
    existing_findings: list[dict[str, Any]],
    new_findings: list[dict[str, Any]],
    *,
    wave_class: str = "",
    target_gate_id: str = "",
) -> tuple[list[dict[str, Any]], Path | None]:
    """Replace non-blocking findings with the latest bridge truth."""
    if not new_findings:
        _clear_deferred_packet(repo_root, wave_id)
        return [], None
    merged: dict[str, dict[str, Any]] = {}
    for finding in new_findings:
        merged[_finding_key(finding)] = finding
    merged_findings = list(merged.values())
    return merged_findings, _write_deferred_packet(
        repo_root, wave_id, merged_findings,
        wave_class=wave_class, target_gate_id=target_gate_id,
    )


def _sync_deferred_non_blocking_state(
    repo_root: Path,
    wave_id: str,
    existing_findings: list[dict[str, Any]],
    new_findings: list[dict[str, Any]],
    *,
    previous_packet_path: str | None,
    executor_created: set[str],
    wave_class: str = "",
    target_gate_id: str = "",
) -> tuple[list[dict[str, Any]], str | None]:
    """Refresh deferred packet state from the latest bridge findings."""
    closed_archive_path = _same_wave_closed_deferred_archive_path(repo_root, wave_id)
    if closed_archive_path is not None:
        current_findings = list(new_findings)
        archive_rel_path = str(closed_archive_path.relative_to(repo_root))
        if current_findings:
            _retain_non_blocking_findings_in_closed_archive(
                repo_root,
                wave_id,
                closed_archive_path,
                current_findings,
            )
            executor_created.add(archive_rel_path)
        elif _clear_non_blocking_findings_from_closed_archive(closed_archive_path):
            executor_created.add(archive_rel_path)
        active_rel_path = _canonical_deferred_packet_relpath(wave_id)
        _clear_deferred_packet(repo_root, wave_id)
        executor_created.add(active_rel_path)
        return current_findings, None

    current_findings, packet_path = _record_non_blocking_findings(
        repo_root,
        wave_id,
        existing_findings,
        new_findings,
        wave_class=wave_class,
        target_gate_id=target_gate_id,
    )
    if packet_path is None:
        if previous_packet_path:
            # Keep the cleared packet in executor-owned scope until the next
            # scoped staging pass reconciles a possible staged-add/worktree-delete
            # state. Dropping it here can leave an AD packet outside the handoff.
            executor_created.add(previous_packet_path)
        return current_findings, None
    rel_path = str(packet_path.relative_to(repo_root))
    executor_created.add(rel_path)
    return current_findings, rel_path


def _checkpoint_bridge_fix_pending(
    repo_root: Path,
    *,
    plan_path: str,
    wave_id: str,
    round_num: int,
    bridge_decision: str,
    bridge_fix_findings: str,
    changed_files: list[str],
    deferred_packet_path: str | None,
    implementer_changed: set[str],
    executor_created: set[str],
    baseline_wave_files: set[str],
    all_non_blocking: list[dict[str, Any]],
    finding_history: dict[str, int],
    bridge_fix_authority_fields: dict[str, Any],
    finalization_context: dict[str, Any],
    reentry_context: dict[str, Any] | None = None,
) -> None:
    """Persist the exact pre-fix bridge state so crash-resume can continue honestly."""
    checkpoint = {
        "plan_path": plan_path,
        "completed_step": "bridge_fix_pending",
        "wave_id": wave_id,
        "bridge_rounds": round_num,
        "current_bridge_round": round_num,
        "bridge_decision": bridge_decision,
        "bridge_fix_findings": bridge_fix_findings,
        "bridge_scope_fingerprint": _bridge_scope_fingerprint(repo_root, changed_files),
        "deferred_packet_path": deferred_packet_path,
        "implementer_changed": sorted(implementer_changed),
        "executor_created": sorted(executor_created),
        "baseline_wave_files": sorted(baseline_wave_files),
        "all_non_blocking": all_non_blocking,
        "finding_history": finding_history,
    }
    checkpoint.update(reentry_context or {})
    checkpoint.update(bridge_fix_authority_fields)
    checkpoint.update(_bridge_fix_mutation_fields({
        **finalization_context,
        "checkpoint": json.loads(json.dumps(checkpoint, allow_nan=False)),
        "pre_fix_files": None,
        "next_step": (
            REENTRY_PRIVATE_ATTR_FIX_COMPLETE if reentry_context else f"bridge_round_{round_num}"
        ),
    }, "PENDING"))
    _save_state(repo_root, checkpoint)


def _supervisor_reason_text(parsed: dict[str, Any]) -> str:
    """Return the actionable supervisor reason instead of only the decision token."""
    parts: list[str] = []
    summary = str(parsed.get("summary", "") or "").strip()
    if summary:
        parts.append(summary)
    error_detail = str(parsed.get("error_detail", "") or "").strip()
    if error_detail and error_detail != summary:
        parts.append(f"detail: {error_detail}")
    request_for_agent = str(parsed.get("request_for_agent") or parsed.get("request_for_claude", "") or "").strip()
    if request_for_agent and request_for_agent not in parts:
        parts.append(f"next: {request_for_agent}")
    return " | ".join(parts)


def _is_staged_deletion(repo_root: Path, rel_path: str) -> bool:
    """Return whether rel_path is staged as a deletion in the git index."""
    try:
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-status", "--", rel_path],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
    except subprocess.CalledProcessError:
        return False
    for line in staged:
        status, _, path = line.partition("\t")
        if path == rel_path and status == "D":
            return True
    return False


def _has_closed_archive_for_deferred_source(rel_path: str, wave_owned_files: list[str]) -> bool:
    """Return whether a deferred source deletion has a tracked closed archive mate."""
    if not (
        rel_path.startswith("reports/deferred/non_blocking/")
        and rel_path.endswith(".md")
    ):
        return False
    source_stem = Path(rel_path).name[:-3]
    for candidate in wave_owned_files:
        if not candidate.startswith("reports/archive/deferred/"):
            continue
        candidate_name = Path(candidate).name
        if (
            candidate_name.startswith(source_stem)
            and "_closed-by-" in candidate_name
            and candidate_name.endswith(".md")
        ):
            return True
    return False


def _collect_supervisor_deferred_items(
    changed_files: list[str],
    deferred_packet_path: str | None,
    *,
    repo_root: Path | None = None,
) -> list[str]:
    """Surface active wave-owned deferred non-blocking packets in supervisor packages."""
    def is_active_deferred_item(rel_path: str) -> bool:
        if repo_root is not None and _is_staged_deletion(repo_root, rel_path):
            return False
        return True

    changed_file_set = set(changed_files)
    deferred_items = {
        rel_path
        for rel_path in changed_file_set
        if rel_path.startswith("reports/deferred/non_blocking/")
        and rel_path.endswith(".md")
        and not rel_path.endswith("/README.md")
        and is_active_deferred_item(rel_path)
    }
    if (
        deferred_packet_path
        and deferred_packet_path in changed_file_set
        and is_active_deferred_item(deferred_packet_path)
    ):
        deferred_items.add(deferred_packet_path)
    return sorted(deferred_items)


def _split_commit_handoff_stage_files(
    repo_root: Path,
    wave_id: str,
    wave_owned_files: list[str],
) -> tuple[list[str], list[str]]:
    """Separate add-able handoff paths from staged-deleted active deferred packets."""
    stage_files: list[str] = []
    staged_deletions: list[str] = []
    for rel_path in wave_owned_files:
        if (
            _has_closed_archive_for_deferred_source(rel_path, wave_owned_files)
            and _is_staged_deletion(repo_root, rel_path)
        ):
            staged_deletions.append(rel_path)
            continue
        stage_files.append(rel_path)
    return stage_files, staged_deletions


def _collect_supervisor_evidence_handles(repo_root: Path, wave_id: str) -> dict[str, str]:
    """Return only package evidence handles that already exist in repo truth."""
    indicator_rel = f"reports/l4_wave_indicators/{wave_id}.json"
    if (repo_root / indicator_rel).exists():
        return {"indicator": indicator_rel}
    return {}


def _extract_agent_envelope_payloads(render_text: str) -> tuple[list[str], bool, bool]:
    """Return payloads, whether markers were present, and whether nesting was seen."""
    payloads: list[str] = []
    current: list[str] = []
    inside = False
    saw_markers = False
    saw_nested_markers = False

    for line in render_text.splitlines():
        stripped = line.strip()
        if stripped == "BEGIN_AGENT_ENVELOPE":
            saw_markers = True
            if inside:
                saw_nested_markers = True
            inside = True
            current = []
            continue
        if stripped == "END_AGENT_ENVELOPE":
            saw_markers = True
            if inside:
                payloads.append("\n".join(current))
                current = []
                inside = False
            continue
        if inside:
            current.append(line)
    if inside:
        saw_markers = True
    return payloads, saw_markers, saw_nested_markers


def _normalize_agent_envelope_payload(payload: str) -> str:
    """Strip optional fenced-code wrapper around an AGENT_ENVELOPE payload."""
    stripped = payload.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _iter_agent_message_texts(text: str) -> list[str]:
    """Extract agent_message payloads from a JSONL bridge raw transcript."""
    texts: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "agent_message":
            continue
        message_text = item.get("text")
        if isinstance(message_text, str) and message_text.strip():
            texts.append(message_text)
    return texts


def _iter_bridge_raw_texts_from_render(render_text: str) -> list[str]:
    """Load raw bridge turn outputs referenced by a rendered transcript.

    The rendered markdown summary omits machine fields like `disposition`, so
    Phase B must prefer the raw reviewer transcript when it is available.
    """
    raw_output_re = re.compile(r"^\s*-\s+Raw output:\s+(.+)$", re.MULTILINE)
    texts: list[str] = []
    seen: set[str] = set()
    for match in reversed(list(raw_output_re.finditer(render_text))):
        raw_ref = match.group(1).strip()
        path = Path(raw_ref)
        if not path.is_absolute():
            continue
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            texts.append(path.read_text(encoding="utf-8"))
        except OSError:
            continue
    return texts


def _iter_bridge_raw_texts(
    repo_root: Path,
    job_id: str,
    render_text: str = "",
) -> list[str]:
    """Load raw bridge reviewer outputs for a job id, falling back to render refs.

    The rendered markdown can lag the raw reviewer transcript briefly after the
    bridge subprocess exits. Prefer direct raw reviewer files by job id so Phase B
    can still classify the authoritative findings when the render is stale.
    """
    texts: list[str] = []
    seen_paths: set[str] = set()

    if BRIDGE_JOB_ID_RE.fullmatch(job_id or ""):
        raw_dir = agent_bus_path(repo_root, _active_bus_dir(), "raw", job_id)
        if raw_dir.is_dir():
            reviewer_files = sorted(
                (
                    path for path in raw_dir.iterdir()
                    if path.is_file() and "reviewer" in path.name
                ),
                reverse=True,
            )
            other_files = sorted(
                (
                    path for path in raw_dir.iterdir()
                    if path.is_file() and path not in reviewer_files
                ),
                reverse=True,
            )
            for path in reviewer_files + other_files:
                key = str(path.resolve())
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                try:
                    texts.append(path.read_text(encoding="utf-8"))
                except OSError:
                    continue

    raw_output_re = re.compile(r"^\s*-\s+Raw output:\s+(.+)$", re.MULTILINE)
    for match in reversed(list(raw_output_re.finditer(render_text))):
        raw_ref = match.group(1).strip()
        path = Path(raw_ref)
        if not path.is_absolute():
            continue
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        try:
            texts.append(path.read_text(encoding="utf-8"))
        except OSError:
            continue

    return texts


def _has_parse_ready_bridge_raw_text(raw_text: str) -> bool:
    """Return True when a raw reviewer transcript is ready for findings parsing."""
    return (
        ("BEGIN_AGENT_ENVELOPE" in raw_text and "END_AGENT_ENVELOPE" in raw_text)
        or bool(re.search(r"^\s*\d+\.\s+\*\*(\w+)\*\*\s*\(([^)]+)\)\s*:\s*(.+)", raw_text, re.MULTILINE))
    )


def _read_bridge_review_material(
    repo_root: Path,
    job_id: str,
    *,
    settle_timeout: float = 2.0,
    poll_sleep: float = 0.05,
) -> tuple[str, list[str]]:
    """Read rendered + raw bridge artifacts, allowing a brief post-exit settle window.

    Bridge subprocess exit can race the final render/raw artifact flush. Poll
    briefly so Phase B reads the completed reviewer envelope instead of treating a
    stale partial view as malformed.
    """
    deadline = time.monotonic() + max(settle_timeout, 0.0)
    best_render = ""
    best_raw_texts: list[str] = []

    while True:
        render_text = _read_bridge_render(repo_root, job_id)
        raw_texts = _iter_bridge_raw_texts(repo_root, job_id, render_text)
        if render_text:
            best_render = render_text
        if raw_texts:
            best_raw_texts = raw_texts
        if any(_has_parse_ready_bridge_raw_text(text) for text in raw_texts):
            return render_text or best_render, raw_texts
        if time.monotonic() >= deadline:
            return render_text or best_render, raw_texts or best_raw_texts
        time.sleep(poll_sleep)


def _parse_findings_from_text(text: str) -> list[dict[str, Any]]:
    """Extract structured findings from raw bridge text or rendered markdown.

    Tries two strategies in order:
    1. JSON envelope between BEGIN_AGENT_ENVELOPE / END_AGENT_ENVELOPE markers.
    2. Numbered markdown findings like:
         1. **DEFECT** (critical): Title text
            - File: path/to/file.py
            - Evidence: description of evidence
    """
    agent_messages = _iter_agent_message_texts(text)
    if agent_messages:
        for message_text in reversed(agent_messages):
            findings = _parse_findings_from_text(message_text)
            if findings:
                return findings
        return []

    # Strategy 1: JSON envelope
    # Parse envelope blocks structurally so malformed markers cannot swallow
    # later payloads, and fail closed if multiple conflicting valid envelopes
    # appear in a single render.
    envelope_payloads, saw_envelope_markers, saw_nested_markers = _extract_agent_envelope_payloads(text)
    if saw_nested_markers:
        return [{
            "title": "Nested AGENT_ENVELOPE markers blocked structured bridge findings parsing",
            "severity": "critical",
            "type": "DEFECT",
            "disposition": "blocking",
            "detail": "Bridge render contained nested AGENT_ENVELOPE markers.",
        }]
    # Use the LAST valid envelope with non-empty findings — same strategy as
    # bridge_supervisor.parse_envelope().  Codex emits draft envelopes during
    # reasoning; only the final one is authoritative.
    any_valid = False
    for payload in reversed(envelope_payloads):
        try:
            envelope = json.loads(_normalize_agent_envelope_payload(payload))
        except (json.JSONDecodeError, TypeError):
            continue
        any_valid = True
        findings = envelope.get("findings")
        if isinstance(findings, list) and findings:
            return findings
    # Envelope markers were present but no valid JSON could be parsed —
    # fail closed so malformed reviewer output doesn't silently pass.
    if saw_envelope_markers and not any_valid and envelope_payloads:
        return [{
            "title": "All AGENT_ENVELOPE payloads in bridge render are malformed JSON",
            "severity": "critical",
            "type": "DEFECT",
            "disposition": "blocking",
            "detail": "Bridge render contained envelope markers but no parseable JSON payload.",
        }]

    # Strategy 2: numbered markdown findings
    # Pattern: "  N. **TYPE** (severity): title"  with optional indented detail lines
    finding_re = re.compile(
        r"^\s*\d+\.\s+\*\*(\w+)\*\*\s*\(([^)]+)\)\s*:\s*(.+)",
        re.MULTILINE,
    )
    findings: list[dict[str, Any]] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        m = finding_re.match(lines[i])
        if m:
            finding_class = m.group(1).strip()
            finding: dict[str, Any] = {
                "title": m.group(3).strip(),
                "severity": m.group(2).strip(),
                "type": finding_class,
                "class": finding_class,
                # Markdown render summaries do not preserve reviewer disposition.
                # Fail closed when envelope data is unavailable.
                "disposition": "blocking",
            }
            # Collect indented detail lines (  - Key: value)
            i += 1
            detail_re = re.compile(r"^\s+-\s+(\w[\w\s]*):\s*(.*)")
            while i < len(lines):
                dm = detail_re.match(lines[i])
                if dm:
                    key = dm.group(1).strip().lower()
                    value = dm.group(2).strip()
                    finding[key] = value
                    i += 1
                elif lines[i].strip() == "":
                    i += 1  # skip blank lines between details
                else:
                    break
            findings.append(finding)
        else:
            i += 1
    if findings:
        return findings

    if saw_envelope_markers and not any_valid:
        return [{
            "title": "Malformed AGENT_ENVELOPE blocked structured bridge findings parsing",
            "severity": "critical",
            "type": "DEFECT",
            "disposition": "blocking",
            "detail": "Bridge render contained AGENT_ENVELOPE markers but no valid JSON findings payload.",
        }]
    return findings


def _parse_findings_from_render(
    render_text: str,
    raw_texts: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract structured findings from bridge render text.

    Prefer raw reviewer transcripts referenced by the render so explicit bridge
    metadata like `disposition` survives classification. Fall back to rendered
    markdown parsing only when raw outputs are unavailable.
    """
    preferred_raw_texts = raw_texts if raw_texts is not None else _iter_bridge_raw_texts_from_render(render_text)
    for raw_text in preferred_raw_texts:
        findings = _parse_findings_from_text(raw_text)
        if findings:
            return findings
    return _parse_findings_from_text(render_text)


def _bounded_bridge_correction_context(text: str) -> str:
    """Bound correction context without dropping all late reviewer content."""
    content = text.strip()
    if len(content) <= BRIDGE_CORRECTION_CONTEXT_LIMIT:
        return content

    omission = "\n\n...[middle omitted from bounded bridge correction context]...\n\n"
    available = BRIDGE_CORRECTION_CONTEXT_LIMIT - len(omission)
    head_limit = available // 2
    tail_limit = available - head_limit
    return content[:head_limit] + omission + content[-tail_limit:]


def _bridge_correction_context(
    parsed_findings: list[dict[str, Any]],
    render_text: str,
    raw_texts: list[str],
    bridge_stdout: str,
) -> str:
    """Select bounded reviewer context for a non-GO implementer correction.

    Structured findings are the narrowest authoritative correction input. If
    the review was not structurally parseable, prefer the final reviewer agent
    message over surrounding command-event noise, then retain the prior raw /
    render / stdout fallback.
    """
    if parsed_findings:
        context = json.dumps(parsed_findings, indent=2)
    else:
        agent_message = ""
        for raw_text in raw_texts:
            agent_messages = _iter_agent_message_texts(raw_text)
            if agent_messages:
                agent_message = agent_messages[-1]
                break
        if not agent_message:
            render_messages = _iter_agent_message_texts(render_text)
            if render_messages:
                agent_message = render_messages[-1]
        if not agent_message:
            stdout_messages = _iter_agent_message_texts(bridge_stdout)
            if stdout_messages:
                agent_message = stdout_messages[-1]
        context = (
            agent_message
            if agent_message
            else "\n\n".join(raw_texts) or render_text or bridge_stdout
        )
    return _bounded_bridge_correction_context(context)


def run_pytest_gate(
    repo_root: Path, test_files: list[str], *, timeout: int = 120, workers: int = 4,
) -> dict[str, Any]:
    """Public native full-profile validation entry point (no dispatch or retry)."""
    if not test_files:
        # Existing gate contract: an empty selection starts no process. The shared
        # runner still refuses an empty selector list from any direct caller.
        return {"exit_code": 0, "stdout": "", "stderr": "", "passed": True}
    try:
        from validation_execution import run_pytest
    except ImportError:
        from mu.tools.executors.validation_execution import run_pytest
    return run_pytest(repo_root, test_files, profile="full", timeout=timeout,
                      workers=workers, env=None)


def _run_pytest_on_files(
    repo_root: Path, test_files: list[str], *, timeout: int = 120,
) -> dict[str, Any]:
    return run_pytest_gate(repo_root, test_files, timeout=timeout)


def _resolve_pytest_gate_timeout(raw_timeout: Any) -> int:
    """Bound local pytest gates to a sane floor/cap inside Phase B."""
    return phase_b_pytest_timeout(raw_timeout)


def resolve_pytest_gate_timeout(raw_timeout: Any) -> int:
    """Public seam for tests and commit-packet refresh code."""
    return _resolve_pytest_gate_timeout(raw_timeout)


def _is_pytest_gate_file(path: str) -> bool:
    if not path.endswith(".py"):
        return False
    return path.startswith("mu/tests/") or "/test_" in path or path.endswith("_test.py")


_RUNTIME_TARGETED_TESTS = {
    "mu/host/js/core/bootstrap_core.js": (
        "tests/l4_gates/test_bootstrap_core_carveout_gate.py",
    ),
    "mu/tools/executors/phase_b_executor.py": (
        "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_phase_b_pytest_gate_timeout_allows_pre_push_budget",
        "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_phase_b_pytest_gate_timeout_keeps_floor_for_invalid_values",
        "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_pytest_selector_hints_max_steps_guard_matrix_diff",
        "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_pytest_selector_hints_max_steps_mixed_diff_falls_back_to_file_gate",
        "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_pytest_selector_hints_executor_test_context_only_marker_falls_back_to_file",
        "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_pytest_gate_diff_text_includes_staged_and_unstaged_diff",
        "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_select_pytest_gate_files_uses_targeted_executor_timeout_selectors",
    ),
}

_PYTEST_DIFF_SELECTOR_HINTS = {
    "mu/tests/parity/test_js_parity_automated.py": (
        (
            ("_MAX_STEPS_GUARDED_ACTIONS", "_GUARDED_ACTION_BASE_ARGS"),
            (
                "maxEngineIterations",
                "Engine actions use one outer iteration",
                "API cap validation",
                "deeper engine convergence",
                "parity coverage with small structural budgets below",
                "Base args for each guarded action",
                "API guard acceptance/rejection",
                "full engine convergence behavior",
            ),
            ("mu/tests/parity/test_js_parity_automated.py::TestAPIMaxStepsGuard",),
        ),
    ),
    "mu/tests/tools/test_phase_b_executor.py": (
        (
            (
                "test_phase_b_pytest_gate_timeout_",
                "test_pytest_selector_hints_",
                "test_select_pytest_gate_files_uses",
            ),
            (),
            (
                "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_phase_b_pytest_gate_timeout_allows_pre_push_budget",
                "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_phase_b_pytest_gate_timeout_keeps_floor_for_invalid_values",
                "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_pytest_selector_hints_max_steps_guard_matrix_diff",
                "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_pytest_selector_hints_max_steps_mixed_diff_falls_back_to_file_gate",
                "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_pytest_selector_hints_executor_test_context_only_marker_falls_back_to_file",
                "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_pytest_gate_diff_text_includes_staged_and_unstaged_diff",
                "mu/tests/tools/test_phase_b_executor.py::TestSdkReviewDepthContract::test_select_pytest_gate_files_uses_targeted_executor_timeout_selectors",
            ),
        ),
    ),
}


def _pytest_gate_diff_text(repo_root: Path, path: str) -> str:
    diff_parts: list[str] = []
    for args in (
        ("git", "diff", "--cached", "--", path),
        ("git", "diff", "--", path),
    ):
        result = subprocess.run(
            args,
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and result.stdout:
            diff_parts.append(result.stdout)
    return "\n".join(diff_parts)


def pytest_gate_diff_text(repo_root: Path, path: str) -> str:
    """Return staged and unstaged diff text for pytest gate selector narrowing."""
    return _pytest_gate_diff_text(repo_root, path)


def _changed_diff_hunks(diff_text: str) -> list[str]:
    hunks: list[str] = []
    current_hunk: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("@@ "):
            if current_hunk:
                hunks.append("\n".join(current_hunk))
            current_hunk = [line]
        elif current_hunk:
            current_hunk.append(line)
    if current_hunk:
        hunks.append("\n".join(current_hunk))
    return [
        hunk
        for hunk in hunks
        if any(
            (line.startswith("+") and not line.startswith("+++"))
            or (line.startswith("-") and not line.startswith("---"))
            for line in hunk.splitlines()
        )
    ]


def _changed_diff_lines(hunk: str) -> list[str]:
    return [
        line[1:].strip()
        for line in hunk.splitlines()
        if (
            (line.startswith("+") and not line.startswith("+++"))
            or (line.startswith("-") and not line.startswith("---"))
        )
    ]


def _diff_hunks_match_only_markers(
    diff_text: str,
    hunk_markers: tuple[str, ...],
    changed_line_markers: tuple[str, ...],
) -> bool:
    changed_hunks = _changed_diff_hunks(diff_text)
    if not changed_hunks:
        return False
    if not all(any(marker in hunk for marker in hunk_markers) for hunk in changed_hunks):
        return False
    effective_changed_line_markers = changed_line_markers or hunk_markers
    return all(
        any(marker in changed_line for marker in effective_changed_line_markers)
        for hunk in changed_hunks
        for changed_line in _changed_diff_lines(hunk)
    )


def _pytest_selector_hints_for_diff(path: str, diff_text: str) -> list[str]:
    selectors: list[str] = []
    for hunk_markers, changed_line_markers, hinted_selectors in _PYTEST_DIFF_SELECTOR_HINTS.get(path, ()):
        if _diff_hunks_match_only_markers(diff_text, hunk_markers, changed_line_markers):
            selectors.extend(hinted_selectors)
    return selectors


def pytest_selector_hints_for_diff(path: str, diff_text: str) -> list[str]:
    """Return public pytest selectors when a diff is known to be narrow."""
    return _pytest_selector_hints_for_diff(path, diff_text)


def _pytest_selector_path(selector: str) -> str:
    return selector.split("::", 1)[0]


def _runtime_targeted_tests_for_path(
    path: str,
    repo_root: Path | None,
) -> tuple[str, ...]:
    candidates = _RUNTIME_TARGETED_TESTS.get(path, ())
    if repo_root is None:
        return candidates
    return tuple(
        selector
        for selector in candidates
        if (repo_root / _pytest_selector_path(selector)).exists()
    )


def _select_pytest_gate_files(changed_files: list[str], repo_root: Path | None = None) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    for path in changed_files:
        normalized = path.replace("\\", "/")
        candidates = []
        if _is_pytest_gate_file(normalized):
            selector_hints: list[str] = []
            if repo_root is not None:
                selector_hints = pytest_selector_hints_for_diff(
                    normalized,
                    pytest_gate_diff_text(repo_root, normalized),
                )
            candidates.extend(selector_hints or [normalized])
        candidates.extend(_runtime_targeted_tests_for_path(normalized, repo_root))
        for candidate in candidates:
            if candidate not in seen:
                selected.append(candidate)
                seen.add(candidate)
    whole_file_candidates = {
        candidate
        for candidate in selected
        if candidate == _pytest_selector_path(candidate)
    }
    return [
        candidate
        for candidate in selected
        if candidate in whole_file_candidates
        or _pytest_selector_path(candidate) not in whole_file_candidates
    ]


def select_pytest_gate_files(changed_files: list[str], repo_root: Path | None = None) -> list[str]:
    """Public selector seam used by tests and commit-packet refresh paths."""
    return _select_pytest_gate_files(changed_files, repo_root)


def select_private_attr_gate_files(changed_files: list[str]) -> list[str]:
    """Return wave-owned Python test files that should trigger anti-cheat."""
    return sorted({
        path.replace("\\", "/")
        for path in changed_files
        if _is_pytest_gate_file(path.replace("\\", "/"))
    })


def _resolve_private_attr_checker(repo_root: Path) -> Path | None:
    """Resolve the tracked private-attr checker from repo or executor paths."""
    candidates = [
        repo_root / "mu" / "tools" / "checks" / "linters" / "check_private_attr_access.py",
        repo_root / "tools" / "checks" / "linters" / "check_private_attr_access.py",
        SCRIPT_DIR.parents[1] / "tools" / "checks" / "linters" / "check_private_attr_access.py",
        SCRIPT_DIR.parents[2] / "tools" / "checks" / "linters" / "check_private_attr_access.py",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def run_private_attr_gate(
    repo_root: Path,
    changed_files: list[str],
    *,
    timeout: int = 120,
) -> dict[str, Any]:
    """Run the existing private-attr checker for wave-owned Python tests."""
    gate_files = select_private_attr_gate_files(changed_files)
    if not gate_files:
        return {
            "passed": True,
            "skipped": True,
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "test_files": [],
        }
    checker = _resolve_private_attr_checker(repo_root)
    if checker is None:
        return {
            "passed": False,
            "skipped": False,
            "exit_code": 127,
            "stdout": "",
            "stderr": "private-attr checker not found",
            "test_files": gate_files,
        }
    try:
        completed = subprocess.run(
            [sys.executable, str(checker), str(repo_root), *gate_files],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        return {
            "passed": completed.returncode == 0,
            "skipped": False,
            "exit_code": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "test_files": gate_files,
        }
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "skipped": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"private-attr checker timed out after {timeout}s",
            "test_files": gate_files,
        }


def private_attr_gate_summary(gate_result: dict[str, Any], *, reentry: bool) -> str:
    output = "\n".join(
        part
        for part in (
            str(gate_result.get("stdout") or ""),
            str(gate_result.get("stderr") or ""),
        )
        if part
    ).strip()
    if len(output) > 2500:
        output = output[-2500:]
    test_files = gate_result.get("test_files") or []
    file_summary = ", ".join(str(path) for path in test_files[:8])
    if len(test_files) > 8:
        file_summary += f", ... (+{len(test_files) - 8} more)"
    prefix = "Re-entry " if reentry else ""
    message = (
        f"{prefix}private-attr test-integrity gate FAILED "
        f"(exit={gate_result.get('exit_code')}). "
        "Python test files in the wave-owned diff must not access single-underscore helpers. "
        "Use public seams or public commit-packet refresh paths instead."
    )
    if file_summary:
        message += f" Triggering test file(s): {file_summary}."
    if output:
        message += f"\n\nChecker output:\n{output}"
    return message


_NON_GATE_TEST_DOMAINS = (
    "tests/engine/", "tests/parity/", "tests/structural/", "tests/tools/", "tests/docs/",
    "mu/tests/engine/", "mu/tests/parity/", "mu/tests/structural/", "mu/tests/tools/", "mu/tests/docs/",
)

_STRUCTURAL_ARTIFACT_PREFIXES = (
    "mu/host/",
    "mu/programs/",
    "mu/substrate/",
    "mu/closures/",
    "mu/tests/l4_gates/",
    "tests/l4_gates/",
)

_EXPLICIT_WORKLOAD_TARGET_RE = re.compile(
    r"^\s*workload_target:\s*`?([A-Za-z0-9_.-]+)`?",
    re.MULTILINE,
)


def _select_non_gate_test_files(paths: list[str]) -> list[str]:
    return [
        path for path in paths
        if _is_pytest_gate_file(path) and path.startswith(_NON_GATE_TEST_DOMAINS)
    ]


def _infer_structural_workload_target(changed_files: list[str], plan_content: str) -> str:
    """Infer the least-surprising L4 structural workload target from wave scope."""
    explicit_target = _EXPLICIT_WORKLOAD_TARGET_RE.search(plan_content or "")
    if explicit_target:
        return explicit_target.group(1).strip("` .")
    scope_text = "\n".join(changed_files) + "\n" + (plan_content or "")
    if (
        "attempt_trace" in scope_text
        or "stage0_vm" in scope_text
        or "step_mu.py" in scope_text
    ):
        return "host_debt_reduction"
    if "rcx_engine" in scope_text or "engine_pipeline" in scope_text:
        return "host_debt_reduction"
    if "recurrence" in scope_text or "exhaustion" in scope_text:
        return "recurrence_exhaustion"
    if "seed_auto_execution" in scope_text:
        return "seed_auto_execution"
    if "execution_layer_truth" in scope_text:
        return "execution_layer_truth"
    if "coverage" in scope_text:
        return "host_debt_reduction"
    return "ontology_promotion"


def _summarize_structural_artifacts(changed_files: list[str], *, limit: int = 8) -> str:
    artifacts = [
        path for path in changed_files
        if path.startswith(_STRUCTURAL_ARTIFACT_PREFIXES)
    ]
    if not artifacts:
        artifacts = list(changed_files)
    visible = artifacts[:limit]
    suffix = ""
    if len(artifacts) > limit:
        suffix = f"; +{len(artifacts) - limit} more structural artifact(s)"
    return "; ".join(visible) + suffix


def _build_structural_post_gate_sweep(test_files: list[str], changed_files: list[str]) -> str:
    non_gate_tests = _select_non_gate_test_files(test_files) or _select_non_gate_test_files(changed_files)
    if non_gate_tests:
        return "PYTHONHASHSEED=0 python3 -m pytest -x --tb=short " + " ".join(non_gate_tests)
    return "PYTHONHASHSEED=0 python3 -m pytest -x --tb=short mu/tests/structural/ mu/tests/parity/"


def _phase_b_scope_has_runtime_substrate_file(changed_files: list[str]) -> bool:
    return any(path.startswith(_MAINTENANCE_FORBIDDEN_PREFIXES) for path in changed_files)


def _phase_b_scope_has_control_plane_tooling_file(changed_files: list[str]) -> bool:
    return any(path.startswith(_CONTROL_PLANE_TOOLING_PREFIXES) for path in changed_files)


def _phase_b_scope_is_tracker_or_packet_only(changed_files: list[str]) -> bool:
    scoped = [path for path in changed_files if path]
    if not scoped:
        return False
    packet_prefixes = (
        "reports/control_plane/",
        "reports/l4_wave_indicators/",
        "reports/deferred/",
    )
    return all(path == "TASKS.md" or path.startswith(packet_prefixes) for path in scoped)


def _plan_declares_classless_comment_only_runtime_override(plan_content: str) -> bool:
    text = (plan_content or "").lower().replace("`", "")
    return (
        "classless founder_override comment-only runtime override" in text
        or "classless founder_override comment/docstring-only runtime override" in text
    )


def _plan_declares_l4_enabler_runtime_text_override(plan_content: str) -> bool:
    """Return true for locked enabler packets that scope runtime edits to text."""
    text = (plan_content or "").lower().replace("`", "")
    if "class: l4_enabler" not in text:
        return False
    text_scope = any(
        phrase in text
        for phrase in (
            "comment, source-lock, and marker wording",
            "comment/source-lock",
            "comment-only",
            "docstring-only",
            "wording/proof-class alignment",
            "source-lock or marker-truth test expectations",
        )
    )
    no_behavior = any(
        phrase in text
        for phrase in (
            "behavior is not in scope",
            "not runtime behavior change",
            "zero executable runtime",
            "no runtime behavior",
            "without runtime behavior",
        )
    )
    return text_scope and no_behavior


def _plan_declares_routing_boundary(plan_content: str) -> bool:
    text = (plan_content or "").lower()
    return (
        "not an implementation packet" in text
        or "phase a routing boundary" in text
        or "control-plane phase a only" in text
        or "control plane phase a only" in text
        or "phase a rewrite may change only this packet" in text
        or "locked later phase b plan" in text
        or "cannot authorize implementation" in text
        or "does not authorize implementation" in text
        or "no phase b implementation write set is authorized" in text
        or "no phase b runtime" in text
        or "implementation is not authorized" in text
        or "does not authorize editing tasks.md or implementation files" in text
        or "do not solve the implementation" in text
        or "phase b is not authorized" in text
        or "stop before phase b implementation" in text
        or "no implementation, commit automation, or count-reduction claim is authorized" in text
        or "no-go package" in text
        or "no-go before commit readiness" in text
        or "no-go for implementation" in text
        or "no-go prerequisite stop" in text
        or "stopped before commit readiness" in text
        or "no accepted executable runtime delta" in text
    )


def _plan_declares_smaller_prerequisite_only(plan_content: str) -> bool:
    text = (plan_content or "").lower()
    return "needs a smaller prerequisite before implementation" in text


def _phase_b_declares_structural_runtime_intent(
    plan_content: str,
    routing_record: dict[str, Any] | None = None,
) -> bool:
    text_parts = [plan_content or ""]
    if routing_record:
        text_parts.extend(
            str(routing_record.get(key) or "")
            for key in ("summary", "request_for_agent", "request_for_claude", "wave_class")
        )
    text = " ".join(text_parts).lower().replace("`", "")
    return (
        "l4_structural implementation wave" in text
        or "l4_structural runtime wave" in text
    )


def _reentry_findings_indicate_runtime_pre_push_failure(findings: Any) -> bool:
    if isinstance(findings, (dict, list, tuple)):
        try:
            findings_text = json.dumps(findings, sort_keys=True)
        except TypeError:
            findings_text = str(findings)
    else:
        findings_text = str(findings or "")
    text = findings_text.lower()
    commit_gate_signal = (
        "run_pre_push_script" in text
        or "pre-push-fast failed" in text
        or "pre-push failed" in text
    )
    runtime_failure_signal = any(
        token in text
        for token in (
            "tests/structural/",
            "tests/parity/",
            "mu/tests/structural/",
            "mu/tests/parity/",
            "mu/host/",
            "eval_step.js",
        )
    )
    return commit_gate_signal and runtime_failure_signal


def _effective_phase_b_tracker_wave_class(
    wave_class: str,
    *,
    plan_content: str,
    changed_files: list[str],
) -> str:
    """Classify final package scope from the actual diff before packet prose.

    L4_STRUCTURAL is reserved for executable runtime/substrate deltas plus L4 gate
    evidence. A control-plane packet that only selects a later structural route is
    an enabler, even when the selected future route is structural.
    """
    if _phase_b_scope_has_runtime_substrate_file(changed_files):
        if _plan_declares_l4_enabler_runtime_text_override(plan_content):
            return "L4_ENABLER"
        if _plan_declares_classless_comment_only_runtime_override(plan_content):
            if _phase_b_scope_has_control_plane_tooling_file(changed_files):
                return "L4_ENABLER"
            return ""
        return "L4_STRUCTURAL"
    if wave_class != "L4_STRUCTURAL":
        return wave_class
    if _plan_declares_routing_boundary(plan_content):
        return "L4_ENABLER"
    if _plan_declares_smaller_prerequisite_only(plan_content):
        return wave_class
    if _phase_b_scope_is_tracker_or_packet_only(changed_files):
        return "L4_ENABLER"
    return wave_class


def _phase_b_structural_metadata(
    *,
    plan_content: str,
    plan_path: str,
    wave_id: str,
    task_id: str,
    repo_root: Path | None,
    routing_record: dict[str, Any] | None,
    bus_dir: str | Path | None,
) -> dict[str, str]:
    """Resolve launch-owned metadata even when the A-to-B route was reduced."""
    phase_a_mod = _load_phase_a_executor_for_launch_tracker_restore()
    route = routing_record if routing_record is not None else {}
    key = phase_a_mod.NATIVE_STUB_PACKET_CONTRACT_KEY
    # Validate a supplied envelope before consulting durable authority. Dict
    # equality alone would equate malformed required=1/version=True markers
    # with the launcher's required=True/version=1 values and erase the failure.
    try:
        phase_a_mod.native_stub_packet_contract_from_routing(route)
    except phase_a_mod.PhaseAExecutorError as exc:
        raise PhaseBExecutorError(f"Invalid structural routing metadata: {exc}") from exc
    native = key in route or phase_a_mod.native_stub_packet_has_contract_provenance(plan_content)
    if repo_root is not None:
        effective_bus = bus_dir if bus_dir is not None else _active_bus_dir()
        route_path = agent_bus_path(repo_root, effective_bus, "meta", "post_merge_routing.json")
        if native or route_path.exists():
            try:
                launch_route = load_routing_record(repo_root, bus_dir=effective_bus)
            except (ExecutorCommonError, OSError, ValueError, TypeError, AttributeError) as exc:
                raise PhaseBExecutorError(f"Structural launch authority is unavailable: {exc}") from exc
            if not isinstance(launch_route, dict):
                raise PhaseBExecutorError("Structural launch authority must be a routing object")
            if key in route and (key not in launch_route or route[key] != launch_route[key]):
                raise PhaseBExecutorError("Structural routing envelope differs from launch-owned authority")
            route = launch_route
    try:
        metadata = phase_a_mod.native_stub_structural_metadata_from_packet(
            plan_content, routing_record=route, plan_path=plan_path,
        )
    except phase_a_mod.PhaseAExecutorError as exc:
        raise PhaseBExecutorError(f"Invalid structural packet metadata: {exc}") from exc
    if key in route and (route.get("wave_name") != wave_id or route.get("task_id") != task_id):
        raise PhaseBExecutorError("Structural tracker identity differs from launch-owned authority")
    return metadata


def build_phase_b_tracker_note(
    *,
    wave_id: str,
    task_id: str,
    wave_class: str = "L4_ENABLER",
    target_gate_id: str,
    plan_path: str,
    plan_content: str = "",
    changed_files: list[str],
    test_files: list[str],
    receipt_path: str,
    bridge_rounds: int,
    reentry: bool,
    post_gate_contract_sweep: str = "",
    founder_override: str = "",
    unblocks_wave_id: str = "",
    unblocks_runtime_blocker: str = "",
    pre_supervisor: bool = False,
    packet_evidence_command: str | None = None,
    tracker_date: str = "",
    repo_root: Path | None = None,
    routing_record: dict[str, Any] | None = None,
    bus_dir: str | Path | None = None,
) -> str:
    """Render a Phase B tracker note through the public package-class seam.

    Native structural packets require repository launch authority or an explicit
    routing envelope for pure rendering. Repository consumers re-read the active
    launch route so a reduced dispatcher record cannot erase that authority.
    """
    effective_wave_class = _effective_phase_b_tracker_wave_class(
        wave_class,
        plan_content=plan_content,
        changed_files=changed_files,
    )
    return _build_phase_b_tracker_note(
        wave_id=wave_id,
        task_id=task_id,
        wave_class=effective_wave_class,
        target_gate_id=target_gate_id,
        plan_path=plan_path,
        plan_content=plan_content,
        changed_files=changed_files,
        test_files=test_files,
        receipt_path=receipt_path,
        bridge_rounds=bridge_rounds,
        reentry=reentry,
        post_gate_contract_sweep=post_gate_contract_sweep,
        founder_override=founder_override,
        unblocks_wave_id=unblocks_wave_id,
        unblocks_runtime_blocker=unblocks_runtime_blocker,
        pre_supervisor=pre_supervisor,
        packet_evidence_command=packet_evidence_command,
        tracker_date=tracker_date,
        repo_root=repo_root,
        routing_record=routing_record,
        bus_dir=bus_dir,
    )


def _summarize_bounded_output(label: str, text: str, *, limit: int) -> list[str]:
    content = text.strip()
    if not content:
        return []
    if limit <= 0:
        return [f"{label}: <{len(content)} char(s) captured; display limit is 0>"]
    if len(content) <= limit:
        return [f"{label}: {content}"]

    head_limit = max(1, limit // 2)
    tail_limit = max(1, limit - head_limit)
    omitted = len(content) - head_limit - tail_limit
    return [
        f"{label}_head: {content[:head_limit]}",
        f"{label}_omitted: {omitted} char(s)",
        f"{label}_tail: {content[-tail_limit:]}",
    ]


def _summarize_pytest_failure(result: dict[str, Any], *, stdout_limit: int = 1000, stderr_limit: int = 1000) -> str:
    """Build a bounded pytest failure summary without dropping tail assertions."""
    stdout = result.get("stdout") or ""
    stderr = result.get("stderr") or ""
    parts: list[str] = []
    parts.extend(_summarize_bounded_output("stdout", stdout, limit=stdout_limit))
    parts.extend(_summarize_bounded_output("stderr", stderr, limit=stderr_limit))
    return " ".join(parts) if parts else "no stdout/stderr captured"


# ---------------------------------------------------------------------------
# State persistence for resume
# ---------------------------------------------------------------------------

STATE_FILE_NAME = "phase_b_state.json"
BRANCH_STASH_STATE_FILE_NAME = "phase_b_branch_stash.json"
LAUNCH_TRACKER_RESTORE_STATE_FILE_NAME = "phase_b_launch_tracker_restore_v1.json"
BRIDGE_FIX_PLAN_AUTHORITY_VERSION = 1
BRIDGE_FIX_PLAN_AUTHORITY_KIND = "ordinary_bridge_fix"
BRIDGE_FIX_UNAVAILABLE_COMMIT = "0" * 64
BRIDGE_FIX_PLAN_AUTHORITY_FIELDS = frozenset({
    "version",
    "kind",
    "identity",
    "round",
    "bridge_decision",
    "bridge_findings",
    "bridge_findings_sha256",
    "review_transition_identity",
    "checkpoint_id",
    "checkpoint_transition_identity",
    "prompt",
    "prompt_sha256",
    "pre_actor_scope_files",
    "pre_actor_scope_fingerprint",
    "authority_sha256",
})
BRIDGE_FIX_PLAN_IDENTITY_FIELDS = frozenset({
    "wave_id",
    "task_id",
    "base_commit",
    "comparison_commit",
    "plan_path",
    "plan_sha256",
})
BRIDGE_FIX_AUTHORITY_CARRY_FIELDS = (
    "bridge_fix_plan_authority",
    "bridge_fix_checkpoint_id",
    "bridge_fix_checkpoint_transition_identity",
    "bridge_fix_review_transition_identity",
    "bridge_fix_expected_authority_sha256",
    "bridge_fix_task_id",
    "bridge_fix_base_commit",
    "bridge_fix_comparison_commit",
    "bridge_fix_plan_sha256",
    "bridge_fix_findings_sha256",
    "bridge_fix_pre_actor_scope_files",
    "bridge_fix_pre_actor_scope_fingerprint",
)
BRIDGE_FIX_MUTATION_VERSION = 1
BRIDGE_FIX_MUTATION_STATES = frozenset({"PENDING", "IN_FLIGHT", "SUCCESS_PENDING_FINALIZE"})
BRIDGE_FIX_MUTATION_FIELDS = frozenset({
    "version", "state", "context_sha256", "result", "result_sha256", "mutation_sha256",
})
BRIDGE_FIX_MUTATION_CARRY_FIELDS = (
    "bridge_fix_mutation_context", "bridge_fix_expected_context_sha256",
    "bridge_fix_mutation", "bridge_fix_expected_mutation_sha256",
)
IMPLEMENTER_MUTATION_CARRY_FIELDS = tuple(
    field.replace("bridge_fix_", "implementer_", 1)
    for field in BRIDGE_FIX_MUTATION_CARRY_FIELDS
)
BRIDGE_FIX_MUTATION_CONTEXT_FIELDS = frozenset({
    "checkpoint", "plan", "pre_fix_files", "next_step", "plan_declared_files",
    "exact_stage_scope_files", "pytest_gate_timeout",
})
LAUNCH_TRACKER_RESTORE_STATE_VERSION = 1
LAUNCH_TRACKER_RESTORE_MARKER = (
    "Phase-B-Launch-Tracker-Restore: "
    "required=true; producer=launch_wave.py; version=1"
)
LAUNCH_TRACKER_RESTORE_STATUSES = {
    "captured",
    "removed",
    "restore_started",
    "restored",
}
LAUNCH_TRACKER_RESTORE_ANCHOR_BYTES = 256
STATE_LOAD_ERROR_KEY = "__phase_b_state_load_error__"
PRIVATE_ATTR_QUESTION_STEPS = {
    "private_attr_remediation_question_for_founder",
    "reentry_private_attr_remediation_question_for_founder",
}
QUESTION_RECEIVED_STEP = "bridge_question_received"
QUESTION_TERMINAL_STEPS = {
    "question_for_founder", "reentry_question_for_founder", *PRIVATE_ATTR_QUESTION_STEPS,
}
PRIVATE_ATTR_UNPREPARED_STEPS = {
    "private_attr_remediation_pending_review",
    "reentry_private_attr_remediation_pending_review",
}
PRIVATE_ATTR_PREPARED_STEPS = {
    "private_attr_remediation_prepared_pending_review",
    "reentry_private_attr_remediation_prepared_pending_review",
}
REENTRY_PRIVATE_ATTR_FIX_COMPLETE = "reentry_private_attr_bridge_fix_complete"
REENTRY_PRIVATE_ATTR_CONTEXT_FIELDS = (
    "reentry_private_attr_review", "reentry_findings", "runtime_pre_push_failure_reentry",
)
RESUMABLE_STATE_STEPS = {
    "implementer_mutation",
    "implementer",
    "agent_review",
    "bridge_fix_pending",
    "bridge_converged",
    "private_attr_remediation_pending_review",
    "needs_phase_b_reentry",
    "reentry_private_attr_remediation_pending_review",
    *QUESTION_TERMINAL_STEPS,
    QUESTION_RECEIVED_STEP,
    *PRIVATE_ATTR_PREPARED_STEPS,
    REENTRY_PRIVATE_ATTR_FIX_COMPLETE,
}


def _state_file_path(repo_root: Path) -> Path:
    return agent_bus_path(repo_root, _active_bus_dir(), "executors", STATE_FILE_NAME)


def _branch_stash_state_file_path(repo_root: Path) -> Path:
    return agent_bus_path(repo_root, _active_bus_dir(), "executors", BRANCH_STASH_STATE_FILE_NAME)


def _launch_tracker_restore_state_file_path(repo_root: Path) -> Path:
    return agent_bus_path(
        repo_root,
        _active_bus_dir(),
        "executors",
        LAUNCH_TRACKER_RESTORE_STATE_FILE_NAME,
    )


def _atomic_write_bytes(path: Path, content: bytes, *, default_mode: int = 0o644) -> None:
    """Atomically replace *path* without changing its byte representation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = default_mode
    if path.exists():
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            mode = default_mode

    tmp_path: Path | None = None
    fd: int | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _atomic_write_text(path: Path, content: str, *, default_mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = default_mode
    if path.exists():
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            mode = default_mode

    tmp_path: Path | None = None
    fd: int | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _write_branch_stash_state(repo_root: Path, state: dict[str, Any]) -> Path:
    state_path = _branch_stash_state_file_path(repo_root)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return state_path


def _load_branch_stash_state(repo_root: Path) -> dict[str, Any] | None:
    state_path = _branch_stash_state_file_path(repo_root)
    try:
        raw = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        state = json.loads(raw)
    except json.JSONDecodeError:
        return {
            "status": "invalid",
            "state_path": agent_bus_relpath(_active_bus_dir(), "executors", BRANCH_STASH_STATE_FILE_NAME),
            "output": "branch-switch stash recovery state is not valid JSON",
        }
    if not isinstance(state, dict):
        return {
            "status": "invalid",
            "state_path": agent_bus_relpath(_active_bus_dir(), "executors", BRANCH_STASH_STATE_FILE_NAME),
            "output": "branch-switch stash recovery state must be a JSON object",
        }
    return state


def _clear_branch_stash_state(repo_root: Path) -> None:
    try:
        _branch_stash_state_file_path(repo_root).unlink()
    except FileNotFoundError:
        return


def _git_output(result: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())


def _git_binary_output(repo_root: Path, args: list[str]) -> bytes | None:
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def _git_revision_exists(repo_root: Path, revision: str) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", revision],
        cwd=str(repo_root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _reverse_stash_patch_applies(
    repo_root: Path,
    left_revision: str,
    right_revision: str,
    *,
    cached: bool,
) -> bool:
    patch = _git_binary_output(
        repo_root,
        ["diff", "--binary", left_revision, right_revision],
    )
    if patch is None:
        return False
    if not patch:
        return True
    apply_cmd = ["git", "apply", "--reverse", "--check"]
    if cached:
        apply_cmd.insert(2, "--cached")
    apply_result = subprocess.run(
        apply_cmd,
        cwd=str(repo_root),
        input=patch,
        capture_output=True,
    )
    return apply_result.returncode == 0


def _branch_switch_stash_appears_applied(
    repo_root: Path,
    stash_record: dict[str, str],
) -> bool:
    """Prove a restore_started stash already reached the worktree/index."""
    stash_ref = stash_record["stash_ref"]
    base_revision = f"{stash_ref}^1"
    index_revision = f"{stash_ref}^2"
    untracked_revision = f"{stash_ref}^3"
    empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

    if not _git_revision_exists(repo_root, base_revision):
        return False
    if not _git_revision_exists(repo_root, index_revision):
        return False
    if not _reverse_stash_patch_applies(
        repo_root,
        base_revision,
        index_revision,
        cached=True,
    ):
        return False
    if not _reverse_stash_patch_applies(
        repo_root,
        index_revision,
        stash_ref,
        cached=False,
    ):
        return False
    if _git_revision_exists(repo_root, untracked_revision):
        return _reverse_stash_patch_applies(
            repo_root,
            empty_tree,
            untracked_revision,
            cached=False,
        )
    return True


def _find_stash_record_for_marker(repo_root: Path, marker: str) -> dict[str, str] | None:
    list_result = subprocess.run(
        ["git", "stash", "list", "--format=%gd%x00%H%x00%s"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if list_result.returncode != 0:
        return None
    for line in list_result.stdout.splitlines():
        parts = line.split("\x00", 2)
        if len(parts) != 3:
            continue
        stash_ref, stash_oid, subject = parts
        if stash_ref and stash_oid and marker in subject:
            return {
                "stash_ref": stash_ref,
                "stash_oid": stash_oid,
                "stash_subject": subject,
            }
    return None


def _resolve_branch_switch_stash_record(
    repo_root: Path,
    stash_state: dict[str, Any],
) -> tuple[dict[str, str] | None, str | None]:
    marker = str(stash_state.get("marker") or "").strip()
    if not marker:
        return None, "branch-switch stash recovery state is missing marker"

    stash_record = _find_stash_record_for_marker(repo_root, marker)
    if not stash_record:
        return None, f"branch-switch stash recovery marker was not found in git stash list: {marker}"

    expected_oid = str(stash_state.get("stash_oid") or "").strip()
    if expected_oid and stash_record["stash_oid"] != expected_oid:
        detail = (
            "branch-switch stash recovery object id mismatch for marker "
            f"{marker}: expected {expected_oid}, found {stash_record['stash_oid']}"
        )
        stash_state.update({
            "status": "stash_oid_mismatch",
            "output": detail,
        })
        _write_branch_stash_state(repo_root, stash_state)
        return None, detail

    prior_status = str(stash_state.get("status") or "").strip()
    resolved_status = prior_status if prior_status in {
        "restore_started",
        "restore_applied",
        "drop_failed",
    } else "stashed"
    stash_state.update({
        "status": resolved_status,
        "stash_ref": stash_record["stash_ref"],
        "stash_oid": stash_record["stash_oid"],
        "stash_subject": stash_record["stash_subject"],
    })
    _write_branch_stash_state(repo_root, stash_state)
    return stash_record, None


def _pop_branch_switch_stash_record(
    repo_root: Path,
    stash_state: dict[str, Any],
    stash_record: dict[str, str],
) -> str | None:
    stash_ref = stash_record["stash_ref"]
    apply_cmd = ["git", "stash", "apply", "--index", stash_ref]
    stash_state.update({
        "status": "restore_started",
        "stash_ref": stash_ref,
        "stash_oid": stash_record["stash_oid"],
        "stash_subject": stash_record["stash_subject"],
        "restore_started_at": datetime.now(timezone.utc).isoformat(),
    })
    _write_branch_stash_state(repo_root, stash_state)

    apply_result = subprocess.run(
        apply_cmd,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if apply_result.returncode != 0:
        stash_state.update({
            "status": "pop_failed",
            "returncode": apply_result.returncode,
            "stash_ref": stash_ref,
            "stash_oid": stash_record["stash_oid"],
            "stash_subject": stash_record["stash_subject"],
            "output": _git_output(apply_result),
        })
        _write_branch_stash_state(repo_root, stash_state)
        return (
            f"{' '.join(apply_cmd)} failed; recovery state preserved at "
            f"{agent_bus_relpath(_active_bus_dir(), 'executors', BRANCH_STASH_STATE_FILE_NAME)}: "
            f"{_git_output(apply_result) or apply_result.returncode}"
        )
    stash_state.update({
        "status": "restore_applied",
        "returncode": apply_result.returncode,
        "stash_ref": stash_ref,
        "stash_oid": stash_record["stash_oid"],
        "stash_subject": stash_record["stash_subject"],
        "apply_output": _git_output(apply_result),
        "restore_applied_at": datetime.now(timezone.utc).isoformat(),
    })
    _write_branch_stash_state(repo_root, stash_state)

    drop_error = _drop_branch_switch_stash_record(repo_root, stash_state)
    if drop_error:
        return drop_error
    _clear_branch_stash_state(repo_root)
    return None


def _complete_already_applied_branch_switch_stash(
    repo_root: Path,
    stash_state: dict[str, Any],
    stash_record: dict[str, str],
) -> tuple[bool, str | None]:
    if not _branch_switch_stash_appears_applied(repo_root, stash_record):
        return False, None

    stash_state.update({
        "status": "restore_applied",
        "stash_ref": stash_record["stash_ref"],
        "stash_oid": stash_record["stash_oid"],
        "stash_subject": stash_record["stash_subject"],
        "apply_output": (
            "branch-switch stash restore was already present in the "
            "worktree/index; reverse patch checks proved restart idempotence"
        ),
        "restore_applied_at": datetime.now(timezone.utc).isoformat(),
    })
    _write_branch_stash_state(repo_root, stash_state)

    drop_error = _drop_branch_switch_stash_record(repo_root, stash_state)
    if drop_error:
        return True, drop_error
    _clear_branch_stash_state(repo_root)
    return True, None


def _drop_branch_switch_stash_record(repo_root: Path, stash_state: dict[str, Any]) -> str | None:
    marker = str(stash_state.get("marker") or "").strip()
    stash_record = _find_stash_record_for_marker(repo_root, marker) if marker else None
    if not stash_record:
        stash_state.update({
            "status": "restore_dropped",
            "drop_output": "branch-switch stash marker is already absent from git stash list",
            "restore_dropped_at": datetime.now(timezone.utc).isoformat(),
        })
        _write_branch_stash_state(repo_root, stash_state)
        return None

    stash_ref = stash_record["stash_ref"]
    drop_cmd = ["git", "stash", "drop", stash_ref]
    drop_result = subprocess.run(
        drop_cmd,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if drop_result.returncode != 0:
        if marker and _find_stash_record_for_marker(repo_root, marker) is None:
            stash_state.update({
                "status": "restore_dropped",
                "drop_output": _git_output(drop_result),
                "restore_dropped_at": datetime.now(timezone.utc).isoformat(),
            })
            _write_branch_stash_state(repo_root, stash_state)
            return None
        stash_state.update({
            "status": "drop_failed",
            "returncode": drop_result.returncode,
            "stash_ref": stash_ref,
            "stash_oid": stash_record["stash_oid"],
            "stash_subject": stash_record["stash_subject"],
            "output": _git_output(drop_result),
        })
        _write_branch_stash_state(repo_root, stash_state)
        return (
            f"{' '.join(drop_cmd)} failed after branch-switch stash restore; "
            "recovery state preserved at "
            f"{agent_bus_relpath(_active_bus_dir(), 'executors', BRANCH_STASH_STATE_FILE_NAME)}: "
            f"{_git_output(drop_result) or drop_result.returncode}"
        )

    stash_state.update({
        "status": "restore_dropped",
        "returncode": drop_result.returncode,
        "stash_ref": stash_ref,
        "stash_oid": stash_record["stash_oid"],
        "stash_subject": stash_record["stash_subject"],
        "drop_output": _git_output(drop_result),
        "restore_dropped_at": datetime.now(timezone.utc).isoformat(),
    })
    _write_branch_stash_state(repo_root, stash_state)
    return None


def _stash_dirty_worktree_for_branch_switch(
    repo_root: Path,
    *,
    current_branch: str,
    feature_branch: str,
) -> tuple[dict[str, Any] | None, str | None]:
    marker = f"phase_b:{feature_branch}:{uuid.uuid4().hex}"
    state = {
        "status": "pending",
        "marker": marker,
        "current_branch": current_branch,
        "feature_branch": feature_branch,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_branch_stash_state(repo_root, state)
    stash_result = subprocess.run(
        ["git", "stash", "push", "--include-untracked", "-m", marker],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    combined_output = _git_output(stash_result)
    if stash_result.returncode != 0:
        state.update({
            "status": "stash_failed",
            "returncode": stash_result.returncode,
            "output": combined_output,
        })
        _write_branch_stash_state(repo_root, state)
        return None, f"git stash push failed before branch checkout: {combined_output or stash_result.returncode}"
    if "No local changes" in combined_output:
        _clear_branch_stash_state(repo_root)
        return None, None

    stash_record = _find_stash_record_for_marker(repo_root, marker)
    if not stash_record:
        state.update({
            "status": "stash_ref_missing",
            "output": combined_output,
        })
        _write_branch_stash_state(repo_root, state)
        return None, (
            "git stash push reported saved changes, but the created stash ref could not be found; "
            f"recovery marker: {marker}"
        )
    state.update({
        "status": "stashed",
        "stash_ref": stash_record["stash_ref"],
        "stash_oid": stash_record["stash_oid"],
        "stash_subject": stash_record["stash_subject"],
        "output": combined_output,
    })
    _write_branch_stash_state(repo_root, state)
    return state, None


def _restore_branch_switch_stash(repo_root: Path, stash_state: dict[str, Any]) -> str | None:
    stash_record, resolve_error = _resolve_branch_switch_stash_record(repo_root, stash_state)
    if resolve_error:
        return resolve_error
    if stash_record is None:
        return "branch-switch stash recovery record resolution failed"
    if str(stash_state.get("status") or "").strip() == "restore_started":
        completed, completion_error = _complete_already_applied_branch_switch_stash(
            repo_root,
            stash_state,
            stash_record,
        )
        if completed:
            return completion_error
    return _pop_branch_switch_stash_record(repo_root, stash_state, stash_record)


def _restore_pending_branch_switch_stash(repo_root: Path) -> str | None:
    stash_state = _load_branch_stash_state(repo_root)
    if stash_state is None:
        return None

    status = str(stash_state.get("status") or "").strip()
    if status == "restore_dropped":
        _clear_branch_stash_state(repo_root)
        return None
    if status in {"restore_applied", "drop_failed"}:
        drop_error = _drop_branch_switch_stash_record(repo_root, stash_state)
        if drop_error:
            return drop_error
        _clear_branch_stash_state(repo_root)
        return None
    if status == "pop_failed":
        return (
            "branch-switch stash recovery previously failed; resolve the worktree conflict "
            f"or restore the stash recorded in "
            f"{agent_bus_relpath(_active_bus_dir(), 'executors', BRANCH_STASH_STATE_FILE_NAME)}"
        )
    if status in {"invalid", "stash_failed", "stash_oid_mismatch"}:
        detail = str(stash_state.get("output") or status)
        return (
            "branch-switch stash recovery is blocked by persisted state at "
            f"{agent_bus_relpath(_active_bus_dir(), 'executors', BRANCH_STASH_STATE_FILE_NAME)}: "
            f"{detail}"
        )

    marker = str(stash_state.get("marker") or "").strip()
    if status == "pending" and marker:
        stash_record, resolve_error = _resolve_branch_switch_stash_record(repo_root, stash_state)
        if stash_record:
            return _pop_branch_switch_stash_record(repo_root, stash_state, stash_record)
        if resolve_error and "was not found in git stash list" not in resolve_error:
            return resolve_error
        _clear_branch_stash_state(repo_root)
        return None

    if marker:
        return _restore_branch_switch_stash(repo_root, stash_state)

    if str(stash_state.get("stash_ref") or "").strip():
        return "branch-switch stash recovery state has stash_ref but no marker; refusing to pop mutable stash ref"

    return (
        "branch-switch stash recovery state has no recoverable stash_ref or marker at "
        f"{agent_bus_relpath(_active_bus_dir(), 'executors', BRANCH_STASH_STATE_FILE_NAME)}"
    )


def _checkout_feature_branch_from_protected_branch(
    repo_root: Path,
    *,
    current_branch: str,
    feature_branch: str,
    branch_exists: bool,
    log: Callable[[str], None],
) -> str | None:
    stash_state, stash_error = _stash_dirty_worktree_for_branch_switch(
        repo_root,
        current_branch=current_branch,
        feature_branch=feature_branch,
    )
    if stash_error:
        return stash_error

    if branch_exists:
        log(f"Step 2.5: Checking out existing feature branch {feature_branch}")
        checkout_cmd = ["git", "checkout", feature_branch]
    else:
        log(f"Step 2.5: Creating feature branch {feature_branch}")
        checkout_cmd = ["git", "checkout", "-b", feature_branch]
    checkout_result = subprocess.run(
        checkout_cmd,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if checkout_result.returncode != 0:
        restore_error = _restore_branch_switch_stash(repo_root, stash_state) if stash_state else None
        checkout_error = _git_output(checkout_result) or str(checkout_result.returncode)
        if restore_error:
            return f"Branch checkout failed: {checkout_error}; additionally, {restore_error}"
        return f"Branch checkout failed: {checkout_error}"

    if stash_state:
        restore_error = _restore_branch_switch_stash(repo_root, stash_state)
        if restore_error:
            return f"Branch checkout succeeded, but dirty worktree restore failed: {restore_error}"
    return None


NATIVE_LATE_RESUME_STEPS = frozenset({"implementer", "agent_review", "bridge_converged"})


def _save_state(repo_root: Path, state: dict[str, Any]) -> Path:
    """Persist executor state to disk for resume capability."""
    if state.get("completed_step") in NATIVE_LATE_RESUME_STEPS:
        binding = _native_late_checkpoint_binding(repo_root, state, require_restored=False)
        if binding is not None:
            state.pop("native_late_resume", None)
            # Bind the checkpoint to the dispatcher invocation that produced it.
            # Missing ownership is retained as uncertainty, never synthesized.
            owner = os.environ.get(EXECUTOR_PROCESS_OWNER_ENV, "").rsplit(":", 1)[-1]
            state["native_process_owner"] = owner if re.fullmatch(r"[0-9a-f]{32}", owner) else None
            state["native_late_resume"] = {
                "version": 1,
                "checkpoint_sha256": _canonical_json_sha256(state),
                "binding": binding,
            }
    state_path = _state_file_path(repo_root)
    try:
        _atomic_write_text(state_path, json.dumps(state, indent=2) + "\n")
    except OSError as exc:
        raise PhaseBExecutorError(
            f"atomic Phase B state replacement failed for "
            f"{agent_bus_relpath(_active_bus_dir(), 'executors', STATE_FILE_NAME)}: {exc}"
        ) from exc
    return state_path


def _native_late_checkpoint_binding(
    repo_root: Path, state: dict[str, Any], routing_record: dict[str, Any] | None = None,
    *, require_restored: bool = True,
) -> dict[str, Any] | None:
    """Read the existing launch/restore authority; never capture or restore it."""
    restore_path = _launch_tracker_restore_state_file_path(repo_root)
    if not restore_path.exists():
        return None
    plan_path = state["plan_path"]
    plan = load_plan_packet(repo_root, plan_path)
    if not _launch_tracker_restore_marker_required(str(plan.get("content") or "")):
        return None
    route = load_routing_record(repo_root, bus_dir=_active_bus_dir())
    authority, launch_route, spec, contract = _resolve_launch_tracker_restore_authority(
        repo_root, plan=plan, plan_path=plan_path, wave_id=state["wave_id"],
        routing_record=route if routing_record is None else routing_record,
    )
    restored = _load_launch_tracker_restore_state(
        repo_root, authority=authority, authority_spec=spec,
        native_contract=contract, launch_route=launch_route,
    )
    if restored is None or restored["status"] != "restored":
        if not require_restored:
            return None
        raise PhaseBExecutorError("late Phase B checkpoint requires restored launch authority")
    if routing_record is not None:
        for key in (
            "native_stub_packet_contract", "launch_wave_override_authority",
            "candidate_authority", "candidate_authority_required", "head_sha", "merge_sha",
            "founder_override", "founder_override_token", "pager_route",
        ):
            if key in routing_record and _canonical_json_sha256(routing_record[key]) != _canonical_json_sha256(route.get(key)):
                raise PhaseBExecutorError(f"late Phase B routing authority changed: {key}")
    index = subprocess.run(
        ["git", "ls-files", "--stage", "-z"], cwd=repo_root, capture_output=True,
        check=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    ).stdout
    config_path = repo_root / "mu/tools/executors/executor_config.json"
    scope = sorted(set(spec.candidate_allowlist) | set(_collect_changed_files(repo_root)))
    return {
        "repo_root": str(repo_root.resolve()),
        "bus_dir": str(agent_bus_relpath(_active_bus_dir())),
        "authority": authority,
        "launch_route_sha256": _sha256_bytes(agent_bus_path(
            repo_root, _active_bus_dir(), "meta", "post_merge_routing.json",
        ).read_bytes()),
        "restored_tracker_sha256": _sha256_bytes(restore_path.read_bytes()),
        "index_sha256": _sha256_bytes(index),
        "scope_fingerprint": _bridge_scope_fingerprint(repo_root, scope),
        "scope_modes": {path: (repo_root / path).lstat().st_mode
                        for path in scope if (repo_root / path).exists()},
        "config_sha256": _sha256_bytes(config_path.read_bytes()) if config_path.exists() else None,
    }


def native_late_checkpoint_error(
    repo_root: Path, routing_record: dict[str, Any] | None, *,
    bus_dir: str | Path | None = None, checkpoint_sha256: str | None = None,
) -> str | None:
    """Validate a native late checkpoint before cleanup or consumer mutation.

    Only completed implementation/review/convergence owns this continuation,
    and every entry requires the dispatcher's exact released-checkpoint record.
    The canonical launch route and the checkpoint seal establish identity,
    not prior-process release. In-flight actors, private reviews, questions and
    commit-ready checkpoints keep their own rules.
    """
    token = _ACTIVE_BUS_DIR.set(bus_dir)
    try:
        if routing_record is None:
            routing_record = load_routing_record(repo_root, bus_dir=bus_dir)
        if not isinstance(routing_record, dict):
            return "native late routing authority must be an object"
        raw = _state_file_path(repo_root).read_bytes()
        retry = routing_record.get("native_late_checkpoint")
        if (type(retry) is not dict
                or set(retry) != {"sha256", "bus_dir", "process_released", "release_evidence"}
                or retry["bus_dir"] != str(agent_bus_relpath(bus_dir))
                or retry["process_released"] is not True
                or not _valid_sha256(retry["sha256"])
                or retry["sha256"] != _sha256_bytes(raw)):
            return "native late consumer lacks the exact released checkpoint"
        release_error = executor_release_evidence_error(retry["release_evidence"], cwd=repo_root)
        if release_error is not None:
            return "native late process release: " + release_error
        if checkpoint_sha256 is not None and _sha256_bytes(raw) != checkpoint_sha256:
            return "native late checkpoint changed after prior process release"
        state = json.loads(raw)
        if not isinstance(state, dict):
            return "native late checkpoint must be an object"
        shape_error = _validate_resumable_state_shape(_state_file_path(repo_root), state)
        if shape_error is not None:
            return str(shape_error)
        if state.get("completed_step") not in NATIVE_LATE_RESUME_STEPS:
            return "native late checkpoint is not a completed implementation/review boundary"
        if state.get("native_supervisor_reentry_exhausted") is True:
            return "native supervisor continuation is exhausted"
        seal = state.get("native_late_resume")
        if type(seal) is not dict or set(seal) != {"version", "checkpoint_sha256", "binding"}:
            return "native late checkpoint has no complete producer binding"
        if type(seal["version"]) is not int or seal["version"] != 1:
            return "native late checkpoint version must be integer 1"
        core = {key: value for key, value in state.items() if key != "native_late_resume"}
        if seal["checkpoint_sha256"] != _canonical_json_sha256(core):
            return "native late checkpoint content changed"
        if state.get("native_process_owner") != retry["release_evidence"]["owner"]:
            return "native late release belongs to a different or unknown executor launch"
        binding = _native_late_checkpoint_binding(repo_root, state, routing_record)
        if binding is None or binding != seal["binding"]:
            return "native late checkpoint candidate or restored authority changed"
        return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        return f"native late checkpoint unavailable: {exc}"
    finally:
        _ACTIVE_BUS_DIR.reset(token)


def _state_load_error(error_type: str, detail: str) -> dict[str, Any]:
    return {
        STATE_LOAD_ERROR_KEY: True,
        "status": "error",
        "step": "load_state",
        "state_error": error_type,
        "state_path": agent_bus_relpath(_active_bus_dir(), "executors", STATE_FILE_NAME),
        "errors": [detail],
    }


def _is_state_load_error(state: Any) -> bool:
    return isinstance(state, dict) and bool(state.get(STATE_LOAD_ERROR_KEY))


def _state_missing_fields_error(
    state_path: Path,
    *,
    fields: list[str],
    completed_step: str | None = None,
) -> dict[str, Any]:
    fields_text = ", ".join(fields)
    step_text = f" for completed_step={completed_step!r}" if completed_step else ""
    return _state_load_error(
        "incomplete",
        "Phase B checkpoint is incomplete"
        f"{step_text}; missing or invalid field(s): {fields_text}. "
        f"Refusing mutable replay from {state_path}.",
    )


def _valid_state_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_state_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _valid_commit_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40,64}", value) is not None


def _bridge_fix_authority_issue(state: dict[str, Any]) -> tuple[str, str] | None:
    """Strictly validate a sealed bridge-fix authority and checkpoint anchors."""
    authority = state.get("bridge_fix_plan_authority")
    if not isinstance(authority, dict):
        return "malformed", "bridge_fix_plan_authority must be an object"
    if set(authority) != BRIDGE_FIX_PLAN_AUTHORITY_FIELDS:
        return (
            "malformed",
            "bridge_fix_plan_authority does not match the version-1 field set",
        )
    version = authority.get("version")
    if not _valid_state_int(version) or version != BRIDGE_FIX_PLAN_AUTHORITY_VERSION:
        return (
            "malformed",
            "bridge_fix_plan_authority version must be integer 1 (boolean is invalid)",
        )
    if authority.get("kind") != BRIDGE_FIX_PLAN_AUTHORITY_KIND:
        return "malformed", "bridge_fix_plan_authority kind is invalid"

    identity = authority.get("identity")
    if not isinstance(identity, dict):
        return "malformed", "bridge_fix_plan_authority identity must be an object"
    if set(identity) != BRIDGE_FIX_PLAN_IDENTITY_FIELDS:
        return (
            "malformed",
            "bridge_fix_plan_authority identity does not match the version-1 field set",
        )
    for field in ("wave_id", "task_id", "plan_path"):
        if not _valid_state_string(identity.get(field)):
            return "malformed", f"bridge_fix_plan_authority identity.{field} must be non-empty text"
    for field in ("base_commit", "comparison_commit"):
        if not _valid_commit_id(identity.get(field)):
            return "malformed", f"bridge_fix_plan_authority identity.{field} must be a commit id"
    if not _valid_sha256(identity.get("plan_sha256")):
        return "malformed", "bridge_fix_plan_authority identity.plan_sha256 must be a SHA-256 digest"

    round_num = authority.get("round")
    if not _valid_state_int(round_num) or round_num <= 0:
        return "malformed", "bridge_fix_plan_authority round must be a positive integer"
    decision = authority.get("bridge_decision")
    if not isinstance(decision, str) or decision not in {"REQUEST_CHANGES", "NO_GO"}:
        return (
            "malformed",
            "bridge_fix_plan_authority bridge_decision must be REQUEST_CHANGES or NO_GO text",
        )
    findings = authority.get("bridge_findings")
    if not _valid_state_string(findings):
        return "malformed", "bridge_fix_plan_authority bridge_findings must be non-empty text"
    prompt = authority.get("prompt")
    if not _valid_state_string(prompt):
        return "malformed", "bridge_fix_plan_authority prompt must be non-empty text"

    for field in (
        "bridge_findings_sha256",
        "prompt_sha256",
        "pre_actor_scope_fingerprint",
        "authority_sha256",
    ):
        if not _valid_sha256(authority.get(field)):
            return "malformed", f"bridge_fix_plan_authority {field} must be a SHA-256 digest"
    checkpoint_id = authority.get("checkpoint_id")
    if not isinstance(checkpoint_id, str) or re.fullmatch(r"[0-9a-f]{32}", checkpoint_id) is None:
        return "malformed", "bridge_fix_plan_authority checkpoint_id must be 32 lowercase hex characters"
    review_transition = authority.get("review_transition_identity")
    if not _valid_state_string(review_transition):
        return "malformed", "bridge_fix_plan_authority review_transition_identity must be non-empty text"
    checkpoint_transition = authority.get("checkpoint_transition_identity")
    expected_transition = f"bridge_fix_pending:{checkpoint_id}"
    if not isinstance(checkpoint_transition, str) or checkpoint_transition != expected_transition:
        return "malformed", "bridge_fix_plan_authority checkpoint transition identity is invalid"

    scope_files = authority.get("pre_actor_scope_files")
    if (
        not isinstance(scope_files, list)
        or not scope_files
        or any(not _valid_state_string(path) for path in scope_files)
        or scope_files != sorted(set(scope_files))
    ):
        return (
            "malformed",
            "bridge_fix_plan_authority pre_actor_scope_files must be a non-empty sorted unique text list",
        )

    try:
        findings_sha256 = _sha256_bytes(findings.encode("utf-8"))
        prompt_sha256 = _sha256_bytes(prompt.encode("utf-8"))
        authority_without_digest = {
            key: value for key, value in authority.items()
            if key != "authority_sha256"
        }
        authority_sha256 = _canonical_json_sha256(authority_without_digest)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        return "malformed", f"bridge_fix_plan_authority cannot be canonically hashed: {exc}"
    if authority.get("bridge_findings_sha256") != findings_sha256:
        return "digest_mismatch", "bridge_fix_plan_authority findings digest is invalid"
    if authority.get("prompt_sha256") != prompt_sha256:
        return "digest_mismatch", "bridge_fix_plan_authority prompt digest is invalid"
    if authority.get("authority_sha256") != authority_sha256:
        return "digest_mismatch", "bridge_fix_plan_authority self-digest is invalid"

    anchor_types = {
        "bridge_fix_checkpoint_id": lambda value: (
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None
        ),
        "bridge_fix_checkpoint_transition_identity": _valid_state_string,
        "bridge_fix_review_transition_identity": _valid_state_string,
        "bridge_fix_expected_authority_sha256": _valid_sha256,
        "bridge_fix_task_id": _valid_state_string,
        "bridge_fix_base_commit": _valid_commit_id,
        "bridge_fix_comparison_commit": _valid_commit_id,
        "bridge_fix_plan_sha256": _valid_sha256,
        "bridge_fix_findings_sha256": _valid_sha256,
        "bridge_fix_pre_actor_scope_fingerprint": _valid_sha256,
    }
    for field, validator in anchor_types.items():
        if not validator(state.get(field)):
            return "malformed", f"Phase B checkpoint {field} has an invalid type or value"
    checkpoint_scope_files = state.get("bridge_fix_pre_actor_scope_files")
    if (
        not isinstance(checkpoint_scope_files, list)
        or any(not _valid_state_string(path) for path in checkpoint_scope_files)
        or checkpoint_scope_files != sorted(set(checkpoint_scope_files))
    ):
        return (
            "malformed",
            "Phase B checkpoint bridge_fix_pre_actor_scope_files must be a sorted unique text list",
        )

    anchor_pairs = (
        ("bridge_fix_checkpoint_id", checkpoint_id),
        ("bridge_fix_checkpoint_transition_identity", checkpoint_transition),
        ("bridge_fix_review_transition_identity", review_transition),
        ("bridge_fix_expected_authority_sha256", authority.get("authority_sha256")),
        ("bridge_fix_task_id", identity.get("task_id")),
        ("bridge_fix_base_commit", identity.get("base_commit")),
        ("bridge_fix_comparison_commit", identity.get("comparison_commit")),
        ("bridge_fix_plan_sha256", identity.get("plan_sha256")),
        ("bridge_fix_findings_sha256", authority.get("bridge_findings_sha256")),
        ("bridge_fix_pre_actor_scope_files", scope_files),
        (
            "bridge_fix_pre_actor_scope_fingerprint",
            authority.get("pre_actor_scope_fingerprint"),
        ),
    )
    for field, expected in anchor_pairs:
        if state.get(field) != expected:
            return (
                "checkpoint_mismatch",
                f"bridge_fix_plan_authority does not match independent checkpoint anchor {field}",
            )
    return None


def _bridge_fix_pending_authority_issue(
    state: dict[str, Any],
) -> tuple[str, str] | None:
    issue = _bridge_fix_authority_issue(state)
    if issue is not None:
        return issue
    authority = state["bridge_fix_plan_authority"]
    round_num = authority["round"]
    if state.get("completed_step") != "bridge_fix_pending":
        return "checkpoint_mismatch", "bridge-fix actor authority requires a PENDING checkpoint"
    if state.get("bridge_rounds") != round_num or state.get("current_bridge_round") != round_num:
        return "checkpoint_mismatch", "bridge-fix authority round does not match its enclosing checkpoint"
    if state.get("bridge_decision") != authority["bridge_decision"]:
        return "checkpoint_mismatch", "bridge-fix authority decision does not match its enclosing checkpoint"
    if state.get("bridge_fix_findings") != authority["bridge_findings"]:
        return "checkpoint_mismatch", "bridge-fix authority findings do not match its enclosing checkpoint"
    if state.get("bridge_scope_fingerprint") != authority["pre_actor_scope_fingerprint"]:
        return "checkpoint_mismatch", "bridge-fix authority scope does not match its enclosing checkpoint"
    return None


def _bridge_fix_authority_load_error(
    state_path: Path,
    issue: tuple[str, str],
) -> dict[str, Any]:
    error_type, detail = issue
    return _state_load_error(
        "bridge_fix_authority",
        "Phase B bridge-fix checkpoint authority is invalid "
        f"({error_type}): {detail}. Refusing mutable replay from {state_path}.",
    )


def _bridge_fix_authority_carry_fields(state: dict[str, Any]) -> dict[str, Any]:
    """Return the exact sealed authority and independent anchors for propagation."""
    return {
        field: state[field]
        for field in BRIDGE_FIX_AUTHORITY_CARRY_FIELDS
        if field in state
    }


def _bridge_fix_mutation_fields(
    context: dict[str, Any],
    outcome: str,
    actor_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind the ordinary outcome to a snapshot without changing input authority."""
    mutation = {
        "version": BRIDGE_FIX_MUTATION_VERSION,
        "state": outcome,
        "context_sha256": _canonical_json_sha256(context),
        "result": actor_result,
        "result_sha256": _canonical_json_sha256(actor_result) if actor_result is not None else None,
    }
    mutation["mutation_sha256"] = _canonical_json_sha256(mutation)
    # No references into actor-owned objects may survive sealing.
    return json.loads(json.dumps({
        "bridge_fix_mutation_context": context,
        "bridge_fix_expected_context_sha256": mutation["context_sha256"],
        "bridge_fix_mutation": mutation,
        "bridge_fix_expected_mutation_sha256": mutation["mutation_sha256"],
    }, allow_nan=False))


def _bridge_fix_success_result_issue(value: Any) -> str | None:
    if not isinstance(value, dict) or value.get("status") != "success":
        return "actor result must be an explicit success object"
    if not _valid_state_int(value.get("exit_code")) or value["exit_code"] != 0:
        return "actor success requires integer exit_code 0"
    for field in ("output", "stderr", "job_id"):
        if not isinstance(value.get(field), str):
            return f"actor success {field} must be text"
    if not value["job_id"].strip():
        return "actor success job_id must be non-empty"
    if type(value.get("model_override_applied")) is not bool:
        return "actor success model_override_applied must be boolean"
    try:
        if json.loads(json.dumps(value, allow_nan=False)) != value:
            return "actor success must be lossless JSON"
        _canonical_json_sha256(value)
    except (TypeError, ValueError, UnicodeError):
        return "actor success must be finite canonical JSON"
    return None


def _bridge_fix_mutation_issue(state: dict[str, Any]) -> tuple[str, str] | None:
    mutation = state.get("bridge_fix_mutation")
    context = state.get("bridge_fix_mutation_context")
    if not isinstance(mutation, dict) or set(mutation) != BRIDGE_FIX_MUTATION_FIELDS:
        return "malformed", "ordinary mutation requires the version-1 field set"
    if not _valid_state_int(mutation["version"]) or mutation["version"] != BRIDGE_FIX_MUTATION_VERSION:
        return "malformed", "ordinary mutation version must be integer 1"
    outcome = mutation["state"]
    if not isinstance(outcome, str) or outcome not in BRIDGE_FIX_MUTATION_STATES:
        return "malformed", "ordinary mutation state is invalid"
    if not isinstance(context, dict) or set(context) != BRIDGE_FIX_MUTATION_CONTEXT_FIELDS:
        return "malformed", "ordinary mutation context requires the version-1 field set"
    source = context["checkpoint"]
    if not isinstance(source, dict):
        return "malformed", "ordinary mutation source checkpoint must be an object"
    issue = _bridge_fix_pending_authority_issue(source)
    if issue is not None:
        return issue
    if _bridge_fix_authority_carry_fields(source) != _bridge_fix_authority_carry_fields(state):
        return "checkpoint_mismatch", "ordinary mutation substituted sealed input authority"
    for field in ("wave_id", "plan_path"):
        if source.get(field) != state.get(field):
            return "checkpoint_mismatch", f"ordinary mutation {field} differs from checkpoint"
        if source[field] != source["bridge_fix_plan_authority"]["identity"][field]:
            return "checkpoint_mismatch", f"ordinary mutation {field} differs from sealed input"
    for field in ("bridge_rounds", "current_bridge_round"):
        if not _valid_state_int(source.get(field)):
            return "malformed", f"ordinary source {field} must be an integer"
    for field in ("implementer_changed", "executor_created", "baseline_wave_files"):
        paths = source.get(field)
        if not isinstance(paths, list) or any(not _valid_state_string(p) for p in paths):
            return "malformed", f"ordinary source {field} must be a text list"
    if not isinstance(source.get("all_non_blocking"), list) or not isinstance(source.get("finding_history"), dict):
        return "malformed", "ordinary source findings bookkeeping is invalid"
    if state.get("completed_step") == "bridge_fix_pending":
        enclosing = {k: v for k, v in state.items() if k not in BRIDGE_FIX_MUTATION_CARRY_FIELDS}
        if enclosing != source:
            return "checkpoint_mismatch", "ordinary source differs from enclosing checkpoint"
    elif outcome != "SUCCESS_PENDING_FINALIZE":
        return "checkpoint_mismatch", "unfinished mutation requires bridge_fix_pending"
    reentry = "reentry_private_attr_review" in source
    if reentry:
        issue = _reentry_private_attr_context_issue(source)
        if issue:
            return "checkpoint_mismatch", issue
        for field in REENTRY_PRIVATE_ATTR_CONTEXT_FIELDS:
            if type(state.get(field)) is not type(source[field]) or state.get(field) != source[field]:
                return "checkpoint_mismatch", f"reentry-private mutation {field} differs from sealed source"
        step = state.get("completed_step")
        if step != "bridge_fix_pending" and not str(step).startswith("reentry_private_attr_"):
            return "checkpoint_mismatch", "reentry-private correction cannot finalize into ordinary review"
        if step == REENTRY_PRIVATE_ATTR_FIX_COMPLETE and any(
            type(state.get(field)) is not int or state[field] != source[field]
            for field in ("bridge_rounds", "current_bridge_round")
        ):
            return "checkpoint_mismatch", "reentry-private correction round differs from sealed source"
    elif "reentry_private_attr_review" in state and state.get("completed_step") in {"bridge_fix_pending", REENTRY_PRIVATE_ATTR_FIX_COMPLETE}:
        return "checkpoint_mismatch", "ordinary correction cannot acquire reentry-private authority"
    expected_next_step = REENTRY_PRIVATE_ATTR_FIX_COMPLETE if reentry else f"bridge_round_{source['current_bridge_round']}"
    if context["next_step"] != expected_next_step:
        return "checkpoint_mismatch", "ordinary mutation next-state intent is invalid"
    plan = context["plan"]
    if not isinstance(plan, dict) or not isinstance(plan.get("content"), str):
        return "malformed", "ordinary mutation requires a sealed plan snapshot"
    for field in ("plan_declared_files", "exact_stage_scope_files", "pre_fix_files"):
        paths = context[field]
        if paths is None and (field == "plan_declared_files" or (field == "pre_fix_files" and outcome == "PENDING")):
            continue
        if not isinstance(paths, list) or any(not _valid_state_string(p) for p in paths):
            return "malformed", f"ordinary context {field} must be a text list"
        if field != "plan_declared_files" and paths != sorted(set(paths)):
            return "malformed", f"ordinary context {field} must be sorted and unique"
    if not _valid_state_int(context["pytest_gate_timeout"]) or context["pytest_gate_timeout"] <= 0:
        return "malformed", "ordinary pytest timeout must be a positive integer"
    if outcome == "SUCCESS_PENDING_FINALIZE":
        result_issue = _bridge_fix_success_result_issue(mutation["result"])
        if result_issue is not None:
            return "malformed", result_issue
    elif mutation["result"] is not None or mutation["result_sha256"] is not None:
        return "malformed", "unfinished mutation cannot carry an actor result"
    try:
        if _sha256_bytes(plan["content"].encode("utf-8")) != source["bridge_fix_plan_sha256"]:
            return "digest_mismatch", "ordinary plan snapshot differs from sealed input"
        context_digest = _canonical_json_sha256(context)
        mutation_digest = _canonical_json_sha256({k: v for k, v in mutation.items() if k != "mutation_sha256"})
        if outcome == "SUCCESS_PENDING_FINALIZE" and mutation["result_sha256"] != _canonical_json_sha256(mutation["result"]):
            return "digest_mismatch", "ordinary success result digest is invalid"
    except (TypeError, ValueError, UnicodeError) as exc:
        return "malformed", f"ordinary mutation cannot be hashed: {exc}"
    for field, expected in (("context_sha256", context_digest), ("mutation_sha256", mutation_digest)):
        if not _valid_sha256(mutation[field]) or mutation[field] != expected:
            return "digest_mismatch", f"ordinary mutation {field} is invalid"
    if state.get("bridge_fix_expected_context_sha256") != context_digest:
        return "checkpoint_mismatch", "ordinary mutation differs from independent context anchor"
    if state.get("bridge_fix_expected_mutation_sha256") != mutation_digest:
        return "checkpoint_mismatch", "ordinary mutation differs from independent outcome anchor"
    return None


def _reentry_private_attr_context_issue(state: dict[str, Any]) -> str | None:
    if state.get("reentry_private_attr_review") is not True:
        return "reentry-private review requires explicit identity"
    if not isinstance(state.get("reentry_findings"), str):
        return "reentry-private review requires exact findings text"
    if type(state.get("runtime_pre_push_failure_reentry")) is not bool:
        return "reentry-private review requires boolean runtime-pre-push authority"
    return None


def reentry_private_attr_continuation_issue(state: dict[str, Any]) -> str | None:
    """Validate the directly affected dispatcher handoff using the producer seal."""
    issue = _reentry_private_attr_context_issue(state)
    if issue:
        return issue
    if state.get("completed_step") != REENTRY_PRIVATE_ATTR_FIX_COMPLETE:
        return "reentry-private correction requires its owed gate/review continuation"
    mutation_issue = _bridge_fix_mutation_issue(state)
    return mutation_issue[1] if mutation_issue else None


def supervisor_reentry_continuation_issue(state: dict[str, Any]) -> str | None:
    """Validate sealed latest-supervisor findings and consumed review ownership."""
    if state.get("completed_step") != "needs_phase_b_reentry" or type(state.get("bridge_rounds")) is not int or state["bridge_rounds"] != 0:
        return "supervisor continuation requires a fresh reentry cycle"
    if not _valid_state_string(state.get("reentry_findings")) or type(state.get("runtime_pre_push_failure_reentry")) is not bool:
        return "supervisor continuation requires fresh findings and runtime authority"
    if "native_supervisor_reentries" in state and (
        type(state["native_supervisor_reentries"]) is not int
        or state["native_supervisor_reentries"] != 1
        or type(state.get("native_supervisor_reentry_exhausted")) is not bool
    ):
        return "native supervisor continuation requires its bounded attempt authority"
    if "native_supervisor_step" in state or "native_status_refresh_candidate" in state:
        candidate = state.get("native_status_refresh_candidate")
        if (state.get("native_supervisor_step") != "commit_ready_status_supervisor"
                or state.get("native_supervisor_reentries") != 1
                or not isinstance(candidate, dict)
                or set(candidate) != {"files", "index", "package_sha256", "candidate", "config_sha256", "launch_sha256", "index_flags_sha256"}
                or not isinstance(candidate.get("files"), list)
                or not candidate["files"]
                or any(not _valid_state_string(path) for path in candidate["files"])
                or candidate["files"] != sorted(set(candidate["files"]))):
            return "native status supervisor continuation requires its current candidate binding"
    if any(key.startswith(("private_attr_", "reentry_private_attr_", "bridge_fix_", "implementer_mutation")) for key in state):
        return "supervisor continuation cannot retain consumed private-review authority"
    identity = state.get("supervisor_reentry_identity")
    if not isinstance(identity, dict) or set(identity) != BRIDGE_FIX_PLAN_IDENTITY_FIELDS:
        return "supervisor continuation requires its invocation identity"
    if any(identity.get(key) != state.get(key) for key in ("wave_id", "plan_path")):
        return "supervisor continuation identity differs from its checkpoint"
    if not _valid_state_string(identity.get("task_id")) or not _valid_sha256(identity.get("plan_sha256")):
        return "supervisor continuation has invalid task or plan authority"
    if any(not _valid_commit_id(identity.get(key)) for key in ("base_commit", "comparison_commit")):
        return "supervisor continuation has invalid commit authority"
    try:
        digest = _canonical_json_sha256({
            key: value for key, value in state.items() if key != "supervisor_reentry_sha256"
        })
    except (TypeError, ValueError, UnicodeError):
        return "supervisor continuation requires finite canonical JSON"
    if state.get("supervisor_reentry_sha256") != digest:
        return "supervisor continuation differs from its sealed checkpoint"
    return None


def _bridge_fix_mutation_error(issue: tuple[str, str], *, step: str = "bridge_fix_mutation") -> dict[str, Any]:
    return {
        "status": "error", "step": step, "authority_error": issue[0],
        "errors": [f"Ordinary bridge-fix mutation rejected ({issue[0]}): {issue[1]}. Checkpoint preserved; actor replay is forbidden."],
    }


def _save_bridge_fix_transition(
    repo_root: Path, previous: dict[str, Any], following: dict[str, Any],
) -> None:
    """Use the existing atomic writer, verifying durable authority on both sides."""
    shape_error = _validate_resumable_state_shape(_state_file_path(repo_root), following)
    if shape_error is not None:
        raise PhaseBExecutorError("; ".join(shape_error["errors"]))
    if _canonical_json_sha256(_load_state(repo_root)) != _canonical_json_sha256(previous):
        raise PhaseBExecutorError("ordinary checkpoint changed before save")
    if isinstance(previous, dict) and "private_attr_post_review" in previous and "private_attr_post_review" not in following:
        _spend_private_attr_post_review(repo_root, previous, terminal=True)
    _save_state(repo_root, following)
    if _canonical_json_sha256(_load_state(repo_root)) != _canonical_json_sha256(following):
        raise PhaseBExecutorError("ordinary checkpoint failed save verification")


def _implementer_mutation_fields(
    context: dict[str, Any], outcome: str, actor_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Reuse the landed canonical, detached outcome representation and writer.
    return {
        key.replace("bridge_fix_", "implementer_", 1): value
        for key, value in _bridge_fix_mutation_fields(context, outcome, actor_result).items()
    }


def _implementer_mutation_issue(state: dict[str, Any]) -> str | None:
    mutation = state.get("implementer_mutation")
    context = state.get("implementer_mutation_context")
    if not isinstance(mutation, dict) or set(mutation) != BRIDGE_FIX_MUTATION_FIELDS:
        return "missing or malformed implementer outcome"
    if type(mutation["version"]) is not int or mutation["version"] != 1:
        return "invalid implementer outcome version"
    if mutation["state"] not in ("IN_FLIGHT", "SUCCESS_PENDING_FINALIZE", "FAILED"):
        return "invalid implementer outcome state"
    if not isinstance(context, dict) or set(context) != {
        "kind", "identity", "plan", "routing_record", "checkpoint", "pre_files", "prompt",
        "plan_declared_files", "exact_stage_scope_files", "fenced_out_files",
        "pytest_gate_timeout", "wave_class", "reader", "candidate_authority_kwargs",
    }:
        return "missing or malformed implementer continuation context"
    if context["kind"] not in ("initial", "private", "reentry"):
        return "invalid implementer entrypoint"
    checkpoint, identity = context["checkpoint"], context["identity"]
    if not isinstance(checkpoint, dict) or not isinstance(identity, dict):
        return "invalid implementer checkpoint identity"
    expected_steps = {
        "initial": ("implementer",),
        "reentry": ("needs_phase_b_reentry",),
        "private": tuple(PRIVATE_ATTR_UNPREPARED_STEPS),
    }[context["kind"]]
    if checkpoint.get("completed_step") not in expected_steps:
        return "invalid sealed implementer continuation step"
    if context["kind"] == "private" and checkpoint["completed_step"].startswith("reentry_"):
        issue = _reentry_private_attr_context_issue(checkpoint)
        if issue:
            return issue
        if state.get("completed_step") != "implementer_mutation":
            for field in REENTRY_PRIVATE_ATTR_CONTEXT_FIELDS:
                if type(state.get(field)) is not type(checkpoint[field]) or state.get(field) != checkpoint[field]:
                    return f"reentry-private implementer {field} differs from sealed continuation"
    if not _valid_state_int(checkpoint.get("bridge_rounds")) or state.get("bridge_rounds") != checkpoint["bridge_rounds"]:
        return "implementer round differs from sealed continuation"
    for field in ("implementer_changed", "executor_created", "baseline_wave_files"):
        paths = checkpoint.get(field)
        if not isinstance(paths, list) or any(not _valid_state_string(path) for path in paths):
            return f"invalid sealed implementer {field}"
    if state.get("completed_step") != "implementer_mutation":
        allowed_steps = [checkpoint["completed_step"]]
        if context["kind"] == "initial":
            allowed_steps.append("agent_review")
        if context["kind"] == "private":
            allowed_steps.append(checkpoint["completed_step"].replace("_pending_review", "_prepared_pending_review"))
        if mutation["state"] != "SUCCESS_PENDING_FINALIZE" or state.get("completed_step") not in allowed_steps:
            return "unfinished or substituted implementer continuation"
        if state.get("completed_step") == "agent_review" and not (
            isinstance(state.get("agent_review_scope"), list) and state["agent_review_scope"]
            and all(_valid_state_string(path) for path in state["agent_review_scope"])
            and _valid_sha256(state.get("agent_review_scope_fingerprint"))
            and _valid_state_int(state.get("agent_exit_code"))
            and state["agent_exit_code"] >= 0 and state["agent_exit_code"] != 4
        ):
            return "incomplete implementer SDK review continuation"
    for field in ("wave_id", "plan_path"):
        if not _valid_state_string(state.get(field)) or checkpoint.get(field) != state[field] or identity.get(field) != state[field]:
            return f"implementer {field} differs from sealed context"
    if not isinstance(context["plan"], dict) or not isinstance(context["plan"].get("content"), str):
        return "invalid sealed implementer plan"
    if not isinstance(context["routing_record"], dict) or not isinstance(context["prompt"], str):
        return "invalid sealed implementer invocation"
    for field in ("pre_files", "exact_stage_scope_files", "fenced_out_files", "plan_declared_files"):
        value = context[field]
        if field == "plan_declared_files" and value is None:
            continue
        if not isinstance(value, list) or any(not _valid_state_string(path) for path in value):
            return f"invalid implementer {field}"
    if not _valid_state_int(context["pytest_gate_timeout"]) or context["pytest_gate_timeout"] <= 0:
        return "invalid implementer validation timeout"
    if mutation["state"] == "SUCCESS_PENDING_FINALIZE":
        issue = _bridge_fix_success_result_issue(mutation["result"])
        if issue:
            return issue
    elif mutation["state"] == "FAILED":
        if not _explicit_implementer_failure(mutation["result"]):
            return "invalid explicit implementer failure"
    elif mutation["result"] is not None or mutation["result_sha256"] is not None:
        return "unfinished implementer cannot carry a result"
    try:
        expected = _implementer_mutation_fields(context, mutation["state"], mutation["result"])
        if any(state.get(key) != value for key, value in expected.items()):
            return "implementer outcome or context digest mismatch"
        if _sha256_bytes(context["plan"]["content"].encode("utf-8")) != identity.get("plan_sha256"):
            return "implementer plan differs from sealed identity"
    except (TypeError, ValueError, UnicodeError):
        return "implementer ownership is not canonical JSON"
    return None


def _explicit_implementer_failure(value: Any) -> bool:
    return (
        isinstance(value, dict) and value.get("status") in ("error", "timeout", "stale")
        and type(value.get("exit_code")) is int and value["exit_code"] != 0
    )


def _finalize_implementer_success(
    repo_root: Path, state: dict[str, Any], *, recovering: bool = False,
) -> dict[str, Any]:
    """Finish only the sealed actor's bookkeeping, without invoking any actor."""
    issue = _implementer_mutation_issue(state)
    if issue or state["implementer_mutation"]["state"] != "SUCCESS_PENDING_FINALIZE":
        raise ImplementerOwnershipError("invalid_success", issue or "sealed success required")
    context = state["implementer_mutation_context"]
    try:
        completed = json.loads(json.dumps(context["checkpoint"]))
        exact = set(context["exact_stage_scope_files"])
        delta = set(_collect_changed_files(repo_root)) - set(context["pre_files"])
        if context["kind"] != "reentry":
            delta -= set(context["fenced_out_files"])
        changed = set(completed["implementer_changed"]) | delta
        if exact:
            changed &= exact
        completed["implementer_changed"] = sorted(changed)
        files = _collect_wave_owned_files(
            repo_root, completed["plan_path"], context["plan_declared_files"], changed or None,
            set(completed["executor_created"]) or None, set(completed["baseline_wave_files"]) or None,
        )
        if context["kind"] != "initial":
            if not completed["plan_path"].startswith("<"):
                files = sorted(set(files) | {completed["plan_path"]})
            if exact:
                files = [path for path in files if path in exact]
            completed["bridge_scope_fingerprint"] = _bridge_scope_fingerprint(repo_root, files)
        completed.update({key: state[key] for key in IMPLEMENTER_MUTATION_CARRY_FIELDS})
        if context["kind"] == "private" and recovering:
            gate = run_private_attr_gate(repo_root, files, timeout=context["pytest_gate_timeout"])
            if not (gate.get("passed") or gate.get("skipped")):
                raise ImplementerOwnershipError("finalization_failed", private_attr_gate_summary(
                    gate, reentry=completed["completed_step"].startswith("reentry_"),
                ))
            reentry = completed["completed_step"].startswith("reentry_")
            files, error = _prepare_phase_b_pre_review_package(
                repo_root, candidate_files=files, exact_stage_scope_files=exact,
                plan_path=completed["plan_path"], wave_id=completed["wave_id"], wave_class=context["wave_class"],
                step_prefix="implementer_finalize", context="private-attr remediation bridge review",
                **context["candidate_authority_kwargs"],
            )
            if error is not None:
                raise ImplementerOwnershipError("finalization_failed", str(error))
            files = sorted(set(files))
            completed.update({
                "completed_step": ("reentry_" if reentry else "") + "private_attr_remediation_prepared_pending_review",
                "private_attr_review_files": files,
                "private_attr_review_round": completed["bridge_rounds"] + 1,
                "private_attr_review_summary": ("Phase B re-entry" if reentry else "Phase B")
                    + f" private-attr remediation review R{completed['bridge_rounds'] + 1} for {completed['plan_path']}",
                "private_attr_review_reader": context["reader"],
                "bridge_scope_fingerprint": _bridge_scope_fingerprint(repo_root, files),
            })
            indicator = _phase_b_same_wave_indicator_path(completed["wave_id"])
            if indicator in files:
                completed["executor_created"] = sorted(set(completed["executor_created"]) | {indicator})
            completed["private_attr_prepared_authority"] = _private_attr_prepared_authority(
                repo_root, completed, routing_record=context["routing_record"], plan=dict(context["plan"]),
                plan_path=completed["plan_path"], wave_id=completed["wave_id"],
            )
            completed["private_attr_prepared_sha256"] = _canonical_json_sha256(completed)
        _save_bridge_fix_transition(repo_root, state, completed)
        return {"checkpoint": completed, "changed_files": files}
    except ImplementerOwnershipError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ImplementerOwnershipError("finalization_failed", str(exc)) from exc


def _finalize_bridge_fix_success(repo_root: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Finish a sealed ordinary success without any actor or remediation calls."""
    issue = _bridge_fix_mutation_issue(state)
    if issue is not None:
        return _bridge_fix_mutation_error(issue)
    if state["bridge_fix_mutation"]["state"] != "SUCCESS_PENDING_FINALIZE":
        return _bridge_fix_mutation_error(("not_success", "finalization requires explicit sealed success"))
    context = state["bridge_fix_mutation_context"]
    try:
        if _canonical_json_sha256(_load_state(repo_root)) != _canonical_json_sha256(state):
            raise PhaseBExecutorError("ordinary checkpoint changed before finalization")
        source = context["checkpoint"]
        exact_scope = set(context["exact_stage_scope_files"])
        fix_files = set(_collect_changed_files(repo_root)) - set(context["pre_fix_files"])
        implementer_changed = set(source["implementer_changed"]) | fix_files
        if exact_scope:
            fix_files &= exact_scope
            implementer_changed &= exact_scope
        implementer_changed = _reconcile_bridge_fix_scope(repo_root, implementer_changed, fix_files)
        changed_files = _collect_wave_owned_files(
            repo_root, source["plan_path"], context["plan_declared_files"],
            implementer_changed or None, set(source["executor_created"]) or None,
            set(source["baseline_wave_files"]) or None,
        )
        test_files = _select_pytest_gate_files(sorted(fix_files), repo_root)
        if test_files:
            pytest_result = _run_pytest_on_files(repo_root, test_files, timeout=context["pytest_gate_timeout"])
            hold = validation_hold_result(pytest_result, step="bridge_fix_finalize_pytest")
            if hold is not None:
                return {**hold, "pytest_result": pytest_result}
            if pytest_result.get("passed") is not True:
                return {
                    "status": "error", "step": "bridge_fix_finalize_pytest",
                    "errors": ["Post-success pytest failed; SUCCESS_PENDING_FINALIZE preserved. Automatic pytest remediation is deferred."],
                    "pytest_result": pytest_result,
                }
        completed = {
            **source,
            **{field: state[field] for field in BRIDGE_FIX_MUTATION_CARRY_FIELDS},
            "completed_step": context["next_step"],
            "last_bridge_decision": source["bridge_decision"],
            "bridge_scope_fingerprint": _bridge_scope_fingerprint(repo_root, changed_files),
            "implementer_changed": sorted(implementer_changed),
        }
        completed.pop("bridge_decision")
        completed.pop("bridge_fix_findings")
        _save_bridge_fix_transition(repo_root, state, completed)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return _bridge_fix_mutation_error(("finalization_failed", str(exc)), step="bridge_fix_finalize")
    return {"status": "success", "step": "bridge_fix_finalize", "checkpoint": completed, "changed_files": changed_files}


def _validate_loaded_state_container(state_path: Path, state: dict[str, Any]) -> dict[str, Any] | None:
    missing: list[str] = []
    if not _valid_state_string(state.get("plan_path")):
        missing.append("plan_path")
    if missing:
        return _state_missing_fields_error(state_path, fields=missing)
    return None


def _validate_resumable_state_shape(state_path: Path, state: dict[str, Any]) -> dict[str, Any] | None:
    if "supervisor_reentry_identity" in state or "supervisor_reentry_sha256" in state:
        issue = supervisor_reentry_continuation_issue(state)
        if issue:
            return _state_load_error("bridge_fix_mutation", issue)
    if state.get("completed_step") == "implementer_mutation" or any(key in state for key in IMPLEMENTER_MUTATION_CARRY_FIELDS):
        issue = _implementer_mutation_issue(state)
        if issue is not None:
            return _state_load_error("implementer_mutation", issue)
    missing: list[str] = []
    completed_step = state.get("completed_step")
    if not _valid_state_string(completed_step):
        missing.append("completed_step")
    if not _valid_state_string(state.get("wave_id")):
        missing.append("wave_id")
    if not _valid_state_int(state.get("bridge_rounds")):
        missing.append("bridge_rounds")
    if missing:
        return _state_missing_fields_error(state_path, fields=missing)

    completed_step = str(completed_step).strip()
    if "reentry_private_attr_review" in state or completed_step.startswith("reentry_private_attr_"):
        context_issue = _reentry_private_attr_context_issue(state)
        if context_issue:
            return _state_load_error("bridge_fix_mutation", context_issue)
    if completed_step == REENTRY_PRIVATE_ATTR_FIX_COMPLETE:
        continuation_issue = reentry_private_attr_continuation_issue(state)
        if continuation_issue:
            return _state_load_error("bridge_fix_mutation", continuation_issue)
    bridge_round_step = completed_step.startswith("bridge_round_")
    if completed_step not in RESUMABLE_STATE_STEPS and not bridge_round_step:
        return _state_load_error(
            "unknown_step",
            "Phase B checkpoint has unrecognized completed_step "
            f"{completed_step!r}; refusing mutable replay from {state_path}.",
        )
    if bridge_round_step:
        try:
            round_num = int(completed_step.removeprefix("bridge_round_"))
        except ValueError:
            round_num = 0
        if round_num <= 0:
            return _state_load_error(
                "unknown_step",
                "Phase B checkpoint has invalid bridge_round completed_step "
                f"{completed_step!r}; refusing mutable replay from {state_path}.",
            )
    if completed_step == "bridge_fix_pending":
        step_missing: list[str] = []
        if not _valid_state_int(state.get("current_bridge_round")) or state.get("current_bridge_round", 0) <= 0:
            step_missing.append("current_bridge_round")
        if not _valid_state_string(state.get("bridge_fix_findings")):
            step_missing.append("bridge_fix_findings")
        if step_missing:
            return _state_missing_fields_error(
                state_path,
                fields=step_missing,
                completed_step=completed_step,
            )
        authority_issue = _bridge_fix_pending_authority_issue(state)
        if authority_issue is not None:
            return _bridge_fix_authority_load_error(state_path, authority_issue)
    elif any(field in state for field in BRIDGE_FIX_AUTHORITY_CARRY_FIELDS):
        authority_issue = _bridge_fix_authority_issue(state)
        if authority_issue is not None:
            return _bridge_fix_authority_load_error(state_path, authority_issue)
    if completed_step == "bridge_fix_pending" or any(field in state for field in BRIDGE_FIX_MUTATION_CARRY_FIELDS):
        mutation_issue = _bridge_fix_mutation_issue(state)
        if mutation_issue is not None:
            return _state_load_error("bridge_fix_mutation", _bridge_fix_mutation_error(mutation_issue)["errors"][0])
    if completed_step in QUESTION_TERMINAL_STEPS or completed_step == QUESTION_RECEIVED_STEP:
        terminal_result = state.get("terminal_result")
        if not isinstance(terminal_result, dict) or terminal_result.get("status") != "question_for_founder":
            return _state_missing_fields_error(
                state_path,
                fields=["terminal_result"],
                completed_step=completed_step,
            )
    return None


def _state_load_error_result(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "error",
        "step": "load_state",
        "state_error": state.get("state_error", "invalid"),
        "state_path": state.get(
            "state_path",
            agent_bus_relpath(_active_bus_dir(), "executors", STATE_FILE_NAME),
        ),
        "errors": list(state.get("errors") or ["Phase B checkpoint is invalid"]),
    }


def _saved_state_matches_invocation(saved_plan: Any, plan_path: str | None) -> bool:
    return saved_plan == plan_path


def _state_plan_mismatch_result(saved_state: dict[str, Any], plan_path: str | None) -> dict[str, Any]:
    saved_plan = saved_state.get("plan_path")
    return {
        "status": "error",
        "step": "load_state",
        "state_error": "plan_mismatch",
        "state_path": agent_bus_relpath(_active_bus_dir(), "executors", STATE_FILE_NAME),
        "errors": [
            "Phase B checkpoint plan_path does not match this invocation; "
            "refusing mutable replay from a mismatched checkpoint "
            f"(saved={saved_plan!r}, requested={plan_path!r})."
        ],
    }


def _private_attr_question_result_from_state(saved_state: dict[str, Any]) -> dict[str, Any]:
    terminal_result = saved_state.get("terminal_result")
    if isinstance(terminal_result, dict):
        result = dict(terminal_result)
    else:
        result = {
            "status": "question_for_founder",
            "step": saved_state.get("question_step", "private_attr_bridge_review"),
            "errors": list(saved_state.get("errors") or [
                "Bridge returned QUESTION after private-attr remediation. Founder input required."
            ]),
        }
    result["resumed_from"] = saved_state.get("completed_step")
    result["terminal_checkpoint"] = agent_bus_relpath(
        _active_bus_dir(),
        "executors",
        STATE_FILE_NAME,
    )
    return result


def _terminal_question_identity(
    repo_root: Path, plan_path: str | None, routing_record: dict[str, Any],
) -> dict[str, Any]:
    """Canonicalize only terminal plan identity; mutator identity stays lexical."""
    if not isinstance(routing_record, dict):
        raise PhaseBExecutorError("Terminal recovery requires a routing object")
    if routing_record.get("decision", "ROUTE_PHASE_B") != "ROUTE_PHASE_B":
        raise PhaseBExecutorError("Terminal recovery requires ROUTE_PHASE_B")
    routed_plan = _dispatcher_handoff_plan_path(routing_record)

    def contained(path: str) -> str:
        return (repo_root / path).resolve(strict=True).relative_to(repo_root.resolve()).as_posix()

    if plan_path is None or plan_path.startswith("<planless:"):
        if plan_path is None and routed_plan:
            plan_path = routed_plan
        else:
            plan = _derive_planless_context(routing_record, repo_root)
            if plan_path is not None and plan_path != plan["path"]:
                raise PhaseBExecutorError("Terminal planless invocation does not match routing")
            plan_path = plan["path"]
    if not plan_path.startswith("<planless:"):
        plan_path = contained(plan_path)
        plan = load_plan_packet(repo_root, plan_path)
    if routed_plan and contained(routed_plan) != plan_path:
        raise PhaseBExecutorError("Terminal routing plan does not match invocation")
    wave_id = normalize_wave_id(
        plan.get("wave_id") or plan_path.replace("reports/control_plane/", "").replace(".md", "")
    )
    for key in ("wave_id", "wave_name"):
        routed_wave = routing_record.get(key)
        if routed_wave is None or (isinstance(routed_wave, str) and not routed_wave.strip()):
            continue
        if not isinstance(routed_wave, str) or normalize_wave_id(routed_wave) != wave_id:
            raise PhaseBExecutorError("Terminal routing wave does not match plan")
    identity, error = _bridge_fix_active_identity(
        repo_root, routing_record=routing_record, plan=plan, plan_path=plan_path,
        wave_id=wave_id, refresh_plan=False,
    )
    if error or identity is None:
        raise PhaseBExecutorError(error or "Terminal invocation identity is unavailable")
    # Retain launch/receipt context already supplied by the invocation, without
    # inferring authority from the checkpoint being recovered.
    identity["invocation_context"] = json.loads(json.dumps({
        key: routing_record[key] for key in (
            "job_id", "invocation_id", "session_id", "candidate_authority",
            "launch_wave_override_authority",
        ) if key in routing_record
    }))
    return identity


def _parse_bridge_decision(stdout: str) -> str:
    """Select the last recognized decision line, allowing trailing diagnostics."""
    return next((
        line.strip() for line in reversed(stdout.strip().splitlines())
        if line.strip() in RECOGNIZED_BRIDGE_DECISIONS
    ), "")


def _accepted_question_review(review: Any, job_id: str) -> bool:
    if not isinstance(review, dict) or not _valid_state_string(job_id):
        return False
    stdout = review.get("stdout")
    return (
        type(review.get("exit_code")) is int and review["exit_code"] in (0, 1)
        and review.get("job_id") == job_id and review.get("decision") == "QUESTION"
        # Root-exit output uses the returned review's parser, including a
        # complete final verdict line without a terminating newline.
        and isinstance(stdout, str) and _parse_bridge_decision(stdout) == "QUESTION"
    )


def _journal_received_question(
    repo_root: Path, review: dict[str, Any], *, job_id: str, plan_path: str,
    routing_record: dict[str, Any], result: dict[str, Any], round_num: int, reentry: bool,
) -> dict[str, Any] | None:
    """Save an accepted verdict before any fallible post-review operation."""
    if not _accepted_question_review(review, job_id):
        return None
    previous = _load_state(repo_root) or {}
    previous_step = previous.get("completed_step")
    if isinstance(previous_step, str) and previous_step in QUESTION_TERMINAL_STEPS | {QUESTION_RECEIVED_STEP}:
        if previous.get("bridge_job_id") != job_id:
            raise PhaseBExecutorError("Another terminal review already owns founder authority")
        return previous
    identity = _terminal_question_identity(repo_root, plan_path, routing_record)
    step = "reentry_question_for_founder" if reentry else "question_for_founder"
    terminal_result = {
        **result, "status": "question_for_founder", "bridge_rounds": round_num,
        "bridge_job_id": job_id, "bridge_stdout_path": review.get("stdout_path"),
        "bridge_stderr_path": review.get("stderr_path"),
        "errors": [f"Bridge returned QUESTION (round {round_num}). Founder input required."],
    }
    state = {
        "plan_path": identity["plan_path"], "wave_id": identity["wave_id"],
        "completed_step": QUESTION_RECEIVED_STEP, "bridge_rounds": round_num,
        "bridge_job_id": job_id, "question_step": step, "terminal_identity": identity,
        "received_review": review, "terminal_result": terminal_result,
    }
    _save_state(repo_root, state)
    return state


def _promote_received_question(repo_root: Path, state: dict[str, Any]) -> dict[str, Any]:
    if state["completed_step"] == QUESTION_RECEIVED_STEP:
        state = {**state, "completed_step": state["question_step"]}
        _save_state(repo_root, state)
    return state


def _save_terminal_question_render(
    repo_root: Path, state: dict[str, Any], render: str,
) -> dict[str, Any]:
    """Enrich the durable founder question without changing verdict authority."""
    if not render or state["terminal_result"].get("bridge_render") == render[:2000]:
        return state
    state = {
        **state,
        "terminal_result": {**state["terminal_result"], "bridge_render": render[:2000]},
    }
    _save_state(repo_root, state)
    return state


def _recover_terminal_question(
    repo_root: Path, state: dict[str, Any], plan_path: str | None,
    routing_record_override: dict[str, Any] | None,
) -> dict[str, Any]:
    try:
        shape_error = _validate_resumable_state_shape(_state_file_path(repo_root), state)
        if shape_error is not None:
            return _state_load_error_result(shape_error)
        route = routing_record_override
        if route is None or (isinstance(route, dict) and "_merge_task_id" in route):
            # Legacy invocations without a routing file can still match their
            # plan/HEAD identity. A previously supplied context cannot disappear
            # this way: the complete terminal identity must still compare equal.
            active_route = (
                load_routing_record(repo_root, bus_dir=_active_bus_dir())
                if agent_bus_path(repo_root, _active_bus_dir(), "meta", "post_merge_routing.json").exists()
                else {}
            )
            route = {**active_route, "task_id": route["_merge_task_id"]} if route is not None else active_route
        identity = _terminal_question_identity(repo_root, plan_path, route)
        if state.get("terminal_identity") != identity or state["wave_id"] != identity["wave_id"]:
            raise PhaseBExecutorError("Terminal wave/plan/invocation identity does not match")
        if state["completed_step"] not in PRIVATE_ATTR_QUESTION_STEPS:
            job_id = state.get("bridge_job_id")
            if (
                not _accepted_question_review(state.get("received_review"), job_id)
                or state["terminal_result"].get("bridge_job_id") != job_id
                or state.get("question_step") not in {"question_for_founder", "reentry_question_for_founder"}
            ):
                raise PhaseBExecutorError("Terminal QUESTION lacks accepted invocation-bound verdict evidence")
            if not state["terminal_result"].get("bridge_render"):
                # Cleanup or rendering may have failed after the early journal.
                # Read only the validated job's artifact; preserve founder wait
                # if that display artifact is still unavailable.
                try:
                    render = _read_bridge_render(repo_root, job_id)
                except (OSError, RuntimeError, TypeError, ValueError):
                    render = ""
                state = _save_terminal_question_render(repo_root, state, render)
        promoted = _promote_received_question(repo_root, state)
        result = _private_attr_question_result_from_state(promoted)
        result["resumed_from"] = state["completed_step"]
        return result
    except (ExecutorCommonError, PhaseBExecutorError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return _state_load_error_result(_state_load_error("terminal_identity", str(exc)))


def _load_state(repo_root: Path) -> dict[str, Any] | None:
    """Load persisted executor state, or None if not found."""
    state_path = _state_file_path(repo_root)
    try:
        raw = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        return _state_load_error(
            "unreadable",
            f"Phase B checkpoint is unreadable; refusing mutable replay: {state_path}: {exc}",
        )
    try:
        state = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _state_load_error(
            "malformed_json",
            f"Phase B checkpoint is malformed or torn; refusing mutable replay: {state_path}: {exc}",
        )
    if not isinstance(state, dict):
        return _state_load_error(
            "non_object",
            f"Phase B checkpoint must be a JSON object; refusing mutable replay: {state_path}",
        )
    shape_error = _validate_loaded_state_container(state_path, state)
    if shape_error is not None:
        return shape_error
    return state


def _clear_state(repo_root: Path, *, terminal_success: bool = False) -> None:
    """Remove persisted state file after successful completion."""
    saved_step = (_load_state(repo_root) or {}).get("completed_step")
    if isinstance(saved_step, str) and saved_step in QUESTION_TERMINAL_STEPS | {QUESTION_RECEIVED_STEP}:
        return
    if not terminal_success and _has_reentry_private_attr_checkpoint(_load_state(repo_root) or {}):
        return
    if implementer_failure_blocks_recovery(repo_root, {"status": "error"}, bus_dir=_active_bus_dir()):
        state = _load_state(repo_root)
        if not (
            terminal_success and isinstance(state, dict)
            and state.get("completed_step") != "implementer_mutation"
            and _implementer_mutation_issue(state) is None
            and state["implementer_mutation"]["state"] == "SUCCESS_PENDING_FINALIZE"
        ):
            return
    state_path = _state_file_path(repo_root)
    if state_path.exists():
        state = _load_state(repo_root) or {}
        if "private_attr_post_review" in state:
            if not terminal_success:
                return
            _spend_private_attr_post_review(repo_root, state, terminal=True)
        state_path.unlink()


def _consume_implementer_review_continuation(repo_root: Path, review: dict[str, Any]) -> None:
    """GO retains completed ownership until the next checkpoint or terminal handoff."""
    decision = review.get("decision")
    if not (
        (review.get("exit_code") == 0 and decision in ("GO", "GO_WITH_NON_BLOCKING", "QUESTION", "REQUEST_CHANGES", "NO_GO"))
        or (review.get("exit_code") == 1 and decision in ("REQUEST_CHANGES", "NO_GO"))
    ):
        return
    state = _load_state(repo_root)
    if not isinstance(state, dict) or "implementer_mutation" not in state:
        return
    if state.get("completed_step") == "implementer_mutation":
        raise ImplementerOwnershipError("ambiguous_outcome", "review cannot consume an unfinished mutator")
    issue = _implementer_mutation_issue(state)
    if issue:
        raise ImplementerOwnershipError("invalid_checkpoint", issue)
    if _is_go_bridge_decision(decision):
        # Pager emission and convergence bookkeeping can still fail. The next
        # durable checkpoint (or terminal handoff) consumes this success; merely
        # returning GO must not let error cleanup erase the completed actor.
        return
    following = {key: value for key, value in state.items() if key not in IMPLEMENTER_MUTATION_CARRY_FIELDS}
    # Prepared private review seals its own entire checkpoint. Its existing
    # decision journal owns consumption; never rewrite that prepared surface.
    if state.get("completed_step") in PRIVATE_ATTR_PREPARED_STEPS:
        return
    try:
        _save_bridge_fix_transition(repo_root, state, following)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ImplementerOwnershipError("continuation_save_failed", str(exc)) from exc


def update_plan_packet_status(repo_root: Path, plan_path: str, new_status: str) -> None:
    """Update the Status: field in a tracked plan packet.

    Called after bridge convergence to advance the packet from
    'Phase A' to 'Phase B (implementation-complete, bridge-converged)'.
    This prevents the pre-commit supervisor from flagging a stale
    Phase A status on a commit-ready wave (Bug 1, 2026-04-06).
    """
    full_path = (repo_root / plan_path).resolve()
    if not full_path.exists():
        return
    content = full_path.read_text(encoding="utf-8")
    lines = content.splitlines()
    updated = False
    for i, line in enumerate(lines):
        clean = line.replace("**", "").strip()
        if clean.startswith("Status:"):
            lines[i] = f"Status: {new_status}"
            updated = True
            break
    if updated:
        full_path.write_text("\n".join(lines), encoding="utf-8")


def _normalize_plan_metadata_line(line: str) -> str:
    """Normalize plan metadata lines by stripping common Markdown wrappers."""
    clean = line.replace("**", "").strip()
    if clean.startswith(("- ", "* ")):
        clean = clean[2:].strip()
    elif re.match(r"^\d+\.\s+", clean):
        clean = re.sub(r"^\d+\.\s+", "", clean, count=1).strip()
    if clean.startswith("`") and clean.endswith("`") and len(clean) >= 2:
        clean = clean[1:-1].strip()
    return clean


def _extract_plan_metadata_value(
    line: str,
    prefixes: tuple[str, ...],
) -> tuple[str | None, str | None]:
    """Return canonical and narrative metadata values for one plan line.

    Canonical Task/Wave identity must come from a real top-level packet header.
    Indented prose is treated as narrative only so body text cannot authorize
    the same-wave task_id exception.
    """
    if line.startswith(prefixes):
        value = line.split(":", 1)[1].strip()
        if value.startswith("`") and value.endswith("`") and len(value) >= 2:
            value = value[1:-1].strip()
        return value, None
    clean = _normalize_plan_metadata_line(line)
    if clean.startswith(prefixes):
        return None, clean.split(":", 1)[1].strip()
    return None, None


def _iter_authoritative_plan_header_lines(plan_content: str) -> Iterator[str]:
    """Yield only the packet header lines that can prove canonical identity.

    For the same-wave task_id exception, authoritative Task/Wave identity must
    come from the real top-level packet header: lines before the first section
    heading and outside fenced code blocks. Body prose and fenced examples are
    informational only and must not authorize routing leniency. The only
    heading allowed inside the authoritative window is an optional top-of-file
    document title; any later ATX or setext heading closes the header scan.
    """
    in_fence = False
    saw_document_title = False
    seen_nonblank_header_content = False
    lines = plan_content.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            index += 1
            continue
        if in_fence:
            index += 1
            continue
        next_stripped = lines[index + 1].strip() if index + 1 < len(lines) else ""
        if re.match(r"^#{1,6}\s", stripped):
            if saw_document_title or seen_nonblank_header_content:
                break
            saw_document_title = True
            seen_nonblank_header_content = True
            yield line
            index += 1
            continue
        if stripped and re.match(r"^(=+|-+)$", next_stripped):
            if saw_document_title or seen_nonblank_header_content:
                break
            saw_document_title = True
            seen_nonblank_header_content = True
            yield line
            yield lines[index + 1]
            index += 2
            continue
        yield line
        if stripped:
            seen_nonblank_header_content = True
        index += 1


def _extract_unique_canonical_plan_identity(plan_content: str) -> tuple[str, str] | None:
    """Return the packet's sole canonical Task/Wave pair, or fail closed."""
    if not plan_content:
        return None

    canonical_task_values: list[str] = []
    canonical_wave_values: list[str] = []
    for line in _iter_authoritative_plan_header_lines(plan_content):
        task_value, _ = _extract_plan_metadata_value(line, ("Task:",))
        if task_value is not None:
            canonical_task_values.append(task_value)
        wave_value, _ = _extract_plan_metadata_value(line, ("Wave ID:", "wave_id:"))
        if wave_value is not None:
            canonical_wave_values.append(wave_value)

    if len(canonical_task_values) != 1 or len(canonical_wave_values) != 1:
        return None
    task_id = canonical_task_values[0]
    wave_id = canonical_wave_values[0]
    if not task_id or not wave_id:
        return None
    return task_id, wave_id


def _extract_authoritative_plan_header_metadata(
    plan_content: str,
) -> tuple[list[str], list[str]]:
    """Return authoritative Task/Wave headers from the packet header only."""
    canonical_task_values: list[str] = []
    canonical_wave_values: list[str] = []
    for line in _iter_authoritative_plan_header_lines(plan_content):
        task_value, _ = _extract_plan_metadata_value(line, ("Task:",))
        if task_value is not None:
            canonical_task_values.append(task_value)
        wave_value, _ = _extract_plan_metadata_value(line, ("Wave ID:", "wave_id:"))
        if wave_value is not None:
            canonical_wave_values.append(wave_value)
    return canonical_task_values, canonical_wave_values


def _extract_authoritative_routed_retained_candidates(plan_content: str) -> list[str]:
    """Return top-level routed retained candidate identities from the packet header."""
    routed_candidates: list[str] = []
    for line in _iter_authoritative_plan_header_lines(plan_content):
        candidate_value, _ = _extract_plan_metadata_value(
            line,
            ("Routed retained candidate:", "routed_retained_candidate:"),
        )
        if candidate_value is not None:
            routed_candidates.append(candidate_value)
    return routed_candidates


def load_plan_packet(repo_root: Path, plan_path: str) -> dict[str, str]:
    """Load and parse key fields from a plan packet."""
    full_path = (repo_root / plan_path).resolve()
    if not full_path.is_relative_to(repo_root.resolve()):
        raise PhaseBExecutorError(f"Path traversal blocked: {plan_path}")
    if not full_path.exists():
        raise PhaseBExecutorError(f"Plan packet not found: {plan_path}")

    content = full_path.read_text(encoding="utf-8")
    result = {"path": plan_path, "content": content}

    # Phase-A-Lock resolution: packets may contain both a malformed stub
    # (e.g. "Phase-A-Lock: PLACEHOLDER" on line 1) and an implementer-added
    # canonical line (e.g. "Phase-A-Lock: LOCKED" on line 6). A naive
    # first-match reader returns PLACEHOLDER, breaking validate_inputs.
    #
    # To resolve safely, we distinguish CANONICAL lock lines (literal
    # "Phase-A-Lock:" at column 0 after optional whitespace trim) from
    # NARRATIVE lock lines (bullet/backtick/numbered forms that
    # _normalize_plan_metadata_line rewrites into canonical-looking text).
    # Narrative forms like "- `Phase-A-Lock: LOCKED`" or "1. `Phase-A-Lock:
    # LOCKED`" MUST NOT upgrade a canonical-UNLOCKED header to LOCKED, or
    # the Phase-B lock gate is weakened — any prose mentioning LOCKED in
    # the body would falsely satisfy validate_inputs.
    #
    # Rule: prefer-LOCKED applies only within canonical values. Narrative
    # values are used only as a fallback when no canonical value exists
    # (preserving the legacy markdown-bypass path tested by
    # test_markdown_bypass_lines_parse / test_late_markdown_bypass_lines_parse).
    canonical_lock_values: list[str] = []
    narrative_lock_values: list[str] = []
    canonical_task_values, canonical_wave_values = _extract_authoritative_plan_header_metadata(
        content
    )

    for line in content.splitlines():
        clean = _normalize_plan_metadata_line(line)
        stripped = line.strip()
        if stripped.startswith("Phase-A-Lock:"):
            canonical_lock_values.append(stripped.split(":", 1)[1].strip())
        elif clean.startswith("Phase-A-Lock:"):
            narrative_lock_values.append(clean.split(":", 1)[1].strip())
        if clean.startswith("Status:") and "status" not in result:
            result["status"] = clean.split(":", 1)[1].strip()
        if "founder_override" not in result:
            founder_override = _extract_founder_override_from_metadata_line(line)
            if founder_override:
                result["founder_override"] = founder_override
        if (
            clean.startswith("Unblocks wave id:") or clean.startswith("unblocks_wave_id:")
        ) and "unblocks_wave_id" not in result:
            result["unblocks_wave_id"] = clean.split(":", 1)[1].strip()
        if (
            clean.startswith("Unblocks runtime blocker:") or clean.startswith("unblocks_runtime_blocker:")
        ) and "unblocks_runtime_blocker" not in result:
            result["unblocks_runtime_blocker"] = clean.split(":", 1)[1].strip()

    # Resolve phase_a_lock: prefer canonical values over narrative values.
    # Within the chosen set, prefer LOCKED then ROUTING_RECORD_AUTHORITY,
    # falling back to first-match when neither is present.
    chosen_values = canonical_lock_values if canonical_lock_values else narrative_lock_values
    if chosen_values:
        if "LOCKED" in chosen_values:
            result["phase_a_lock"] = "LOCKED"
        elif "ROUTING_RECORD_AUTHORITY" in chosen_values:
            result["phase_a_lock"] = "ROUTING_RECORD_AUTHORITY"
        else:
            result["phase_a_lock"] = chosen_values[0]

    # Task/Wave identity is authoritative only when it appears in the real
    # packet header, before the first section heading and outside fenced code.
    # Later prose examples, grounding sections, or markdown bullets must not
    # silently become the packet's routing identity.
    if canonical_task_values:
        result["task_id"] = canonical_task_values[0]

    if canonical_wave_values:
        result["wave_id"] = canonical_wave_values[0]

    return result


_LOCKED_PACKET_EVIDENCE_COMMAND_RE = re.compile(
    # The validated Phase A value may itself contain shell command-substitution
    # backticks.  Keep this capture greedy so the final backtick is treated as
    # the renderer's closing delimiter and any interior backticks are preserved.
    r"^[ \t]*-[ \t]+evidence_command:[ \t]*`(?P<value>[^\r\n]+)`[ \t]*$"
)


def _resolve_locked_l4_enabler_packet_evidence_command(
    plan: dict[str, Any],
    *,
    wave_id: str,
    wave_class: str,
) -> str | None:
    """Return one exact builder-authored command from an eligible locked packet.

    The native packet renderer emits the command as one canonical Validation
    gates list item. Only a locked, same-wave L4_ENABLER packet may override
    Phase B's legacy changed-test inference. Multiple distinct authored values
    are conflicting authority and fail closed before implementation begins.
    """
    if wave_class != "L4_ENABLER" or plan.get("phase_a_lock") != "LOCKED":
        return None

    content = str(plan.get("content") or "")
    canonical_identity = _extract_unique_canonical_plan_identity(content)
    if canonical_identity is None:
        return None
    _task_id, packet_wave_id = canonical_identity
    if normalize_wave_id(packet_wave_id) != normalize_wave_id(wave_id):
        return None

    commands = {
        match.group("value")
        for line in content.splitlines()
        if (match := _LOCKED_PACKET_EVIDENCE_COMMAND_RE.fullmatch(line)) is not None
    }
    if len(commands) > 1:
        raise PhaseBExecutorError(
            "Locked same-wave L4_ENABLER packet has conflicting explicit "
            f"evidence_command values: {plan.get('path') or wave_id}"
        )
    return next(iter(commands)) if commands else None


def _matches_explicit_same_wave_task_id_exception(
    routing_record: dict[str, Any],
    plan: dict[str, str],
) -> bool:
    """Allow one explicit same-wave mismatch class for the recovery follow-up.

    This remains fail-closed: the only admitted mismatch is the current
    [PIPELINE-RECOVERY] routing anchor paired with a same-wave plan whose
    `Task:` field mirrors that packet's explicit `Wave ID:` and whose path is
    the tracked packet named in the routing record.
    """
    routing_task_id = str(routing_record.get("task_id", "")).strip()
    if routing_task_id != "[PIPELINE-RECOVERY]":
        return False

    canonical_identity = _extract_unique_canonical_plan_identity(
        str(plan.get("content", ""))
    )
    if canonical_identity is None:
        return False
    plan_task_id, plan_wave_id = canonical_identity
    plan_path = str(plan.get("path", "")).strip()
    routing_wave_id = str(
        routing_record.get("wave_name") or routing_record.get("wave_id") or ""
    ).strip()
    if not (plan_task_id and plan_wave_id and plan_path and routing_wave_id):
        return False
    if plan_task_id != plan_wave_id:
        return False
    if normalize_wave_id(plan_wave_id) != normalize_wave_id(routing_wave_id):
        return False

    candidates = routing_record.get("next_candidates")
    if not isinstance(candidates, list):
        return False
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("bounded") is not True:
            continue
        tracked_packet = str(candidate.get("tracked_packet", "")).strip()
        candidate_wave_id = str(candidate.get("candidate", "")).strip()
        if tracked_packet != plan_path:
            continue
        if candidate_wave_id and (
            normalize_wave_id(candidate_wave_id) != normalize_wave_id(plan_wave_id)
        ):
            return False
        return True
    return False


def _is_tracked_pipeline_recovery_packet(
    routing_record: dict[str, Any],
    plan: dict[str, str],
) -> bool:
    """Return True when the plan is the tracked [PIPELINE-RECOVERY] packet."""
    routing_task_id = str(routing_record.get("task_id", "")).strip()
    if routing_task_id != "[PIPELINE-RECOVERY]":
        return False

    plan_path = str(plan.get("path", "")).strip()
    if not plan_path:
        return False

    candidates = routing_record.get("next_candidates")
    if not isinstance(candidates, list):
        return False
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        tracked_packet = str(candidate.get("tracked_packet", "")).strip()
        if tracked_packet == plan_path:
            return True
    return False


def _phase_b_task_id(routing_record: dict[str, Any], plan: dict[str, Any]) -> str:
    return str(
        routing_record.get("task_id")
        or plan.get("task_id")
        or "[PIPELINE-AGENT-PAGER]"
    ).strip()


def _phase_b_pager_route(routing_record: dict[str, Any]) -> str | None:
    route = str(routing_record.get("pager_route") or "").strip()
    return route or None


def _emit_phase_b_event(
    repo_root: Path,
    *,
    routing_record: dict[str, Any],
    plan: dict[str, Any],
    plan_path: str,
    event_type: str,
    state: str,
    transition_key: str,
    summary: str,
    artifact_paths: dict[str, str] | None = None,
) -> dict[str, Any]:
    # Derive wave_id with a 3-tier fallback so a missing routing_record
    # (e.g. BOOTSTRAP_PHASE_B_EXCEPTION synthetic routing) or a packet
    # without an explicit `wave_id:` field does not crash phase_b's pager
    # emit at pipeline_agent_pager.py:347. Priority: plan.wave_id →
    # routing_record.wave_name → plan filename stem → "phase_b_unknown_wave".
    # The pager still requires a non-empty wave_id, so the final fallback
    # guarantees emit never raises on missing identity.
    # Bot P2 fix (2026-04-17, PR #791 follow-up): coerce each fallback
    # source to str() BEFORE calling .strip(). plan.get("wave_id") and
    # routing_record.get("wave_name") come from untyped JSON and may be
    # int / float / bool / None. Calling .strip() on a non-str raises
    # AttributeError and crashes phase_b's pager emit, defeating the
    # entire purpose of this fallback chain.
    derived_wave_id = (
        str(plan.get("wave_id") or "").strip()
        or str(routing_record.get("wave_name") or "").strip()
    )
    if not derived_wave_id and plan_path:
        derived_wave_id = Path(str(plan_path)).stem.strip()
    if not derived_wave_id:
        derived_wave_id = "phase_b_unknown_wave"
    return emit_pipeline_agent_event(
        repo_root,
        bus_dir=_active_bus_dir(),
        event_type=event_type,
        wave_id=derived_wave_id,
        task_id=_phase_b_task_id(routing_record, plan),
        plan_path=plan_path,
        phase="phase_b",
        state=state,
        transition_key=transition_key,
        summary=summary,
        reason=summary,
        artifact_paths=artifact_paths,
        route=_phase_b_pager_route(routing_record),
    )


def _phase_b_review_transition_key(round_num: int, bridge_job_id: str) -> str:
    return str(bridge_job_id or "").strip() or f"phase-b-r{round_num}"


def _phase_b_transition_key(bridge_job_id: str, state: str) -> str:
    bridge_job_text = str(bridge_job_id or "").strip() or "phase-b"
    return f"{bridge_job_text}:{state}"


def _phase_b_reentry_implementer_transition_key(
    reentry_round: int,
    *,
    source_key: str,
    state: str,
) -> str:
    source_text = str(source_key or "").strip() or "supervisor"
    return _phase_b_transition_key(
        f"reentry-round-{reentry_round}:{source_text}",
        state,
    )


def _phase_b_hard_fail_transition_key(
    repo_root: Path,
    *,
    state: str,
    changed_files: list[str],
    reentry: bool = False,
) -> str:
    scope_fingerprint = _bridge_scope_fingerprint(repo_root, changed_files)
    prefix = "phase-b-reentry" if reentry else "phase-b"
    return f"{prefix}:{state}:{scope_fingerprint}"


def _emit_phase_b_hard_fail(
    repo_root: Path,
    *,
    routing_record: dict[str, Any],
    plan: dict[str, Any],
    plan_path: str,
    state: str,
    changed_files: list[str],
    summary: str,
    reentry: bool = False,
) -> dict[str, Any]:
    return _emit_phase_b_event(
        repo_root,
        routing_record=routing_record,
        plan=plan,
        plan_path=plan_path,
        event_type="pipeline_hard_fail",
        state=state,
        transition_key=_phase_b_hard_fail_transition_key(
            repo_root,
            state=state,
            changed_files=changed_files,
            reentry=reentry,
        ),
        summary=summary,
    )


def _emit_phase_b_pytest_failure(
    repo_root: Path,
    *,
    routing_record: dict[str, Any],
    plan: dict[str, Any],
    plan_path: str,
    state: str,
    source_key: str,
    changed_files: list[str],
    test_files: list[str],
    summary: str,
    reentry: bool = False,
) -> None:
    artifact_paths = {"test_files": ",".join(test_files)}
    _emit_phase_b_event(
        repo_root,
        routing_record=routing_record,
        plan=plan,
        plan_path=plan_path,
        event_type="phase_b_final_verdict",
        state=state,
        transition_key=_phase_b_transition_key(source_key, state),
        summary=summary,
        artifact_paths=artifact_paths,
    )
    _emit_phase_b_hard_fail(
        repo_root,
        routing_record=routing_record,
        plan=plan,
        plan_path=plan_path,
        state=state,
        changed_files=changed_files,
        summary=summary,
        reentry=reentry,
    )


_FOUNDER_OVERRIDE_TOKEN_RE = re.compile(r"FOUNDER_OVERRIDE:\s*(\S+)")
_FOUNDER_OVERRIDE_METADATA_PREFIXES = (
    "founder override:",
    "founder_override:",
    "founder override token:",
    "founder_override_token:",
    "wave-bound authorization:",
)


def _extract_founder_override_from_metadata_line(line: str) -> str:
    clean = _normalize_plan_metadata_line(line)
    lowered = clean.lower()
    if clean.startswith("FOUNDER_OVERRIDE:"):
        token = clean.split(":", 1)[1].strip()
    elif clean.startswith("`FOUNDER_OVERRIDE:"):
        token = clean.split(":", 1)[1].strip()
    elif lowered.startswith(_FOUNDER_OVERRIDE_METADATA_PREFIXES):
        match = _FOUNDER_OVERRIDE_TOKEN_RE.search(clean)
        if not match:
            return ""
        token = match.group(1).strip()
    else:
        return ""
    return token.split()[0].strip().strip("`").rstrip("`.,;)")


def _extract_founder_override(plan_content: str) -> str:
    """Read an optional canonical founder override token from the plan text."""
    if not plan_content:
        return ""
    for line in plan_content.splitlines():
        founder_override = _extract_founder_override_from_metadata_line(line)
        if founder_override:
            return founder_override
    return ""


def _extract_founder_override_candidates(plan_content: str) -> list[str]:
    """Return founder override tokens in packet order, stripped to bare IDs."""
    candidates: list[str] = []
    if not plan_content:
        return candidates
    for line in plan_content.splitlines():
        founder_override = _extract_founder_override_from_metadata_line(line)
        if founder_override:
            candidates.append(founder_override)
    return candidates


def _bare_founder_override_token(raw_token: str) -> str:
    token = str(raw_token or "").strip()
    if token.startswith("FOUNDER_OVERRIDE:"):
        token = token.split(":", 1)[1].strip()
    if not token:
        return ""
    return token.split()[0].strip().strip("`").rstrip("`.,;)")


def _derive_phase_b_founder_override(
    *,
    plan_content: str,
    wave_id: str,
    wave_class: str,
    explicit_founder_override: str = "",
) -> str:
    """Prefer the same-wave override when the locked packet authorizes one."""
    normalized_wave_id = normalize_wave_id(wave_id)
    candidates = [
        token
        for token in [
            _bare_founder_override_token(explicit_founder_override),
            *_extract_founder_override_candidates(plan_content),
        ]
        if token
    ]
    for token in candidates:
        if normalize_wave_id(token) == normalized_wave_id:
            return token

    authorized = _extract_authorized_control_surface_founder_override(
        plan_content,
        wave_id=wave_id,
        wave_class=wave_class,
    )
    if authorized:
        return authorized
    return candidates[0] if candidates else ""


def _extract_founder_override_from_tracker_note(tracker_note_text: str) -> str:
    """Return a prefixed founder override token from rendered tracker text."""
    if not tracker_note_text:
        return ""
    match = re.search(r"FOUNDER_OVERRIDE:\s*(\S+)", tracker_note_text)
    if not match:
        return ""
    bare_token = match.group(1).strip().rstrip("`.,;")
    return f"FOUNDER_OVERRIDE:{bare_token}" if bare_token else ""


def _supervisor_package_founder_override_token(raw_token: str, *, wave_class: str) -> str:
    """Return an override token only for wave classes allowed by supervisor schema."""
    token = str(raw_token or "").strip()
    if not token:
        return ""
    if str(wave_class or "").strip() not in _SUPERVISOR_OVERRIDE_WAVE_CLASSES:
        return ""
    if not token.startswith("FOUNDER_OVERRIDE:"):
        token = f"FOUNDER_OVERRIDE:{token}"
    return token


_CONTROL_SURFACE_TOKEN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])control-surface(?![A-Za-z0-9_-])"
)
_NEGATED_CONTROL_SURFACE_RE = re.compile(
    r"(?i)\b(?:anti|no|non|not|without)[-\s]+control-surface\b"
)
_AUTHORIZED_CONTROL_SURFACE_L4_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])authorized\s+control-surface\s+l4[_ -]?enabler"
    r"(?![A-Za-z0-9_-])"
)
_STANDING_PIPELINE_BUG_FIX_AUTHORIZATION_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])standing pipeline-bug-fix authorization(?![A-Za-z0-9_-])"
)
_NEGATED_AUTHORIZATION_RE = re.compile(
    r"(?i)\b(?:authorization\s+(?:is\s+)?(?:denied|not|rejected|revoked)|"
    r"denied|not\s+(?:authorized|approved|granted)|no\s+(?:standing\s+pipeline-bug-fix\s+)?"
    r"authorization|rejected|revoked|without\s+authorization)\b"
)


def _extract_authorized_control_surface_founder_override(
    plan_content: str,
    *,
    wave_id: str,
    wave_class: str,
) -> str:
    """Derive same-wave override only from explicit control-surface authority."""
    if str(wave_class or "").strip() not in _SUPERVISOR_OVERRIDE_WAVE_CLASSES:
        return ""
    normalized_wave_id = normalize_wave_id(wave_id)
    if not plan_content or not normalized_wave_id:
        return ""

    has_control_surface_lane = False
    has_authorization = False
    for raw_line in _iter_authoritative_plan_header_lines(plan_content):
        clean = raw_line.strip()
        if _NEGATED_AUTHORIZATION_RE.search(clean):
            return ""
        if clean.lower().startswith("lane:"):
            lane = clean.split(":", 1)[1]
            if (
                _CONTROL_SURFACE_TOKEN_RE.search(lane)
                and not _NEGATED_CONTROL_SURFACE_RE.search(lane)
            ):
                has_control_surface_lane = True
        if clean.lower().startswith(("authorization:", "founder authorization:", "authority:")):
            auth = clean.split(":", 1)[1]
            if (
                _STANDING_PIPELINE_BUG_FIX_AUTHORIZATION_RE.search(auth)
                or _AUTHORIZED_CONTROL_SURFACE_L4_RE.search(auth)
            ):
                has_authorization = True

    if has_control_surface_lane and has_authorization:
        return normalized_wave_id
    return ""


def _extract_maintenance_bypass_fields(plan_content: str) -> tuple[str, str]:
    """Read optional consecutive-maintenance bypass fields from the plan text."""
    if not plan_content:
        return "", ""
    unblocks_wave_id = ""
    unblocks_runtime_blocker = ""
    for line in plan_content.splitlines():
        clean = _normalize_plan_metadata_line(line)
        if (
            clean.startswith("Unblocks wave id:") or clean.startswith("unblocks_wave_id:")
        ) and not unblocks_wave_id:
            unblocks_wave_id = clean.split(":", 1)[1].strip().strip("`")
        if (
            clean.startswith("Unblocks runtime blocker:")
            or clean.startswith("unblocks_runtime_blocker:")
        ) and not unblocks_runtime_blocker:
            unblocks_runtime_blocker = clean.split(":", 1)[1].strip().strip("`")
        if unblocks_wave_id and unblocks_runtime_blocker:
            return unblocks_wave_id, unblocks_runtime_blocker
    return "", ""


def validate_inputs(
    routing_record: dict[str, Any],
    plan: dict[str, str],
) -> None:
    """Validate inputs before proceeding with Phase B.

    Raises PhaseBExecutorError on invalid routing token or unlocked plan.
    Callers holding BOOTSTRAP_PHASE_B_EXCEPTION may catch and override.
    """
    errors: list[str] = []

    # Routing decision must be ROUTE_PHASE_B
    decision = routing_record.get("decision", "")
    if decision != "ROUTE_PHASE_B":
        errors.append(f"Expected ROUTE_PHASE_B, got {decision}")

    # Plan must be locked (or ROUTING_RECORD_AUTHORITY for planless mode)
    lock = plan.get("phase_a_lock", "")
    if lock not in ("LOCKED", "ROUTING_RECORD_AUTHORITY"):
        errors.append(f"Plan Phase-A-Lock must be LOCKED (or ROUTING_RECORD_AUTHORITY for planless), got {lock}")

    plan_task_id = str(plan.get("task_id", "")).strip()
    routing_task_id = str(routing_record.get("task_id", "")).strip()
    same_wave_exception = _matches_explicit_same_wave_task_id_exception(
        routing_record, plan
    )
    canonical_task_values, canonical_wave_values = _extract_authoritative_plan_header_metadata(
        str(plan.get("content", ""))
    )
    duplicate_authoritative_identity_fields: list[str] = []
    if len(canonical_task_values) > 1:
        duplicate_authoritative_identity_fields.append("Task")
    if len(canonical_wave_values) > 1:
        duplicate_authoritative_identity_fields.append("Wave ID")
    tracked_pipeline_recovery_packet = _is_tracked_pipeline_recovery_packet(
        routing_record, plan
    )
    tracked_pipeline_recovery_identity_error = ""
    tracked_pipeline_recovery_identity_message = (
        "Tracked [PIPELINE-RECOVERY] packet is missing authoritative "
        "Task/Wave header identity required to prove any same-wave "
        f"task_id exception against routing task_id {routing_task_id}"
    )
    duplicate_authoritative_identity_error = ""
    if duplicate_authoritative_identity_fields:
        duplicate_authoritative_identity_error = (
            "Plan contains duplicate authoritative identity headers: "
            f"{', '.join(duplicate_authoritative_identity_fields)}"
        )
    if tracked_pipeline_recovery_packet:
        if duplicate_authoritative_identity_fields:
            tracked_pipeline_recovery_identity_error = (
                tracked_pipeline_recovery_identity_message
            )
    elif duplicate_authoritative_identity_error:
        errors.append(duplicate_authoritative_identity_error)
    if (
        routing_task_id
        and lock != "ROUTING_RECORD_AUTHORITY"
        and not plan_task_id
        and not same_wave_exception
    ):
        if tracked_pipeline_recovery_packet:
            tracked_pipeline_recovery_identity_error = (
                tracked_pipeline_recovery_identity_error
                or tracked_pipeline_recovery_identity_message
            )
        else:
            errors.append(
                "Plan is missing authoritative Task header required to match "
                f"routing task_id {routing_task_id}"
            )
    if tracked_pipeline_recovery_identity_error:
        errors.append(tracked_pipeline_recovery_identity_error)
    if (
        plan_task_id
        and routing_task_id
        and plan_task_id != routing_task_id
        and not same_wave_exception
    ):
        errors.append(
            f"Plan task_id {plan_task_id} does not match routing task_id {routing_task_id}"
        )
    if errors:
        raise PhaseBExecutorError(
            f"validate_inputs fatal: {'; '.join(errors)}"
        )


def _parse_ps_time_seconds(value: str) -> float:
    """Parse `ps` TIME output into seconds."""
    text = value.strip()
    if not text:
        return 0.0
    days = 0
    if "-" in text:
        day_text, text = text.split("-", 1)
        try:
            days = int(day_text)
        except ValueError:
            return 0.0
    parts = text.split(":")
    try:
        seconds = float(parts[-1])
    except (IndexError, ValueError):
        return 0.0
    minutes = int(parts[-2]) if len(parts) >= 2 else 0
    hours = int(parts[-3]) if len(parts) >= 3 else 0
    return (days * 86400) + (hours * 3600) + (minutes * 60) + seconds


def _bridge_process_snapshot(root_pid: int, repo_root: Path) -> tuple[tuple[int, ...], tuple[tuple[int, float], ...]]:
    """Return descendant PID list and CPU-time fingerprint for a bridge subprocess tree."""
    if root_pid <= 0:
        return (), ()
    try:
        os.kill(root_pid, 0)
    except (ProcessLookupError, PermissionError):
        return (), ()

    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,time="],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
    except (PermissionError, OSError, subprocess.CalledProcessError):
        return (), ()

    children_by_parent: dict[int, set[int]] = {}
    cpu_by_pid: dict[int, float] = {}
    for raw in proc.stdout.splitlines():
        parts = raw.split(None, 2)
        if len(parts) != 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        children_by_parent.setdefault(ppid, set()).add(pid)
        cpu_by_pid[pid] = _parse_ps_time_seconds(parts[2])

    descendants: set[int] = set()
    stack = list(children_by_parent.get(root_pid, set()))
    while stack:
        pid = stack.pop()
        if pid in descendants:
            continue
        descendants.add(pid)
        stack.extend(children_by_parent.get(pid, set()))

    tracked = {root_pid, *descendants}
    cpu_fingerprint = tuple(
        sorted((pid, cpu_by_pid.get(pid, 0.0)) for pid in tracked)
    )
    return tuple(sorted(descendants)), cpu_fingerprint


def _bridge_owned_processes(repo_root: Path, ownership_token: str) -> tuple[int, ...]:
    """Find inherited bridge ownership even after setsid and root reparenting.

    The per-invocation marker is installed before launch, so this reconciliation
    needs no earlier live-parent snapshot. It covers environment-inheriting
    descendants; it is not containment of processes that discard the marker.
    """
    try:
        proc = subprocess.run(
            ["ps", "axeww", "-o", "pid=,command="],
            cwd=repo_root,
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
            timeout=5,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        # Preserve the existing graph/recorded-child cleanup when ps is unavailable.
        return ()

    marker = f"{BRIDGE_PROCESS_OWNER_ENV}={ownership_token}"
    owned_pids: set[int] = set()
    for line in proc.stdout.splitlines():
        fields = line.split(None, 1)
        if len(fields) != 2 or marker not in fields[1].split():
            continue
        try:
            pid = int(fields[0])
        except ValueError:
            continue
        if pid > 0:
            owned_pids.add(pid)
    return tuple(sorted(owned_pids))


def _bridge_file_fingerprint(path: Path) -> tuple[bool, int, int | None]:
    if not path.exists():
        return (False, 0, None)
    stat = path.stat()
    return (True, stat.st_size, stat.st_mtime_ns)


def _bridge_artifact_fingerprint(
    repo_root: Path,
    job_id: str,
    stdout_path: Path,
    stderr_path: Path,
) -> tuple[Any, ...]:
    rendered_path = agent_bus_path(repo_root, _active_bus_dir(), "rendered", f"{job_id}.md")
    raw_dir = agent_bus_path(repo_root, _active_bus_dir(), "raw", job_id)
    raw_files: tuple[tuple[str, tuple[bool, int, int | None]], ...] = ()
    if raw_dir.exists():
        raw_files = tuple(
            sorted(
                (path.name, _bridge_file_fingerprint(path))
                for path in raw_dir.iterdir()
                if path.is_file()
            )
        )
    return (
        _bridge_file_fingerprint(stdout_path),
        _bridge_file_fingerprint(stderr_path),
        _bridge_file_fingerprint(rendered_path),
        raw_files,
    )


def _bridge_progress_snapshot(
    repo_root: Path,
    job_id: str,
    root_pid: int,
    stdout_path: Path,
    stderr_path: Path,
) -> dict[str, Any]:
    child_pids, cpu_fingerprint = _bridge_process_snapshot(root_pid, repo_root)
    return {
        "child_pids": child_pids,
        "cpu_fingerprint": cpu_fingerprint,
        "artifact_fingerprint": _bridge_artifact_fingerprint(
            repo_root, job_id, stdout_path, stderr_path
        ),
    }


def _signal_process_group_or_pid(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
        return
    except (OSError, ProcessLookupError):
        pass
    try:
        os.kill(pid, sig)
    except (OSError, ProcessLookupError):
        pass


def _pid_is_live(pid: int) -> bool:
    if pid <= 0:
        return False
    # ``kill(pid, 0)`` also succeeds for zombies.  Detached bridge children can
    # be reparented to a PID 1 that does not reap promptly, so treat Linux's
    # terminal process states as exited instead of waiting out cleanup timeouts.
    try:
        proc_stat = (Path("/proc") / str(pid) / "stat").read_bytes()
    except OSError:
        # /proc is not portable and may be hidden; retain the kill(0) fallback.
        pass
    else:
        stat_tail = proc_stat.rpartition(b")")[2]
        stat_fields = stat_tail.split()
        if stat_fields and stat_fields[0] in {b"Z", b"X", b"x"}:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _reap_pid_if_child(pid: int) -> None:
    if pid <= 0:
        return
    try:
        while True:
            reaped_pid, _status = os.waitpid(pid, os.WNOHANG)
            if reaped_pid == 0:
                return
            if reaped_pid == pid:
                return
    except ChildProcessError:
        return
    except OSError:
        return


def _live_recorded_bridge_children(child_pids: tuple[int, ...]) -> tuple[int, ...]:
    live: list[int] = []
    for child_pid in child_pids:
        _reap_pid_if_child(child_pid)
        if _pid_is_live(child_pid):
            live.append(child_pid)
    return tuple(live)


def _wait_for_bridge_subprocess_exit(
    proc: subprocess.Popen[str],
    child_pids: tuple[int, ...],
    *,
    deadline: float,
) -> bool:
    while time.monotonic() < deadline:
        proc_done = proc.poll() is not None
        live_children = _live_recorded_bridge_children(child_pids)
        if proc_done and not live_children:
            return True
        time.sleep(0.1)
    return proc.poll() is not None and not _live_recorded_bridge_children(child_pids)


def _terminate_bridge_subprocess(
    proc: subprocess.Popen[str],
    *,
    child_pids: tuple[int, ...] = (),
) -> None:
    """Terminate a bridge subprocess, including detached adapter children."""
    try:
        pgid = os.getpgid(proc.pid)
    except (OSError, ProcessLookupError):
        pgid = None

    detached_child_pids = tuple(
        sorted({pid for pid in child_pids if pid > 0 and pid != proc.pid})
    )
    for child_pid in detached_child_pids:
        _signal_process_group_or_pid(child_pid, signal.SIGTERM)

    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except (OSError, ProcessLookupError):
        pass

    if _wait_for_bridge_subprocess_exit(
        proc,
        detached_child_pids,
        deadline=time.monotonic() + 2.0,
    ):
        return

    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass
    for child_pid in _live_recorded_bridge_children(detached_child_pids):
        _signal_process_group_or_pid(child_pid, signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    _wait_for_bridge_subprocess_exit(
        proc,
        detached_child_pids,
        deadline=time.monotonic() + 5.0,
    )


def _run_bridge_review_subprocess(
    repo_root: Path,
    cmd: list[str],
    *,
    job_id: str,
    timeout: int,
    verbose: bool,
    env: dict[str, str] | None = None,
    on_started: Callable[[], None] | None = None,
    on_result: Callable[[dict[str, Any]], None] | None = None,
    poll_interval: float = BRIDGE_REVIEW_POLL_INTERVAL,
    stale_timeout: float = BRIDGE_REVIEW_STALE_TIMEOUT,
    aggregation_hang_timeout: float = BRIDGE_REVIEW_AGGREGATION_HANG_TIMEOUT,
) -> dict[str, Any]:
    """Run bridge review with active stale/aggregation monitoring."""
    scratch_dir = repo_root / ".scratch"
    scratch_dir.mkdir(exist_ok=True)
    run_id = job_id or uuid.uuid4().hex[:8]
    stdout_path = scratch_dir / f"phase_b_bridge_{run_id}.stdout.log"
    stderr_path = scratch_dir / f"phase_b_bridge_{run_id}.stderr.log"
    poll_sleep = min(BRIDGE_REVIEW_POLL_SLEEP, poll_interval)
    ownership_token = uuid.uuid4().hex
    bridge_env = dict(os.environ if env is None else env)
    bridge_env[BRIDGE_PROCESS_OWNER_ENV] = ownership_token

    with stdout_path.open("w", encoding="utf-8") as stdout_handle, \
            stderr_path.open("w", encoding="utf-8") as stderr_handle:
        proc = subprocess.Popen(
            cmd,
            cwd=repo_root,
            stdout=stdout_handle,
            stderr=stderr_handle,
            text=True,
            env=bridge_env,
            start_new_session=True,
        )
        last_child_pids: tuple[int, ...] = ()

        def _cleanup_bridge(child_pids: tuple[int, ...]) -> None:
            owned_pids = set(child_pids).union(
                last_child_pids, _bridge_owned_processes(repo_root, ownership_token)
            )
            owned_pids.discard(proc.pid)
            _terminate_bridge_subprocess(proc, child_pids=tuple(sorted(owned_pids)))

        try:
            if on_started is not None:
                on_started()

            def _read_logs() -> tuple[str, str]:
                stdout_handle.flush()
                stderr_handle.flush()
                return (
                    stdout_path.read_text(encoding="utf-8"),
                    stderr_path.read_text(encoding="utf-8"),
                )

            last_snapshot = _bridge_progress_snapshot(
                repo_root, job_id, proc.pid, stdout_path, stderr_path
            )
            last_child_pids = tuple(last_snapshot.get("child_pids") or ())
            last_progress_at = time.monotonic()
            start_time = last_progress_at
            last_heartbeat_at = 0.0

            while True:
                snapshot = _bridge_progress_snapshot(
                    repo_root, job_id, proc.pid, stdout_path, stderr_path
                )
                current_child_pids = tuple(snapshot.get("child_pids") or ())
                # Only a root known live after this snapshot may advance PID authority.
                exit_code = proc.poll()
                if exit_code is None:
                    last_child_pids = current_child_pids
                now = time.monotonic()
                if snapshot != last_snapshot:
                    last_progress_at = now
                idle_for = now - last_progress_at

                if verbose and (now - last_heartbeat_at >= poll_interval):
                    stderr_bytes = snapshot["artifact_fingerprint"][1][1]
                    print(
                        "[phase-b] Bridge heartbeat: "
                        f"job={job_id} pid={proc.pid} child_pids={list(snapshot['child_pids'])} "
                        f"idle_seconds={idle_for:.1f} stderr_bytes={stderr_bytes}",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_heartbeat_at = now

                if exit_code is not None:
                    stdout_size, _ = artifact_size_mtime_ns(stdout_path)
                    stderr_size, _ = artifact_size_mtime_ns(stderr_path)
                    if on_result is not None:
                        # Freeze the root-exit byte boundary before descendant
                        # cleanup or truncation can fail or append late output.
                        with stdout_path.open("rb") as handle:
                            received_stdout = handle.read(stdout_size).decode("utf-8")
                        with stderr_path.open("rb") as handle:
                            received_stderr = handle.read(stderr_size).decode("utf-8")
                        on_result({
                            "exit_code": exit_code, "stdout": received_stdout,
                            "stderr": received_stderr,
                            "stdout_path": str(stdout_path.relative_to(repo_root)),
                            "stderr_path": str(stderr_path.relative_to(repo_root)),
                        })
                    _cleanup_bridge(current_child_pids)
                    os.truncate(stdout_path, stdout_size)
                    os.truncate(stderr_path, stderr_size)
                    stdout, stderr = _read_logs()
                    return {
                        "exit_code": exit_code,
                        "stdout": stdout,
                        "stderr": stderr,
                        "stdout_path": str(stdout_path.relative_to(repo_root)),
                        "stderr_path": str(stderr_path.relative_to(repo_root)),
                    }

                if not snapshot["child_pids"] and idle_for >= aggregation_hang_timeout:
                    _cleanup_bridge(snapshot["child_pids"])
                    stdout, stderr = _read_logs()
                    return {
                        "exit_code": -3,
                        "stdout": stdout,
                        "stderr": (
                            f"Bridge review aggregation hang after {idle_for:.1f}s "
                            f"(job_id={job_id}, stdout_log={stdout_path.name}, stderr_log={stderr_path.name}).\n"
                            f"{stderr}"
                        ).strip(),
                        "stdout_path": str(stdout_path.relative_to(repo_root)),
                        "stderr_path": str(stderr_path.relative_to(repo_root)),
                    }

                if idle_for >= stale_timeout:
                    _cleanup_bridge(snapshot["child_pids"])
                    stdout, stderr = _read_logs()
                    return {
                        "exit_code": -2,
                        "stdout": stdout,
                        "stderr": (
                            f"Bridge review stale after {idle_for:.1f}s "
                            f"(job_id={job_id}, child_pids={list(snapshot['child_pids'])}, "
                            f"stdout_log={stdout_path.name}, stderr_log={stderr_path.name}).\n"
                            f"{stderr}"
                        ).strip(),
                        "stdout_path": str(stdout_path.relative_to(repo_root)),
                        "stderr_path": str(stderr_path.relative_to(repo_root)),
                    }

                if now - start_time >= timeout:
                    _cleanup_bridge(snapshot["child_pids"])
                    stdout, stderr = _read_logs()
                    return {
                        "exit_code": -1,
                        "stdout": stdout,
                        "stderr": (
                            f"Bridge review timed out after {timeout}s "
                            f"(job_id={job_id}, stdout_log={stdout_path.name}, stderr_log={stderr_path.name}).\n"
                            f"{stderr}"
                        ).strip(),
                        "stdout_path": str(stdout_path.relative_to(repo_root)),
                        "stderr_path": str(stderr_path.relative_to(repo_root)),
                    }

                last_snapshot = snapshot
                time.sleep(poll_sleep)
        except BaseException:
            cleanup_child_pids = set(last_child_pids)
            try:
                cleanup_snapshot = _bridge_progress_snapshot(
                    repo_root,
                    job_id,
                    proc.pid,
                    stdout_path,
                    stderr_path,
                )
                cleanup_child_pids.update(cleanup_snapshot.get("child_pids") or ())
            except BaseException:
                pass
            _cleanup_bridge(tuple(sorted(pid for pid in cleanup_child_pids if pid)))
            raise


def _bridge_terminal_failure_fields(
    bridge_result: dict[str, Any], job_id: str,
) -> dict[str, Any]:
    """Bind opaque terminal evidence only on an already-failed review path."""
    exit_code = bridge_result.get("exit_code")
    if type(exit_code) is not int or exit_code in (0, -1, -2, -3):
        return {}
    if not isinstance(job_id, str) or not job_id.strip() or bridge_result.get("job_id") != job_id:
        return {}
    stderr = bridge_result.get("stderr")
    if not isinstance(stderr, str):
        return {}
    # Use physical stream lines: Unicode separators may be opaque JSON values.
    final_line = next((line for line in reversed(stderr.split("\n")) if line.strip()), "")
    try:
        terminal = json.loads(final_line)
    except (ValueError, RecursionError):
        return {}
    if (
        not isinstance(terminal, dict)
        or terminal.get("agent_role") != "reviewer"
        or terminal.get("job_id") != job_id
        or any(
            not isinstance(terminal.get(field), str) or not terminal[field].strip()
            for field in ("error_code", "terminal_decision")
        )
    ):
        return {}
    return {
        "bridge_terminal_result": terminal,
        "bridge_exit_code": exit_code,
        "bridge_job_id": job_id,
        "bridge_stdout_path": bridge_result["stdout_path"],
        "bridge_stderr_path": bridge_result["stderr_path"],
    }


def run_bridge_review(
    repo_root: Path,
    task_summary: str,
    *,
    job_id: str | None = None,
    reader_agent: str | None = None,
    verbose: bool = False,
    timeout: int = 1200,
    on_started: Callable[[], None] | None = None,
    on_result: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run bridge_supervisor.py review and return the result.

    If job_id is provided, it's passed to bridge_supervisor so the rendered
    output is written to a deterministic path under the active bus rendered
    directory.
    The decision is parsed from stdout (bridge_supervisor prints it).
    """
    config = load_executor_config(repo_root)
    reader = (
        reader_agent
        if reader_agent is not None
        else config.get("backends", {}).get(
            "phase_b_executor",
            DEFAULT_EXECUTOR_CONFIG["backends"]["phase_b_executor"],
        )
    )
    if not isinstance(reader, str) or not reader.strip():
        raise PhaseBExecutorError(
            f"Invalid bridge reader {reader!r} for phase_b; expected non-empty string"
        )
    reader = reader.strip()
    reviewer = _resolve_bridge_reviewer(config, "phase_b")
    bridge_turn_timeout = _resolve_bridge_turn_timeout(config, "phase_b", default=300.0)

    # Write task file
    scratch_dir = repo_root / ".scratch"
    scratch_dir.mkdir(exist_ok=True)
    task_path = scratch_dir / "phase_b_bridge_task.md"
    task_path.write_text(task_summary, encoding="utf-8")

    bridge_script = repo_root / "tools" / "agents" / "bridge_supervisor.py"
    active_bus_dir = _active_bus_dir()
    cmd = [sys.executable, str(bridge_script)]
    if active_bus_dir is not None:
        cmd.extend(["--bus-dir", str(active_bus_dir)])
    cmd.extend([
        "review",
        "--task-file", str(task_path),
        "--summary", "Phase B implementation review",
        "--reader", reader,
        "--reviewer", reviewer,
    ])
    if job_id:
        cmd.extend(["--job-id", job_id])
    if verbose:
        cmd.append("-v")

    def bind_result(result: dict[str, Any]) -> dict[str, Any]:
        decision = _parse_bridge_decision(result["stdout"])
        return {**result, "decision": decision, "job_id": job_id or ""}

    result = _run_bridge_review_subprocess(
        repo_root,
        cmd,
        job_id=job_id or "",
        timeout=timeout,
        verbose=verbose,
        on_started=on_started,
        on_result=(lambda received: on_result(bind_result(received))) if on_result is not None else None,
        stale_timeout=max(BRIDGE_REVIEW_STALE_TIMEOUT, bridge_turn_timeout),
        env={
            **os.environ,
            # The outer bridge wrapper already enforces the authoritative total
            # review budget. Keep the inner adapter aligned with that outer
            # subprocess timeout so an in-progress reviewer does not get killed
            # early by the narrower config stale window.
            "RCX_BRIDGE_MAX_TURN_WALL_TIME_S": str(float(timeout)),
        },
    )
    return bind_result(result)


def declared_review_artifact_contract(
    repo_root: Path, *, wave_id: str, candidate_authority_required: bool = False,
    candidate_authority_metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Read exact report destinations from existing authority, without mutation."""
    error = _guard_candidate_authority_scope_if_configured(
        repo_root, wave_id=wave_id, context="review artifact handoff",
        required=candidate_authority_required, trusted_metadata=candidate_authority_metadata,
    )
    if error:
        raise PhaseBExecutorError(error)
    path = _candidate_authority_spec_path(repo_root, wave_id=wave_id)
    if candidate_authority_metadata and candidate_authority_metadata.get("spec_path"):
        path = repo_root / candidate_authority_metadata["spec_path"]
    if not path.exists():
        return None  # Optional legacy invocation with no candidate authority.
    spec = _candidate_authority.load_authority_spec(path)
    if spec.wave_id != wave_id:
        raise PhaseBExecutorError("Review artifact authority belongs to another wave")
    # Verify the very spec used for rendering, not just the preceding guard's read.
    identity = (candidate_authority_metadata or {}).get("spec_identity")
    if identity is not None:
        _candidate_authority.verify_authority_spec_identity(repo_root, spec, identity)
    reports = {
        lane: [p for p in spec.candidate_allowlist
               if Path(p).parent.as_posix() == f"reports/deferred/{lane}"
               and Path(p).name.startswith(wave_id + "_") and Path(p).suffix == ".md"]
        for lane in ("blocking", "non_blocking")
    }
    for paths in reports.values():
        for report in paths:
            target = repo_root.resolve() / report
            if target.resolve() != target:
                raise PhaseBExecutorError(f"Review report destination traverses a symlink: {report}")
    return {"wave_id": wave_id, "authority": _candidate_authority.authority_spec_identity(repo_root, spec),
            "candidate_files": list(spec.candidate_allowlist), "reports": reports}


def _review_task_with_artifact_contract(task_summary: str, contract: dict[str, Any] | None) -> str:
    """Render the exact native task, also used to verify durable reviewer ownership."""
    if contract is None:
        return task_summary
    rendered = task_summary + (
        "\n\n## Declared review artifact contract\n\n"
        "The validated frozen candidate authority permits only these exact report destinations:\n"
        + json.dumps(contract["reports"], sort_keys=True, indent=2)
        + "\nThis contract applies to the entire review, including rechecks after an envelope. "
        "Do not invent report suffixes, use directory globs, expand authority, delete findings, "
        "or downgrade REQUEST_CHANGES/NO_GO. If a required report has no writable allowed "
        "destination, return the existing structured blocking outcome with the findings in "
        "the reviewer envelope; do not write another repository path. Preserve candidate source, "
        "index, configuration and owner bindings. All later native candidate checks and fresh "
        "convergence remain required.\n"
    )
    # The native bridge task-file reader strips outer whitespace before storing
    # jobs.task_text. Bind the exact stored task in launch and continuation.
    return rendered.strip()


def _review_input_binding(repo_root: Path, contract: dict[str, Any]) -> dict[str, Any]:
    """Read immutable review inputs; only declared report bytes may change."""
    reports = {p for paths in contract["reports"].values() for p in paths}

    def file_binding(path: Path) -> dict[str, Any]:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return {"missing": True}
        if stat.S_ISLNK(mode):
            content = os.fsencode(os.readlink(path))
        elif stat.S_ISREG(mode):
            content = path.read_bytes()
        else:
            raise PhaseBExecutorError(f"Review input is not a regular file or symlink: {path}")
        return {"mode": mode, "sha256": _sha256_bytes(content)}

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=repo_root, capture_output=True, timeout=30,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
        if result.returncode:
            raise PhaseBExecutorError(f"Cannot bind review Git inputs: {args[0]}")
        return _sha256_bytes(result.stdout)

    return {
        "files": {p: file_binding(repo_root / p) for p in contract["candidate_files"] if p not in reports},
        "index": git("ls-files", "--stage", "-z"), "index_flags": git("ls-files", "-v", "-z"),
        "head": git("rev-parse", "HEAD^{commit}"), "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "executor_config": file_binding(repo_root / "mu/tools/executors/executor_config.json"),
        "bridge_config": file_binding(agent_bus_path(repo_root, _active_bus_dir(), "bridge_config.json")),
        "effective_config": _canonical_json_sha256(load_executor_config(repo_root)),
        "owner": os.environ.get(EXECUTOR_PROCESS_OWNER_ENV),
    }


def run_scoped_bridge_review(
    repo_root: Path, task_summary: str, *, wave_id: str,
    candidate_authority_required: bool = False,
    candidate_authority_metadata: dict[str, Any] | None = None, **kwargs: Any,
) -> dict[str, Any]:
    """Enforce review output before any correction, including post-envelope work.

    The original reviewer decision and diagnostics remain authoritative. This
    read-only boundary cannot expand a spec, delete a report or refresh a receipt.
    """
    authority = dict(wave_id=wave_id, candidate_authority_required=candidate_authority_required,
                     candidate_authority_metadata=candidate_authority_metadata)
    review: dict[str, Any] = {"exit_code": 125, "decision": "", "stdout": "", "stderr": "",
                              "job_id": kwargs.get("job_id", "")}
    try:
        contract = declared_review_artifact_contract(repo_root, **authority)
        inputs = _review_input_binding(repo_root, contract) if contract is not None else None
        existing_reports = set()
        if contract is not None:
            existing_reports = {p for paths in contract["reports"].values() for p in paths
                                if (repo_root / p).exists()}
        task_summary = _review_task_with_artifact_contract(task_summary, contract)
    except (PhaseBExecutorError, _candidate_authority.CandidateAuthorityError, ExecutorCommonError,
            OSError, ValueError, subprocess.SubprocessError) as exc:
        return {**review, "candidate_scope_error": str(exc)}
    review = run_bridge_review(repo_root, task_summary, **kwargs)
    try:
        # Re-read actual worktree AND index after the reviewer finishes, before
        # consuming any approval or admitting a corrective actor. Compare the
        # original contract even for an optional legacy spec without launch pins.
        current = declared_review_artifact_contract(repo_root, **authority)
        if current != contract:
            raise PhaseBExecutorError("Review artifact authority changed during review")
        if contract is not None:
            if _review_input_binding(repo_root, contract) != inputs:
                raise PhaseBExecutorError("Candidate source/index/configuration/owner changed during review")
            if any(not (repo_root / p).is_file() for p in existing_reports):
                raise PhaseBExecutorError("Reviewer deleted a declared findings report")
            reports = {p for paths in contract["reports"].values() for p in paths}
            review = {**review, "review_artifact_files": sorted(reports & set(_collect_changed_files(repo_root)))}
        return review
    except (PhaseBExecutorError, _candidate_authority.CandidateAuthorityError, ExecutorCommonError,
            OSError, ValueError, subprocess.SubprocessError) as exc:
        return {**review, "candidate_scope_error": str(exc)}


def _review_scope_failure(review: dict[str, Any], step: str) -> dict[str, Any]:
    return {"status": "error", "step": step + "_candidate_authority_scope",
            "errors": [review["candidate_scope_error"]], "bridge_decision": review.get("decision"),
            "bridge_job_id": review.get("job_id"), "bridge_exit_code": review.get("exit_code"),
            "bridge_stdout_path": review.get("stdout_path"), "bridge_stderr_path": review.get("stderr_path")}


def _read_bridge_render(repo_root: Path, job_id: str) -> str:
    """Read the rendered bridge output for a specific job_id.

    Returns the rendered content, or empty string if not found.
    The rendered file is under the active agent bus rendered directory.
    """
    if not BRIDGE_JOB_ID_RE.fullmatch(job_id or ""):
        return ""
    rendered_path = agent_bus_path(repo_root, _active_bus_dir(), "rendered", f"{job_id}.md")
    if rendered_path.exists():
        return rendered_path.read_text(encoding="utf-8")
    return ""


def run_sdk_agents(
    repo_root: Path,
    files: list[str],
    *,
    depth: str = "quick",
    verbose: bool = False,
    timeout: int = 600,
) -> dict[str, Any]:
    """Run SDK agent review on implementation files."""
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _read_status_snapshot(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _status_fingerprint(snapshot: dict[str, Any]) -> tuple[Any, ...]:
        """Ignore pure heartbeat rewrites; track only semantic status changes."""
        return (
            snapshot.get("status", ""),
            snapshot.get("phase_label", ""),
            tuple(snapshot.get("running_agents", []) or []),
            json.dumps(snapshot.get("completed_agents", {}) or {}, sort_keys=True),
            snapshot.get("last_progress_label", ""),
            snapshot.get("last_progress_timestamp", ""),
        )

    cmd = [
        sys.executable, "tools/runners/run_review.py",
        *files,
        "--depth", depth,
        "--fail-fast-hard-gate",
        "--no-memory",
    ]
    scratch_dir = repo_root / ".scratch"
    scratch_dir.mkdir(exist_ok=True)
    run_id = uuid.uuid4().hex[:8]
    stdout_path = scratch_dir / f"phase_b_agent_review_{run_id}.stdout.log"
    stderr_path = scratch_dir / f"phase_b_agent_review_{run_id}.stderr.log"
    status_path = scratch_dir / f"phase_b_agent_review_{run_id}.status.json"
    report_path = scratch_dir / f"phase_b_agent_review_{run_id}.report.md"
    cmd.extend(["--output", str(report_path)])
    findings_path = repo_root / ".agent_memory" / "findings.json"
    poll_interval = 30.0
    stale_timeout = 300.0
    aggregation_hang_timeout = 120.0
    single_tail_timeout = 180

    with stdout_path.open("w", encoding="utf-8") as stdout_handle, \
            stderr_path.open("w", encoding="utf-8") as stderr_handle:
        proc = subprocess.Popen(
            cmd,
            cwd=repo_root,
            stdout=stdout_handle,
            stderr=stderr_handle,
            text=True,
            env={
                **os.environ,
                "PYTHONHASHSEED": "0",
                "RCX_REVIEW_STATUS_PATH": str(status_path),
                "RCX_REVIEW_HEARTBEAT_INTERVAL": str(int(poll_interval)),
                "RCX_REVIEW_SINGLE_TAIL_TIMEOUT": str(single_tail_timeout),
                "RCX_REVIEW_GROUP_STALE_TIMEOUT": str(int(stale_timeout)),
                "RCX_REVIEW_AGENT_TIMEOUT": str(max(timeout, single_tail_timeout)),
            },
        )

        last_stdout_size, _ = artifact_size_mtime_ns(stdout_path)
        last_stderr_size, _ = artifact_size_mtime_ns(stderr_path)
        last_findings_size, last_findings_mtime = artifact_size_mtime_ns(findings_path)
        last_status_snapshot = _read_status_snapshot(status_path)
        last_status_fingerprint = _status_fingerprint(last_status_snapshot)
        last_children = process_descendants(proc.pid, cwd=repo_root)
        last_progress_ts = _timestamp()
        last_progress_at = time.monotonic()
        start_time = last_progress_at
        last_heartbeat_at = 0.0

        def _read_logs() -> tuple[str, str]:
            stdout_handle.flush()
            stderr_handle.flush()
            return (
                stdout_path.read_text(encoding="utf-8"),
                stderr_path.read_text(encoding="utf-8"),
            )

        while True:
            exit_code = proc.poll()
            child_pids = process_descendants(proc.pid, cwd=repo_root)
            stdout_size, _ = artifact_size_mtime_ns(stdout_path)
            stderr_size, _ = artifact_size_mtime_ns(stderr_path)
            findings_size, findings_mtime = artifact_size_mtime_ns(findings_path)
            status_snapshot = _read_status_snapshot(status_path)
            status_fingerprint = _status_fingerprint(status_snapshot)
            status_changed = status_fingerprint != last_status_fingerprint

            output_growth = (
                stdout_size != last_stdout_size
                or stderr_size != last_stderr_size
                or findings_size != last_findings_size
                or findings_mtime != last_findings_mtime
                or status_changed
            )
            child_state_changed = child_pids != last_children

            if output_growth or child_state_changed:
                last_progress_at = time.monotonic()
                last_progress_ts = _timestamp()

            now = time.monotonic()
            if verbose and (now - last_heartbeat_at >= poll_interval):
                pending_agents = status_snapshot.get("running_agents", [])
                phase_label = status_snapshot.get("phase_label", "")
                print(
                    "[phase-b] SDK heartbeat: "
                    f"step=agent_review pid={proc.pid} child_pids={sorted(child_pids)} "
                    f"stdout_bytes={stdout_size} stderr_bytes={stderr_size} "
                    f"findings_mtime_ns={findings_mtime} status_pending={pending_agents} "
                    f"status_phase={phase_label} last_progress={last_progress_ts}",
                    file=sys.stderr,
                    flush=True,
                )
                last_heartbeat_at = now

            if exit_code is not None:
                break

            idle_for = now - last_progress_at
            if not child_pids and idle_for >= aggregation_hang_timeout:
                terminate_process_tree(proc.pid, cwd=repo_root)
                stdout_text, stderr_text = _read_logs()
                status_detail = ""
                if status_snapshot:
                    status_detail = (
                        f"\nstatus_phase={status_snapshot.get('phase_label', '')} "
                        f"running_agents={status_snapshot.get('running_agents', [])} "
                        f"last_progress={status_snapshot.get('last_progress_timestamp', '')}"
                    )
                return {
                    "exit_code": -3,
                    "stdout": stdout_text,
                    "stderr": (
                        "aggregation_hang: reviewer children exited but aggregator "
                        f"remained alive for {int(idle_for)}s"
                        + status_detail
                        + (f"\n{stderr_text[:2000]}" if stderr_text else "")
                    ).strip(),
                    "stdout_path": str(stdout_path.relative_to(repo_root)),
                    "stderr_path": str(stderr_path.relative_to(repo_root)),
                    "status_path": str(status_path.relative_to(repo_root)),
                    "report_path": str(report_path.relative_to(repo_root)),
                    "last_progress_timestamp": last_progress_ts,
                }
            if idle_for >= stale_timeout:
                terminate_process_tree(proc.pid, cwd=repo_root)
                stdout_text, stderr_text = _read_logs()
                status_detail = ""
                if status_snapshot:
                    status_detail = (
                        f"\nstatus_phase={status_snapshot.get('phase_label', '')} "
                        f"running_agents={status_snapshot.get('running_agents', [])} "
                        f"last_progress={status_snapshot.get('last_progress_timestamp', '')}"
                    )
                return {
                    "exit_code": -2,
                    "stdout": stdout_text,
                    "stderr": (
                        "stale_run: no output growth, findings artifact change, or "
                        f"child-state change for {int(idle_for)}s"
                        + status_detail
                        + (f"\n{stderr_text[:2000]}" if stderr_text else "")
                    ).strip(),
                    "stdout_path": str(stdout_path.relative_to(repo_root)),
                    "stderr_path": str(stderr_path.relative_to(repo_root)),
                    "status_path": str(status_path.relative_to(repo_root)),
                    "report_path": str(report_path.relative_to(repo_root)),
                    "last_progress_timestamp": last_progress_ts,
                }
            if now - start_time >= timeout:
                terminate_process_tree(proc.pid, cwd=repo_root)
                stdout_text, stderr_text = _read_logs()
                status_detail = ""
                if status_snapshot:
                    status_detail = (
                        f"\nstatus_phase={status_snapshot.get('phase_label', '')} "
                        f"running_agents={status_snapshot.get('running_agents', [])} "
                        f"last_progress={status_snapshot.get('last_progress_timestamp', '')}"
                    )
                return {
                    "exit_code": -1,
                    "stdout": stdout_text,
                    "stderr": (
                        f"Agent review timed out after {timeout}s "
                        f"(last progress {last_progress_ts})"
                        + status_detail
                        + (f"\n{stderr_text[:2000]}" if stderr_text else "")
                    ).strip(),
                    "stdout_path": str(stdout_path.relative_to(repo_root)),
                    "stderr_path": str(stderr_path.relative_to(repo_root)),
                    "status_path": str(status_path.relative_to(repo_root)),
                    "report_path": str(report_path.relative_to(repo_root)),
                    "last_progress_timestamp": last_progress_ts,
                }

            last_stdout_size = stdout_size
            last_stderr_size = stderr_size
            last_findings_size = findings_size
            last_findings_mtime = findings_mtime
            last_status_snapshot = status_snapshot
            last_status_fingerprint = status_fingerprint
            last_children = child_pids
            time.sleep(poll_interval)

        stdout_text, stderr_text = _read_logs()
        return {
            "exit_code": proc.returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "stdout_path": str(stdout_path.relative_to(repo_root)),
            "stderr_path": str(stderr_path.relative_to(repo_root)),
            "status_path": str(status_path.relative_to(repo_root)),
            "report_path": str(report_path.relative_to(repo_root)),
            "last_progress_timestamp": last_progress_ts,
        }


def _select_sdk_review_files(files: list[str]) -> list[str]:
    """Prefer tool/runtime implementation files for the one-time SDK gate.

    Test files stay mechanically validated in the wave, but they should not
    consume the limited one-time SDK hard-gate budget unless no tool/runtime
    surfaces remain.
    """
    implementation = [
        f for f in files
        if f.startswith(("mu/tools/", "tools/"))
        or f in {"CLAUDE.md", "TASKS.md", "STATUS.md", "CHANGELOG.md"}
    ]
    return implementation


def _build_bridge_status(rounds: Any, *, reentry: bool = False) -> dict[str, Any]:
    """Render a normalized bridge-status block from an explicit round count."""
    try:
        normalized_rounds = max(int(rounds or 0), 0)
    except (TypeError, ValueError):
        normalized_rounds = 0
    bridge_status: dict[str, Any] = {
        "rounds": normalized_rounds,
        "total_rounds": normalized_rounds,
    }
    if reentry:
        bridge_status["reentry"] = True
    return bridge_status


_BRIDGE_ROUND_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
}
_BRIDGE_ROUND_WORD_PATTERN = "|".join(
    sorted((re.escape(word) for word in _BRIDGE_ROUND_WORDS), key=len, reverse=True)
)
_BRIDGE_ROUND_ILLUSTRATIVE_PREFIX_RE = re.compile(
    r"\b(?:"
    r"such\s+as|for\s+example|e\.g\.|"
    r"examples?\s+include|examples?\s*:|sample\s*:"
    r")\s*(?:[,:-]\s*)?",
    flags=re.IGNORECASE,
)
_BRIDGE_ROUND_ILLUSTRATIVE_CLAUSE_BREAK_RE = re.compile(r"[.;!?,:]")


def _documented_bridge_round_value(raw_value: str) -> int:
    normalized = raw_value.strip().lower()
    if normalized.isdigit():
        return int(normalized)
    return _BRIDGE_ROUND_WORDS.get(normalized, 0)


def _bridge_round_match_is_illustrative(text: str, match_start: int) -> bool:
    line_start = text.rfind("\n", 0, match_start) + 1
    prefix = text[line_start:match_start]
    for marker in _BRIDGE_ROUND_ILLUSTRATIVE_PREFIX_RE.finditer(prefix):
        if not _BRIDGE_ROUND_ILLUSTRATIVE_CLAUSE_BREAK_RE.search(prefix[marker.end():]):
            return True
    return False


def _documented_bridge_round_floor_from_text(text: str) -> int:
    round_floor = 0
    for match in re.finditer(
        r"\bBridge\s+Round\s+(\d+)\s+Remediation\b",
        text,
        flags=re.IGNORECASE,
    ):
        if _bridge_round_match_is_illustrative(text, match.start()):
            continue
        round_floor = max(round_floor, int(match.group(1)))
    for match in re.finditer(
        rf"\b(\d+|{_BRIDGE_ROUND_WORD_PATTERN})\s+"
        r"(?:Phase\s+[AB]\s+)?bridge\s+rounds?\b",
        text,
        flags=re.IGNORECASE,
    ):
        if _bridge_round_match_is_illustrative(text, match.start()):
            continue
        round_floor = max(round_floor, _documented_bridge_round_value(match.group(1)))
    return round_floor


def _documented_bridge_round_floor(repo_root: Path, wave_id: str, plan_path: str) -> int:
    """Return the highest same-wave bridge remediation round recorded in repo truth."""
    round_floor = 0
    if plan_path and not plan_path.startswith("<"):
        packet_path = repo_root / plan_path
        try:
            packet_text = packet_path.read_text(encoding="utf-8")
        except OSError:
            packet_text = ""
        round_floor = max(round_floor, _documented_bridge_round_floor_from_text(packet_text))

    wave_date_match = re.search(r"(\d{4}-\d{2}-\d{2})$", str(wave_id or ""))
    if wave_date_match:
        wave_date = wave_date_match.group(1)
        try:
            tasks_text = (repo_root / "TASKS.md").read_text(encoding="utf-8")
        except OSError:
            tasks_text = ""
        wave_index = tasks_text.find(str(wave_id or ""))
        if wave_index != -1:
            entry_start = tasks_text.rfind("\n  - Tracker sync note", 0, wave_index)
            if entry_start == -1:
                entry_start = tasks_text.rfind("\n- **[", 0, wave_index)
            entry_start = 0 if entry_start == -1 else entry_start + 1
            entry_end_candidates = [
                pos for marker in ("\n  - Tracker sync note", "\n- **[", "\n## ")
                if (pos := tasks_text.find(marker, wave_index + len(str(wave_id or "")))) != -1
            ]
            entry_end = min(entry_end_candidates) if entry_end_candidates else len(tasks_text)
            tasks_window = tasks_text[entry_start:entry_end]
            for match in re.finditer(
                rf"\b{re.escape(wave_date)}\s+bridge\s+round\s+(\d+)\s+remediation\b",
                tasks_window,
                flags=re.IGNORECASE,
            ):
                round_floor = max(round_floor, int(match.group(1)))
    return round_floor


def _build_effective_bridge_status(
    repo_root: Path,
    wave_id: str,
    plan_path: str,
    rounds: Any,
    *,
    reentry: bool = False,
) -> dict[str, Any]:
    """Render bridge status without underreporting same-wave documented rounds."""
    try:
        executor_rounds = max(int(rounds or 0), 0)
    except (TypeError, ValueError):
        executor_rounds = 0
    documented_rounds = _documented_bridge_round_floor(repo_root, wave_id, plan_path)
    return _build_bridge_status(max(executor_rounds, documented_rounds), reentry=reentry)


def _bridge_rounds_for_tracker_note(bridge_status: dict[str, Any]) -> int:
    """Use the package bridge-status floor when rendering tracker prose."""
    round_candidates: list[int] = []
    for key in ("rounds", "total_rounds"):
        try:
            round_candidates.append(max(int(bridge_status.get(key) or 0), 0))
        except (TypeError, ValueError):
            round_candidates.append(0)
    return max(round_candidates or [0])


def _collect_changed_files(
    repo_root: Path,
    allowed_files: set[str] | None = None,
) -> list[str]:
    """Collect changed files (staged + unstaged + untracked) from git.

    When *allowed_files* is provided, only files in that set are returned.
    This prevents sweeping unrelated dirty-worktree files into the wave.
    """
    changed: list[str] = []
    try:
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=repo_root, capture_output=True, text=True, check=True,
        ).stdout.strip().splitlines()
        unstaged = subprocess.run(
            ["git", "diff", "--name-only"],
            cwd=repo_root, capture_output=True, text=True, check=True,
        ).stdout.strip().splitlines()
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=repo_root, capture_output=True, text=True, check=True,
        ).stdout.strip().splitlines()
        changed = sorted(set(f for f in staged + unstaged + untracked if f))
    except subprocess.CalledProcessError:
        pass
    if allowed_files is not None:
        changed = [f for f in changed if f in allowed_files]
    return changed


def _collect_staged_files(repo_root: Path) -> list[str]:
    """Collect files already staged in git."""
    try:
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip().splitlines()
    except subprocess.CalledProcessError:
        return []
    return sorted(set(f for f in staged if f))


def _reconcile_bridge_fix_scope(
    repo_root: Path,
    implementer_changed_files: set[str],
    current_fix_changed_files: set[str],
) -> set[str]:
    """Honor a bridge-fix agent's intentional staging boundary.

    Bridge fixes sometimes resolve package-composition findings by unstaging
    pre-existing files from a broader implementation scope. Accumulated
    ``implementer_changed`` state must not blindly re-stage those files for the
    next review round, but files newly changed by this fix round still need to
    remain tracked even when the agent did not stage them itself.
    """
    staged_after_fix = set(_collect_staged_files(repo_root))
    if not staged_after_fix:
        return set(implementer_changed_files)

    current_fix_changed = set(current_fix_changed_files)
    preexisting_tracked = set(implementer_changed_files) - current_fix_changed
    return (preexisting_tracked & staged_after_fix) | current_fix_changed


def _collect_commit_bound_files(
    repo_root: Path,
    changed_files: list[str],
    *,
    allowed_files: set[str] | None = None,
) -> list[str]:
    """Return the supervisor/commit package truth for files bound to this commit.

    Phase B stages wave-owned files before the pre-commit supervisor so the
    receipt hash matches the later commit path. Once a file is staged, it is
    commit-bound git truth; packaging it as fenced dirty work creates a false
    package contradiction.
    """
    commit_bound = set(changed_files) | set(_collect_staged_files(repo_root))
    if allowed_files is not None:
        commit_bound &= set(allowed_files)
    return sorted(commit_bound)


def _collect_fenced_dirty_files(repo_root: Path, commit_bound_files: list[str]) -> list[str]:
    """Collect dirty files that are not currently commit-bound."""
    commit_bound = set(commit_bound_files)
    return [f for f in _collect_changed_files(repo_root) if f not in commit_bound]


# Prefixes that are valid wave-owned output paths for Phase B handoff staging.
_WAVE_OWNED_PREFIXES = (
    "mu/tools/",
    "mu/tests/",
    "mu/docs/",
    "tools/",
    "reports/",
    ".agent_bus/",
    ".scratch/",
    "TASKS.md",
    "STATUS.md",
    "CHANGELOG.md",
    "CLAUDE.md",
    ".gitignore",
)


_DECLARED_PATH_EXTENSIONS = (".py", ".json", ".md", ".txt", ".sh")
_DECLARED_ROOT_FILES = {".gitignore", "CLAUDE.md", "TASKS.md", "STATUS.md", "CHANGELOG.md"}
_LINE_REF_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+)(?::(?P<col>\d+))?$")
_INLINE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+|(?:CLAUDE|TASKS|STATUS|CHANGELOG)\.md|\.gitignore)(?![A-Za-z0-9_./-])")
_PLAN_WAVE_CLASS_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?:wave[_ -]?class|class)\s*[:=]\s*`?(?P<value>[A-Za-z0-9_-]+)",
    flags=re.IGNORECASE,
)
_PLAN_TARGET_GATE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?(?:target[_ -]?gate(?:[_ -]?id)?)\s*[:=]\s*`?(?P<value>G[1-8])\b",
    flags=re.IGNORECASE,
)
_PLAN_GATE_ID_TOKEN_RE = re.compile(r"^(?P<gate>G[1-8])\b", flags=re.IGNORECASE)


def _normalize_declared_path_token(token: str) -> str | None:
    """Normalize markdown-ish path tokens from plan packets into repo-relative paths."""
    candidate = token.strip().strip("`'\"*()[]{}<>")
    candidate = candidate.rstrip(",;:.")
    if not candidate:
        return None
    if candidate.startswith("./"):
        candidate = candidate.removeprefix("./")
    line_ref = _LINE_REF_RE.match(candidate)
    if line_ref:
        candidate = line_ref.group("path")
    if not candidate or any(part == ".." for part in Path(candidate).parts):
        return None
    if candidate.startswith("/"):
        return None
    if candidate in _DECLARED_ROOT_FILES:
        return candidate
    if "/" not in candidate:
        return candidate if candidate.endswith(_DECLARED_PATH_EXTENSIONS) else None
    if candidate.endswith(_DECLARED_PATH_EXTENSIONS):
        return candidate
    return None


def _parse_plan_declared_files(plan_content: str) -> list[str]:
    """Extract repo-relative file paths from a locked plan packet."""
    lines = plan_content.splitlines()
    broad_refresh_lines = _phase_b_broad_refresh_line_indices(lines)
    seen: set[str] = set()
    parsed: list[str] = []

    def _add(token: str) -> None:
        normalized = _normalize_declared_path_token(token)
        if normalized and normalized not in seen:
            seen.add(normalized)
            parsed.append(normalized)

    for index, line in enumerate(lines):
        if index in broad_refresh_lines:
            continue
        for token in re.findall(r"`([^`\n]+)`", line):
            _add(token)
        stripped = line.strip()
        if stripped.startswith("- "):
            bullet_body = stripped[2:].strip()
            if bullet_body:
                _add(bullet_body.split()[0])
        for token in _INLINE_PATH_RE.findall(line):
            _add(token)

    return parsed


def _phase_b_broad_refresh_line_indices(lines: list[str]) -> set[int]:
    """Return line indices belonging to explicitly non-authoritative refresh blocks."""
    broad_refresh_lines: set[int] = set()
    refresh_start: int | None = None
    for index, line in enumerate(lines):
        if PHASE_B_INDICATOR_SCOPE_REFRESH_START in line:
            refresh_start = index
        if (
            refresh_start is not None
            and PHASE_B_INDICATOR_SCOPE_REFRESH_END in line
        ):
            block_lines = lines[refresh_start:index + 1]
            if any(
                PHASE_B_INDICATOR_SCOPE_BROAD_SNAPSHOT_MARKER in block_line
                for block_line in block_lines
            ):
                broad_refresh_lines.update(range(refresh_start, index + 1))
            refresh_start = None
    if refresh_start is not None and any(
        PHASE_B_INDICATOR_SCOPE_BROAD_SNAPSHOT_MARKER in block_line
        for block_line in lines[refresh_start:]
    ):
        broad_refresh_lines.update(range(refresh_start, len(lines)))
    return broad_refresh_lines


def _parse_exact_stage_scope_files(plan_content: str) -> list[str]:
    """Extract a packet section that explicitly declares the exact staged scope."""
    lines = plan_content.splitlines()
    broad_refresh_lines = _phase_b_broad_refresh_line_indices(lines)

    def _section_text(header: str) -> str:
        section_start: int | None = None
        for index, line in enumerate(lines):
            if line.strip().lower() == header:
                section_start = index + 1
                break
        if section_start is None:
            return ""
        section_end = len(lines)
        for index in range(section_start, len(lines)):
            if lines[index].strip().startswith("## "):
                section_end = index
                break
        return "\n".join(lines[section_start:section_end])

    acceptance_text = " ".join(
        _section_text("## acceptance criteria").lower().split()
    )
    launcher_exact_final_set = (
        "final staged set contains exactly" in acceptance_text
    )
    marker_index: int | None = None
    launcher_scope = False
    for index, line in enumerate(lines):
        if index in broad_refresh_lines:
            continue
        stripped = line.strip()
        lower = stripped.lower()
        bullet_body = lower[2:].strip() if lower.startswith("- ") else lower
        is_launcher_scope_header = (
            launcher_exact_final_set
            and lower == "files and surfaces in scope:"
        )
        is_exact_stage_header = (
            "`" not in stripped
            and (
                lower == "allowed write scope:"
                or ("may stage exactly" in lower and "file" in lower and lower.endswith(":"))
                or bullet_body in {"authorized staged files:", "current staged files:"}
                or is_launcher_scope_header
            )
        )
        if is_exact_stage_header:
            marker_index = index
            launcher_scope = is_launcher_scope_header
            break
    if marker_index is None:
        return []

    seen: set[str] = set()
    parsed: list[str] = []
    started = False
    for line in lines[marker_index + 1:]:
        stripped = line.strip()
        if not stripped:
            if started:
                break
            continue
        if stripped.startswith("#"):
            break
        if not stripped.startswith("- "):
            if started:
                break
            continue
        normalized = _normalize_declared_path_token(stripped[2:].strip().split()[0])
        if normalized and normalized not in seen:
            seen.add(normalized)
            parsed.append(normalized)
            started = True
    if launcher_scope:
        optional_reviewer_nonblocker = bool(
            "final staged set contains exactly" in acceptance_text
            and re.search(
                r"\bplus only the standard generated reviewer[ -]nonblocker "
                r"report if one is required\b",
                acceptance_text,
            )
        )
        if optional_reviewer_nonblocker:
            _tasks, waves = _extract_authoritative_plan_header_metadata(plan_content)
            if len(waves) == 1:
                deferred_path = _canonical_deferred_packet_relpath(waves[0])
                if deferred_path not in seen:
                    parsed.append(deferred_path)
    return parsed


def parse_exact_stage_scope_files(plan_content: str) -> list[str]:
    """Public selector seam for exact staged-scope control-packet tests."""
    return _parse_exact_stage_scope_files(plan_content)


def _parse_fenced_out_files(plan_content: str) -> list[str]:
    """Extract repo-relative files explicitly marked as fenced out in the packet."""
    seen: set[str] = set()
    parsed: list[str] = []

    for line in plan_content.splitlines():
        if "fenced out" not in line.lower():
            continue
        for token in re.findall(r"`([^`\n]+)`", line):
            normalized = _normalize_declared_path_token(token)
            if normalized and normalized not in seen:
                seen.add(normalized)
                parsed.append(normalized)

    return parsed


def _parse_plan_wave_class(plan_content: str) -> str:
    """Extract the locked packet's declared header wave class."""
    for line in _iter_authoritative_plan_header_lines(plan_content):
        match = _PLAN_WAVE_CLASS_RE.match(line.strip())
        if match:
            return match.group("value").strip().strip("`.,;")
    return ""


def _resolve_phase_b_wave_class(
    routing_record: dict[str, Any],
    plan_content: str,
) -> str:
    """Resolve package class from the locked packet before stale routing metadata."""
    plan_wave_class = _parse_plan_wave_class(plan_content)
    if plan_wave_class:
        return plan_wave_class
    if _phase_b_declares_structural_runtime_intent(plan_content, routing_record):
        return "L4_STRUCTURAL"
    return str(routing_record.get("wave_class") or "").strip() or "L4_ENABLER"


def _refresh_phase_b_package_governance(
    repo_root: Path,
    plan: dict[str, Any],
    plan_path: str,
    routing_record: dict[str, Any],
) -> tuple[str, str]:
    """Refresh package governance from the live packet before supervisor packaging."""
    plan_content = str(plan.get("content", "") or "")
    if plan_path and not plan_path.startswith("<"):
        try:
            plan_content = (repo_root / plan_path).read_text(encoding="utf-8")
            plan["content"] = plan_content
        except OSError:
            pass
    wave_class = _resolve_phase_b_wave_class(routing_record, plan_content)
    target_gate_id = (
        _normalize_plan_target_gate_id(routing_record.get("target_gate_id"))
        or _parse_plan_target_gate_id(plan_content)
        or "G8"
    )
    return wave_class, target_gate_id


def _parse_plan_target_gate_id(plan_content: str) -> str:
    """Extract the locked packet's target gate id when routing omits it."""
    for line in plan_content.splitlines():
        match = _PLAN_TARGET_GATE_RE.match(line.strip())
        if match:
            return _normalize_plan_target_gate_id(match.group("value"))
    return ""


def _normalize_plan_target_gate_id(value: Any) -> str:
    """Return a concrete target gate, or empty for packet NO-GO placeholders."""
    gate = str(value or "").strip().split(" #", 1)[0].strip().strip("`.,;")
    normalized = " ".join(gate.lower().split())
    if normalized in {
        "",
        "-",
        "n/a",
        "na",
        "none",
        "none selected",
        "none-selected",
        "not applicable",
        "not selected",
        "not-selected",
    }:
        return ""
    match = _PLAN_GATE_ID_TOKEN_RE.match(gate)
    return match.group("gate").upper() if match else gate


def _is_phase_b_indicator_scope_refresh_temp_path(
    candidate_path: str,
    plan_path: str,
) -> bool:
    """Identify only same-packet temporary files created by atomic scope refresh."""
    normalized_plan = str(plan_path or "").strip().replace("\\", "/")
    normalized_candidate = str(candidate_path or "").strip().replace("\\", "/")
    if (
        not normalized_plan
        or normalized_plan.startswith("<")
        or not normalized_candidate
    ):
        return False
    packet = Path(normalized_plan)
    candidate = Path(normalized_candidate)
    if candidate.parent != packet.parent:
        return False
    prefix = f".{packet.name}."
    suffix = ".tmp"
    if not candidate.name.startswith(prefix) or not candidate.name.endswith(suffix):
        return False
    nonce = candidate.name[len(prefix):-len(suffix)]
    return bool(nonce)


def _collect_baseline_wave_files(repo_root: Path, plan_path: str) -> list[str]:
    """Capture the preserved dirty-wave baseline before implementer deltas are applied.

    This preserves the caller-approved dirty wave on runs that intentionally start
    from an already-dirty control-plane lane. Later implementer/executor deltas
    are unioned on top of this baseline.
    """
    all_changed = _collect_changed_files(repo_root)
    plan_prefix = plan_path.rsplit("/", 1)[0] + "/" if "/" in plan_path else ""
    baseline: list[str] = []
    for f in all_changed:
        if _is_phase_b_indicator_scope_refresh_temp_path(f, plan_path):
            continue
        if any(f.startswith(p) or f == p for p in _WAVE_OWNED_PREFIXES):
            baseline.append(f)
        elif plan_prefix and f.startswith(plan_prefix):
            baseline.append(f)
    return sorted(set(baseline))


def _restrict_baseline_to_exact_scope(
    baseline_wave_files: set[str],
    exact_stage_scope_files: set[str] | None,
) -> set[str]:
    """Prevent dirty-worktree baseline capture from widening an exact package."""
    if not exact_stage_scope_files:
        return baseline_wave_files
    return set(baseline_wave_files) & set(exact_stage_scope_files)


def _expand_exact_stage_scope_files_for_git(
    repo_root: Path,
    exact_stage_scope_files: set[str],
) -> set[str]:
    """Include git-tracked equivalents for exact-scope paths behind symlinks."""
    if not exact_stage_scope_files:
        return set()
    expanded = set(exact_stage_scope_files)
    try:
        root_resolved = repo_root.resolve()
    except OSError:
        return expanded
    for rel_path in list(exact_stage_scope_files):
        candidate = repo_root / rel_path
        try:
            resolved = candidate.resolve(strict=False)
            git_rel = resolved.relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            continue
        if git_rel and git_rel != rel_path and not git_rel.startswith("../"):
            expanded.add(git_rel)
    return expanded


def expand_exact_stage_scope_files_for_git(
    repo_root: Path,
    exact_stage_scope_files: set[str],
) -> set[str]:
    """Public seam for resolving exact staged-scope paths to git paths."""
    return _expand_exact_stage_scope_files_for_git(repo_root, exact_stage_scope_files)


def _collect_wave_owned_files(
    repo_root: Path,
    plan_path: str,
    plan_declared_files: list[str] | None = None,
    implementer_changed_files: set[str] | None = None,
    executor_created_files: set[str] | None = None,
    baseline_wave_files: set[str] | None = None,
) -> list[str]:
    """Collect changed files scoped to plan-declared + implementer-tracked set only.

    Only stages files that are BOTH dirty in git AND either:
      1. Declared in the plan (plan_declared_files), OR
      2. Actually changed by the implementer (implementer_changed_files), OR
      3. Created by the executor itself (executor_created_files — e.g. deferred packets), OR
      4. Part of the preserved dirty-wave baseline (baseline_wave_files), OR
      5. Under the plan's directory prefix.

    When neither plan_declared_files nor implementer_changed_files are provided
    (both are None), falls back to prefix-based filtering as a degraded path.
    An empty list/set means "tracking is active but nothing matched" — which
    still allows plan-prefix files through.
    """
    all_changed = [
        path for path in _collect_changed_files(repo_root)
        if not _is_phase_b_indicator_scope_refresh_temp_path(path, plan_path)
    ]
    plan_prefix = plan_path.rsplit("/", 1)[0] + "/" if "/" in plan_path else ""

    # If we have explicit tracking, use it strictly — no prefix glob
    if plan_declared_files is not None or implementer_changed_files is not None:
        allowed = set(plan_declared_files or [])
        allowed |= (implementer_changed_files or set())
        allowed |= (executor_created_files or set())
        allowed |= (baseline_wave_files or set())
        # The plan file itself is always wave-owned
        allowed.add(plan_path)
        scoped = []
        for f in all_changed:
            if f in allowed:
                scoped.append(f)
        return sorted(scoped)

    # Degraded fallback: prefix-based filtering (no explicit tracking available)
    scoped = []
    for f in all_changed:
        if any(f.startswith(p) or f == p for p in _WAVE_OWNED_PREFIXES):
            scoped.append(f)
        elif plan_prefix and f.startswith(plan_prefix):
            scoped.append(f)
        elif baseline_wave_files and f in baseline_wave_files:
            scoped.append(f)
    return sorted(scoped)


def _resolve_review_depth(config: dict[str, Any], phase_key: str, default: str = "quick") -> str:
    """Resolve review depth from executor config and fail closed on invalid values."""
    depth = config.get("review_depths", {}).get(phase_key, default)
    if depth not in ALLOWED_REVIEW_DEPTHS:
        raise PhaseBExecutorError(
            f"Invalid review depth {depth!r} for {phase_key}; "
            f"expected one of {sorted(ALLOWED_REVIEW_DEPTHS)}"
        )
    return depth


def _stage_files_with_diagnostics(repo_root: Path, files: list[str]) -> tuple[bool, str]:
    """Stage files for commit and return a failure detail when git rejects them.

    Files under .claude/ are staged individually to avoid the git multi-path
    pathspec resolver false-positive: batch ``git add`` with .claude/ paths
    alongside other top-level paths triggers "ignored by .gitignore" on the
    .claude parent directory even for tracked files under negation-rule
    subdirectories (.claude/hooks/).  Single-path adds work correctly.
    See .claude/rules/learning.md 2026-04-11 entry (git add multi-path).
    """
    if not files:
        return False, "no files supplied"
    try:
        staged_files = set(_collect_staged_files(repo_root))
    except subprocess.CalledProcessError as exc:
        detail_parts = [
            f"git add failed with exit={exc.returncode}",
            (exc.stderr or "").strip(),
            (exc.stdout or "").strip(),
        ]
        return False, " | ".join(part for part in detail_parts if part)
    stageable_files: list[str] = []
    for f in files:
        if (repo_root / f).exists():
            stageable_files.append(f)
            continue
        try:
            in_index = subprocess.run(
                ["git", "ls-files", "--error-unmatch", "--", f],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
        except subprocess.CalledProcessError as exc:
            detail_parts = [
                f"git add failed with exit={exc.returncode}",
                (exc.stderr or "").strip(),
                (exc.stdout or "").strip(),
            ]
            return False, " | ".join(part for part in detail_parts if part)
        if in_index.returncode == 0:
            stageable_files.append(f)
            continue
        if f in staged_files:
            # Already-staged deletions/renames have no index path left; re-adding
            # that missing source path fails with "pathspec did not match".
            continue
        stageable_files.append(f)
    if not stageable_files:
        return True, ""
    claude_files = [f for f in stageable_files if f.startswith(".claude/") or f.startswith(".claude\\")]
    other_files = [f for f in stageable_files if f not in claude_files]
    try:
        if other_files:
            subprocess.run(
                ["git", "add", "--", *other_files],
                cwd=repo_root, capture_output=True, text=True, check=True,
            )
        for cf in claude_files:
            subprocess.run(
                ["git", "add", "--", cf],
                cwd=repo_root, capture_output=True, text=True, check=True,
            )
        return True, ""
    except subprocess.CalledProcessError as exc:
        # Fail closed. Phase B must not bypass ignore rules by force-adding
        # files the repo has explicitly excluded from normal staging.
        detail_parts = [
            f"git add failed with exit={exc.returncode}",
            (exc.stderr or "").strip(),
            (exc.stdout or "").strip(),
        ]
        return False, " | ".join(part for part in detail_parts if part)


_LAST_STAGE_FILES_DETAIL = ""


def _stage_files(repo_root: Path, files: list[str]) -> bool:
    """Stage files for commit. Returns True on success."""
    global _LAST_STAGE_FILES_DETAIL
    ok, detail = _stage_files_with_diagnostics(repo_root, files)
    _LAST_STAGE_FILES_DETAIL = detail
    return ok


def _stage_files_for_pipeline(repo_root: Path, files: list[str]) -> tuple[bool, str]:
    """Stage through the existing seam while preserving git diagnostics."""
    global _LAST_STAGE_FILES_DETAIL
    _LAST_STAGE_FILES_DETAIL = ""
    ok = _stage_files(repo_root, files)
    detail = _LAST_STAGE_FILES_DETAIL
    if not ok and not detail:
        detail = "git add failed without diagnostic detail"
    return ok, detail


def _unstage_out_of_exact_scope(
    repo_root: Path,
    allowed_files: set[str],
) -> tuple[bool, str]:
    """Keep an exact-scope package from inheriting stale staged wave files."""
    stale_staged = sorted(
        path for path in _collect_staged_files(repo_root)
        if path not in allowed_files
    )
    if not stale_staged:
        return True, ""
    try:
        subprocess.run(
            ["git", "restore", "--staged", "--", *stale_staged],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        return True, ""
    except subprocess.CalledProcessError as exc:
        detail_parts = [
            f"git restore --staged failed with exit={exc.returncode}",
            (exc.stderr or "").strip(),
            (exc.stdout or "").strip(),
        ]
        return False, " | ".join(part for part in detail_parts if part)


def _agent_review_scope_fingerprint(repo_root: Path, files: list[str], *, depth: str) -> str:
    """Fingerprint the exact SDK review scope for safe resume."""
    digest = hashlib.sha256()
    digest.update(depth.encode("utf-8"))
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


def _bridge_scope_fingerprint(repo_root: Path, files: list[str]) -> str:
    """Fingerprint the exact bridge-reviewed scope for safe resume."""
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


def run_pre_commit_supervisor(
    repo_root: Path,
    package_path: Path,
    *,
    verbose: bool = False,
    timeout: int = 1200,
    bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run pre-commit supervisor via structured meta_bridge_client.

    Uses the Python API — no subprocess, no shell, no grep.
    Returns dict with 'parsed' containing structured result and 'receipt_path'.
    """
    try:
        agents_dir = str(repo_root / "mu" / "tools" / "agents")
        if agents_dir not in sys.path:
            sys.path.insert(0, agents_dir)
        from meta_bridge_client import run_meta_bridge_package, MetaBridgeClientError
    except ImportError:
        # Fallback: try direct import
        script_dir = Path(__file__).resolve().parent.parent / "agents"
        if str(script_dir) not in sys.path:
            sys.path.insert(0, str(script_dir))
        from meta_bridge_client import run_meta_bridge_package, MetaBridgeClientError

    try:
        result = run_meta_bridge_package(
            package_path,
            wait_for_lock_seconds=30,
            verbose=verbose,
            bus_dir=bus_dir,
        )
        return {
            "exit_code": 0 if not result.is_error else 1,
            "parsed": {
                "decision": result.decision,
                "summary": result.summary,
                "status": result.status,
                "findings": result.findings,
                "request_for_agent": result.request_for_claude,
                "request_for_claude": result.request_for_claude,
                "error_code": result.error_code,
                "error_detail": result.error_detail,
                "validations_passed": result.validations_passed,
                "validations_failed": result.validations_failed,
            },
            "receipt_path": result.receipt_path,
        }
    except MetaBridgeClientError as exc:
        return {
            "exit_code": -1,
            "parsed": {
                "decision": "ERROR_INTERNAL",
                "status": "error",
                "summary": "Pre-commit supervisor client error",
                "findings": [],
                "error_detail": str(exc)[:2000],
            },
            "receipt_path": "",
        }


def prepare_commit_handoff(
    repo_root: Path,
    *,
    wave_id: str,
    task_id: str,
    wave_class: str,
    target_gate_id: str,
    caller: str = "phase_b",
    branch_prefix: str = "jabramsja",
    target_branch: str | None = None,
    tracker_note_text: str = "",
    fixes_implemented: list[str] | None = None,
    files_to_stage: list[str] | None = None,
    force_add_files: list[str] | None = None,
    commit_message: str = "",
    pr_title: str = "",
    pr_body: str = "",
    pre_commit_receipt_path: str | None = None,
    tracked_packet: str | None = None,
    supervisor_lane: str | None = None,
    deferred_items: list[str] | None = None,
    bridge_status: dict[str, Any] | None = None,
    scope_items: list[str] | None = None,
    evidence_handles: dict[str, str] | None = None,
    pager_route: str | None = None,
    bus_dir: str | Path | None = None,
) -> Path:
    """Prepare a commit executor handoff file (new schema).

    Produces the 15-field handoff required by the commit executor state machine.
    """
    try:
        from commit_executor import build_commit_handoff
    except ImportError:
        import importlib.util as _ilu
        _commit_path = SCRIPT_DIR / "commit_executor.py"
        _commit_spec = _ilu.spec_from_file_location("commit_executor", str(_commit_path))
        _commit_mod = _ilu.module_from_spec(_commit_spec)
        assert _commit_spec.loader is not None
        _commit_spec.loader.exec_module(_commit_mod)
        build_commit_handoff = _commit_mod.build_commit_handoff

    if pre_commit_receipt_path is None:
        pre_commit_receipt_path = str(
            agent_bus_relpath(bus_dir, "meta", "pre_commit_receipt.json")
        )
    handoff, errors = build_commit_handoff(
        wave_id=wave_id,
        task_id=task_id,
        files_to_stage=list(files_to_stage or []),
        commit_message=commit_message,
        fixes_implemented=list(fixes_implemented or []),
        wave_class=wave_class,
        target_gate_id=target_gate_id,
        caller=caller,
        base_branch="dev",
        branch_prefix=branch_prefix,
        target_branch=target_branch,
        force_add_files=list(force_add_files or []),
        pr_title=pr_title,
        pr_body=pr_body,
        tracker_note_text=tracker_note_text or None,
        tracked_packet=tracked_packet,
        supervisor_lane=supervisor_lane,
        deferred_items=deferred_items,
        bridge_status=bridge_status,
        scope_items=scope_items,
        evidence_handles=evidence_handles,
        pre_commit_receipt_path=pre_commit_receipt_path,
        pager_route=pager_route,
        repo_root=repo_root,
    )
    if errors:
        raise PhaseBExecutorError(
            "Cannot prepare commit handoff via build_commit_handoff: "
            + "; ".join(errors)
        )

    handoff_dir = agent_bus_path(repo_root, bus_dir, "executors")
    handoff_dir.mkdir(parents=True, exist_ok=True)
    handoff_path = handoff_dir / "phase_b_handoff.json"
    handoff_path.write_text(json.dumps(handoff, indent=2) + "\n", encoding="utf-8")
    return handoff_path


def _dispatcher_handoff_plan_path(routing_record: dict[str, Any]) -> str:
    for candidate in (
        routing_record.get("plan_path"),
        routing_record.get("tracked_packet"),
    ):
        path = str(candidate or "").strip()
        if path:
            return path
    next_candidates = routing_record.get("next_candidates")
    if isinstance(next_candidates, list):
        for item in next_candidates:
            if isinstance(item, dict):
                path = str(item.get("tracked_packet") or "").strip()
                if path:
                    return path
    return ""


def _dispatcher_handoff_explicit_files(routing_record: dict[str, Any]) -> list[str]:
    paths: list[str] = []

    def add_many(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                text = str(item or "").strip()
                if text:
                    paths.append(text)

    add_many(routing_record.get("files_to_stage"))
    add_many(routing_record.get("force_add_files"))
    next_candidates = routing_record.get("next_candidates")
    if isinstance(next_candidates, list):
        for item in next_candidates:
            if isinstance(item, dict):
                add_many(item.get("files"))
    return _dedupe_phase_b_repo_paths(paths)


def _validate_dispatcher_handoff_receipt(
    repo_root: Path,
    receipt_rel: str,
    receipt_file: Path,
    *,
    bus_dir: str | Path | None = None,
) -> list[str]:
    errors: list[str] = []
    expected_prefix = str(
        agent_bus_relpath(bus_dir, "meta", "pre_commit_receipts")
    ).rstrip("/") + "/"
    if not receipt_rel.startswith(expected_prefix):
        errors.append(
            "receipt_path must point to a pre-commit supervisor receipt under "
            f"{expected_prefix}: {receipt_rel}"
        )
    if Path(receipt_rel).suffix != ".json":
        errors.append(f"receipt_path must be a JSON receipt file: {receipt_rel}")
    try:
        receipt_data = json.loads(receipt_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        errors.append(f"receipt_path is not a readable JSON receipt: {receipt_rel}: {exc}")
        return errors
    if not isinstance(receipt_data, dict):
        errors.append(f"receipt_path must decode to a JSON object: {receipt_rel}")
        return errors
    receipt_decision = str(receipt_data.get("decision") or "").strip()
    if receipt_decision not in {"COMMIT_GO", "COMMIT_GO_HOLD_PUSH"}:
        errors.append(
            "receipt_path decision must be COMMIT_GO or COMMIT_GO_HOLD_PUSH, "
            f"got {receipt_decision or '<missing>'}: {receipt_rel}"
        )
    for field in ("staged_sha", "timestamp_utc", "package_digest", "package_path"):
        value = receipt_data.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(
                "receipt_path missing required supervisor receipt field "
                f"{field}: {receipt_rel}"
            )
    timestamp_utc = str(receipt_data.get("timestamp_utc") or "").strip()
    if timestamp_utc:
        try:
            datetime.fromisoformat(timestamp_utc.replace("Z", "+00:00"))
        except ValueError:
            errors.append(
                f"receipt_path timestamp_utc is unparseable: {receipt_rel}"
            )
    return errors


def prepare_dispatcher_commit_handoff_from_routing_record(
    repo_root: Path,
    routing_record: dict[str, Any],
    *,
    receipt_path: str,
    plan_path: str | None = None,
    bus_dir: str | Path | None = None,
) -> tuple[Path | None, list[str]]:
    """Rebuild the dispatcher-visible Phase B handoff through Phase B builders.

    This is for recovery after Phase B already has receipt evidence but the
    durable handoff is missing, stale, or mismatched. It does not run the
    pre-commit supervisor and refuses to synthesize receipt authority.
    """
    errors: list[str] = []
    if not isinstance(routing_record, dict):
        return None, ["routing_record must be a JSON object"]

    receipt_rel = str(receipt_path or "").strip()
    if not receipt_rel:
        errors.append("receipt_path is required for dispatcher Phase B handoff rebuild")
    elif os.path.isabs(receipt_rel) or any(part == ".." for part in Path(receipt_rel).parts):
        errors.append(f"unsafe receipt_path for dispatcher Phase B handoff rebuild: {receipt_rel}")
    else:
        receipt_file = (repo_root / receipt_rel).resolve()
        try:
            receipt_file.relative_to(repo_root.resolve())
        except ValueError:
            errors.append(f"receipt_path escapes repo root: {receipt_rel}")
        if not receipt_file.exists():
            errors.append(f"receipt_path does not exist: {receipt_rel}")
        else:
            errors.extend(
                _validate_dispatcher_handoff_receipt(
                    repo_root,
                    receipt_rel,
                    receipt_file,
                    bus_dir=bus_dir,
                )
            )

    routing_plan_path = _dispatcher_handoff_plan_path(routing_record)
    resolved_plan_path = str(plan_path or "").strip() or routing_plan_path
    if not resolved_plan_path:
        errors.append("routing record missing plan_path/tracked_packet for dispatcher Phase B handoff rebuild")
    if resolved_plan_path.startswith("<"):
        errors.append(f"dispatcher Phase B handoff rebuild requires a real plan packet, got {resolved_plan_path}")
    if (
        routing_plan_path
        and not routing_plan_path.startswith("<")
        and resolved_plan_path
        and resolved_plan_path != routing_plan_path
    ):
        errors.append(
            "dispatcher Phase B handoff rebuild plan_path "
            f"{resolved_plan_path} does not match routing tracked_packet {routing_plan_path}"
        )
    if errors:
        return None, errors

    try:
        plan = load_plan_packet(repo_root, resolved_plan_path)
    except PhaseBExecutorError as exc:
        return None, [str(exc)]
    plan_content = str(plan.get("content") or "")
    plan_wave_id = normalize_wave_id(str(plan.get("wave_id") or ""))
    routing_wave_id = normalize_wave_id(
        str(routing_record.get("wave_name") or routing_record.get("wave_id") or "")
    )
    if plan_wave_id and routing_wave_id and plan_wave_id != routing_wave_id:
        return None, [
            "plan Wave ID "
            f"{plan_wave_id} does not match routing wave {routing_wave_id} "
            "for dispatcher Phase B handoff rebuild"
        ]
    wave_id = plan_wave_id or routing_wave_id
    if not wave_id:
        return None, ["cannot resolve wave_id for dispatcher Phase B handoff rebuild"]

    wave_class, target_gate_id = _refresh_phase_b_package_governance(
        repo_root,
        plan,
        resolved_plan_path,
        routing_record,
    )
    try:
        packet_evidence_command = _resolve_locked_l4_enabler_packet_evidence_command(
            plan,
            wave_id=wave_id,
            wave_class=wave_class,
        )
    except PhaseBExecutorError as exc:
        return None, [str(exc)]
    fenced_out_files = set(_parse_fenced_out_files(plan_content))
    exact_stage_scope_files = _expand_exact_stage_scope_files_for_git(
        repo_root,
        set(_parse_exact_stage_scope_files(plan_content)),
    )
    if exact_stage_scope_files:
        plan_declared_files = sorted(
            path for path in exact_stage_scope_files
            if path not in fenced_out_files
        )
    else:
        plan_declared_files = [
            path for path in _parse_plan_declared_files(plan_content)
            if path not in fenced_out_files
        ]
    explicit_files = set(_dispatcher_handoff_explicit_files(routing_record)) - fenced_out_files
    if exact_stage_scope_files:
        explicit_files &= exact_stage_scope_files
    baseline_files = (
        set(_collect_baseline_wave_files(repo_root, resolved_plan_path))
        - fenced_out_files
    )
    baseline_files = _restrict_baseline_to_exact_scope(
        baseline_files,
        exact_stage_scope_files or None,
    )
    wave_owned_files = _collect_wave_owned_files(
        repo_root,
        resolved_plan_path,
        plan_declared_files or None,
        explicit_files or None,
        set(),
        baseline_files,
    )
    wave_owned_files = _collect_commit_bound_files(
        repo_root,
        wave_owned_files,
        allowed_files=set(wave_owned_files),
    )
    wave_owned_files = [
        path for path in wave_owned_files
        if path != receipt_rel
        and not path.startswith(".agent_bus/meta/pre_commit_receipts/")
        and path != ".agent_bus/executors/phase_b_handoff.json"
    ]
    if not wave_owned_files:
        return None, ["no wave-owned files available for dispatcher Phase B handoff rebuild"]

    handoff_files_to_stage, handoff_staged_deletions = _split_commit_handoff_stage_files(
        repo_root,
        wave_id,
        wave_owned_files,
    )
    if not handoff_files_to_stage:
        return None, ["no add-able files available for dispatcher Phase B handoff rebuild"]

    bridge_status = _build_effective_bridge_status(repo_root, wave_id, resolved_plan_path, 0)
    test_files = _select_pytest_gate_files(wave_owned_files, repo_root=repo_root)
    try:
        tracker_note_text = build_phase_b_tracker_note(
            wave_id=wave_id,
            task_id=str(routing_record.get("task_id") or plan.get("task_id") or f"[{wave_id}]"),
            wave_class=wave_class,
            target_gate_id=target_gate_id,
            plan_path=resolved_plan_path,
            plan_content=plan_content,
            changed_files=wave_owned_files,
            test_files=test_files,
            receipt_path=receipt_rel,
            bridge_rounds=_bridge_rounds_for_tracker_note(bridge_status),
            reentry=False,
            founder_override=str(plan.get("founder_override") or ""),
            unblocks_wave_id=str(plan.get("unblocks_wave_id") or ""),
            unblocks_runtime_blocker=str(plan.get("unblocks_runtime_blocker") or ""),
            packet_evidence_command=packet_evidence_command,
            repo_root=repo_root,
            routing_record=routing_record,
            bus_dir=bus_dir,
        )
    except PhaseBExecutorError as exc:
        return None, [str(exc)]
    handoff_scope_items = list(dict.fromkeys([resolved_plan_path, *handoff_staged_deletions]))
    handoff_path = prepare_commit_handoff(
        repo_root,
        wave_id=wave_id,
        task_id=str(routing_record.get("task_id") or plan.get("task_id") or f"[{wave_id}]"),
        wave_class=wave_class,
        target_gate_id=target_gate_id,
        tracker_note_text=tracker_note_text,
        fixes_implemented=["Phase B handoff rebuilt by dispatcher recovery via Phase B builder"],
        files_to_stage=handoff_files_to_stage,
        pre_commit_receipt_path=receipt_rel,
        commit_message=f"feat: Phase B implementation for {wave_id}\n\nCo-Authored-By: Codex GPT-5.5 xhigh <noreply@openai.com>",
        pr_title=f"feat: Phase B - {wave_id}",
        pr_body=f"## Summary\nPhase B implementation per locked plan at {resolved_plan_path}",
        tracked_packet=resolved_plan_path,
        supervisor_lane="hooks/agents/bridge control-surface",
        deferred_items=_collect_supervisor_deferred_items(
            wave_owned_files,
            _canonical_deferred_packet_relpath(wave_id),
            repo_root=repo_root,
        ),
        bridge_status=bridge_status,
        scope_items=handoff_scope_items,
        evidence_handles={"indicator": f"reports/l4_wave_indicators/{wave_id}.json"},
        pager_route=str(routing_record.get("pager_route") or "").strip() or None,
        bus_dir=bus_dir,
    )
    return handoff_path, []


def _wave_bound_target_branch(
    observed_branch: str,
    *,
    wave_id: str,
    branch_prefix: str = "jabramsja",
) -> str:
    """Return only a canonical wave branch or a restart branch for that wave."""
    if not observed_branch or not wave_id or not branch_prefix:
        return ""
    canonical_branch = f"{branch_prefix}/{wave_id}"
    if observed_branch == canonical_branch:
        return observed_branch
    if observed_branch == f"{canonical_branch}-restart":
        return observed_branch
    if observed_branch.startswith(f"{canonical_branch}-restart-"):
        return observed_branch
    return ""


def _phase_b_target_branch_for_current_worktree(
    observed_branch: str,
    *,
    wave_id: str,
    wave_class: str,
    plan_content: str,
    branch_prefix: str = "jabramsja",
) -> str:
    """Return the commit target branch Phase B may preserve from the worktree."""
    wave_bound = _wave_bound_target_branch(
        observed_branch,
        wave_id=wave_id,
        branch_prefix=branch_prefix,
    )
    if wave_bound:
        return wave_bound
    if str(wave_class or "").strip() != "L4_ENABLER":
        return ""
    if "existing PR branch" not in plan_content:
        return ""
    if f"FOUNDER_OVERRIDE:{wave_id}" not in plan_content:
        return ""
    if observed_branch in ("dev", "main", "master", "HEAD"):
        return ""
    prefix = f"{branch_prefix}/"
    if not observed_branch.startswith(prefix):
        return ""
    if ".." in observed_branch or observed_branch.endswith("/"):
        return ""
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", observed_branch):
        return ""
    return observed_branch


def _launch_target_branch_authority_from_routing_record(
    routing_record: dict[str, Any],
    *,
    wave_id: str,
) -> tuple[str, str, str | None]:
    metadata = _candidate_authority_metadata_from_routing_record(routing_record)
    authority = (
        metadata.get("target_branch_authority")
        if isinstance(metadata, dict)
        else None
    )
    if authority is None:
        return "", "", None
    if not isinstance(authority, dict):
        return "", "", "launch target-branch authority must be a JSON object"
    target_branch = str(authority.get("target_branch") or "").strip()
    branch_prefix = str(authority.get("branch_prefix") or "").strip()
    if not target_branch or not branch_prefix:
        return "", "", "launch target-branch authority is missing target_branch or branch_prefix"
    if _wave_bound_target_branch(
        target_branch,
        wave_id=wave_id,
        branch_prefix=branch_prefix,
    ) != target_branch:
        return "", "", (
            "launch target-branch authority is not wave-bound: "
            f"{target_branch!r}"
        )
    return branch_prefix, target_branch, None


def _phase_b_tracker_scope_refs(changed_files: list[str], indicator_path: str, *, limit: int = 32) -> str:
    refs: list[str] = []
    for raw_path in [*changed_files, indicator_path]:
        path = str(raw_path or "").strip().replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not path or path in refs:
            continue
        refs.append(path)
    if not refs:
        return ""
    visible = refs[:limit]
    suffix = ""
    if len(refs) > limit:
        suffix = f", +{len(refs) - limit} more"
    return "scope_refs: " + ", ".join(f"`{path}`" for path in visible) + suffix + "."


def _phase_b_tracker_non_scope_note(plan_content: str, changed_files: list[str]) -> str:
    """Project explicit packet non-scope constraints into the tracker note."""
    if _phase_b_scope_has_runtime_substrate_file(changed_files):
        return ""
    normalized = " ".join(str(plan_content or "").split()).lower()
    if "optimization" not in normalized or "runtime/substrate" not in normalized:
        return ""
    if "seed" not in normalized or "parity" not in normalized:
        return ""
    return (
        "Optimization and production runtime/substrate/seed/parity edits remain out of scope. "
        "Optimization is LAST."
    )


def _build_phase_b_tracker_note(
    *,
    wave_id: str,
    task_id: str,
    wave_class: str = "L4_ENABLER",
    target_gate_id: str,
    plan_path: str,
    plan_content: str = "",
    changed_files: list[str],
    test_files: list[str],
    receipt_path: str,
    bridge_rounds: int,
    reentry: bool,
    post_gate_contract_sweep: str = "",
    founder_override: str = "",
    unblocks_wave_id: str = "",
    unblocks_runtime_blocker: str = "",
    pre_supervisor: bool = False,
    packet_evidence_command: str | None = None,
    tracker_date: str = "",
    repo_root: Path | None = None,
    routing_record: dict[str, Any] | None = None,
    bus_dir: str | Path | None = None,
) -> str:
    """Render an L4-compliant tracker note for a Phase B commit handoff."""
    declared_metadata = {}
    if wave_class == "L4_STRUCTURAL":
        declared_metadata = _phase_b_structural_metadata(
            plan_content=plan_content,
            plan_path=plan_path,
            wave_id=wave_id,
            task_id=task_id,
            repo_root=repo_root,
            routing_record=routing_record,
            bus_dir=bus_dir,
        )
    display_task = (task_id or "").strip() or wave_id
    if display_task.startswith("[") and display_task.endswith("]"):
        display_task = display_task[1:-1]
    if not display_task:
        display_task = wave_id

    indicator_path = f"reports/l4_wave_indicators/{wave_id}.json"

    def _pytest_coverage_label(selectors: list[str]) -> str:
        test_paths: list[str] = []
        for selector in selectors:
            path = _pytest_selector_path(str(selector or "").strip())
            if path and path not in test_paths:
                test_paths.append(path)
        if len(selectors) == len(test_paths):
            return f"{len(test_paths)} test file(s)"
        return f"{len(selectors)} pytest selector(s) across {len(test_paths)} test file(s)"

    def _append_l4_files_contract(command: str) -> str:
        if wave_class != "L4_STRUCTURAL":
            return command
        contract_files: list[str] = []
        for path in [*changed_files, indicator_path]:
            normalized = str(path or "").strip()
            if normalized and normalized not in contract_files:
                contract_files.append(normalized)
        files_arg = " ".join(contract_files)
        return (
            f"{command} && python3 tools/checks/enforce_l4_execution_contract.py "
            f"--files {files_arg} --wave-id {wave_id} --wave-class {wave_class}"
        )

    effective_test_files = list(test_files)
    if not effective_test_files and wave_class == "L4_STRUCTURAL":
        effective_test_files = _select_pytest_gate_files(changed_files)
    if effective_test_files:
        pytest_coverage_label = _pytest_coverage_label(effective_test_files)
        evidence_command = _append_l4_files_contract(
            "PYTHONHASHSEED=0 python3 -m pytest -x --tb=short "
            + " ".join(effective_test_files)
        )
        if pre_supervisor:
            evidence_delta = (
                f"(1) Phase B converged on the locked plan at {plan_path}. "
                f"(2) Final pytest gate covered {pytest_coverage_label} from the wave-owned diff. "
                f"(3) Pre-commit supervisor package is staged at {receipt_path}; "
                "commit handoff receipt remains pending the supervisor decision."
            )
        else:
            evidence_delta = (
                f"(1) Phase B converged on the locked plan at {plan_path}. "
                f"(2) Final pytest gate covered {pytest_coverage_label} from the wave-owned diff. "
                f"(3) Commit handoff carries explicit receipt authority at {receipt_path}."
            )
    else:
        evidence_command = _append_l4_files_contract(
            f"python3 mu/tools/metrics/collect_l4_wave_indicators.py --wave-id {wave_id} "
            f"--output {indicator_path}"
        )
        if pre_supervisor:
            evidence_delta = (
                f"(1) Phase B converged on the locked plan at {plan_path}. "
                f"(2) Pre-commit supervisor package is staged at {receipt_path} with "
                f"{len(changed_files)} wave-owned file(s). "
                "(3) No test files were present in the wave-owned diff, so indicator collection is the "
                "mechanical evidence surface."
            )
        else:
            evidence_delta = (
                f"(1) Phase B converged on the locked plan at {plan_path}. "
                f"(2) Commit handoff carries {len(changed_files)} wave-owned file(s) with explicit receipt "
                f"authority at {receipt_path}. "
                "(3) No test files were present in the wave-owned diff, so indicator collection is the "
                "mechanical evidence surface."
            )

    if wave_class == "L4_ENABLER" and packet_evidence_command is not None:
        evidence_command = packet_evidence_command

    scope_refs = _phase_b_tracker_scope_refs(changed_files, indicator_path)
    non_scope_note = _phase_b_tracker_non_scope_note(plan_content, changed_files)
    if scope_refs:
        evidence_delta = f"{evidence_delta} {scope_refs}"
    if non_scope_note:
        evidence_delta = f"{evidence_delta} {non_scope_note}"

    if pre_supervisor:
        progress_before = (
            "Phase B could reach pre-commit supervisor review before TASKS.md contained a "
            "canonical tracker note for the wave, so Gate 2 and Gate 8 could not bind "
            "the package to trusted L4 authority."
        )
        progress_after = (
            f"Phase B staged a canonical tracker note for {wave_id} before pre-commit "
            f"supervisor validation with {len(changed_files)} wave-owned file(s), "
            f"bridge rounds={bridge_rounds}"
        )
        if reentry:
            progress_after += ", reentry=true"
        progress_after += ", and package-bound L4 authority."
    else:
        progress_before = (
            "Phase B had not yet emitted a commit-ready handoff with a canonical tracker note, "
            "so downstream governance could not bind the wave cleanly to its indicator artifact."
        )
        progress_after = (
            f"Phase B emitted a commit-ready handoff for {wave_id} with {len(changed_files)} wave-owned "
            f"file(s), bridge rounds={bridge_rounds}"
        )
        if reentry:
            progress_after += ", reentry=true"
        progress_after += ", explicit receipt authority, and an L4-compliant tracker note."
    founder_override = _derive_phase_b_founder_override(
        plan_content=plan_content,
        wave_id=wave_id,
        wave_class=wave_class,
        explicit_founder_override=founder_override,
    )

    tracker_kwargs: dict[str, str] = {
        "evidence_command": evidence_command,
        "evidence_delta": evidence_delta,
        "progress_proof_before": progress_before,
        "progress_proof_after": progress_after,
    }
    runtime_comment_override = (
        (
            _plan_declares_classless_comment_only_runtime_override(plan_content)
            or _plan_declares_l4_enabler_runtime_text_override(plan_content)
        )
        and _phase_b_scope_has_runtime_substrate_file(changed_files)
    )
    if not wave_class or (wave_class == "L4_ENABLER" and runtime_comment_override):
        tracker_kwargs["no_op_proof"] = (
            "wave-owned runtime/substrate edits are comment-only debt-map text "
            "with zero executable runtime delta, bound to the same-wave "
            "FOUNDER_OVERRIDE and revalidated from the staged diff"
        )
    if wave_class == "L4_STRUCTURAL":
        tracker_kwargs.update({
            "workload_target": _infer_structural_workload_target(changed_files, plan_content),
            "host_semantics_delta_before": (
                "host semantics ratchet baseline and authority inventory baseline before this wave; "
                "runtime or substrate scope is allowed only as a parity-preserving structural reduction "
                "without new host authority sites"
            ),
            "host_semantics_delta_after": (
                "host semantics ratchet remains unchanged after this wave; indicator net_host_semantic_delta=0 "
                "and authority inventory must remain at baseline for commit"
            ),
            "structural_artifact_ref": _summarize_structural_artifacts(changed_files),
            "post_gate_contract_sweep": (
                post_gate_contract_sweep
                or _build_structural_post_gate_sweep(effective_test_files, changed_files)
            ),
        })
        # Both pre-supervisor and final handoff notes use this builder. The
        # validated native declaration outranks scope heuristics and defaults.
        tracker_kwargs.update(declared_metadata)
    if wave_class == "MAINTENANCE":
        runtime_like = [
            path for path in changed_files
            if path.startswith(_MAINTENANCE_FORBIDDEN_PREFIXES)
        ]
        if runtime_like:
            offenders = ", ".join(runtime_like[:3])
            if len(runtime_like) > 3:
                offenders += f" (+{len(runtime_like) - 3} more)"
            raise PhaseBExecutorError(
                "MAINTENANCE Phase B handoff cannot claim no-op proof while wave-owned files include "
                f"runtime/substrate paths: {offenders}"
            )
        tracker_kwargs.update({
            "no_op_proof": (
                "wave-owned scope is limited to control-surface/tooling/test/doc files; "
                f"no host/runtime/substrate paths are present in this handoff ({len(changed_files)} file(s))"
            ),
            "defer_reason_code": "PIPELINE_HARDENING",
        })
        if not (unblocks_wave_id and unblocks_runtime_blocker):
            extracted_wave_id, extracted_runtime_blocker = _extract_maintenance_bypass_fields(
                plan_content,
            )
            if extracted_wave_id and extracted_runtime_blocker:
                unblocks_wave_id = unblocks_wave_id or extracted_wave_id
                unblocks_runtime_blocker = unblocks_runtime_blocker or extracted_runtime_blocker
        if unblocks_wave_id:
            tracker_kwargs["unblocks_wave_id"] = unblocks_wave_id
        if unblocks_runtime_blocker:
            tracker_kwargs["unblocks_runtime_blocker"] = unblocks_runtime_blocker

    fields = TrackerSyncNoteFields(
        wave_id=wave_id,
        date=tracker_date,
        title=(
            f"{display_task} — Phase B pre-commit supervisor package"
            if pre_supervisor
            else f"{display_task} — commit-ready Phase B handoff"
        ),
        wave_class=wave_class,
        target_gate_id=target_gate_id,
        packet_ref=plan_path if plan_path and not plan_path.startswith("<") else "",
        primary_blocker_class="INTEGRATION",
        primary_invariant_id="INV_STRUCTURAL_FORWARD_MOTION",
        indicator_artifact_ref=indicator_path,
        indicator_collection_command=(
            f"python3 mu/tools/metrics/collect_l4_wave_indicators.py --wave-id {wave_id} "
            f"--output {indicator_path}"
        ),
        founder_override=founder_override,
        **tracker_kwargs,
    )
    return render_tracker_sync_note(fields)


def _load_commit_executor_for_tracker_sync() -> Any:
    try:
        import commit_executor
        return commit_executor
    except ImportError:
        import importlib.util as _ilu

        _commit_path = SCRIPT_DIR / "commit_executor.py"
        _commit_spec = _ilu.spec_from_file_location("commit_executor", str(_commit_path))
        _commit_mod = _ilu.module_from_spec(_commit_spec)
        assert _commit_spec.loader is not None
        _commit_spec.loader.exec_module(_commit_mod)
        return _commit_mod


def _strip_tracker_inline_code(value: str) -> str:
    text = str(value or "").strip()
    if text.startswith("`") and text.endswith("`."):
        return text[1:-2].strip()
    if text.startswith("`") and text.endswith("`"):
        return text[1:-1].strip()
    return text


def _tracker_evidence_command_value(tracker_note_text: str) -> str:
    commit_mod = _load_commit_executor_for_tracker_sync()
    return _strip_tracker_inline_code(
        commit_mod._tracker_marker_value(tracker_note_text, "evidence_command")
    )


def _sync_phase_b_tasks_tracker_note(
    repo_root: Path,
    *,
    wave_id: str,
    tracker_note_text: str,
) -> tuple[str | None, bool]:
    """Insert or refresh the canonical Phase B tracker note before supervisor review."""
    tasks_path = repo_root / "TASKS.md"
    if not tasks_path.exists():
        return None, False

    commit_mod = _load_commit_executor_for_tracker_sync()
    lines = tasks_path.read_text(encoding="utf-8").splitlines(keepends=True)
    ra_idx, ra_end_idx = commit_mod._find_ra_section_range(lines)
    if ra_idx is None or ra_end_idx is None:
        return None, False

    global_matcher = getattr(commit_mod, "_matching_tracker_note_indices", None)
    if callable(global_matcher):
        matching_tracker_indices = global_matcher(lines, wave_id)
    else:
        matching_tracker_indices = commit_mod._matching_tracker_note_indices_in_range(
            lines,
            wave_id,
            start_idx=0,
            end_idx=len(lines),
        )

    note_line = tracker_note_text if tracker_note_text.endswith("\n") else tracker_note_text + "\n"
    existing_idx = (
        matching_tracker_indices[0] if len(matching_tracker_indices) == 1 else None
    )
    last_tracker_idx = None
    for idx in range(ra_idx + 1, ra_end_idx):
        if lines[idx].strip().startswith("- Tracker sync note"):
            last_tracker_idx = idx
    if existing_idx is not None and lines[existing_idx] == note_line and existing_idx == last_tracker_idx:
        return None, False
    for idx in sorted(matching_tracker_indices, reverse=True):
        lines.pop(idx)

    ra_idx, ra_end_idx = commit_mod._find_ra_section_range(lines)
    if ra_idx is None or ra_end_idx is None:
        return None, False

    last_tracker_idx = None
    for idx in range(ra_idx + 1, ra_end_idx):
        if lines[idx].strip().startswith("- Tracker sync note"):
            last_tracker_idx = idx
    insert_idx = last_tracker_idx + 1 if last_tracker_idx is not None else ra_idx + 1
    lines.insert(insert_idx, note_line)

    tasks_path.write_text("".join(lines), encoding="utf-8")
    return None, True


def _collect_and_stage_l4_indicator_artifact(
    repo_root: Path,
    *,
    wave_id: str,
) -> tuple[str | None, str | None]:
    """Collect and stage the L4 indicator artifact required by tracker notes."""
    if not normalize_wave_id(wave_id):
        return None, "cannot collect L4 indicator artifact without a canonical wave_id"
    indicator_script = repo_root / "mu" / "tools" / "metrics" / "collect_l4_wave_indicators.py"
    indicator_path = f"reports/l4_wave_indicators/{wave_id}.json"
    if not indicator_script.exists():
        return None, f"Indicator collector script not found: {indicator_script}"
    try:
        collect_result = subprocess.run(
            [
                sys.executable,
                str(indicator_script),
                "--wave-id",
                wave_id,
                "--output",
                indicator_path,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return None, "Indicator collection timed out after 120s"
    if collect_result.returncode != 0:
        detail = (collect_result.stderr or collect_result.stdout or "").strip()
        if len(detail) > 500:
            detail = detail[:500] + "..."
        return None, (
            f"Indicator collection failed with exit={collect_result.returncode}: "
            f"{detail or '(no output)'}"
        )
    if not (repo_root / indicator_path).exists():
        return None, f"Indicator artifact not created: {indicator_path}"
    try:
        subprocess.run(
            ["git", "add", "-f", "--", indicator_path],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        return None, f"git add -f failed for {indicator_path}: {detail or '(no output)'}"
    return indicator_path, None


def _dedupe_phase_b_repo_paths(paths: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for path in paths:
        relpath = str(path or "").strip().replace("\\", "/")
        while relpath.startswith("./"):
            relpath = relpath[2:]
        if not relpath or relpath in seen:
            continue
        seen.add(relpath)
        deduped.append(relpath)
    return deduped


def _render_phase_b_indicator_scope_refresh_block(
    *,
    wave_id: str,
    plan_path: str,
    indicator_path: str,
    changed_files: list[str],
    broad_package_snapshot: bool = False,
) -> str:
    if broad_package_snapshot:
        staged_paths = sorted(
            _dedupe_phase_b_repo_paths([*changed_files, indicator_path, plan_path])
        )
    else:
        staged_paths = _dedupe_phase_b_repo_paths(changed_files)
    lines = [
        PHASE_B_INDICATOR_SCOPE_REFRESH_START,
        "## Phase B Indicator Scope Reconciliation",
        "",
    ]
    if broad_package_snapshot:
        lines.extend([
            PHASE_B_INDICATOR_SCOPE_BROAD_SNAPSHOT_MARKER,
            "",
        ])
    lines.extend([
        f"- Refresh wave: `{wave_id}`",
        f"- Active packet: `{plan_path}`",
        f"- Indicator artifact: `{indicator_path}`",
        "- Purpose: Phase B mechanically collected and staged this same-wave L4 indicator "
        "before review so the tracker note, Gate 8 package, and "
        "governing packet describe one staged scope.",
        "- Scope binding: no indicator file other than the artifact above is in scope for this wave.",
        "- Authorized staged files:",
    ])
    for path in staged_paths:
        lines.append(f"  - `{path}`")
    lines.append(PHASE_B_INDICATOR_SCOPE_REFRESH_END)
    return "\n".join(lines) + "\n"


def _replace_phase_b_indicator_scope_refresh_block(packet_text: str, block: str) -> str:
    start = packet_text.find(PHASE_B_INDICATOR_SCOPE_REFRESH_START)
    end = packet_text.find(PHASE_B_INDICATOR_SCOPE_REFRESH_END)
    if start != -1 and end != -1 and end > start:
        end += len(PHASE_B_INDICATOR_SCOPE_REFRESH_END)
        trailing_newline = "\n" if end < len(packet_text) and packet_text[end:end + 1] != "\n" else ""
        return packet_text[:start].rstrip() + "\n\n" + block.rstrip() + trailing_newline + packet_text[end:]
    if start != -1 or end != -1:
        raise ValueError("existing Phase B indicator scope refresh markers are unbalanced")
    return packet_text.rstrip() + "\n\n" + block


def _reconcile_phase_b_indicator_scope_text(packet_text: str, *, indicator_path: str) -> str:
    exact_scope = (
        "Indicator scope is limited to the exact same-wave artifact "
        f"`{indicator_path}`, mechanically collected and staged by Phase B before "
        "pre-commit supervisor review. No other indicator file is in scope."
    )
    refreshed = re.sub(
        r"(?m)^No indicator file is in scope[^\n]*(?:\n|$)",
        exact_scope + "\n",
        packet_text,
    )
    refreshed = re.sub(
        r"(?m)^(\d+\.\s+After implementation is locked and validated, update only .*?)"
        r"\s+Do not update indicator files unless [^\n]*$",
        rf"\1 Update only `{indicator_path}` when Phase B or commit automation "
        "mechanically collects the same-wave L4 indicator artifact.",
        refreshed,
    )
    refreshed = re.sub(
        r"(?m)^- Do not touch indicator files without [^\n]*$",
        f"- Do not touch indicator files other than `{indicator_path}`; it is the exact "
        "same-wave L4 artifact authorized by this Phase B indicator scope reconciliation.",
        refreshed,
    )
    refreshed = re.sub(
        r"(?m)^- Aside from the same-wave `TASKS\.md` tracker entry required to bind "
        r"this packet, this packet does not authorize creation of a new report, indicator,"
        r"([^\n]*)$",
        f"- Aside from the same-wave `TASKS.md` tracker entry and exact same-wave "
        f"indicator artifact `{indicator_path}` required for commit packaging, this packet "
        r"does not authorize creation of a new report,\1",
        refreshed,
    )
    refreshed = re.sub(
        r"(?m)^- Closeout updates, if any, are limited to directly required "
        r"`TASKS\.md` lines and this governing packet unless [^\n]*$",
        f"- Closeout updates may include directly required `TASKS.md` lines, this governing "
        f"packet, and exact same-wave indicator artifact `{indicator_path}`; all closeout "
        "text must cite the validation that proved the implementation.",
        refreshed,
    )
    refreshed = re.sub(
        r"No Phase B runtime, marker, ratchet-baseline, indicator, or successor packet\n"
        r"write set is authorized by this decision\.",
        "No Phase B runtime, marker, ratchet-baseline, or successor packet\n"
        "write set is authorized by this decision. The exact same-wave indicator\n"
        f"artifact `{indicator_path}` is authorized only for mechanical commit packaging.",
        refreshed,
    )
    return refreshed.replace(
        "No indicator file was touched.",
        f"Indicator artifact `{indicator_path}` was collected and staged mechanically before "
        "pre-commit supervisor review.",
    )


def _refresh_phase_b_indicator_packet_scope(
    repo_root: Path,
    *,
    plan_path: str,
    wave_id: str,
    indicator_path: str,
    changed_files: list[str],
) -> tuple[bool, str | None]:
    """Refresh the active packet when Phase B adds a same-wave L4 indicator."""
    packet_rel = str(plan_path or "").strip()
    indicator_rel = str(indicator_path or "").strip()
    normalized_wave = normalize_wave_id(str(wave_id or ""))
    if not packet_rel or packet_rel.startswith("<"):
        return False, None
    if not normalized_wave:
        return False, "cannot refresh Phase B indicator packet scope without a canonical wave_id"
    if not indicator_rel:
        return False, "cannot refresh Phase B indicator packet scope without an indicator path"
    if indicator_rel != f"reports/l4_wave_indicators/{normalized_wave}.json":
        return False, (
            "indicator path does not match same-wave L4 indicator artifact: "
            f"{indicator_rel} (wave_id={normalized_wave})"
        )

    packet_full = (repo_root / packet_rel).resolve()
    repo_resolved = repo_root.resolve()
    if not packet_full.is_relative_to(repo_resolved):
        return False, f"active packet escapes repo root: {packet_rel}"
    if not packet_full.exists():
        return False, f"active packet not found for Phase B indicator scope refresh: {packet_rel}"

    try:
        packet_text = packet_full.read_text(encoding="utf-8")
        packet_mode = stat.S_IMODE(os.stat(packet_full).st_mode)
    except OSError as exc:
        return False, (
            "cannot read active packet for Phase B indicator scope refresh: "
            f"{packet_rel}: {exc}"
        )
    original_exact_scope = _parse_exact_stage_scope_files(packet_text)
    _tasks, waves = _extract_authoritative_plan_header_metadata(packet_text)
    routed_candidates = _extract_authoritative_routed_retained_candidates(packet_text)
    identity_matches_wave = waves == [normalized_wave]
    identity_matches_routed_candidate = (
        len(waves) == 1
        and routed_candidates == [normalized_wave]
    )
    if not identity_matches_wave and not identity_matches_routed_candidate:
        return False, (
            "active packet missing unique matching Wave ID or routed retained candidate "
            "for Phase B indicator scope refresh: "
            f"{packet_rel} (wave_id={normalized_wave})"
        )

    refreshed = _reconcile_phase_b_indicator_scope_text(
        packet_text,
        indicator_path=indicator_rel,
    )
    block = _render_phase_b_indicator_scope_refresh_block(
        wave_id=normalized_wave,
        plan_path=packet_rel,
        indicator_path=indicator_rel,
        changed_files=original_exact_scope or changed_files,
        broad_package_snapshot=not bool(original_exact_scope),
    )
    try:
        refreshed = _replace_phase_b_indicator_scope_refresh_block(refreshed, block)
    except ValueError as exc:
        return False, str(exc)
    if refreshed == packet_text:
        return False, None

    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(packet_full.parent),
            prefix=f".{packet_full.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(refreshed)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, packet_mode)
        os.replace(tmp_path, packet_full)
    except BaseException as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return False, (
            "atomic Phase B indicator packet scope refresh failed for "
            f"{packet_rel}: {exc}"
        )
    ok, detail = _stage_files_for_pipeline(repo_root, [packet_rel])
    if not ok:
        return False, f"git add failed for refreshed packet {packet_rel}: {detail}"
    return True, None


def _tasks_has_canonical_wave_tracker_note(repo_root: Path, *, wave_id: str) -> bool:
    """Return True when TASKS.md carries trusted same-wave tracker authority."""
    tasks_path = repo_root / "TASKS.md"
    if not tasks_path.exists():
        return False

    commit_mod = _load_commit_executor_for_tracker_sync()
    lines = tasks_path.read_text(encoding="utf-8").splitlines(keepends=True)
    ra_idx, ra_end_idx = commit_mod._find_ra_section_range(lines)
    if ra_idx is None or ra_end_idx is None:
        return False

    matching_tracker_indices = commit_mod._matching_tracker_note_indices_in_range(
        lines,
        wave_id,
        start_idx=ra_idx,
        end_idx=ra_end_idx,
    )
    canonical_tracker_indices = [
        idx
        for idx in matching_tracker_indices
        if commit_mod._is_canonical_tracker_note_line(
            lines[idx].rstrip("\n"),
            wave_id,
        )
    ]
    return (
        len(matching_tracker_indices) == 1
        and len(canonical_tracker_indices) == 1
    )


def _should_collect_l4_indicator_artifact(
    repo_root: Path,
    *,
    wave_id: str,
    wave_class: str,
    tracker_note_modified: bool,
    founder_override_token: str,
    changed_files: list[str],
) -> bool:
    if wave_class not in {"L4_STRUCTURAL", "L4_ENABLER", "MAINTENANCE"} or not wave_id:
        return False
    if not (repo_root / "TASKS.md").exists():
        return False
    indicator_path = f"reports/l4_wave_indicators/{wave_id}.json"
    return (
        tracker_note_modified
        or bool(founder_override_token)
        or indicator_path not in changed_files
        or not (repo_root / indicator_path).exists()
    )


def _phase_b_same_wave_indicator_path(wave_id: str) -> str:
    return f"reports/l4_wave_indicators/{wave_id}.json"


def _candidate_authority_spec_path(repo_root: Path, *, wave_id: str) -> Path:
    return agent_bus_path(
        repo_root,
        _active_bus_dir(),
        "meta",
        "candidate_authority",
        f"{wave_id}.spec.json",
    )


def _candidate_authority_required_from_routing_record(
    routing_record: dict[str, Any],
) -> bool:
    metadata = routing_record.get("candidate_authority")
    if isinstance(metadata, dict) and isinstance(metadata.get("required"), bool):
        return metadata["required"]
    required = routing_record.get("candidate_authority_required")
    return required if isinstance(required, bool) else False


def _candidate_authority_metadata_from_routing_record(
    routing_record: dict[str, Any],
) -> dict[str, Any] | None:
    metadata = routing_record.get("candidate_authority")
    return metadata if isinstance(metadata, dict) else None


def _prepare_candidate_authority_if_configured(
    repo_root: Path,
    *,
    wave_id: str,
    phase: str,
    review_round: str,
    context: str,
    required: bool = True,
    trusted_metadata: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Run launch-owned candidate authority before reviewer entry."""
    spec_path = _candidate_authority_spec_path(repo_root, wave_id=wave_id)
    if trusted_metadata is not None:
        trusted_spec_path = str(trusted_metadata.get("spec_path") or "").strip()
        if trusted_spec_path:
            spec_path = Path(trusted_spec_path)
            if not spec_path.is_absolute():
                spec_path = repo_root / spec_path
        elif required:
            return None, (
                f"Candidate authority launch metadata is required before {context}: "
                "missing spec_path"
            )
    if not spec_path.exists():
        if not required:
            return None, None
        return None, (
            f"Candidate authority spec is required before {context}: "
            f"missing {spec_path}"
        )
    try:
        base_spec = _candidate_authority.load_authority_spec(spec_path)
        trusted_identity = (
            trusted_metadata.get("spec_identity")
            if isinstance(trusted_metadata, dict)
            else None
        )
        if trusted_identity is None:
            if required:
                return None, (
                    "Candidate authority launch-bound spec identity is required "
                    f"before {context}"
                )
        else:
            _candidate_authority.verify_authority_spec_identity(
                repo_root,
                base_spec,
                trusted_identity,
            )
        spec = _candidate_authority.CandidateAuthoritySpec.from_mapping(
            {
                **base_spec.to_dict(),
                "phase": phase,
                "review_round": review_round,
            }
        )
        receipt = _candidate_authority.prepare_candidate_authority(
            repo_root,
            spec,
            bus_dir=_active_bus_dir(),
        )
    except _candidate_authority.CandidateAuthorityError as exc:
        return None, (
            f"Candidate authority failed before {context}: {exc}"
        )
    receipt_path = str(receipt.get("receipt_path") or "")
    try:
        _candidate_authority.verify_current_receipt(
            repo_root,
            Path(receipt_path),
            trusted_spec=spec,
            phase=phase,
            review_round=review_round,
        )
    except _candidate_authority.CandidateAuthorityError as exc:
        return None, (
            f"Candidate authority receipt verification failed before {context}: {exc}"
        )
    return receipt_path, None


def prepare_candidate_authority_if_configured(
    repo_root: Path,
    *,
    wave_id: str,
    phase: str,
    review_round: str,
    context: str,
    required: bool = True,
    trusted_metadata: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Public review-entry seam for candidate authority refresh."""
    return _prepare_candidate_authority_if_configured(
        repo_root,
        wave_id=wave_id,
        phase=phase,
        review_round=review_round,
        context=context,
        required=required,
        trusted_metadata=trusted_metadata,
    )


def _guard_candidate_authority_scope_if_configured(
    repo_root: Path,
    *,
    wave_id: str,
    context: str,
    required: bool,
    trusted_metadata: dict[str, Any] | None,
) -> str | None:
    spec_path = _candidate_authority_spec_path(repo_root, wave_id=wave_id)
    if trusted_metadata is not None:
        trusted_spec_path = str(trusted_metadata.get("spec_path") or "").strip()
        if trusted_spec_path:
            spec_path = Path(trusted_spec_path)
            if not spec_path.is_absolute():
                spec_path = repo_root / spec_path
        elif required:
            return (
                f"Candidate authority launch metadata is required before {context}: "
                "missing spec_path"
            )
    if not spec_path.exists():
        if not required:
            return None
        return f"Candidate authority spec is required before {context}: missing {spec_path}"
    try:
        base_spec = _candidate_authority.load_authority_spec(spec_path)
        trusted_identity = (
            trusted_metadata.get("spec_identity")
            if isinstance(trusted_metadata, dict)
            else None
        )
        if trusted_identity is None:
            if required:
                return (
                    "Candidate authority launch-bound spec identity is required "
                    f"before {context}"
                )
        else:
            _candidate_authority.verify_authority_spec_identity(
                repo_root,
                base_spec,
                trusted_identity,
            )
        _candidate_authority.guard_candidate_scope_before_mutation(repo_root, base_spec)
    except _candidate_authority.CandidateAuthorityError as exc:
        return f"Candidate authority scope guard failed before {context}: {exc}"
    return None


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical_json_sha256(value: Any) -> str:
    return _sha256_bytes(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    )


def _git_head_commit_or_none(repo_root: Path) -> str | None:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD^{commit}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    candidate = result.stdout.strip() if result.returncode == 0 else ""
    return candidate if _valid_commit_id(candidate) else None


def _private_attr_index_snapshot(repo_root: Path, files: list[str]) -> dict[str, Any]:
    """Read literal index objects and require identical candidate worktree bytes."""
    def git(*args: str) -> bytes:
        completed = subprocess.run(
            ["git", *args], cwd=repo_root, capture_output=True, check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
        if completed.returncode:
            raise PhaseBExecutorError(f"Cannot read prepared index authority: {args[0]}")
        return completed.stdout

    raw_index = git("ls-files", "--stage", "-z")
    entries: dict[str, tuple[str, str]] = {}
    for record in raw_index.split(b"\0"):
        if not record:
            continue
        header, raw_path = record.split(b"\t", 1)
        mode, oid, stage = header.decode("ascii").split()
        if stage != "0":
            raise PhaseBExecutorError("Prepared index contains an unmerged entry")
        entries[raw_path.decode("utf-8")] = (mode, oid)
    staged = sorted(git(
        "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD", "--",
    ).decode("utf-8").rstrip("\0").split("\0"))
    staged = [path for path in staged if path]
    if not set(staged).issubset(files):
        raise PhaseBExecutorError("Prepared index contains paths outside the review inventory")
    blobs: list[dict[str, Any]] = []
    for path in files:
        full_path = repo_root / path
        entry = entries.get(path)
        if entry is None:
            if full_path.exists() or full_path.is_symlink() or path not in staged:
                raise PhaseBExecutorError(f"Prepared path is not staged: {path}")
            blobs.append({"path": path, "mode": None, "oid": None, "sha256": None})
            continue
        mode, oid = entry
        content = git("cat-file", "blob", oid)
        file_stat = full_path.lstat()
        if mode == "120000" and stat.S_ISLNK(file_stat.st_mode):
            worktree = os.fsencode(os.readlink(full_path))
            worktree_mode = "120000"
        elif mode in {"100644", "100755"} and stat.S_ISREG(file_stat.st_mode):
            worktree = full_path.read_bytes()
            worktree_mode = "100755" if file_stat.st_mode & 0o111 else "100644"
        else:
            raise PhaseBExecutorError(f"Prepared index/worktree type mismatch: {path}")
        if content != worktree or mode != worktree_mode:
            raise PhaseBExecutorError(f"Prepared index/worktree bytes or mode mismatch: {path}")
        blobs.append({"path": path, "mode": mode, "oid": oid, "sha256": _sha256_bytes(content)})
    return {
        "head_commit": git("rev-parse", "HEAD^{commit}").decode().strip(),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD").decode().strip(),
        "index_entries_sha256": _sha256_bytes(raw_index),
        "staged_files": staged,
        "blobs": blobs,
    }


def _private_attr_candidate_binding(
    repo_root: Path, wave_id: str, routing_record: dict[str, Any],
) -> dict[str, Any]:
    """Bind existing launch metadata/spec/receipt without refreshing any of them."""
    required = _candidate_authority_required_from_routing_record(routing_record)
    metadata = _candidate_authority_metadata_from_routing_record(routing_record)
    if "candidate_authority_required" in routing_record and not isinstance(
        routing_record["candidate_authority_required"], bool,
    ):
        raise PhaseBExecutorError("Malformed private-review candidate authority requirement")
    if "candidate_authority" in routing_record and metadata is None:
        raise PhaseBExecutorError("Malformed private-review candidate authority metadata")
    if metadata is not None and "required" in metadata and not isinstance(metadata["required"], bool):
        raise PhaseBExecutorError("Malformed private-review candidate authority requirement")
    guard_error = _guard_candidate_authority_scope_if_configured(
        repo_root, wave_id=wave_id, context="private-review checkpoint",
        required=required, trusted_metadata=metadata,
    )
    if guard_error:
        raise PhaseBExecutorError(guard_error)
    spec_path = _candidate_authority_spec_path(repo_root, wave_id=wave_id)
    if metadata and metadata.get("spec_path"):
        spec_path = repo_root / metadata["spec_path"]
    receipt_path = _candidate_authority.receipt_path_for(
        repo_root, bus_dir=_active_bus_dir(), wave_id=wave_id,
        phase="phase_b", review_round=PHASE_B_BRIDGE_AUTHORITY_ROUND,
    )
    return {
        "required": required,
        "metadata": metadata,
        "spec_sha256": _sha256_bytes(spec_path.read_bytes()) if spec_path.exists() else None,
        "receipt_sha256": (
            _sha256_bytes(receipt_path.read_bytes()) if spec_path.exists() else None
        ),
    }


def _native_status_refresh_candidate(
    repo_root: Path, files: list[str], routing_record: dict[str, Any], wave_id: str,
) -> dict[str, Any]:
    """Bind a rejected status-refresh package without refreshing any approval."""
    files = sorted(set(files))
    for path in files:
        if Path(path).is_absolute() or ".." in Path(path).parts:
            raise PhaseBExecutorError("Native status supervisor has a nonlocal candidate path")
    package_raw = (repo_root / ".scratch/phase_b_supervisor_package.json").read_bytes()
    package = json.loads(package_raw)
    if (sorted(package.get("changed_files", [])) != files
            or package.get("wave_name") != wave_id):
        raise PhaseBExecutorError("Native status supervisor package inventory changed")
    config = repo_root / "mu/tools/executors/executor_config.json"
    flags = subprocess.run(
        ["git", "ls-files", "-v", "-z"], cwd=repo_root, capture_output=True, check=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    ).stdout
    return {
        "files": files,
        "index": _private_attr_index_snapshot(repo_root, files),
        "package_sha256": _sha256_bytes(package_raw),
        "candidate": _private_attr_candidate_binding(repo_root, wave_id, routing_record),
        "config_sha256": _sha256_bytes(config.read_bytes()) if config.exists() else None,
        "index_flags_sha256": _sha256_bytes(flags),
        "launch_sha256": _canonical_json_sha256({key: routing_record.get(key) for key in (
            "native_stub_packet_contract", "launch_wave_override_authority", "head_sha", "merge_sha",
            "founder_override", "founder_override_token", "pager_route",
        )}),
    }


def _private_attr_prepared_authority(
    repo_root: Path, state: dict[str, Any], *, routing_record: dict[str, Any],
    plan: dict[str, Any], plan_path: str, wave_id: str,
) -> dict[str, Any]:
    identity, error = _bridge_fix_active_identity(
        repo_root, routing_record=routing_record, plan=plan,
        plan_path=plan_path, wave_id=wave_id,
    )
    if error or identity is None:
        raise PhaseBExecutorError(error or "Missing prepared review identity")
    return {
        "version": 1,
        "identity": identity,
        "candidate": _private_attr_candidate_binding(repo_root, wave_id, routing_record),
        "index": _private_attr_index_snapshot(repo_root, state["private_attr_review_files"]),
    }


def _validate_private_attr_prepared_state(
    repo_root: Path, state: dict[str, Any], *, routing_record: dict[str, Any],
    plan: dict[str, Any], plan_path: str, wave_id: str,
) -> dict[str, Any] | None:
    """Fail before any recovery mutation; live bytes never become saved authority."""
    try:
        if _load_state(repo_root) != state:
            raise PhaseBExecutorError("Durable prepared checkpoint changed during recovery")
        payload = {key: value for key, value in state.items()
                   if key not in {"private_attr_prepared_sha256", "private_attr_post_review"}}
        if state.get("private_attr_prepared_sha256") != _canonical_json_sha256(payload):
            raise PhaseBExecutorError("Missing or mismatched prepared checkpoint digest")
        if state.get("wave_id") != wave_id or state.get("plan_path") != plan_path:
            raise PhaseBExecutorError("Prepared checkpoint wave/plan identity mismatch")
        for key in (
            "private_attr_review_files", "implementer_changed", "executor_created",
            "baseline_wave_files", "private_attr_gate_test_files",
        ):
            files = state.get(key)
            if not isinstance(files, list) or any(
                not isinstance(path, str) or not path or path.startswith("/")
                or "\\" in path or "\0" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))
                for path in files
            ) or files != sorted(set(files)):
                raise PhaseBExecutorError(f"Malformed prepared checkpoint inventory: {key}")
        if not state["private_attr_review_files"]:
            raise PhaseBExecutorError("Prepared review inventory is empty")
        if not isinstance(state.get("all_non_blocking"), list) or any(
            not isinstance(finding, dict) for finding in state["all_non_blocking"]
        ) or not isinstance(state.get("finding_history"), dict):
            raise PhaseBExecutorError("Malformed prepared findings context")
        if any(not _valid_state_int(count) for count in state["finding_history"].values()):
            raise PhaseBExecutorError("Malformed prepared finding history")
        if "deferred_packet_path" not in state or (
            state["deferred_packet_path"] is not None
            and not _valid_state_string(state["deferred_packet_path"])
        ):
            raise PhaseBExecutorError("Malformed prepared deferred identity")
        reentry = state["completed_step"].startswith("reentry_")
        review_round = state.get("private_attr_review_round")
        expected_summary = (
            ("Phase B re-entry" if reentry else "Phase B")
            + f" private-attr remediation review R{state['bridge_rounds'] + 1} for {plan_path}"
        )
        if (
            not _valid_state_int(review_round) or review_round != state["bridge_rounds"] + 1
            or state.get("private_attr_review_summary") != expected_summary
            or not _valid_state_string(state.get("private_attr_review_reader"))
        ):
            raise PhaseBExecutorError("Malformed prepared reviewer round/context identity")
        authority = state.get("private_attr_prepared_authority")
        if "private_attr_post_review" in state:
            post = _read_private_attr_post_review(repo_root, state)
            if _private_attr_post_review_path(repo_root, post, spent=True).exists():
                raise PhaseBExecutorError("Post-review continuation already consumed or interrupted")
            authority = post["authority"]
        expected = _private_attr_prepared_authority(
            repo_root, state, routing_record=routing_record, plan=plan,
            plan_path=plan_path, wave_id=wave_id,
        )
        if authority != expected:
            raise PhaseBExecutorError("Prepared checkpoint authority or staged candidate changed")
    except (PhaseBExecutorError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        return {
            "status": "error", "step": "private_attr_prepared_resume",
            "authority_error": "invalid", "errors": [str(exc)],
        }
    return None


def _private_attr_post_review_path(repo_root, post, *, spent=False):
    return agent_bus_path(repo_root, _active_bus_dir(), "executors",
        "private_attr_post_review_" + post["sha256"] + (".used" if spent else ".json"))


def _read_private_attr_post_review(repo_root, state):
    """Read the native producer's exact transition, never re-seal live bytes."""
    post = state["private_attr_post_review"]
    if (type(post) is not dict or set(post) != {"version", "prepared_sha256", "authority", "review",
            "envelope", "findings", "finding_history", "report", "generated_sha256", "sha256"}
            or type(post["version"]) is not int or post["version"] != 1):
        raise PhaseBExecutorError("Malformed post-review producer transition")
    body = {key: value for key, value in post.items() if key != "sha256"}
    if (post["sha256"] != _canonical_json_sha256(body)
            or post["prepared_sha256"] != state["private_attr_prepared_sha256"]):
        raise PhaseBExecutorError("Post-review transition seal differs")
    path = _private_attr_post_review_path(repo_root, post)
    if path.is_symlink() or json.loads(path.read_bytes()) != post:
        raise PhaseBExecutorError("Post-review producer record missing or changed")
    envelope = _read_recovered_private_attr_envelope(repo_root, post["review"]["job_id"], post["review"])
    if envelope != post["envelope"] or not _is_go_bridge_decision(envelope["decision"]):
        raise PhaseBExecutorError("Post-review reviewer output changed")
    return post


def _spend_private_attr_post_review(repo_root, state, *, terminal=False):
    post = _read_private_attr_post_review(repo_root, state)
    path = _private_attr_post_review_path(repo_root, post, spent=True)
    if terminal and path.is_file() and not path.is_symlink():
        if path.read_text() == post["sha256"]:
            return
    try:
        with path.open("x") as handle:
            handle.write(post["sha256"])
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise PhaseBExecutorError("Post-review continuation already consumed or interrupted") from exc
    return post


def _seal_private_attr_post_review(repo_root, previous, review, *, routing_record,
                                   plan, plan_path, wave_id, findings, wave_class, target_gate_id):
    """Seal only the deterministic active-report update produced by this GO.

    Original preparation/review bindings stay byte-for-byte in the checkpoint.
    All source/index entries except the already-owned active report must match.
    Archive/deletion transitions need their own authority and HOLD here.
    """
    report = _canonical_deferred_packet_relpath(wave_id)
    before = previous["private_attr_prepared_authority"]
    original = {row["path"]: row for row in before["index"]["blobs"]}
    live = repo_root / report
    if report not in original or original[report]["mode"] != "100644" or not findings:
        raise PhaseBExecutorError("Post-review transition requires the prepared active report")
    expected = _deferred_packet_text(wave_id, findings, wave_class=wave_class,
                                     target_gate_id=target_gate_id).encode()
    if live.is_symlink() or live.read_bytes() != expected:
        raise PhaseBExecutorError("Post-review generated report differs from deterministic reviewer output")
    envelope = _read_recovered_private_attr_envelope(repo_root, review["job_id"], review)
    history = dict(previous["finding_history"])
    parsed = _parse_findings_from_render("", ["BEGIN_AGENT_ENVELOPE\n" + json.dumps(envelope) + "\nEND_AGENT_ENVELOPE"])
    blocking, nonblocking = _classify_findings(parsed, history)
    deduplicated = list({_finding_key(f): f for f in nonblocking}.values())
    if blocking or deduplicated != findings:
        raise PhaseBExecutorError("Post-review report findings differ from canonical reviewer envelope")
    if not _stage_files(repo_root, [report]):
        raise PhaseBExecutorError("Cannot stage deterministic post-review report")
    after = _private_attr_prepared_authority(repo_root, previous, routing_record=routing_record,
        plan=plan, plan_path=plan_path, wave_id=wave_id)
    newer = {row["path"]: row for row in after["index"]["blobs"]}
    if (before["identity"] != after["identity"] or before["candidate"] != after["candidate"]
            or set(newer) != set(original)
            or any(original[p] != newer[p] for p in original if p != report)
            or any(before["index"][key] != after["index"][key] for key in ("head_commit", "branch"))
            or set(before["index"]["staged_files"]) - {report} != set(after["index"]["staged_files"]) - {report}
            or newer[report]["mode"] != "100644"):
        raise PhaseBExecutorError("Unrelated source/index drift during post-review generation")
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=repo_root)
    old, new = original[report], newer[report]
    restored_entries = entries.replace(f"{new['mode']} {new['oid']} 0\t{report}\0".encode(),
                                      f"{old['mode']} {old['oid']} 0\t{report}\0".encode())
    if _sha256_bytes(restored_entries) != before["index"]["index_entries_sha256"]:
        raise PhaseBExecutorError("Index outside post-review report changed")
    post = {"version": 1, "prepared_sha256": previous["private_attr_prepared_sha256"],
            "authority": after, "review": review, "envelope": envelope, "findings": findings,
            "finding_history": history, "report": report, "generated_sha256": _sha256_bytes(expected)}
    post["sha256"] = _canonical_json_sha256(post)
    path = _private_attr_post_review_path(repo_root, post)
    with path.open("x") as handle:
        json.dump(post, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    following = {**previous, "private_attr_post_review": post}
    _save_bridge_fix_transition(repo_root, previous, following)
    return following


COMMIT_READY_STATUS = "IMPLEMENTED - PIPELINE REPAIR PENDING COMMIT"


def go_receipt_covers_index(repo_root: Path, receipt_path: Any, decision: Any) -> bool:
    """Whether a pass's supervisor go still stands for the present index.

    Coverage is read from the go's own receipt: the receipt records this go's
    decision and a staged hash equal to the present index hash, computed as the
    receipt check before the commit computes it (sha256 of the bytes of
    `git diff --cached --binary`). Anything else is False, including a non-go
    decision, an empty receipt path, an unreadable receipt, a receipt without a
    staged hash and a failed Git read; the caller then refreshes the packet
    status and reviews again.
    """
    if decision not in {"COMMIT_GO", "COMMIT_GO_HOLD_PUSH"}:
        return False
    if not isinstance(receipt_path, (str, os.PathLike)) or not str(receipt_path).strip():
        return False
    try:
        receipt = json.loads((Path(repo_root) / receipt_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(receipt, dict) or receipt.get("decision") != decision:
        return False
    staged_sha = receipt.get("staged_sha")
    if not isinstance(staged_sha, str) or not staged_sha:
        return False
    try:
        staged = _git_binary_output(Path(repo_root), ["diff", "--cached", "--binary"])
    except (OSError, subprocess.SubprocessError):
        return False
    return staged is not None and staged_sha == _sha256_bytes(staged)


def commit_ready_resume_authority(
    repo_root: Path, *, bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Validate the retained private-review -> commit-ready transition read-only.

    This is deliberately limited to the observed ordinary private-attr case.
    The old checkpoint and receipt remain evidence, never current approval.
    Temporary indexes refer only to already existing Git objects; neither the
    candidate index nor the object store is rewritten to manufacture authority.
    """
    if bus_dir is not None:
        token = _ACTIVE_BUS_DIR.set(agent_bus_relpath(bus_dir))
        try:
            return commit_ready_resume_authority(repo_root)
        finally:
            _ACTIVE_BUS_DIR.reset(token)
    repo_root = Path(repo_root)

    def read(path: Path) -> bytes:
        if path.is_symlink() or not path.is_file():
            raise PhaseBExecutorError(f"Missing regular commit-ready evidence: {path}")
        return path.read_bytes()

    def git(*args: str, input: bytes | None = None, env=None) -> bytes:
        proc = subprocess.run(["git", *args], cwd=repo_root, input=input,
                              capture_output=True, env=env or {**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
        if proc.returncode:
            raise PhaseBExecutorError(f"Cannot read commit-ready Git evidence: {args[0]}")
        return proc.stdout

    state_path = _state_file_path(repo_root)
    state_raw = read(state_path)
    state = json.loads(state_raw)
    if (not isinstance(state, dict)
            or state.get("completed_step") != "private_attr_remediation_prepared_pending_review"
            or state.get("native_supervisor_reentry_exhausted")
            or _validate_resumable_state_shape(state_path, state) is not None):
        raise PhaseBExecutorError("Not a completed ordinary private-review checkpoint")
    payload = {k: v for k, v in state.items()
               if k not in {"private_attr_prepared_sha256", "private_attr_post_review"}}
    if state.get("private_attr_prepared_sha256") != _canonical_json_sha256(payload):
        raise PhaseBExecutorError("Prepared checkpoint seal changed")
    if ("implementer_mutation" not in state or _implementer_mutation_issue(state)
            or state["implementer_mutation"]["state"] != "SUCCESS_PENDING_FINALIZE"
            or state["implementer_mutation_context"]["kind"] != "private"):
        raise PhaseBExecutorError("Prepared implementer ownership is invalid")
    wave, plan_path = state["wave_id"], state["plan_path"]
    if (state["private_attr_review_round"] != state["bridge_rounds"] + 1
            or state["private_attr_review_summary"] !=
            f"Phase B private-attr remediation review R{state['private_attr_review_round']} for {plan_path}"):
        raise PhaseBExecutorError("Prepared review accounting changed")
    route_path = agent_bus_path(repo_root, _active_bus_dir(), "meta", "post_merge_routing.json")
    route_raw = read(route_path)
    route = json.loads(route_raw)
    before = state["private_attr_prepared_authority"]
    if "private_attr_post_review" in state:
        before = _read_private_attr_post_review(repo_root, state)["authority"]
    if (before["candidate"] != _private_attr_candidate_binding(repo_root, wave, route)
            or not before["candidate"]["required"]):
        raise PhaseBExecutorError("Prepared candidate/role authority changed")
    candidate_receipt = json.loads(read(_candidate_authority.receipt_path_for(
        repo_root, bus_dir=_active_bus_dir(), wave_id=wave,
        phase="phase_b", review_round=PHASE_B_BRIDGE_AUTHORITY_ROUND,
    )))
    try:
        provenance = reviewer_launch_provenance(
            repo_root, bus_dir=_active_bus_dir(),
            selected_agent=route["candidate_authority"]["spec_identity"]["reviewer_agent"],
        )
    except ExecutorCommonError as exc:
        raise PhaseBExecutorError(str(exc)) from exc
    if provenance != candidate_receipt.get("reviewer_launch_provenance"):
        raise PhaseBExecutorError("Reviewer command/model/config changed")
    current = _private_attr_index_snapshot(repo_root, state["private_attr_review_files"])
    prior = before["index"]
    if any(current[k] != prior[k] for k in ("head_commit", "branch", "staged_files")):
        raise PhaseBExecutorError("Commit-ready branch or inventory changed")
    indicator = f"reports/l4_wave_indicators/{wave}.json"
    permitted = {"TASKS.md", plan_path, indicator}
    old_blobs = {v["path"]: v for v in prior["blobs"]}
    new_blobs = {v["path"]: v for v in current["blobs"]}
    if old_blobs.keys() != new_blobs.keys() or not permitted <= old_blobs.keys():
        raise PhaseBExecutorError("Commit-ready metadata inventory changed")
    entries = git("ls-files", "--stage", "-z")
    old_entries = entries
    for name, old in old_blobs.items():
        new = new_blobs[name]
        if old == new:
            continue
        if name not in permitted or old["mode"] != new["mode"] or old["mode"] != "100644":
            raise PhaseBExecutorError(f"Unrelated candidate change: {name}")
        original = git("cat-file", "blob", old["oid"])
        if _sha256_bytes(original) != old["sha256"]:
            raise PhaseBExecutorError("Prepared blob evidence changed")
        old_entries = old_entries.replace(
            f"{new['mode']} {new['oid']} 0\t{name}\0".encode(),
            f"{old['mode']} {old['oid']} 0\t{name}\0".encode(),
        )
    if _sha256_bytes(old_entries) != prior["index_entries_sha256"]:
        raise PhaseBExecutorError("Index outside the three producer paths changed")
    flags = git("ls-files", "-v", "-z")
    if any(row[:1] != b"H" for row in flags.split(b"\0") if row):
        raise PhaseBExecutorError("Hidden index flags are not continuation authority")
    old_packet = git("cat-file", "blob", old_blobs[plan_path]["oid"]).decode()
    packet = read(repo_root / plan_path)

    def status_text(text: str, status: str) -> bytes:
        lines = text.splitlines()
        positions = [i for i, line in enumerate(lines) if line.startswith("Status:")]
        if len(positions) != 1:
            raise PhaseBExecutorError("Ambiguous packet status")
        lines[positions[0]] = f"Status: {status}"
        return "\n".join(lines).encode()

    if packet != status_text(old_packet, COMMIT_READY_STATUS):
        raise PhaseBExecutorError("Packet changed beyond the producer status transition")
    identity, error = _bridge_fix_active_identity(
        repo_root, routing_record=route, plan=load_plan_packet(repo_root, plan_path),
        plan_path=plan_path, wave_id=wave,
    )
    if error or identity != {**before["identity"], "plan_sha256": _sha256_bytes(packet)}:
        raise PhaseBExecutorError("Commit-ready invocation identity changed")
    package_path = repo_root / ".scratch/phase_b_supervisor_package.json"
    package_raw = read(package_path)
    package = json.loads(package_raw)
    if (package.get("changed_files") != current["staged_files"]
            or package.get("task_id") != identity["task_id"] or package.get("wave_name") != wave
            or package.get("bridge_status") != {"rounds": state["private_attr_review_round"],
                                                "total_rounds": state["private_attr_review_round"]}):
        raise PhaseBExecutorError("Supervisor package scope or completed review accounting changed")
    note = package["tracker_note_text"]
    spec_identity = route["candidate_authority"]["spec_identity"]
    phase_a = _load_phase_a_executor_for_launch_tracker_restore()
    try:
        native_contract = phase_a.native_stub_packet_contract_from_routing(route)
    except phase_a.PhaseAExecutorError as exc:
        raise PhaseBExecutorError(f"Commit-ready native launch authority is invalid: {exc}") from exc
    if (package.get("wave_class") != spec_identity["wave_class"]
            or (native_contract is not None
                and package.get("evidence_command") != native_contract["evidence_command"])):
        raise PhaseBExecutorError("Supervisor package class or evidence differs from launch authority")
    expected_note = read_restored_launch_tracker_note(
        repo_root, plan={**load_plan_packet(repo_root, plan_path), "content": old_packet},
        plan_path=plan_path, wave_id=wave, routing_record=route,
    )
    restored_note = expected_note is not None
    if not restored_note:
        note_date = note.split("- Tracker sync note (", 1)[1].split(",", 1)[0]
        expected_note = build_phase_b_tracker_note(
            wave_id=wave, task_id=identity["task_id"], wave_class=spec_identity["wave_class"],
            target_gate_id="G8", plan_path=plan_path, plan_content=old_packet,
            changed_files=current["staged_files"], test_files=state["private_attr_gate_test_files"],
            receipt_path=".scratch/phase_b_supervisor_package.json",
            bridge_rounds=state["private_attr_review_round"], reentry=False,
            founder_override=wave, pre_supervisor=True, tracker_date=note_date,
            packet_evidence_command=package["evidence_command"], routing_record=route,
        )
    if note != expected_note:
        raise PhaseBExecutorError("Tracker note is not the native pre-supervisor rendering")
    old_tasks = git("cat-file", "blob", old_blobs["TASKS.md"]["oid"])
    tasks = read(repo_root / "TASKS.md")
    old_notes = _same_wave_tracker_note_indices(old_tasks, wave)
    new_notes = _same_wave_tracker_note_indices(tasks, wave)
    old_lines, new_lines = old_tasks.splitlines(keepends=True), tasks.splitlines(keepends=True)
    # Restoration publishes the captured physical line, including its terminator.
    # The generic renderer publishes text and its writer appends one newline.
    expected_line = expected_note.encode() if restored_note else (expected_note + "\n").encode()
    if len(old_notes) != 1 or len(new_notes) != 1 or new_lines[new_notes[0]] != expected_line:
        raise PhaseBExecutorError("Missing exact producer tracker note")
    old_lines.pop(old_notes[0])
    new_lines.pop(new_notes[0])
    if old_lines != new_lines:
        raise PhaseBExecutorError("TASKS changed outside the same-wave tracker note")
    old_indicator = json.loads(git("cat-file", "blob", old_blobs[indicator]["oid"]))
    new_indicator = json.loads(read(repo_root / indicator))
    measured = {"repeat_run_speedup_ratio", "step_growth_slope", "repeat_run_raw_seconds",
                "step_growth_points", "collection_timestamp_utc"}
    if (old_indicator.keys() != new_indicator.keys()
            or {k: v for k, v in old_indicator.items() if k not in measured}
            != {k: v for k, v in new_indicator.items() if k not in measured}):
        raise PhaseBExecutorError("Indicator authority changed beyond fresh measurements")
    # The historical receipt must authorize the complete intermediate index,
    # including the refreshed tracker and measured indicator. Do not restamp it.
    intermediate = status_text(old_packet, PHASE_B_PRE_SUPERVISOR_PENDING_STATUS)
    intermediate_oid = git("hash-object", "--stdin", input=intermediate).decode().strip()
    if git("cat-file", "blob", intermediate_oid) != intermediate:
        raise PhaseBExecutorError("Missing retained pre-supervisor packet object")
    with tempfile.TemporaryDirectory(prefix="rcx-commit-ready-proof-") as temp:
        index = Path(temp) / "index"
        index_path = Path(os.fsdecode(git("rev-parse", "--git-path", "index")).strip())
        if not index_path.is_absolute():
            index_path = repo_root / index_path
        index.write_bytes(read(index_path))
        env = {**os.environ, "GIT_INDEX_FILE": str(index), "GIT_OPTIONAL_LOCKS": "0"}
        git("update-index", "--cacheinfo", f"100644,{intermediate_oid},{plan_path}", env=env)
        approved_sha = _sha256_bytes(git("diff", "--cached", "--binary", env=env))
    receipt_dir = agent_bus_path(repo_root, _active_bus_dir(), "meta", "pre_commit_receipts")
    receipts = []
    for path in receipt_dir.glob("*.json"):
        raw = read(path)
        value = json.loads(raw)
        if (value.get("decision") in {"COMMIT_GO", "COMMIT_GO_HOLD_PUSH"}
                and value.get("staged_sha") == approved_sha
                and value.get("package_digest") == _sha256_bytes(package_raw)[:16]
                and value.get("package_path") == str(package_path)):
            receipts.append((path, raw, value))
    if len(receipts) != 1:
        raise PhaseBExecutorError("Missing or ambiguous historical COMMIT_GO binding")
    receipt_path, receipt_raw, _receipt = receipts[0]
    db_path = agent_bus_path(repo_root, _active_bus_dir(), "bridge.db").resolve()
    # The saved summary and frozen authority remain unchanged. Match the exact
    # task sent to the reviewer, including the deterministically rendered report
    # contract, rather than accepting another task or restamping old evidence.
    review_task = _review_task_with_artifact_contract(
        state["private_attr_review_summary"],
        declared_review_artifact_contract(
            repo_root, wave_id=wave, candidate_authority_required=True,
            candidate_authority_metadata=_candidate_authority_metadata_from_routing_record(route),
        ),
    )
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        jobs = conn.execute("SELECT * FROM jobs WHERE task_text = ?", (review_task,)).fetchall()
    if (len(jobs) != 1 or jobs[0]["status"] != "DONE" or jobs[0]["terminal_decision"] != "GO"
            or jobs[0]["reader_agent"] != state["private_attr_review_reader"]
            or jobs[0]["reviewer_agent"] != route["candidate_authority"]["spec_identity"]["reviewer_agent"]):
        raise PhaseBExecutorError("Missing completed private-review owner")
    job = dict(jobs[0])
    envelope = _read_recovered_private_attr_envelope(
        repo_root, job["job_id"], {"job_id": job["job_id"], "decision": "GO"},
    )
    if _classify_findings(envelope["findings"])[0]:
        raise PhaseBExecutorError("Retained private review has blocking findings")
    return {
        "version": 1, "wave_id": wave, "plan_path": plan_path,
        "pytest_gate_timeout": state["implementer_mutation_context"]["pytest_gate_timeout"],
        "state_sha256": _sha256_bytes(state_raw), "route_sha256": _sha256_bytes(route_raw),
        "candidate": before["candidate"], "index": current, "index_flags_sha256": _sha256_bytes(flags),
        "package_sha256": _sha256_bytes(package_raw),
        "initial_receipt_path": str(receipt_path.relative_to(repo_root)),
        "initial_receipt_sha256": _sha256_bytes(receipt_raw), "approved_staged_sha": approved_sha,
        "private_review_job_id": job["job_id"],
        "private_review_sha256": _canonical_json_sha256({"job": job, "envelope": envelope}),
    }


def commit_ready_interruption_authority(
    repo_root: Path, progress: dict[str, Any], *, bus_dir: str | Path | None = None,
) -> dict[str, str]:
    """Require the retained native missing-envelope sequence, not a rejection."""
    bus = _active_bus_dir() if bus_dir is None else bus_dir
    events_path = agent_bus_path(repo_root, bus, "observability", "pipeline_agent_events.jsonl")
    if events_path.is_symlink():
        raise PhaseBExecutorError("Interrupted review events must be regular evidence")
    events = [json.loads(line) for line in events_path.read_bytes().splitlines() if line.strip()]
    if any(not isinstance(event, dict) for event in events):
        raise PhaseBExecutorError("Malformed interrupted-review event")
    package = json.loads((repo_root / ".scratch/phase_b_supervisor_package.json").read_bytes())
    relevant = [event for event in events if event.get("phase") == "phase_b"
                and event.get("wave_id") == progress["wave_id"]]
    expected = [
        ("phase_b_bridge_completed", "private_attr_bridge_go"),
        ("phase_b_final_pytest_started", "final_pytest_started"),
        ("phase_b_final_pytest_passed", "final_pytest_passed"),
        ("pre_commit_supervisor_started", "started"),
        ("pre_commit_supervisor_completed", json.loads(
            (repo_root / progress["initial_receipt_path"]).read_bytes())["decision"]),
        ("pre_commit_supervisor_started", "commit_ready_status_refresh_started"),
        ("pre_commit_supervisor_completed", "commit_ready_status_refresh_ERROR_INTERNAL"),
    ]
    tail = relevant[-len(expected):]
    test_files = ",".join(select_pytest_gate_files(progress["index"]["staged_files"], repo_root))
    if ([(e.get("event_type"), e.get("state")) for e in tail] != expected
            or any(e.get("plan_path") != progress["plan_path"] or e.get("task_id") != package["task_id"] for e in tail)
            or tail[0].get("transition_key") != progress["private_review_job_id"] + ":private_attr_bridge_go"
            or any(e.get("artifact_paths", {}).get("test_files") != test_files for e in tail[1:3])
            or tail[4].get("artifact_paths", {}).get("supervisor_receipt") != progress["initial_receipt_path"]
            or tail[-1].get("artifact_paths", {}).get("supervisor_receipt")):
        raise PhaseBExecutorError("Missing native private-GO/tests/COMMIT_GO/interrupted-review sequence")
    incomplete = []
    meta = agent_bus_path(repo_root, bus, "meta")
    for prompt in (meta / "prompts").glob("meta-*--r1-meta.txt"):
        raw = meta / "raw" / prompt.name
        if prompt.is_symlink() or raw.is_symlink():
            raise PhaseBExecutorError("Supervisor evidence must not be a symlink")
        text = prompt.read_text()
        try:
            supplied = json.loads(text.split("## Package Under Review", 1)[1].split("```json\n", 1)[1].split("\n```", 1)[0])
        except (ValueError, IndexError):
            continue
        if supplied != package:
            continue
        output = raw.read_bytes()
        if output and b"BEGIN_META_ENVELOPE" not in output and b"END_META_ENVELOPE" not in output:
            incomplete.append((prompt, raw, output))
    if len(incomplete) != 1:
        raise PhaseBExecutorError("Missing or ambiguous retained supervisor output without a terminal envelope")
    prompt, raw, output = incomplete[0]
    return {"events_sha256": _canonical_json_sha256(tail),
            "prompt_path": str(prompt.relative_to(repo_root)), "prompt_sha256": _sha256_bytes(prompt.read_bytes()),
            "raw_path": str(raw.relative_to(repo_root)), "raw_sha256": _sha256_bytes(output)}


def _resume_commit_ready_supervisor(
    repo_root: Path, plan_path: str, *, verbose: bool, invocation: dict[str, Any] | None,
) -> dict[str, Any]:
    """Spend one launcher claim on fresh approval, preserving all prior evidence."""
    try:
        authority = commit_ready_resume_authority(repo_root)
        interruption = commit_ready_interruption_authority(repo_root, authority)
        if authority["plan_path"] != plan_path:
            raise PhaseBExecutorError("Commit-ready plan mismatch")
        meta = agent_bus_path(repo_root, _active_bus_dir(), "meta")
        claimed = meta / "launch_wave_dispatch_terminal.claimed.json"
        if (not claimed.is_file() or claimed.is_symlink()
                or (meta / "launch_wave_dispatch_terminal.json").exists()):
            raise PhaseBExecutorError("Commit-ready continuation requires the native launcher claim")
        route = json.loads((meta / "post_merge_routing.json").read_bytes())
        active = invocation if invocation is not None else load_routing_record(repo_root, bus_dir=_active_bus_dir())
        if (active.get("decision") != "ROUTE_PHASE_B"
                or any(active.get(k) != route.get(k) for k in ("task_id", "wave_name"))
                or ("candidate_authority" in active and active["candidate_authority"] != route["candidate_authority"])):
            raise PhaseBExecutorError("Commit-ready dispatcher invocation changed")
        receipt = json.loads(claimed.read_bytes())
        if (receipt.get("state") != "available" or receipt.get("wave_id") != authority["wave_id"]
                or type(receipt.get("version")) is not int or receipt["version"] != 1
                or type(receipt.get("returncode")) is not int or receipt["returncode"] == 0
                or receipt.get("task_id") != route["task_id"] or receipt.get("tracked_packet") != plan_path
                or receipt.get("native_stub_packet_contract_digest") != route["native_stub_packet_contract"]["digest"]
                or receipt.get("routing_record_sha256") != authority["route_sha256"]
                or receipt.get("packet_index_sha256") != _sha256_bytes((repo_root / plan_path).read_bytes())
                or receipt.get("packet_worktree_sha256") != receipt.get("packet_index_sha256")
                or receipt.get("candidate_authority_spec_sha256") != authority["candidate"]["spec_sha256"]):
            raise PhaseBExecutorError("Claimed terminal authority changed")
        checkpoint = meta / "phase_b_commit_ready_checkpoint.json"
        if checkpoint.exists() and json.loads(checkpoint.read_bytes()) != authority:
            raise PhaseBExecutorError("Producer commit-ready checkpoint changed")
        adoption = meta / "phase_b_commit_ready_adoption.json"
        # Exclusive creation is the bounded adoption transaction. A torn or
        # interrupted adoption remains spent; no resets and no actor replay.
        claimed_hash = _sha256_bytes(claimed.read_bytes())
        prepared_raw = _state_file_path(repo_root).read_bytes()
        if _sha256_bytes(prepared_raw) != authority["state_sha256"]:
            raise PhaseBExecutorError("Prepared checkpoint changed before adoption")
        adoption_record = {"authority": authority, "interruption": interruption,
                           "terminal_sha256": claimed_hash, "state": "CLAIMED",
                           "prepared_checkpoint_text": prepared_raw.decode("utf-8")}
        with adoption.open("x", encoding="utf-8") as handle:
            json.dump(adoption_record, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        package_path = repo_root / ".scratch/phase_b_supervisor_package.json"
        package = json.loads(package_path.read_bytes())
        files = authority["index"]["staged_files"]
        gate = run_private_attr_gate(repo_root, files, timeout=authority["pytest_gate_timeout"])
        if not gate.get("passed"):
            raise PhaseBExecutorError("Commit-ready private-attribute gate failed")
        tests = _run_pytest_on_files(repo_root, select_pytest_gate_files(files, repo_root),
                                    timeout=authority["pytest_gate_timeout"])
        hold = validation_hold_result(tests, step="commit_ready_resume")
        if hold is not None:
            return hold
        if not tests.get("passed"):
            raise PhaseBExecutorError("Commit-ready final tests failed")
        if commit_ready_resume_authority(repo_root) != authority:
            raise PhaseBExecutorError("Candidate changed during continuation gates")
        review = run_pre_commit_supervisor(repo_root, package_path, verbose=verbose, bus_dir=_active_bus_dir())
        decision = review.get("parsed", {}).get("decision")
        fresh_path = review.get("receipt_path", "")
        if (review.get("exit_code") != 0 or decision not in {"COMMIT_GO", "COMMIT_GO_HOLD_PUSH"}
                or not fresh_path):
            raise PhaseBExecutorError(f"Fresh commit-ready supervisor returned {decision}")
        fresh = repo_root / fresh_path
        if (fresh.is_symlink() or fresh.resolve().parent != (meta / "pre_commit_receipts").resolve()
                or fresh.resolve() == (repo_root / authority["initial_receipt_path"]).resolve()):
            raise PhaseBExecutorError("Historical approval cannot authorize continuation")
        fresh_receipt = json.loads(fresh.read_bytes())
        diff = _git_binary_output(repo_root, ["diff", "--cached", "--binary"])
        if (diff is None or fresh_receipt.get("staged_sha") != _sha256_bytes(diff)
                or fresh_receipt.get("decision") != decision
                or fresh_receipt.get("package_digest") != authority["package_sha256"][:16]
                or fresh_receipt.get("package_path") != str(package_path)
                or commit_ready_resume_authority(repo_root) != authority
                or commit_ready_interruption_authority(repo_root, authority) != interruption
                or _sha256_bytes(claimed.read_bytes()) != claimed_hash):
            raise PhaseBExecutorError("Fresh supervisor receipt does not bind the unchanged candidate")
        branch = authority["index"]["branch"]
        handoff = prepare_commit_handoff(
            repo_root, wave_id=authority["wave_id"], task_id=package["task_id"],
            wave_class=package["wave_class"], target_gate_id="G8",
            target_branch=branch, branch_prefix=branch.split("/", 1)[0],
            tracker_note_text=package["tracker_note_text"], files_to_stage=files,
            fixes_implemented=package.get("fixes_implemented", []),
            commit_message=f"feat: Phase B implementation for {authority['wave_id']}",
            pr_title=f"feat: Phase B - {authority['wave_id']}",
            pr_body=f"Phase B implementation per locked plan at {plan_path}",
            pre_commit_receipt_path=fresh_path, tracked_packet=plan_path,
            supervisor_lane=package["lane"], deferred_items=package["deferred_items"],
            bridge_status=package["bridge_status"], scope_items=package["scope_items"],
            evidence_handles=package["evidence_handles"], pager_route=route.get("pager_route"),
            bus_dir=_active_bus_dir(),
        )
        if (commit_ready_resume_authority(repo_root) != authority
                or json.loads(adoption.read_bytes()) != adoption_record):
            raise PhaseBExecutorError("Preserved authority changed during handoff")
        # Use normal terminal ownership consumption only after the handoff.
        # The immutable adoption retains the exact original checkpoint bytes;
        # leaving it active would make the dispatcher reject a valid handoff
        # as outstanding implementer ownership.
        _clear_state(repo_root, terminal_success=True)
        if _state_file_path(repo_root).exists():
            raise PhaseBExecutorError("Completed ownership could not be consumed")
        return {"status": "commit_ready", "resumed_from": "commit_ready_status_supervisor",
                "wave_id": authority["wave_id"], "plan_path": plan_path,
                "handoff_path": str(handoff), "receipt_path": fresh_path,
                "preserved_checkpoint_path": str(adoption),
                "pre_commit_decision": decision, "implementer_invoked": False,
                "agent_review_ran": False, "bridge_rounds": package["bridge_status"]["total_rounds"]}
    except (PhaseBExecutorError, OSError, ValueError, KeyError, TypeError, IndexError, sqlite3.Error) as exc:
        return {"status": "error", "step": "commit_ready_resume", "authority_error": "invalid_or_spent",
                "errors": [str(exc)]}


def _read_recovered_private_attr_envelope(
    repo_root: Path, job_id: str, bridge_result: dict[str, Any],
) -> dict[str, Any]:
    """Consume the retained canonical reviewer turn for this exact bridge job."""
    if bridge_result.get("job_id") != job_id:
        raise PhaseBExecutorError("Recovered reviewer job identity mismatch")
    db_path = agent_bus_path(repo_root, _active_bus_dir(), "bridge.db").resolve()
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        turns = conn.execute(
            "SELECT t.* FROM turns t JOIN jobs j ON j.job_id = t.job_id "
            "WHERE t.job_id = ? AND t.round_no = j.current_round "
            "AND t.agent_role = 'reviewer' AND t.is_canonical = 1 "
            "AND t.status = 'completed'", (job_id,),
        ).fetchall()
    if len(turns) != 1:
        raise PhaseBExecutorError("Missing or ambiguous retained recovered reviewer turn")
    turn = turns[0]
    envelope = json.loads(turn["envelope_json"] or "null")
    if not isinstance(envelope, dict):
        raise PhaseBExecutorError("Recovered reviewer envelope must be an object")
    for key in ("job_id", "turn_id", "agent_role", "decision", "summary", "request_for_next_agent"):
        if not isinstance(envelope.get(key), str):
            raise PhaseBExecutorError(f"Malformed recovered reviewer envelope: {key}")
    if (
        envelope["job_id"] != job_id or envelope["turn_id"] != turn["turn_id"]
        or not re.fullmatch(rf"{re.escape(job_id)}--r{turn['round_no']}-reviewer-[0-9a-f]{{8}}", turn["turn_id"])
        or envelope["agent_role"] != "reviewer"
        or envelope["decision"] != turn["decision"]
        or envelope["decision"] != bridge_result.get("decision")
        or envelope["decision"] not in RECOGNIZED_BRIDGE_DECISIONS
    ):
        raise PhaseBExecutorError("Recovered reviewer job/turn/decision identity mismatch")
    for key in ("findings", "touched_files_claimed", "validations_claimed"):
        if not isinstance(envelope.get(key), list):
            raise PhaseBExecutorError(f"Malformed recovered reviewer envelope: {key}")
    if any(not isinstance(path, str) for path in envelope["touched_files_claimed"]):
        raise PhaseBExecutorError("Malformed recovered reviewer touched files")
    for finding in envelope["findings"]:
        if not isinstance(finding, dict) or any(
            not isinstance(finding.get(key), str)
            for key in ("title", "file", "evidence_cmd", "evidence_result")
        ):
            raise PhaseBExecutorError("Malformed recovered reviewer finding")
        if (
            finding.get("class") not in {"DEFECT", "POLICY_BOUND", "DOC_ACCURACY"}
            or finding.get("severity") not in {"low", "medium", "high", "critical"}
            or finding.get("status") not in {"new", "addressed", "persisting", "blocked"}
            or not _valid_state_int(finding.get("line_start"))
            or not _valid_state_int(finding.get("line_end"))
            or finding["line_end"] < finding["line_start"]
        ):
            raise PhaseBExecutorError("Malformed recovered reviewer finding schema")
        if "disposition" in finding and finding["disposition"] not in ALLOWED_FINDING_DISPOSITIONS:
            raise PhaseBExecutorError("Malformed recovered reviewer finding disposition")
    for validation in envelope["validations_claimed"]:
        if not isinstance(validation, dict) or not isinstance(validation.get("command"), str) or validation.get("result") not in {"pass", "fail", "not_run"}:
            raise PhaseBExecutorError("Malformed recovered reviewer validation")
    return envelope


def _bridge_fix_active_identity(
    repo_root: Path,
    *,
    routing_record: dict[str, Any],
    plan: dict[str, Any],
    plan_path: str,
    wave_id: str,
    refresh_plan: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve bridge-fix identity from live invocation authority, not checkpoint data."""
    candidate_required = _candidate_authority_required_from_routing_record(routing_record)
    metadata = routing_record.get("candidate_authority")
    spec_identity: dict[str, Any] | None = None
    if metadata is not None:
        if not isinstance(metadata, dict):
            return None, "active-run candidate_authority must be an object"
        raw_spec_identity = metadata.get("spec_identity")
        if raw_spec_identity is not None:
            if not isinstance(raw_spec_identity, dict):
                return None, "active-run candidate_authority.spec_identity must be an object"
            spec_identity = raw_spec_identity
        elif candidate_required:
            return None, "active-run candidate authority is missing spec_identity"
    elif candidate_required:
        return None, "active-run candidate authority metadata is missing"

    def _commit_value(label: str, value: Any) -> tuple[str | None, str | None]:
        if value is None or value == "":
            return None, None
        if not _valid_commit_id(value):
            return None, f"active-run {label} must be a canonical commit id"
        return value, None

    comparison_commit: str | None = None
    comparison_sources = (
        (
            "candidate_authority.spec_identity.comparison_commit",
            spec_identity.get("comparison_commit") if spec_identity is not None else None,
        ),
        ("comparison_commit", routing_record.get("comparison_commit")),
        ("merge_sha", routing_record.get("merge_sha")),
        ("head_sha", routing_record.get("head_sha")),
    )
    for label, raw_value in comparison_sources:
        candidate, error = _commit_value(label, raw_value)
        if error is not None:
            return None, error
        if candidate is not None:
            comparison_commit = candidate
            break

    base_commit: str | None = None
    for label, raw_value in (
        ("head_sha", routing_record.get("head_sha")),
        ("merge_sha", routing_record.get("merge_sha")),
    ):
        candidate, error = _commit_value(label, raw_value)
        if error is not None:
            return None, error
        if candidate is not None:
            base_commit = candidate
            break

    live_head = _git_head_commit_or_none(repo_root)
    comparison_commit = comparison_commit or live_head or BRIDGE_FIX_UNAVAILABLE_COMMIT
    base_commit = base_commit or comparison_commit
    if candidate_required and comparison_commit == BRIDGE_FIX_UNAVAILABLE_COMMIT:
        return None, "active-run candidate authority has no comparison commit"

    # Pre-review package preparation may atomically refresh the governing
    # packet (for example, to reconcile the same-wave L4 indicator scope).
    # The plan was initially loaded before that boundary, so re-read it for
    # every bridge-fix identity check.  Updating the shared plan object keeps a
    # newly constructed prompt and its identity digest bound to the same live
    # packet bytes.  Re-reading again during _apply_bridge_fix also closes the
    # interval between sealing and actor invocation instead of trusting this
    # cache on the validation pass.
    if refresh_plan and plan_path and not plan_path.startswith("<"):
        try:
            live_plan = load_plan_packet(repo_root, plan_path)
        except (PhaseBExecutorError, OSError, RuntimeError, UnicodeError, ValueError) as exc:
            return None, f"active-run governing plan refresh failed: {exc}"
        plan_content = live_plan.get("content")
        plan["content"] = plan_content
    else:
        plan_content = plan.get("content")
    if not isinstance(plan_content, str):
        return None, "active-run governing plan content must be text"
    try:
        plan_sha256 = _sha256_bytes(plan_content.encode("utf-8"))
    except UnicodeEncodeError as exc:
        return None, f"active-run governing plan cannot be hashed as UTF-8: {exc}"
    task_id = _phase_b_task_id(routing_record, plan)
    if not task_id:
        return None, "active-run task_id must be non-empty text"
    return {
        "wave_id": wave_id,
        "task_id": task_id,
        "base_commit": base_commit,
        "comparison_commit": comparison_commit,
        "plan_path": plan_path,
        "plan_sha256": plan_sha256,
    }, None


def _build_bridge_fix_authority_fields(
    repo_root: Path,
    *,
    active_identity: dict[str, Any],
    round_num: int,
    bridge_decision: str,
    bridge_findings: str,
    review_transition_identity: str,
    prompt: str,
    scope_files: list[str],
) -> dict[str, Any]:
    """Seal exact ordinary bridge-fix input plus independent checkpoint anchors."""
    if not _valid_state_int(round_num) or round_num <= 0:
        raise PhaseBExecutorError("bridge-fix authority round must be a positive integer")
    if bridge_decision not in {"REQUEST_CHANGES", "NO_GO"}:
        raise PhaseBExecutorError("bridge-fix authority decision must be REQUEST_CHANGES or NO_GO")
    if not _valid_state_string(bridge_findings):
        raise PhaseBExecutorError("bridge-fix authority findings must be non-empty text")
    if not _valid_state_string(review_transition_identity):
        raise PhaseBExecutorError("bridge-fix review transition identity must be non-empty text")
    if not _valid_state_string(prompt):
        raise PhaseBExecutorError("bridge-fix prompt builder must return non-empty text")
    if set(active_identity) != BRIDGE_FIX_PLAN_IDENTITY_FIELDS:
        raise PhaseBExecutorError("bridge-fix active identity is incomplete")

    normalized_scope_files = sorted(set(scope_files))
    if not normalized_scope_files or any(
        not _valid_state_string(path) for path in normalized_scope_files
    ):
        raise PhaseBExecutorError("bridge-fix pre-actor scope must contain canonical text paths")
    checkpoint_id = uuid.uuid4().hex
    checkpoint_transition_identity = f"bridge_fix_pending:{checkpoint_id}"
    findings_sha256 = _sha256_bytes(bridge_findings.encode("utf-8"))
    prompt_sha256 = _sha256_bytes(prompt.encode("utf-8"))
    scope_fingerprint = _bridge_scope_fingerprint(repo_root, normalized_scope_files)
    authority: dict[str, Any] = {
        "version": BRIDGE_FIX_PLAN_AUTHORITY_VERSION,
        "kind": BRIDGE_FIX_PLAN_AUTHORITY_KIND,
        "identity": dict(active_identity),
        "round": round_num,
        "bridge_decision": bridge_decision,
        "bridge_findings": bridge_findings,
        "bridge_findings_sha256": findings_sha256,
        "review_transition_identity": review_transition_identity,
        "checkpoint_id": checkpoint_id,
        "checkpoint_transition_identity": checkpoint_transition_identity,
        "prompt": prompt,
        "prompt_sha256": prompt_sha256,
        "pre_actor_scope_files": normalized_scope_files,
        "pre_actor_scope_fingerprint": scope_fingerprint,
    }
    authority["authority_sha256"] = _canonical_json_sha256(authority)
    return {
        "bridge_fix_plan_authority": authority,
        "bridge_fix_checkpoint_id": checkpoint_id,
        "bridge_fix_checkpoint_transition_identity": checkpoint_transition_identity,
        "bridge_fix_review_transition_identity": review_transition_identity,
        "bridge_fix_expected_authority_sha256": authority["authority_sha256"],
        "bridge_fix_task_id": active_identity["task_id"],
        "bridge_fix_base_commit": active_identity["base_commit"],
        "bridge_fix_comparison_commit": active_identity["comparison_commit"],
        "bridge_fix_plan_sha256": active_identity["plan_sha256"],
        "bridge_fix_findings_sha256": findings_sha256,
        "bridge_fix_pre_actor_scope_files": normalized_scope_files,
        "bridge_fix_pre_actor_scope_fingerprint": scope_fingerprint,
    }


def _bridge_fix_active_context_issue(
    state: dict[str, Any],
    active_identity: dict[str, Any],
) -> tuple[str, str] | None:
    """Bind sealed self-authentication back to independently loaded run truth."""
    authority = state.get("bridge_fix_plan_authority")
    if not isinstance(authority, dict) or not isinstance(authority.get("identity"), dict):
        return "malformed", "bridge-fix authority identity is unavailable"
    if authority["identity"] != active_identity:
        return "active_context_mismatch", "bridge-fix authority identity does not match the active run"
    if state.get("wave_id") != active_identity["wave_id"]:
        return "active_context_mismatch", "checkpoint wave_id does not match the active run"
    if state.get("plan_path") != active_identity["plan_path"]:
        return "active_context_mismatch", "checkpoint plan_path does not match the active run"
    if state.get("bridge_fix_task_id") != active_identity["task_id"]:
        return "active_context_mismatch", "checkpoint task_id does not match the active run"
    if state.get("bridge_fix_base_commit") != active_identity["base_commit"]:
        return "active_context_mismatch", "checkpoint base commit does not match the active run"
    if state.get("bridge_fix_comparison_commit") != active_identity["comparison_commit"]:
        return "active_context_mismatch", "checkpoint comparison commit does not match the active run"
    return None


def _bridge_fix_outcome_invocation_issue(
    state: dict[str, Any], routing_record: dict[str, Any], plan_path: str | None,
) -> tuple[str, str] | None:
    """Check independent invocation identity before adopting a saved plan snapshot."""
    waves = [routing_record[key] for key in ("wave_name", "wave_id") if key in routing_record]
    for wave in waves:
        if not _valid_state_string(wave) or normalize_wave_id(wave) != state["wave_id"]:
            return "active_context_mismatch", "recovery routing wave does not match checkpoint"
    routed_plan = _dispatcher_handoff_plan_path(routing_record)
    if routed_plan and routed_plan != state["plan_path"]:
        return "active_context_mismatch", "recovery routing plan does not match checkpoint"
    if plan_path is None:
        if not waves:
            return "active_context_mismatch", "planless recovery requires an independent routing wave"
        # Match the existing synthetic plan convention without deriving from
        # the checkpoint or reading an actor-mutable packet.
        expected_plan = routed_plan or f"<planless:{waves[0]}>"
        if expected_plan != state["plan_path"]:
            return "active_context_mismatch", "recovery requires independent matching plan authority"
    elif plan_path != state["plan_path"]:
        return "active_context_mismatch", "recovery invocation plan does not match checkpoint"
    return None


def _launch_tracker_restore_marker_required(plan_content: str) -> bool:
    """Recognize only the launcher's exact native work-item opt-in.

    Merely discussing tracker restoration must never activate this path.  The
    marker is therefore an exact numbered item in the canonical Work items H2,
    which also lets the native packet contract bind it to launch-time truth.
    """
    in_work_items = False
    exact_markers = 0
    reserved_items = 0
    for line in str(plan_content or "").splitlines():
        stripped = line.strip()
        if re.match(r"^##(?!#)(?:\s+|$)", stripped):
            in_work_items = stripped == "## Work items"
            continue
        if not in_work_items:
            continue
        match = re.match(r"^\d+\.\s+(.+)$", line)
        if match is None:
            continue
        item = match.group(1)
        if item.startswith("Phase-B-Launch-Tracker-Restore:"):
            reserved_items += 1
            if item == LAUNCH_TRACKER_RESTORE_MARKER:
                exact_markers += 1
    if reserved_items == 0:
        return False
    if reserved_items != 1 or exact_markers != 1:
        raise LaunchTrackerRestoreError(
            "malformed",
            "launch-tracker restore opt-in must be exactly one canonical "
            f"Work item: {LAUNCH_TRACKER_RESTORE_MARKER!r}",
        )
    return True


def _load_phase_a_executor_for_launch_tracker_restore() -> Any:
    try:
        import phase_a_executor as phase_a_mod  # type: ignore[import-not-found]
    except ImportError:
        module_path = SCRIPT_DIR / "phase_a_executor.py"
        spec = importlib.util.spec_from_file_location(
            "phase_a_executor_launch_tracker_restore",
            str(module_path),
        )
        if spec is None or spec.loader is None:
            raise LaunchTrackerRestoreError(
                "missing",
                f"cannot load native packet validator from {module_path}",
            )
        phase_a_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = phase_a_mod
        spec.loader.exec_module(phase_a_mod)
    return phase_a_mod


def _launch_tracker_restore_source_repo_root() -> Path:
    """Return the repository supplying this loaded Phase B implementation."""
    return SCRIPT_DIR.parents[2]


def _git_resolve_commit(repo_root: Path, revision: str) -> str:
    result = subprocess.run(
        ["git", "rev-parse", f"{revision}^{{commit}}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise LaunchTrackerRestoreError(
            "missing",
            f"cannot resolve {revision!r} in {repo_root}: {detail}",
        )
    resolved = result.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40,64}", resolved):
        raise LaunchTrackerRestoreError(
            "malformed",
            f"git resolved {revision!r} to a noncanonical object id: {resolved!r}",
        )
    return resolved


def _resolve_launch_tracker_restore_authority(
    repo_root: Path,
    *,
    plan: dict[str, Any],
    plan_path: str,
    wave_id: str,
    routing_record: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], Any, dict[str, Any]]:
    """Resolve one exact launch base from existing launch-owned authorities."""
    try:
        launch_route = load_routing_record(repo_root, bus_dir=_active_bus_dir())
    except (ExecutorCommonError, OSError, ValueError, TypeError) as exc:
        raise LaunchTrackerRestoreError(
            "missing",
            f"launch-bound routing authority is unavailable: {exc}",
        ) from exc
    if not isinstance(launch_route, dict):
        raise LaunchTrackerRestoreError(
            "malformed",
            "launch-bound routing authority must be a JSON object",
        )

    phase_a_mod = _load_phase_a_executor_for_launch_tracker_restore()
    try:
        phase_a_mod.validate_native_stub_packet_contract(
            launch_route,
            plan_path,
            str(plan.get("content") or ""),
            allow_post_lock_machine_sections=True,
        )
        native_contract = phase_a_mod.native_stub_packet_contract_from_routing(
            launch_route
        )
    except Exception as exc:
        raise LaunchTrackerRestoreError(
            "drifted",
            f"launch-bound native packet authority did not validate: {exc}",
        ) from exc
    if not isinstance(native_contract, dict):
        raise LaunchTrackerRestoreError(
            "missing",
            "launch-bound native packet contract is required",
        )
    work_items = native_contract.get("work_items")
    if (
        not isinstance(work_items, list)
        or work_items.count(LAUNCH_TRACKER_RESTORE_MARKER) != 1
    ):
        raise LaunchTrackerRestoreError(
            "drifted",
            "launch-bound native packet contract does not contain exactly one "
            "tracker-restore opt-in",
        )

    contract_identity = native_contract.get("identity")
    if not isinstance(contract_identity, dict):
        raise LaunchTrackerRestoreError(
            "malformed",
            "launch-bound native packet identity must be an object",
        )
    plan_task_id = str(plan.get("task_id") or "").strip()
    if (
        contract_identity.get("wave_id") != wave_id
        or contract_identity.get("tracked_packet") != plan_path
        or contract_identity.get("task_id") != plan_task_id
    ):
        raise LaunchTrackerRestoreError(
            "drifted",
            "launch-bound packet identity does not match the current Phase B invocation",
        )
    for key, expected in (("wave_name", wave_id), ("task_id", plan_task_id)):
        observed = routing_record.get(key)
        if observed not in (None, "") and observed != expected:
            raise LaunchTrackerRestoreError(
                "drifted",
                f"Phase B routing {key} does not match launch-bound authority",
            )

    if launch_route.get("candidate_authority_required") is not True:
        raise LaunchTrackerRestoreError(
            "missing",
            "launch-bound candidate authority is not required",
        )
    metadata = launch_route.get("candidate_authority")
    if not isinstance(metadata, dict):
        raise LaunchTrackerRestoreError(
            "missing",
            "launch-bound candidate authority metadata is missing",
        )
    if metadata.get("required") is not True:
        raise LaunchTrackerRestoreError(
            "malformed",
            "launch-bound candidate authority metadata must declare required=true",
        )
    raw_spec_path = metadata.get("spec_path")
    trusted_identity = metadata.get("spec_identity")
    if not isinstance(raw_spec_path, str) or not raw_spec_path.strip():
        raise LaunchTrackerRestoreError(
            "missing",
            "launch-bound candidate authority spec_path is missing",
        )
    if not isinstance(trusted_identity, dict):
        raise LaunchTrackerRestoreError(
            "missing",
            "launch-bound candidate authority spec_identity is missing",
        )
    spec_path = Path(raw_spec_path)
    if not spec_path.is_absolute():
        spec_path = repo_root / spec_path
    expected_spec_path = _candidate_authority_spec_path(
        repo_root,
        wave_id=wave_id,
    )
    if spec_path.resolve(strict=False) != expected_spec_path.resolve(strict=False):
        raise LaunchTrackerRestoreError(
            "drifted",
            "launch-bound candidate authority spec_path is outside the active wave bus",
        )
    if not expected_spec_path.exists():
        raise LaunchTrackerRestoreError(
            "missing",
            f"launch-bound candidate authority spec is missing: {expected_spec_path}",
        )
    try:
        authority_spec = _candidate_authority.load_authority_spec(expected_spec_path)
        verified_identity = _candidate_authority.verify_authority_spec_identity(
            repo_root,
            authority_spec,
            trusted_identity,
        )
        comparison_commit = _candidate_authority.validate_comparison_commit(
            repo_root,
            authority_spec.comparison_commit,
        )
    except _candidate_authority.CandidateAuthorityError as exc:
        message = str(exc)
        error_kind = "malformed" if (
            "not JSON" in message
            or "must be" in message
            or "cannot read" in message
        ) else "drifted"
        raise LaunchTrackerRestoreError(
            error_kind,
            f"launch-bound candidate authority did not validate: {exc}",
        ) from exc
    expected_indicator = _phase_b_same_wave_indicator_path(wave_id)
    required_allowlist = {"TASKS.md", plan_path, expected_indicator}
    if (
        authority_spec.wave_id != wave_id
        or authority_spec.plan_path != plan_path
        or authority_spec.require_l4_staged is not True
        or not required_allowlist.issubset(set(authority_spec.candidate_allowlist))
        or authority_spec.indicator_artifact_ref != expected_indicator
    ):
        raise LaunchTrackerRestoreError(
            "drifted",
            "candidate authority is not bound to the current packet, tracker, and "
            "same-wave staged L4 artifact",
        )

    route_head = launch_route.get("head_sha")
    route_merge = launch_route.get("merge_sha")
    identity_comparison = trusted_identity.get("comparison_commit")
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40,64}", value)
        for value in (route_head, route_merge, identity_comparison)
    ):
        raise LaunchTrackerRestoreError(
            "malformed",
            "launch route and candidate identity must carry canonical exact-base commits",
        )
    if not (
        route_head == route_merge == identity_comparison == comparison_commit
    ):
        raise LaunchTrackerRestoreError(
            "drifted",
            "launch route, merge, and candidate comparison authorities disagree",
        )

    source_root = _launch_tracker_restore_source_repo_root().resolve()
    target_root = repo_root.resolve()
    source_head = _git_resolve_commit(source_root, "HEAD")
    target_head = _git_resolve_commit(target_root, "HEAD")
    if source_head != comparison_commit or target_head != comparison_commit:
        raise LaunchTrackerRestoreError(
            "stale",
            "loaded executor source HEAD, target HEAD, and launch comparison base "
            "must be exactly equal",
        )

    branch_prefix, target_branch, branch_error = (
        _launch_target_branch_authority_from_routing_record(
            launch_route,
            wave_id=wave_id,
        )
    )
    if branch_error is not None:
        raise LaunchTrackerRestoreError("malformed", branch_error)
    if target_branch:
        branch_result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(target_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if branch_result.returncode != 0 or branch_result.stdout.strip() != target_branch:
            raise LaunchTrackerRestoreError(
                "stale",
                "current target branch no longer matches launch-bound branch authority",
            )

    envelope = launch_route.get("native_stub_packet_contract")
    native_digest = envelope.get("digest") if isinstance(envelope, dict) else None
    spec_hash = verified_identity.get("spec_hash")
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
        for value in (native_digest, spec_hash)
    ):
        raise LaunchTrackerRestoreError(
            "malformed",
            "launch-bound packet and candidate identities require canonical digests",
        )
    authority = {
        "wave_id": wave_id,
        "task_id": plan_task_id,
        "plan_path": plan_path,
        "source_head": source_head,
        "target_head": target_head,
        "route_head": route_head,
        "route_merge": route_merge,
        "comparison_commit": comparison_commit,
        "native_contract_digest": native_digest,
        "candidate_spec_hash": spec_hash,
        "candidate_spec_path": str(expected_spec_path.resolve(strict=False)),
        "branch_prefix": branch_prefix,
        "target_branch": target_branch,
    }
    authority["authority_sha256"] = _canonical_json_sha256(authority)
    return authority, launch_route, authority_spec, native_contract


def _launch_tracker_note_lines(raw_tasks: bytes) -> list[str]:
    try:
        return [line.decode("utf-8") for line in raw_tasks.splitlines(keepends=True)]
    except UnicodeDecodeError as exc:
        raise LaunchTrackerRestoreError(
            "malformed",
            f"TASKS.md is not strict UTF-8: {exc}",
        ) from exc


def _same_wave_tracker_note_indices(raw_tasks: bytes, wave_id: str) -> list[int]:
    lines = _launch_tracker_note_lines(raw_tasks)
    commit_mod = _load_commit_executor_for_tracker_sync()
    ra_idx, ra_end_idx = commit_mod._find_ra_section_range(lines)
    if ra_idx is None or ra_end_idx is None:
        raise LaunchTrackerRestoreError(
            "missing",
            "TASKS.md does not contain the active ## Ra tracker section",
        )
    return commit_mod._matching_tracker_note_indices_in_range(
        lines,
        wave_id,
        start_idx=ra_idx,
        end_idx=ra_end_idx,
    )


def _validate_launch_tracker_note_authority(
    note_text: str,
    *,
    authority: dict[str, Any],
    authority_spec: Any,
    native_contract: dict[str, Any],
    launch_route: dict[str, Any],
) -> None:
    """Require launch values to occupy their canonical tracker fields."""
    identity = native_contract["identity"]
    wave_id = str(authority["wave_id"])
    title = str(identity["title"]).rstrip(".")
    expected_header = (
        f"- Tracker sync note ({identity['date']}, {wave_id}): "
        f"**{title}.**. "
    )
    if not note_text.startswith(expected_header) or not note_text.endswith("."):
        raise LaunchTrackerRestoreError(
            "drifted",
            "same-wave tracker note header/date/wave/title is not launch-bound",
        )
    body = note_text[len(expected_header) :]
    founder_override = str(launch_route.get("founder_override") or "").strip()
    if not founder_override:
        raise LaunchTrackerRestoreError(
            "missing",
            "launch route is missing founder_override tracker authority",
        )

    expected_fields = (
        ("Class", f"Class: {authority_spec.wave_class}"),
        ("Packet", f"Packet: `{authority['plan_path']}`"),
        (
            "evidence_command",
            f"evidence_command: `{native_contract['evidence_command']}`",
        ),
        (
            "FOUNDER_OVERRIDE",
            f"FOUNDER_OVERRIDE:{founder_override}",
        ),
        (
            "indicator_artifact_ref",
            f"indicator_artifact_ref: {authority_spec.indicator_artifact_ref}",
        ),
        (
            "indicator_collection_command",
            "indicator_collection_command: "
            f"{authority_spec.indicator_collection_command}",
        ),
    )
    field_positions: dict[str, int] = {}
    for label, rendered in expected_fields:
        label_prefix = (
            "FOUNDER_OVERRIDE:"
            if label == "FOUNDER_OVERRIDE"
            else f"{label}:"
        )
        label_matches = list(
            re.finditer(
                rf"(?:^|\. ){re.escape(label_prefix)}",
                body,
            )
        )
        expected_matches = list(
            re.finditer(
                rf"(?:^|\. ){re.escape(rendered)}"
                r"(?=\. (?:[A-Za-z_][A-Za-z0-9_]*:|FOUNDER_OVERRIDE:)|\.$)",
                body,
            )
        )
        if len(label_matches) != 1 or len(expected_matches) != 1:
            raise LaunchTrackerRestoreError(
                "drifted",
                f"same-wave tracker field {label} is missing, duplicated, or drifted",
            )
        field_positions[label] = expected_matches[0].start()

    target_gate_matches = list(
        re.finditer(
            r"(?:^|\. )target_gate_id: ([A-Za-z0-9_-]+)(?=\. )",
            body,
        )
    )
    if len(target_gate_matches) != 1:
        raise LaunchTrackerRestoreError(
            "malformed",
            "same-wave tracker note must contain exactly one canonical target_gate_id field",
        )
    ordered_positions = [
        field_positions["Class"],
        target_gate_matches[0].start(),
        field_positions["Packet"],
        field_positions["evidence_command"],
        field_positions["FOUNDER_OVERRIDE"],
        field_positions["indicator_artifact_ref"],
        field_positions["indicator_collection_command"],
    ]
    if ordered_positions != sorted(ordered_positions):
        raise LaunchTrackerRestoreError(
            "drifted",
            "same-wave tracker authority fields are outside canonical launcher order",
        )


def _capture_launch_tracker_note(
    repo_root: Path,
    *,
    authority: dict[str, Any],
    authority_spec: Any,
    native_contract: dict[str, Any],
    launch_route: dict[str, Any],
) -> dict[str, Any]:
    tasks_path = repo_root / "TASKS.md"
    try:
        raw_tasks = tasks_path.read_bytes()
    except OSError as exc:
        raise LaunchTrackerRestoreError(
            "missing",
            f"launcher tracker authority is unavailable: {tasks_path}: {exc}",
        ) from exc
    lines = _launch_tracker_note_lines(raw_tasks)
    wave_id = str(authority["wave_id"])
    commit_mod = _load_commit_executor_for_tracker_sync()
    ra_idx, ra_end_idx = commit_mod._find_ra_section_range(lines)
    if ra_idx is None or ra_end_idx is None:
        raise LaunchTrackerRestoreError(
            "missing",
            "TASKS.md does not contain the active ## Ra tracker section",
        )
    matching = commit_mod._matching_tracker_note_indices_in_range(
        lines,
        wave_id,
        start_idx=ra_idx,
        end_idx=ra_end_idx,
    )
    canonical = [
        index
        for index in matching
        if commit_mod._is_canonical_tracker_note_line(
            lines[index].rstrip("\r\n"),
            wave_id,
        )
    ]
    if len(matching) != 1 or len(canonical) != 1:
        error_kind = "missing" if not matching else "malformed"
        raise LaunchTrackerRestoreError(
            error_kind,
            "launcher truth must contain exactly one canonical same-wave tracker note",
    )
    note_index = canonical[0]
    note_text = lines[note_index].rstrip("\r\n")
    _validate_launch_tracker_note_authority(
        note_text,
        authority=authority,
        authority_spec=authority_spec,
        native_contract=native_contract,
        launch_route=launch_route,
    )

    raw_lines = raw_tasks.splitlines(keepends=True)
    note_bytes = raw_lines[note_index]
    offset = sum(len(line) for line in raw_lines[:note_index])
    end = offset + len(note_bytes)
    removed_tasks = raw_tasks[:offset] + raw_tasks[end:]
    anchor_size = LAUNCH_TRACKER_RESTORE_ANCHOR_BYTES
    left_anchor = raw_tasks[max(0, offset - anchor_size) : offset]
    right_anchor = raw_tasks[end : end + anchor_size]
    state: dict[str, Any] = {
        "version": LAUNCH_TRACKER_RESTORE_STATE_VERSION,
        "status": "captured",
        "wave_id": wave_id,
        "task_id": authority["task_id"],
        "plan_path": authority["plan_path"],
        "base_commit": authority["comparison_commit"],
        "tasks_path": "TASKS.md",
        "note_b64": base64.b64encode(note_bytes).decode("ascii"),
        "note_sha256": _sha256_bytes(note_bytes),
        "note_offset": offset,
        "left_anchor_b64": base64.b64encode(left_anchor).decode("ascii"),
        "right_anchor_b64": base64.b64encode(right_anchor).decode("ascii"),
        "original_tasks_sha256": _sha256_bytes(raw_tasks),
        "removed_tasks_sha256": _sha256_bytes(removed_tasks),
        "authority": authority,
        "authority_sha256": authority["authority_sha256"],
    }
    state["capture_sha256"] = _launch_tracker_restore_capture_sha256(state)
    _write_launch_tracker_restore_state(repo_root, state)
    return state


_LAUNCH_TRACKER_RESTORE_STATE_KEYS = {
    "version",
    "status",
    "wave_id",
    "task_id",
    "plan_path",
    "base_commit",
    "tasks_path",
    "note_b64",
    "note_sha256",
    "note_offset",
    "left_anchor_b64",
    "right_anchor_b64",
    "original_tasks_sha256",
    "removed_tasks_sha256",
    "authority",
    "authority_sha256",
    "capture_sha256",
}

_LAUNCH_TRACKER_RESTORE_CAPTURE_KEYS = (
    "version",
    "wave_id",
    "task_id",
    "plan_path",
    "base_commit",
    "tasks_path",
    "note_b64",
    "note_sha256",
    "note_offset",
    "left_anchor_b64",
    "right_anchor_b64",
    "original_tasks_sha256",
    "removed_tasks_sha256",
    "authority_sha256",
)


def _launch_tracker_restore_capture_sha256(state: dict[str, Any]) -> str:
    return _canonical_json_sha256(
        {key: state.get(key) for key in _LAUNCH_TRACKER_RESTORE_CAPTURE_KEYS}
    )


def _write_launch_tracker_restore_state(
    repo_root: Path,
    state: dict[str, Any],
) -> Path:
    state_path = _launch_tracker_restore_state_file_path(repo_root)
    try:
        _atomic_write_text(
            state_path,
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
    except OSError as exc:
        raise LaunchTrackerRestoreError(
            "malformed",
            f"cannot persist tracker-restore checkpoint {state_path}: {exc}",
        ) from exc
    return state_path


def _decode_launch_tracker_restore_state_bytes(
    state: dict[str, Any],
    field: str,
) -> bytes:
    value = state.get(field)
    if not isinstance(value, str):
        raise LaunchTrackerRestoreError(
            "malformed",
            f"tracker-restore checkpoint field {field} must be base64 text",
        )
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as exc:
        raise LaunchTrackerRestoreError(
            "malformed",
            f"tracker-restore checkpoint field {field} is not canonical base64",
        ) from exc


def _load_launch_tracker_restore_state(
    repo_root: Path,
    *,
    authority: dict[str, Any],
    authority_spec: Any,
    native_contract: dict[str, Any],
    launch_route: dict[str, Any],
) -> dict[str, Any] | None:
    state_path = _launch_tracker_restore_state_file_path(repo_root)
    try:
        raw = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise LaunchTrackerRestoreError(
            "malformed",
            f"tracker-restore checkpoint is unreadable: {state_path}: {exc}",
        ) from exc
    try:
        state = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LaunchTrackerRestoreError(
            "malformed",
            f"tracker-restore checkpoint is not JSON: {state_path}: {exc}",
        ) from exc
    if not isinstance(state, dict) or set(state) != _LAUNCH_TRACKER_RESTORE_STATE_KEYS:
        raise LaunchTrackerRestoreError(
            "malformed",
            "tracker-restore checkpoint does not match the version-1 schema",
        )
    if (
        state.get("version") != LAUNCH_TRACKER_RESTORE_STATE_VERSION
        or state.get("status") not in LAUNCH_TRACKER_RESTORE_STATUSES
        or state.get("tasks_path") != "TASKS.md"
        or not isinstance(state.get("note_offset"), int)
        or isinstance(state.get("note_offset"), bool)
        or state.get("note_offset", -1) < 0
    ):
        raise LaunchTrackerRestoreError(
            "malformed",
            "tracker-restore checkpoint carries an invalid version, status, path, or offset",
        )
    for field in (
        "note_sha256",
        "original_tasks_sha256",
        "removed_tasks_sha256",
        "authority_sha256",
        "capture_sha256",
    ):
        if not isinstance(state.get(field), str) or not re.fullmatch(
            r"[0-9a-f]{64}",
            state[field],
        ):
            raise LaunchTrackerRestoreError(
                "malformed",
                f"tracker-restore checkpoint field {field} is not a SHA-256 digest",
            )
    note = _decode_launch_tracker_restore_state_bytes(state, "note_b64")
    left = _decode_launch_tracker_restore_state_bytes(state, "left_anchor_b64")
    right = _decode_launch_tracker_restore_state_bytes(state, "right_anchor_b64")
    if (
        not note
        or _sha256_bytes(note) != state["note_sha256"]
        or len(left) > LAUNCH_TRACKER_RESTORE_ANCHOR_BYTES
        or len(right) > LAUNCH_TRACKER_RESTORE_ANCHOR_BYTES
        or _launch_tracker_restore_capture_sha256(state) != state["capture_sha256"]
    ):
        raise LaunchTrackerRestoreError(
            "malformed",
            "tracker-restore checkpoint byte payload does not match its digest/anchor bounds",
        )
    try:
        decoded_note = note.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LaunchTrackerRestoreError(
            "malformed",
            f"tracker-restore checkpoint note is not strict UTF-8: {exc}",
        ) from exc
    note_text = decoded_note.rstrip("\r\n")
    if "\n" in note_text or "\r" in note_text:
        raise LaunchTrackerRestoreError(
            "malformed",
            "tracker-restore checkpoint note must be exactly one physical line",
        )
    _validate_launch_tracker_note_authority(
        note_text,
        authority=authority,
        authority_spec=authority_spec,
        native_contract=native_contract,
        launch_route=launch_route,
    )
    state_authority = state.get("authority")
    if not isinstance(state_authority, dict):
        raise LaunchTrackerRestoreError(
            "malformed",
            "tracker-restore checkpoint authority must be an object",
        )
    authority_without_hash = {
        key: value
        for key, value in state_authority.items()
        if key != "authority_sha256"
    }
    if (
        state_authority.get("authority_sha256") != state["authority_sha256"]
        or _canonical_json_sha256(authority_without_hash) != state["authority_sha256"]
    ):
        raise LaunchTrackerRestoreError(
            "malformed",
            "tracker-restore checkpoint authority digest is invalid",
        )
    identity_fields = {
        "wave_id": authority["wave_id"],
        "task_id": authority["task_id"],
        "plan_path": authority["plan_path"],
        "base_commit": authority["comparison_commit"],
    }
    if any(state.get(key) != value for key, value in identity_fields.items()):
        raise LaunchTrackerRestoreError(
            "stale",
            "tracker-restore checkpoint belongs to a different launch identity",
        )
    if state_authority != authority or state["authority_sha256"] != authority["authority_sha256"]:
        raise LaunchTrackerRestoreError(
            "stale",
            "tracker-restore checkpoint authority no longer matches the current launch",
        )
    return state


def _launch_tracker_restore_state_payload(
    state: dict[str, Any],
) -> tuple[bytes, bytes, bytes]:
    return (
        _decode_launch_tracker_restore_state_bytes(state, "note_b64"),
        _decode_launch_tracker_restore_state_bytes(state, "left_anchor_b64"),
        _decode_launch_tracker_restore_state_bytes(state, "right_anchor_b64"),
    )


def _unique_bytes_position(haystack: bytes, needle: bytes) -> int | None:
    if not needle:
        return None
    first = haystack.find(needle)
    if first < 0 or haystack.find(needle, first + 1) >= 0:
        return None
    return first


def _removed_tracker_boundary(
    raw_tasks: bytes,
    state: dict[str, Any],
) -> int | None:
    _note, left, right = _launch_tracker_restore_state_payload(state)
    boundary = left + right
    position = _unique_bytes_position(raw_tasks, boundary)
    if position is None:
        return None
    return position + len(left)


def _launch_tracker_restore_update_status(
    repo_root: Path,
    state: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    updated = dict(state)
    updated["status"] = status
    _write_launch_tracker_restore_state(repo_root, updated)
    return updated


def prepare_launch_tracker_restore(
    repo_root: Path,
    *,
    plan: dict[str, Any],
    plan_path: str,
    wave_id: str,
    routing_record: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Prepare marker-gated authority without perturbing markerless execution."""
    if not _launch_tracker_restore_marker_required(str(plan.get("content") or "")):
        return None, None
    authority, launch_route, authority_spec, native_contract = (
        _resolve_launch_tracker_restore_authority(
            repo_root,
            plan=plan,
            plan_path=plan_path,
            wave_id=wave_id,
            routing_record=routing_record,
        )
    )
    state = _load_launch_tracker_restore_state(
        repo_root,
        authority=authority,
        authority_spec=authority_spec,
        native_contract=native_contract,
        launch_route=launch_route,
    )
    if state is None:
        state = _capture_launch_tracker_note(
            repo_root,
            authority=authority,
            authority_spec=authority_spec,
            native_contract=native_contract,
            launch_route=launch_route,
        )
    return {
        "state": state,
        "authority": authority,
        "state_path": str(_launch_tracker_restore_state_file_path(repo_root)),
    }, launch_route


def remove_launch_tracker_note(
    repo_root: Path,
    session: dict[str, Any],
) -> dict[str, Any]:
    """Remove exactly the captured physical tracker note and prove the splice."""
    state = dict(session["state"])
    if state["status"] in {"removed", "restore_started", "restored"}:
        if state["status"] == "removed":
            raw_tasks = (repo_root / "TASKS.md").read_bytes()
            if _same_wave_tracker_note_indices(raw_tasks, state["wave_id"]):
                raise LaunchTrackerRestoreError(
                    "drifted",
                    "same-wave tracker note reappeared while removal was checkpointed",
                )
            if _removed_tracker_boundary(raw_tasks, state) is None:
                raise LaunchTrackerRestoreError(
                    "drifted",
                    "removed tracker boundary no longer matches TASKS.md",
                )
        session["state"] = state
        return session
    if state["status"] != "captured":
        raise LaunchTrackerRestoreError(
            "malformed",
            f"cannot remove tracker note from state {state['status']!r}",
        )
    tasks_path = repo_root / "TASKS.md"
    raw_tasks = tasks_path.read_bytes()
    note, _left, _right = _launch_tracker_restore_state_payload(state)
    offset = state["note_offset"]
    original_matches = (
        _sha256_bytes(raw_tasks) == state["original_tasks_sha256"]
        and raw_tasks[offset : offset + len(note)] == note
    )
    if not original_matches:
        if (
            _sha256_bytes(raw_tasks) == state["removed_tasks_sha256"]
            and not _same_wave_tracker_note_indices(raw_tasks, state["wave_id"])
            and _removed_tracker_boundary(raw_tasks, state) is not None
        ):
            state = _launch_tracker_restore_update_status(repo_root, state, "removed")
            session["state"] = state
            return session
        raise LaunchTrackerRestoreError(
            "drifted",
            "TASKS.md changed after launch tracker capture and before exact removal",
        )
    expected_removed = raw_tasks[:offset] + raw_tasks[offset + len(note) :]
    if _sha256_bytes(expected_removed) != state["removed_tasks_sha256"]:
        raise LaunchTrackerRestoreError(
            "malformed",
            "captured tracker removal digest does not match the exact byte splice",
        )
    _atomic_write_bytes(tasks_path, expected_removed)
    observed = tasks_path.read_bytes()
    if (
        observed != expected_removed
        or _sha256_bytes(observed) != state["removed_tasks_sha256"]
        or note in observed
        or _same_wave_tracker_note_indices(observed, state["wave_id"])
    ):
        raise LaunchTrackerRestoreError(
            "drifted",
            "exact whole-note removal proof failed after atomic TASKS.md replacement",
        )
    state = _launch_tracker_restore_update_status(repo_root, state, "removed")
    session["state"] = state
    return session


def restore_launch_tracker_note(
    repo_root: Path,
    session: dict[str, Any],
) -> dict[str, Any]:
    """Restore captured launcher truth byte-exactly and at most once."""
    state = dict(session["state"])
    checkpoint_status = state["status"]
    if checkpoint_status not in {"removed", "restore_started", "restored"}:
        raise LaunchTrackerRestoreError(
            "malformed",
            f"cannot restore tracker note from state {checkpoint_status!r}",
        )
    if checkpoint_status == "removed":
        state = _launch_tracker_restore_update_status(
            repo_root,
            state,
            "restore_started",
        )
        session["state"] = state

    tasks_path = repo_root / "TASKS.md"
    raw_tasks = tasks_path.read_bytes()
    note, left, right = _launch_tracker_restore_state_payload(state)
    wave_id = state["wave_id"]
    matching = _same_wave_tracker_note_indices(raw_tasks, wave_id)

    original_offset = state["note_offset"]
    already_original = (
        _sha256_bytes(raw_tasks) == state["original_tasks_sha256"]
        and raw_tasks[original_offset : original_offset + len(note)] == note
    )
    anchored_note = left + note + right
    anchored_note_position = _unique_bytes_position(raw_tasks, anchored_note)
    if already_original or (
        len(matching) == 1
        and anchored_note_position is not None
        and raw_tasks[
            anchored_note_position + len(left) :
            anchored_note_position + len(left) + len(note)
        ] == note
    ):
        if checkpoint_status != "restored":
            state = _launch_tracker_restore_update_status(repo_root, state, "restored")
            session["state"] = state
        return session
    if checkpoint_status == "restored":
        raise LaunchTrackerRestoreError(
            "drifted",
            "checkpointed restored launcher tracker truth no longer matches TASKS.md",
        )
    if matching:
        raise LaunchTrackerRestoreError(
            "drifted",
            "TASKS.md contains duplicate or changed same-wave tracker truth during restore",
        )
    insertion_offset = _removed_tracker_boundary(raw_tasks, state)
    if insertion_offset is None:
        raise LaunchTrackerRestoreError(
            "drifted",
            "captured tracker boundary is missing or ambiguous during restore",
        )
    restored_tasks = raw_tasks[:insertion_offset] + note + raw_tasks[insertion_offset:]
    _atomic_write_bytes(tasks_path, restored_tasks)
    observed = tasks_path.read_bytes()
    if observed != restored_tasks:
        raise LaunchTrackerRestoreError(
            "drifted",
            "byte-exact tracker restoration readback did not match the intended splice",
        )
    if observed[:insertion_offset] + observed[insertion_offset + len(note) :] != raw_tasks:
        raise LaunchTrackerRestoreError(
            "drifted",
            "tracker restoration changed bytes outside the captured whole-note span",
        )
    if (
        observed[insertion_offset : insertion_offset + len(note)] != note
        or len(_same_wave_tracker_note_indices(observed, wave_id)) != 1
    ):
        raise LaunchTrackerRestoreError(
            "drifted",
            "restored launcher tracker truth is missing or not unique",
        )
    state = _launch_tracker_restore_update_status(repo_root, state, "restored")
    session["state"] = state
    return session


def _restored_launch_tracker_note_text(
    repo_root: Path,
    session: dict[str, Any],
    *,
    wave_id: str,
) -> str:
    """Return text only from a validated, restored launch-tracker session."""
    state = session.get("state")
    authority = session.get("authority")
    if not isinstance(state, dict) or set(state) != _LAUNCH_TRACKER_RESTORE_STATE_KEYS:
        raise LaunchTrackerRestoreError(
            "malformed",
            "validated launch-tracker session has no canonical restore checkpoint",
        )
    if not isinstance(authority, dict) or state.get("authority") != authority:
        raise LaunchTrackerRestoreError(
            "stale",
            "validated launch-tracker session authority no longer matches its checkpoint",
        )
    if (
        state.get("status") != "restored"
        or state.get("wave_id") != wave_id
        or authority.get("wave_id") != wave_id
        or state.get("authority_sha256") != authority.get("authority_sha256")
    ):
        raise LaunchTrackerRestoreError(
            "stale",
            "launch-tracker authority is not a restored checkpoint for the active wave",
        )
    if _launch_tracker_restore_capture_sha256(state) != state.get("capture_sha256"):
        raise LaunchTrackerRestoreError(
            "malformed",
            "restored launch-tracker checkpoint no longer matches its capture digest",
        )

    # This restored-state call is read-only on the success path and re-proves
    # the captured raw bytes, anchors, and same-wave uniqueness in TASKS.md.
    restore_launch_tracker_note(repo_root, session)

    note, _left, _right = _launch_tracker_restore_state_payload(state)
    if not note or _sha256_bytes(note) != state.get("note_sha256"):
        raise LaunchTrackerRestoreError(
            "malformed",
            "restored launch-tracker note no longer matches its captured digest",
        )
    try:
        decoded_note = note.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LaunchTrackerRestoreError(
            "malformed",
            f"restored launch-tracker note is not strict UTF-8: {exc}",
        ) from exc
    note_text = decoded_note.rstrip("\r\n")
    if not note_text or "\n" in note_text or "\r" in note_text:
        raise LaunchTrackerRestoreError(
            "malformed",
            "restored launch-tracker note must be exactly one non-empty physical line",
        )
    return decoded_note


def read_restored_launch_tracker_note(
    repo_root: Path, *, plan: dict[str, Any], plan_path: str, wave_id: str,
    routing_record: dict[str, Any], bus_dir: str | Path | None = None,
) -> str | None:
    """Read the exact launch producer's note, without capturing or restoring it.

    The opt-in, native contract, candidate spec, base/source/branch and sealed
    capture select this producer. Package text is never an authority source.
    A restored checkpoint is required before invoking the existing readback,
    whose restored-state path cannot write the tracker or checkpoint.
    """
    if bus_dir is not None:
        token = _ACTIVE_BUS_DIR.set(agent_bus_relpath(bus_dir))
        try:
            return read_restored_launch_tracker_note(
                repo_root, plan=plan, plan_path=plan_path, wave_id=wave_id,
                routing_record=routing_record,
            )
        finally:
            _ACTIVE_BUS_DIR.reset(token)
    if not _launch_tracker_restore_marker_required(str(plan.get("content") or "")):
        return None
    authority, launch_route, spec, contract = _resolve_launch_tracker_restore_authority(
        repo_root, plan=plan, plan_path=plan_path, wave_id=wave_id,
        routing_record=routing_record,
    )
    state_path = _launch_tracker_restore_state_file_path(repo_root)
    if state_path.is_symlink() or not state_path.is_file():
        raise PhaseBExecutorError("Missing regular restored launch-tracker authority")
    state = _load_launch_tracker_restore_state(
        repo_root, authority=authority, authority_spec=spec,
        native_contract=contract, launch_route=launch_route,
    )
    if state is None or state["status"] != "restored":
        raise PhaseBExecutorError("Pre-supervisor note requires restored launch authority")
    return _restored_launch_tracker_note_text(
        repo_root, {"state": state, "authority": authority}, wave_id=wave_id,
    )


def _launch_tracker_restore_error_result(
    error: LaunchTrackerRestoreError,
    *,
    step: str = "launch_tracker_restore_authority",
) -> dict[str, Any]:
    return {
        "status": "error",
        "step": step,
        "authority_error": error.authority_error,
        "errors": [str(error)],
    }


def _prepare_phase_b_pre_review_package(
    repo_root: Path,
    *,
    candidate_files: list[str],
    exact_stage_scope_files: set[str],
    plan_path: str,
    wave_id: str,
    wave_class: str,
    step_prefix: str,
    context: str,
    candidate_authority_required: bool = False,
    candidate_authority_metadata: dict[str, Any] | None = None,
) -> tuple[list[str], dict[str, Any] | None]:
    """Prepare one complete, staged Phase B package before bridge review."""
    prepared_files = [
        path for path in _dedupe_phase_b_repo_paths(candidate_files)
        if not _is_phase_b_indicator_scope_refresh_temp_path(path, plan_path)
    ]
    if plan_path and not plan_path.startswith("<") and plan_path not in prepared_files:
        prepared_files.append(plan_path)

    def _failure(
        suffix: str,
        message: str,
        *,
        detail: str = "",
    ) -> tuple[list[str], dict[str, Any]]:
        errors = [message]
        if detail and detail != message:
            errors.append(detail)
        error: dict[str, Any] = {
            "status": "error",
            "step": f"{step_prefix}_{suffix}",
            "errors": errors,
        }
        if detail:
            error["stderr"] = detail
        return prepared_files, error

    normalized_wave = ""
    if not plan_path.startswith("<planless:") and wave_class in {
        "L4_STRUCTURAL",
        "L4_ENABLER",
        "MAINTENANCE",
    }:
        normalized_wave = normalize_wave_id(str(wave_id or ""))
        if not normalized_wave:
            return _failure(
                "tracker_authority",
                f"Canonical same-wave TASKS authority is unavailable before {context}: "
                "wave_id is missing or invalid",
            )
        authority_guard_error = _guard_candidate_authority_scope_if_configured(
            repo_root,
            wave_id=normalized_wave,
            context=f"{context} collector",
            required=candidate_authority_required,
            trusted_metadata=candidate_authority_metadata,
        )
        if authority_guard_error is not None:
            return _failure(
                "candidate_authority_scope",
                f"Candidate authority scope is required before {context}",
                detail=authority_guard_error,
            )

    staged_files = set(_collect_staged_files(repo_root))
    staged_refresh_temps = {
        path
        for path in staged_files
        if _is_phase_b_indicator_scope_refresh_temp_path(path, plan_path)
    }
    if staged_refresh_temps:
        reconciled_ok, reconciled_detail = _unstage_out_of_exact_scope(
            repo_root,
            staged_files - staged_refresh_temps,
        )
        if not reconciled_ok:
            return _failure(
                "scope_reconcile",
                f"Failed to exclude stale packet-refresh temporary files before {context}",
                detail=reconciled_detail,
            )

    exact_scope = set(exact_stage_scope_files)
    if exact_scope:
        reconciled_ok, reconciled_detail = _unstage_out_of_exact_scope(
            repo_root,
            exact_scope,
        )
        if not reconciled_ok:
            return _failure(
                "scope_reconcile",
                f"Failed to reconcile exact staged scope before {context}",
                detail=reconciled_detail,
            )
        out_of_scope = sorted(path for path in prepared_files if path not in exact_scope)
        if out_of_scope:
            return _failure(
                "scope_reconcile",
                f"Current Phase B candidate exceeds exact staged scope before {context}",
                detail=", ".join(out_of_scope),
            )

    if prepared_files:
        staged_ok, stage_detail = _stage_files_for_pipeline(
            repo_root,
            prepared_files,
        )
        if not staged_ok:
            return _failure(
                "staging",
                f"Failed to stage current Phase B candidate before {context}",
                detail=stage_detail,
            )

    if plan_path.startswith("<planless:"):
        return prepared_files, None

    if wave_class not in {"L4_STRUCTURAL", "L4_ENABLER", "MAINTENANCE"}:
        return prepared_files, None

    try:
        tracker_authorized = _tasks_has_canonical_wave_tracker_note(
            repo_root,
            wave_id=normalized_wave,
        )
    except Exception as exc:
        return _failure(
            "tracker_authority",
            f"Canonical same-wave TASKS authority check failed before {context}",
            detail=str(exc),
        )
    if not tracker_authorized:
        return _failure(
            "tracker_authority",
            f"Canonical same-wave TASKS authority is required before {context}: "
            f"{normalized_wave}",
        )

    indicator_path = _phase_b_same_wave_indicator_path(normalized_wave)
    if exact_scope and indicator_path not in exact_scope:
        return _failure(
            "scope_reconcile",
            f"Canonical same-wave indicator is outside exact staged scope before {context}",
            detail=indicator_path,
        )
    try:
        collected_path, indicator_error = _collect_and_stage_l4_indicator_artifact(
            repo_root,
            wave_id=normalized_wave,
        )
    except Exception as exc:
        return _failure(
            "l4_indicator",
            f"Canonical same-wave indicator collection failed before {context}",
            detail=str(exc),
        )
    if indicator_error is not None:
        return _failure(
            "l4_indicator",
            f"Canonical same-wave indicator preparation failed before {context}",
            detail=indicator_error,
        )
    if collected_path != indicator_path:
        return _failure(
            "l4_indicator",
            f"Canonical collector returned the wrong same-wave indicator before {context}",
            detail=f"expected {indicator_path}, got {collected_path or '(none)'}",
        )
    if indicator_path not in prepared_files:
        prepared_files.append(indicator_path)

    try:
        _packet_modified, packet_error = _refresh_phase_b_indicator_packet_scope(
            repo_root,
            plan_path=plan_path,
            wave_id=normalized_wave,
            indicator_path=indicator_path,
            changed_files=prepared_files,
        )
    except Exception as exc:
        return _failure(
            "indicator_scope",
            f"Governing packet scope refresh failed before {context}",
            detail=str(exc),
        )
    if packet_error is not None:
        return _failure(
            "indicator_scope",
            f"Governing packet scope refresh failed before {context}",
            detail=packet_error,
        )
    _receipt_path, authority_error = prepare_candidate_authority_if_configured(
        repo_root,
        wave_id=normalized_wave,
        phase="phase_b",
        review_round=PHASE_B_BRIDGE_AUTHORITY_ROUND,
        context=context,
        required=candidate_authority_required,
        trusted_metadata=candidate_authority_metadata,
    )
    if authority_error is not None:
        return _failure(
            "candidate_authority",
            f"Candidate authority is required before {context}",
            detail=authority_error,
        )
    return prepared_files, None


def _phase_b_pre_supervisor_note_scope(changed_files: list[str]) -> list[str]:
    return sorted({*changed_files, "TASKS.md"})


def _verify_phase_b_pre_supervisor_tracker_note(
    repo_root: Path,
    *,
    wave_id: str,
    expected_note_text: str,
    changed_files: list[str],
) -> str | None:
    """Fail closed when the final package scope and latest tracker note diverge."""
    tasks_path = repo_root / "TASKS.md"
    if not tasks_path.exists():
        return None

    expected_indicator = _phase_b_same_wave_indicator_path(wave_id)
    if expected_indicator not in changed_files:
        return (
            "pre-supervisor tracker note verification failed: same-wave "
            f"indicator '{expected_indicator}' is not in the final supervisor scope"
        )

    commit_mod = _load_commit_executor_for_tracker_sync()
    lines = tasks_path.read_text(encoding="utf-8").splitlines(keepends=True)
    ra_idx, ra_end_idx = commit_mod._find_ra_section_range(lines)
    if ra_idx is None or ra_end_idx is None:
        return "pre-supervisor tracker note verification failed: TASKS.md has no Ra tracker section"

    tracker_indices = [
        idx
        for idx in range(ra_idx + 1, ra_end_idx)
        if lines[idx].strip().startswith("- Tracker sync note")
    ]
    if not tracker_indices:
        return "pre-supervisor tracker note verification failed: TASKS.md has no tracker notes"

    top_idx = tracker_indices[-1]
    matching_indices = commit_mod._matching_tracker_note_indices_in_range(
        lines,
        wave_id,
        start_idx=ra_idx,
        end_idx=ra_end_idx,
    )
    canonical_indices = [
        idx
        for idx in matching_indices
        if commit_mod._is_canonical_tracker_note_line(lines[idx].rstrip("\n"), wave_id)
    ]
    if canonical_indices != [top_idx]:
        return (
            "pre-supervisor tracker note verification failed: latest tracker "
            f"note is not the canonical note for wave_id '{wave_id}'"
        )

    expected_line = expected_note_text.rstrip("\n")
    observed_line = lines[top_idx].rstrip("\n")
    if observed_line != expected_line:
        return (
            "pre-supervisor tracker note verification failed: latest tracker "
            "note does not match the final supervisor scope"
        )

    checker = repo_root / "tools" / "checks" / "enforce_l4_execution_contract.py"
    if checker.exists():
        check = subprocess.run(
            [
                "python3",
                "tools/checks/enforce_l4_execution_contract.py",
                "--staged",
                "--wave-id",
                wave_id,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if check.returncode != 0:
            detail = (check.stdout + "\n" + check.stderr).strip()
            return (
                "pre-supervisor tracker note verification failed: L4 execution "
                f"contract rejected final staged scope (exit={check.returncode}): "
                f"{detail[:1200]}"
            )

    return None


def _finalize_phase_b_pre_supervisor_tracker_note(
    repo_root: Path,
    *,
    wave_id: str,
    task_id: str,
    wave_class: str,
    target_gate_id: str,
    plan_path: str,
    plan_content: str,
    changed_files: list[str],
    test_files: list[str],
    receipt_path: str,
    bridge_status: dict[str, Any],
    reentry: bool,
    founder_override: str = "",
    unblocks_wave_id: str = "",
    unblocks_runtime_blocker: str = "",
    allowed_files: set[str] | None = None,
    launch_tracker_restore_session: dict[str, Any] | None = None,
    packet_evidence_command: str | None = None,
    routing_record: dict[str, Any] | None = None,
) -> tuple[str, str, str, bool, list[str], str | None]:
    """Finalize the pre-supervisor note from generic or restored launch authority."""
    final_scope = _phase_b_pre_supervisor_note_scope(changed_files)
    modified_any = False
    tracker_note = ""
    raw_founder_override = ""
    package_founder_override = ""
    preserved_tracker_note: str | None = None
    if launch_tracker_restore_session is not None:
        try:
            preserved_tracker_note = _restored_launch_tracker_note_text(
                repo_root,
                launch_tracker_restore_session,
                wave_id=wave_id,
            )
        except LaunchTrackerRestoreError as exc:
            return (
                tracker_note,
                raw_founder_override,
                package_founder_override,
                modified_any,
                final_scope,
                f"pre-supervisor restored launch-tracker authority failed: {exc}",
            )

    for _attempt in range(2):
        note_wave_class = _effective_phase_b_tracker_wave_class(
            wave_class,
            plan_content=plan_content,
            changed_files=final_scope,
        )
        if preserved_tracker_note is not None:
            tracker_note = preserved_tracker_note
        else:
            try:
                tracker_note = build_phase_b_tracker_note(
                    wave_id=wave_id,
                    task_id=task_id,
                    wave_class=note_wave_class,
                    target_gate_id=target_gate_id,
                    plan_path=plan_path,
                    plan_content=plan_content,
                    changed_files=final_scope,
                    test_files=test_files,
                    receipt_path=receipt_path,
                    bridge_rounds=_bridge_rounds_for_tracker_note(bridge_status),
                    reentry=reentry,
                    founder_override=founder_override,
                    unblocks_wave_id=unblocks_wave_id,
                    unblocks_runtime_blocker=unblocks_runtime_blocker,
                    pre_supervisor=True,
                    packet_evidence_command=packet_evidence_command,
                    repo_root=repo_root,
                    routing_record=routing_record,
                )
            except PhaseBExecutorError as exc:
                return tracker_note, raw_founder_override, package_founder_override, modified_any, final_scope, str(exc)
        raw_founder_override = _extract_founder_override_from_tracker_note(tracker_note)
        package_founder_override = _supervisor_package_founder_override_token(
            raw_founder_override,
            wave_class=note_wave_class,
        )
        if preserved_tracker_note is None:
            tracker_sync_error, tracker_note_modified = _sync_phase_b_tasks_tracker_note(
                repo_root,
                wave_id=wave_id,
                tracker_note_text=tracker_note,
            )
            if tracker_sync_error is not None:
                return tracker_note, raw_founder_override, package_founder_override, modified_any, final_scope, tracker_sync_error
            if tracker_note_modified:
                modified_any = True
                ok, detail = _stage_files_for_pipeline(repo_root, ["TASKS.md"])
                if not ok:
                    return (
                        tracker_note,
                        raw_founder_override,
                        package_founder_override,
                        modified_any,
                        final_scope,
                        f"git add failed for final Phase B tracker note: {detail}",
                    )

        refreshed_scope = _phase_b_pre_supervisor_note_scope(
            _collect_commit_bound_files(
                repo_root,
                final_scope,
                allowed_files=allowed_files,
            )
        )
        if refreshed_scope == final_scope:
            verify_error = _verify_phase_b_pre_supervisor_tracker_note(
                repo_root,
                wave_id=wave_id,
                expected_note_text=tracker_note,
                changed_files=final_scope,
            )
            return (
                tracker_note,
                raw_founder_override,
                package_founder_override,
                modified_any,
                final_scope,
                verify_error,
            )
        final_scope = refreshed_scope

    verify_error = _verify_phase_b_pre_supervisor_tracker_note(
        repo_root,
        wave_id=wave_id,
        expected_note_text=tracker_note,
        changed_files=final_scope,
    )
    return (
        tracker_note,
        raw_founder_override,
        package_founder_override,
        modified_any,
        final_scope,
        verify_error,
    )


def _derive_planless_context(
    routing_record: dict[str, Any],
    repo_root: Path,
) -> dict[str, str]:
    """Derive a bounded implementation context from a routing record.

    Used when Phase B is invoked without --plan. The routing record must
    contain enough information to bound the scope:
    - wave_name or wave_id (task identity)
    - summary (what to implement)
    - next_candidates with at least one candidate (bounded scope)

    Returns a synthetic plan dict compatible with the plan loading path.
    Raises PhaseBExecutorError if the routing record is under-specified.
    """
    wave_id = routing_record.get("wave_name") or routing_record.get("wave_id", "")
    summary = routing_record.get("summary", "")
    request = routing_record.get("request_for_agent") or routing_record.get("request_for_claude", "")
    candidates = routing_record.get("next_candidates", [])

    errors: list[str] = []
    if not wave_id:
        errors.append("Routing record missing wave_name/wave_id — cannot derive task identity")
    if not summary:
        errors.append("Routing record missing summary — cannot derive implementation scope")
    if not candidates:
        errors.append("Routing record missing next_candidates — scope is unbounded")

    if errors:
        raise PhaseBExecutorError(
            f"Cannot derive planless Phase B context: {'; '.join(errors)}. "
            f"Either provide --plan or enrich the routing record."
        )

    # Check for a tracked_packet in candidates — if one exists, the caller
    # should have used --plan instead.
    for c in candidates:
        tp = c.get("tracked_packet")
        if tp and (repo_root / tp).exists():
            raise PhaseBExecutorError(
                f"Routing record references tracked packet '{tp}' which exists. "
                f"Use --plan {tp} instead of planless mode."
            )

    # Build a synthetic plan content from routing record scope
    candidate_text = "\n".join(
        f"- {c.get('candidate', 'unknown')}" for c in candidates
    )
    content = (
        f"# Planless Phase B: {wave_id}\n\n"
        f"Date: derived-from-routing-record\n"
        f"Status: Phase B (planless — authority from routing record)\n"
        f"Phase-A-Lock: ROUTING_RECORD_AUTHORITY\n\n"
        f"## Summary\n\n{summary}\n\n"
        f"## Request\n\n{request or '(none)'}\n\n"
        f"## Candidates\n\n{candidate_text}\n"
    )

    return {
        "path": f"<planless:{wave_id}>",
        "content": content,
        "phase_a_lock": "ROUTING_RECORD_AUTHORITY",
        "status": "Phase B (planless)",
        "planless": "true",
        "wave_id": wave_id,
    }


_IMPLEMENTER_DIAGNOSTIC_FIELDS = ("error_subtype", "stop_reason", "num_turns")


def _copy_implementer_diagnostics(
    target: dict[str, Any],
    impl_result: dict[str, Any],
) -> None:
    for field in _IMPLEMENTER_DIAGNOSTIC_FIELDS:
        if field in impl_result and impl_result[field] not in (None, ""):
            target[field] = impl_result[field]


def _implementer_failure_result(
    *,
    step: str,
    message: str,
    impl_result: dict[str, Any],
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "error",
        "step": step,
        "errors": [message],
        "implementer_status": impl_result.get("status"),
    }
    _copy_implementer_diagnostics(result, impl_result)
    return result


def _preserve_implementer_ownership(run):
    @wraps(run)
    def guarded(*args, **kwargs):
        try:
            return run(*args, **kwargs)
        except ImplementerOwnershipError as exc:
            return exc.result
    return guarded


@_preserve_implementer_ownership
def run_phase_b(
    repo_root: Path,
    plan_path: str | None = None,
    *,
    max_bridge_rounds: int = 10,
    verbose: bool = False,
    force: bool = False,
    routing_record_override: dict[str, Any] | None = None,
    bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Execute the Phase B loop.

    This is the main entry point. It orchestrates:
    1. Plan loading + validation (or planless derivation from routing record)
    2. Invoke implementer agent (separate code-writing actor via bridge adapter)
    3. SDK agent review (once) — FAIL CLOSED on nonzero exit
    4. Bridge convergence loop — bound to exact job_id, not newest file
    5. Stage the final file set BEFORE supervisor
    6. Run pre-commit supervisor (receipt minted against actual staged state)
    7. On COMMIT_GO: prepare handoff with explicit receipt path
    8. On NEEDS_PHASE_B: re-enter bridge loop (not agents)

    If plan_path is None, derives bounded context from routing record.
    Fails closed on ambiguous or under-specified routing records.

    Returns a result dict with status and details.
    """
    if bus_dir is not None:
        try:
            resolve_agent_bus_dir(repo_root, bus_dir)
        except ExecutorCommonError as exc:
            return {"status": "error", "step": "bus_dir", "errors": [str(exc)]}
        token = _ACTIVE_BUS_DIR.set(agent_bus_relpath(bus_dir))
        try:
            return run_phase_b(
                repo_root,
                plan_path,
                max_bridge_rounds=max_bridge_rounds,
                verbose=verbose,
                force=force,
                routing_record_override=routing_record_override,
            )
        finally:
            _ACTIVE_BUS_DIR.reset(token)
    try:
        ensure_not_agent_review_mode("phase_b_executor.run_phase_b")
    except ExecutorCommonError as exc:
        return {
            "status": "error",
            "step": "review_mode_guard",
            "errors": [str(exc)],
        }

    import executor_common as budget_common
    try:
        budget_common.validate_native_stage_context(repo_root, key="phase_b_executor")
    except budget_common.ValidationBudgetError as exc:
        return {"status": "validation_budget_hold", "step": "validation_budget_admission",
                "validation_budget_hold": True, "errors": [str(exc)]}

    result: dict[str, Any] = {
        "status": "success",
        "plan_path": plan_path,
        "bridge_rounds": 0,
        "agent_review_ran": False,
        "implementer_invoked": False,
        "pre_commit_decision": None,
        "handoff_path": None,
        "deferred_packet_path": None,
    }

    def log(msg: str) -> None:
        if verbose:
            print(f"[phase-b] {msg}")

    def _supervisor_validation_hold(envelope: dict[str, Any], step: str) -> dict[str, Any] | None:
        parsed = envelope.get("parsed", {})
        hold = validation_hold_result(parsed, step=step)
        if hold is None:
            return None
        held = {**result, **hold, "supervisor_result": envelope,
                "pre_commit_decision": parsed.get("decision"),
                "pre_commit_summary": _supervisor_reason_text(parsed)}
        log(f"{step}: validation HOLD; checkpoint and diagnostics retained")
        try:
            _emit_phase_b_event(
                repo_root, routing_record=routing_record, plan=plan, plan_path=plan_path,
                event_type="pre_commit_supervisor_completed", state="validation_budget_hold",
                transition_key=_phase_b_transition_key(str(package_path.relative_to(repo_root)), f"{step}:validation_budget_hold"),
                summary=held["pre_commit_summary"],
                artifact_paths={"supervisor_package": str(package_path.relative_to(repo_root))},
            )
        except Exception as exc:
            held["errors"].append(f"Phase B pager emission failed during validation HOLD: {exc}")
        # No checkpoint cleanup, corrective actor, status refresh or handoff.
        return held

    def _activate_matching_saved_state(saved: dict[str, Any]) -> str | dict[str, Any]:
        shape_error = _validate_resumable_state_shape(_state_file_path(repo_root), saved)
        if shape_error is not None:
            return _state_load_error_result(shape_error)
        if saved.get("native_supervisor_reentry_exhausted") is True:
            return {"status": "needs_phase_b", "step": "native_supervisor_reentry",
                    "errors": ["Bounded latest-supervisor repair exhausted; findings retained, no replay"]}
        completed_step = saved.get("completed_step", "")
        if completed_step in PRIVATE_ATTR_QUESTION_STEPS:
            return _private_attr_question_result_from_state(saved)
        log(f"Resuming from saved state (completed_step={completed_step})")
        result["resumed_from"] = completed_step
        if saved.get("bridge_rounds"):
            result["bridge_rounds"] = saved["bridge_rounds"]
        if saved.get("deferred_packet_path"):
            result["deferred_packet_path"] = saved["deferred_packet_path"]
        return str(completed_step)

    # Check for resumable state
    saved_state = _load_state(repo_root)
    if _is_state_load_error(saved_state):
        return _state_load_error_result(saved_state)
    late_binding_required = bool(
        (saved_state and "native_late_resume" in saved_state)
        or (isinstance(routing_record_override, dict)
            and "native_late_checkpoint" in routing_record_override)
    )
    if (saved_state and saved_state.get("completed_step") in NATIVE_LATE_RESUME_STEPS
            and _launch_tracker_restore_state_file_path(repo_root).exists()):
        try:
            late_binding_required |= json.loads(
                _launch_tracker_restore_state_file_path(repo_root).read_bytes(),
            ).get("status") == "restored"
        except (OSError, ValueError, AttributeError):
            late_binding_required = True
    if late_binding_required:
        late_error = native_late_checkpoint_error(
            repo_root, routing_record_override, bus_dir=_active_bus_dir(),
        )
        if late_error is not None:
            return {"status": "error", "step": "native_late_checkpoint",
                    "authority_error": "invalid_checkpoint", "errors": [late_error]}
    saved_step = saved_state.get("completed_step") if saved_state else None
    if saved_step == "private_attr_remediation_prepared_pending_review" and plan_path:
        packet = repo_root / plan_path
        if packet.is_file() and f"Status: {COMMIT_READY_STATUS}" in packet.read_text().splitlines():
            return _resume_commit_ready_supervisor(
                repo_root, plan_path, verbose=verbose, invocation=routing_record_override,
            )
    if isinstance(saved_step, str) and saved_step in QUESTION_TERMINAL_STEPS | {QUESTION_RECEIVED_STEP}:
        return _recover_terminal_question(repo_root, saved_state, plan_path, routing_record_override)
    if saved_step == "implementer_mutation":
        issue = _implementer_mutation_issue(saved_state)
        if issue:
            raise ImplementerOwnershipError("invalid_checkpoint", issue)
        mutation = saved_state["implementer_mutation"]
        if mutation["state"] == "IN_FLIGHT":
            raise ImplementerOwnershipError("ambiguous_outcome", "IN_FLIGHT has no sealed outcome; actor replay is forbidden")
        context = saved_state["implementer_mutation_context"]
        try:
            active_route = routing_record_override if routing_record_override is not None else load_routing_record(repo_root, bus_dir=_active_bus_dir())
            if isinstance(active_route, dict) and "_merge_task_id" in active_route:
                active_route = {
                    **load_routing_record(repo_root, bus_dir=_active_bus_dir()),
                    "task_id": active_route["_merge_task_id"],
                }
            if not isinstance(active_route, dict) or active_route.get("decision") != "ROUTE_PHASE_B":
                raise PhaseBExecutorError("owned continuation requires ROUTE_PHASE_B")
            invocation_issue = _bridge_fix_outcome_invocation_issue(
                saved_state, active_route, plan_path,
            )
            if invocation_issue:
                raise PhaseBExecutorError(invocation_issue[1])
            identity, error = _bridge_fix_active_identity(
                repo_root, routing_record=active_route, plan=context["plan"],
                plan_path=saved_state["plan_path"], wave_id=saved_state["wave_id"], refresh_plan=False,
            )
            if error or identity != context["identity"]:
                raise PhaseBExecutorError(error or "owned invocation identity changed")
        except (ExecutorCommonError, PhaseBExecutorError, OSError, TypeError, ValueError) as exc:
            raise ImplementerOwnershipError("invocation_mismatch", str(exc)) from exc
        if mutation["state"] == "FAILED":
            failure_step = {
                "initial": "implementer", "reentry": "implementer_reentry",
                "private": ("reentry_private_attr_gate" if context["checkpoint"]["completed_step"].startswith("reentry_") else "private_attr_gate"),
            }[context["kind"]]
            return _implementer_failure_result(
                step=failure_step,
                message="Retained explicit implementer failure", impl_result=mutation["result"],
            )
        finalized = _finalize_implementer_success(repo_root, saved_state, recovering=True)
        checkpoint = finalized["checkpoint"]
        return {
            "status": "continue_phase_b", "step": "implementer_finalize", "resumed_from": "implementer_mutation",
            "plan_path": checkpoint["plan_path"], "wave_id": checkpoint["wave_id"],
            "completed_step": checkpoint["completed_step"], "bridge_rounds": checkpoint["bridge_rounds"],
            "checkpoint_sha256": _sha256_bytes(_state_file_path(repo_root).read_bytes()),
        }
    if isinstance(saved_step, str) and saved_step in PRIVATE_ATTR_UNPREPARED_STEPS:
        return {
            "status": "error", "step": "private_attr_prepared_resume",
            "authority_error": "unprepared",
            "errors": ["Private-attr pending checkpoint predates preparation; prepared authority is unavailable."],
        }
    private_attr_prepared_recovery = bool(
        isinstance(saved_step, str) and saved_step in PRIVATE_ATTR_PREPARED_STEPS
    )
    resume_after: str = ""
    if saved_state and plan_path is not None:
        saved_plan = saved_state.get("plan_path")
        if _saved_state_matches_invocation(saved_plan, plan_path):
            activated_state = _activate_matching_saved_state(saved_state)
            if isinstance(activated_state, dict):
                return activated_state
            resume_after = activated_state
        else:
            return _state_plan_mismatch_result(saved_state, plan_path)

    # Started ordinary outcomes resolve before branch/tracker work or live plan
    # loading. Never infer the current invocation's identity from saved state.
    if saved_step == "bridge_fix_pending" and not resume_after:
        activated_state = _activate_matching_saved_state(saved_state)
        if isinstance(activated_state, dict):
            return activated_state
        resume_after = activated_state
    ordinary_outcome_recovery = bool(
        saved_step == "bridge_fix_pending"
        and saved_state["bridge_fix_mutation"]["state"] != "PENDING"
    )
    branch_stash_error = (
        None if private_attr_prepared_recovery or ordinary_outcome_recovery
        else _restore_pending_branch_switch_stash(repo_root)
    )
    if branch_stash_error:
        return {
            "status": "error",
            "step": "restore_branch_switch_stash",
            "errors": [branch_stash_error],
        }

    # Step 1: Load and validate
    # Routing validation is FATAL: wrong routing token → error (not silent rewrite).
    # Only --bootstrap-exception (force=True) bypasses this gate.
    try:
        # _merge_task_id sentinel: load normal routing record, then merge task_id
        merge_task_id = None
        if isinstance(routing_record_override, dict) and "_merge_task_id" in routing_record_override:
            merge_task_id = routing_record_override.pop("_merge_task_id")
            routing_record_override = None  # don't replace, just merge
        if routing_record_override is not None:
            if not isinstance(routing_record_override, dict):
                raise PhaseBExecutorError("routing_record_override must be a JSON object")
            routing_record = routing_record_override
        else:
            routing_record = load_routing_record(repo_root, bus_dir=_active_bus_dir())
        if merge_task_id:
            routing_record["task_id"] = merge_task_id
        if routing_record.get("decision") != "ROUTE_PHASE_B":
            if force:
                log(f"BOOTSTRAP_PHASE_B_EXCEPTION: Routing says {routing_record.get('decision')}, "
                    f"overriding to ROUTE_PHASE_B for bootstrap exception invocation")
                routing_record["decision"] = "ROUTE_PHASE_B"
                # Inject task_id from override if routing record lacks it
                if routing_record_override and routing_record_override.get("task_id") and not routing_record.get("task_id"):
                    routing_record["task_id"] = routing_record_override["task_id"]
                result["bootstrap_exception"] = True
            else:
                return {"status": "error", "step": "validate_inputs",
                        "errors": [f"Routing decision is {routing_record.get('decision')}, expected ROUTE_PHASE_B. "
                                   f"Use --bootstrap-exception to override."]}
    except (PhaseBExecutorError, ExecutorCommonError) as exc:
        if force:
            log(f"BOOTSTRAP_PHASE_B_EXCEPTION: Routing record load failed: {exc}")
            log("Using synthetic ROUTE_PHASE_B — this is the narrow bootstrap exception "
                "for waves that modify executor/implementer surfaces themselves.")
            routing_record = {"decision": "ROUTE_PHASE_B", "summary": "BOOTSTRAP_PHASE_B_EXCEPTION invocation"}
            # Preserve task_id from override if provided (e.g., via --task-id CLI)
            if routing_record_override and routing_record_override.get("task_id"):
                routing_record["task_id"] = routing_record_override["task_id"]
            # ALSO preserve task_id from _merge_task_id sentinel (CLI --task-id
            # path when there is no full override). merge_task_id is popped at
            # line 2371 before load_routing_record runs; if load raises, the
            # exception path lands here with routing_record_override=None but
            # merge_task_id still holds the user-supplied task_id. Without this
            # block the synthetic routing_record gets no task_id, and the
            # downstream default at _phase_b_task_id / handoff construction
            # falls back to the hardcoded "[EXECUTOR-SURFACES]" — which the
            # supervisor then rejects because that task is CLOSED in TASKS.md.
            # Observed 2026-04-17 on tier3-short-circuit-2026-04-17 wave.
            if merge_task_id:
                routing_record["task_id"] = merge_task_id
            result["bootstrap_exception"] = True
        else:
            return {"status": "error", "step": "load_routing_record",
                    "errors": [f"Routing record load failed: {exc}. Use --bootstrap-exception to override."]}

    # Plan loading: either from --plan path or derived from routing record
    if ordinary_outcome_recovery:
        invocation_issue = _bridge_fix_outcome_invocation_issue(saved_state, routing_record, plan_path)
        if invocation_issue is not None:
            return _state_load_error_result(
                _bridge_fix_authority_load_error(_state_file_path(repo_root), invocation_issue)
            )
        plan = saved_state["bridge_fix_mutation_context"]["plan"]
        plan_path = saved_state["plan_path"]
        result["plan_path"] = plan_path
    elif plan_path:
        try:
            plan = load_plan_packet(repo_root, plan_path)
        except PhaseBExecutorError as exc:
            return {
                "status": "error",
                "step": "load_plan",
                "plan_path": plan_path,
                "errors": [str(exc)],
            }
        result["plan_path"] = plan_path
        log(f"Plan loaded: {plan_path}")
    else:
        # Planless mode: derive bounded context from routing record
        try:
            plan = _derive_planless_context(routing_record, repo_root)
            plan_path = plan["path"]
            result["plan_path"] = plan_path
            result["planless"] = True
            log(f"Planless mode: derived context from routing record (wave={plan.get('wave_id', '?')})")
        except PhaseBExecutorError as exc:
            return {"status": "error", "step": "derive_planless_context", "errors": [str(exc)]}

    if saved_state and not resume_after:
        if not _saved_state_matches_invocation(saved_state.get("plan_path"), plan_path):
            return _state_plan_mismatch_result(saved_state, plan_path)
        activated_state = _activate_matching_saved_state(saved_state)
        if isinstance(activated_state, dict):
            return activated_state
        resume_after = activated_state

    plan_task_id = str(plan.get("task_id", "")).strip()
    if plan_task_id and not str(routing_record.get("task_id", "")).strip():
        routing_record["task_id"] = plan_task_id

    log(f"Phase-A-Lock: {plan.get('phase_a_lock', 'unknown')}")

    try:
        validate_inputs(routing_record, plan)
    except PhaseBExecutorError as exc:
        if force:
            log(f"BOOTSTRAP_PHASE_B_EXCEPTION: Validation errors overridden: {exc}")
            result["bootstrap_exception"] = True
        else:
            return {
                "status": "error",
                "step": "validate_inputs",
                "plan_path": plan_path,
                "errors": [str(exc)],
            }

    raw_wave_id = (
        plan.get("wave_id")
        or plan_path.replace("reports/control_plane/", "").replace(".md", "")
    )
    wave_id = normalize_wave_id(raw_wave_id)
    if saved_state and "supervisor_reentry_identity" in saved_state:
        invocation_issue = _bridge_fix_outcome_invocation_issue(saved_state, routing_record, plan_path)
        if invocation_issue:
            return _bridge_fix_mutation_error(invocation_issue)
        identity, identity_error = _bridge_fix_active_identity(
            repo_root, routing_record=routing_record, plan=plan, plan_path=plan_path,
            wave_id=wave_id, refresh_plan=False,
        )
        if identity_error or identity != saved_state["supervisor_reentry_identity"]:
            return _bridge_fix_mutation_error((
                "invocation_mismatch", identity_error or "supervisor continuation invocation changed",
            ))
        if "native_status_refresh_candidate" in saved_state:
            try:
                before = saved_state["native_status_refresh_candidate"]
                if _native_status_refresh_candidate(repo_root, before["files"], routing_record, wave_id) != before:
                    raise PhaseBExecutorError("Native status supervisor candidate changed before continuation")
            except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
                return _bridge_fix_mutation_error(("candidate_mismatch", str(exc)))
    if private_attr_prepared_recovery:
        # Resolve reduced dispatcher metadata read-only. Capturing/restoring a
        # tracker note is forbidden until the prepared review has been consumed.
        if _launch_tracker_restore_marker_required(str(plan.get("content") or "")):
            try:
                _, launch_route, _, _ = _resolve_launch_tracker_restore_authority(
                    repo_root, plan=plan, plan_path=plan_path,
                    wave_id=wave_id, routing_record=routing_record,
                )
            except LaunchTrackerRestoreError as exc:
                return _launch_tracker_restore_error_result(exc)
            routing_record = {
                **routing_record,
                "candidate_authority_required": launch_route["candidate_authority_required"],
                "candidate_authority": launch_route["candidate_authority"],
            }
        assert saved_state is not None
        prepared_error = _validate_private_attr_prepared_state(
            repo_root, saved_state, routing_record=routing_record, plan=plan,
            plan_path=plan_path, wave_id=wave_id,
        )
        if prepared_error is not None:
            return prepared_error
    if resume_after in {"bridge_fix_pending", REENTRY_PRIVATE_ATTR_FIX_COMPLETE}:
        assert saved_state is not None
        reentry_fix_complete = resume_after == REENTRY_PRIVATE_ATTR_FIX_COMPLETE
        if reentry_fix_complete:
            invocation_issue = _bridge_fix_outcome_invocation_issue(saved_state, routing_record, plan_path)
            if invocation_issue:
                return _state_load_error_result(_bridge_fix_authority_load_error(_state_file_path(repo_root), invocation_issue))
        active_identity, active_identity_error = _bridge_fix_active_identity(
            repo_root,
            routing_record=routing_record,
            plan=saved_state["bridge_fix_mutation_context"]["plan"] if reentry_fix_complete else plan,
            plan_path=plan_path,
            wave_id=wave_id,
            refresh_plan=not (ordinary_outcome_recovery or reentry_fix_complete),
        )
        if active_identity_error is not None or active_identity is None:
            issue = (
                "active_context_mismatch",
                active_identity_error or "active bridge-fix identity is unavailable",
            )
            return _state_load_error_result(
                _bridge_fix_authority_load_error(_state_file_path(repo_root), issue)
            )
        active_context_issue = _bridge_fix_active_context_issue(
            saved_state,
            active_identity,
        )
        if active_context_issue is not None:
            return _state_load_error_result(
                _bridge_fix_authority_load_error(
                    _state_file_path(repo_root),
                    active_context_issue,
                )
            )
        if ordinary_outcome_recovery:
            if saved_state["bridge_fix_mutation"]["state"] == "IN_FLIGHT":
                return _bridge_fix_mutation_error((
                    "ambiguous_outcome", "IN_FLIGHT has no sealed success; actor replay is forbidden",
                ))
            finalized = _finalize_bridge_fix_success(repo_root, saved_state)
            if finalized["status"] != "success":
                return finalized
            return {
                "status": "continue_phase_b", "step": "bridge_fix_finalize",
                "resumed_from": "bridge_fix_pending",
                "plan_path": plan_path, "wave_id": wave_id,
                "completed_step": finalized["checkpoint"]["completed_step"],
                "bridge_rounds": finalized["checkpoint"]["bridge_rounds"],
                "bridge_fix_result": saved_state["bridge_fix_mutation"]["result"],
                "checkpoint_sha256": _sha256_bytes(_state_file_path(repo_root).read_bytes()),
            }
    launch_tracker_restore_session: dict[str, Any] | None = None
    launch_tracker_routing_record: dict[str, Any] | None = None
    try:
        (
            launch_tracker_restore_session,
            launch_tracker_routing_record,
        ) = (None, None) if private_attr_prepared_recovery else prepare_launch_tracker_restore(
            repo_root,
            plan=plan,
            plan_path=plan_path,
            wave_id=wave_id,
            routing_record=routing_record,
        )
    except LaunchTrackerRestoreError as exc:
        return _launch_tracker_restore_error_result(exc)

    if launch_tracker_restore_session is not None:
        restore_status = launch_tracker_restore_session["state"]["status"]
        if restore_status == "restore_started" and not resume_after:
            try:
                restore_launch_tracker_note(repo_root, launch_tracker_restore_session)
            except LaunchTrackerRestoreError as exc:
                return _launch_tracker_restore_error_result(
                    exc,
                    step="launch_tracker_restore",
                )
            restore_status = "restored"
        if restore_status == "restored" and not resume_after:
            return {
                "status": "error",
                "step": "launch_tracker_restore_consumed",
                "authority_error": "consumed",
                "errors": [
                    "launch-bound tracker note was already restored; terminal "
                    "at-most-once authority forbids recapture"
                ],
            }
        # The A->B dispatcher intentionally passes a reduced routing object.
        # Rehydrate only the launch-owned authority fields needed by existing
        # downstream candidate preparation and final branch handoff.
        assert launch_tracker_routing_record is not None
        routing_record = dict(routing_record)
        routing_record["candidate_authority_required"] = (
            launch_tracker_routing_record["candidate_authority_required"]
        )
        routing_record["candidate_authority"] = (
            launch_tracker_routing_record["candidate_authority"]
        )

    # Step 2: Load executor config for backend/model/timeout
    try:
        from phase_b_implementer import (
            build_implementation_prompt,
            invoke_implementer,
            load_executor_config,
        )
    except ImportError:
        # Fallback: try relative import
        script_dir = Path(__file__).resolve().parent
        if str(script_dir) not in sys.path:
            sys.path.insert(0, str(script_dir))
        from phase_b_implementer import (
            build_implementation_prompt,
            invoke_implementer,
            load_executor_config,
        )

    # Import load_relevant_learnings for subagent warming
    try:
        from recovery_gate import load_relevant_learnings
    except ImportError:
        _rg_path = SCRIPT_DIR / "recovery_gate.py"
        import importlib.util as _rg_ilu
        _rg_spec = _rg_ilu.spec_from_file_location("recovery_gate", str(_rg_path))
        _rg_mod = _rg_ilu.module_from_spec(_rg_spec)
        assert _rg_spec.loader is not None
        _rg_spec.loader.exec_module(_rg_mod)
        load_relevant_learnings = _rg_mod.load_relevant_learnings

    config = load_executor_config(repo_root)
    backend = config.get("backends", {}).get(
        "phase_b_executor",
        DEFAULT_EXECUTOR_CONFIG["backends"]["phase_b_executor"],
    )
    model = config.get("model_overrides", {}).get("phase_b_executor")
    timeout = config.get("timeouts", {}).get("phase_b_executor", 1200)
    pytest_gate_timeout = _resolve_pytest_gate_timeout(timeout)
    candidate_authority_required = _candidate_authority_required_from_routing_record(
        routing_record
    )
    candidate_authority_metadata = _candidate_authority_metadata_from_routing_record(
        routing_record
    )
    candidate_authority_package_kwargs: dict[str, Any] = {
        "candidate_authority_required": candidate_authority_required,
    }
    if candidate_authority_metadata is not None:
        candidate_authority_package_kwargs["candidate_authority_metadata"] = (
            candidate_authority_metadata
        )

    plan_content = plan.get("content", "")

    # The locked packet is the package-truth authority when it declares class.
    wave_class, target_gate_id = _refresh_phase_b_package_governance(
        repo_root,
        plan,
        plan_path,
        routing_record,
    )
    packet_evidence_command: str | None = None
    if launch_tracker_restore_session is None:
        try:
            packet_evidence_command = _resolve_locked_l4_enabler_packet_evidence_command(
                plan,
                wave_id=wave_id,
                wave_class=wave_class,
            )
        except PhaseBExecutorError as exc:
            return {
                "status": "error",
                "step": "locked_packet_evidence_command",
                "errors": [str(exc)],
            }

    # Parse plan-declared files from markdown/body content.
    fenced_out_files = set(_parse_fenced_out_files(plan_content))
    exact_stage_scope_files = _expand_exact_stage_scope_files_for_git(
        repo_root,
        set(_parse_exact_stage_scope_files(plan_content)),
    )
    plan_declared_files: list[str] | None = None
    if exact_stage_scope_files:
        _parsed = sorted(path for path in exact_stage_scope_files if path not in fenced_out_files)
    else:
        _parsed = [
            path for path in _parse_plan_declared_files(plan_content)
            if path not in fenced_out_files
        ]
    # Only activate strict tracking when the plan actually declares files.
    # An empty parse means "plan has no file list" → use prefix fallback.
    if _parsed:
        plan_declared_files = _parsed
    if exact_stage_scope_files:
        log(f"Exact staged scope declares {len(exact_stage_scope_files)} file(s)")
    if fenced_out_files:
        log(
            f"Checkout-state fence excludes {len(fenced_out_files)} file(s) "
            "from this wave-owned scope"
        )

    # A recovered PENDING bridge fix must consume only its sealed prompt. Delay
    # volatile learning reads until a genuinely new prompt is constructed.
    learning_context: str | None = None

    def _learning_context_for_new_prompt() -> str:
        nonlocal learning_context
        if learning_context is None:
            learning_context = load_relevant_learnings(
                "implementer", plan_declared_files or [], repo_root,
            )
            if learning_context:
                log(f"Learning context loaded ({len(learning_context)} chars)")
        return learning_context

    if resume_after != "bridge_fix_pending" and not private_attr_prepared_recovery:
        _learning_context_for_new_prompt()

    # Track implementer-changed files: snapshot before, diff after
    implementer_changed: set[str] = set()
    # Track files created by the executor itself (e.g. deferred packets)
    executor_created: set[str] = set()
    # Preserve the dirty-wave baseline so resumed packaging does not collapse to
    # only the latest implementer delta.
    baseline_wave_files: set[str] = set()
    # Track accumulated non-blocking findings across rounds (for deferred packet freshness)
    all_non_blocking: list[dict[str, Any]] = []
    # Track repeat-finding counts across bridge rounds (key → consecutive blocking count)
    finding_history: dict[str, int] = {}
    changed_files: list[str] = []
    deferred_packet_path: str | None = result.get("deferred_packet_path")

    # Restore wave-owned file tracking from persisted state (R7-1: crash-resume)
    if saved_state and resume_after:
        if saved_state.get("implementer_changed"):
            implementer_changed = set(saved_state["implementer_changed"]) - fenced_out_files
        if saved_state.get("executor_created"):
            executor_created = set(saved_state["executor_created"]) - fenced_out_files
        if saved_state.get("baseline_wave_files"):
            baseline_wave_files = set(saved_state["baseline_wave_files"]) - fenced_out_files
        if saved_state.get("all_non_blocking"):
            all_non_blocking = list(saved_state["all_non_blocking"])
        if saved_state.get("finding_history"):
            finding_history = dict(saved_state["finding_history"])
        if private_attr_prepared_recovery:
            result["private_attr_gate_test_files"] = saved_state["private_attr_gate_test_files"]

    bridge_fix_authority_fields: dict[str, Any] = {}
    approved_private_attr_state: dict[str, Any] | None = None
    native_status_refresh_owner: dict[str, Any] | None = None
    native_status_refresh_candidate: dict[str, Any] | None = None
    bridge_fix_outcome_fields = {
        field: saved_state[field] for field in BRIDGE_FIX_MUTATION_CARRY_FIELDS
        if saved_state and field in saved_state
    }
    if saved_state and any(
        field in saved_state for field in BRIDGE_FIX_AUTHORITY_CARRY_FIELDS
    ):
        bridge_fix_authority_fields = _bridge_fix_authority_carry_fields(saved_state)

    def _carry_bridge_fix_authority(state: dict[str, Any]) -> dict[str, Any]:
        if bridge_fix_authority_fields:
            state.update(bridge_fix_authority_fields)
        state.update(bridge_fix_outcome_fields)
        if saved_state and "native_supervisor_reentries" in saved_state:
            state["native_supervisor_reentries"] = saved_state["native_supervisor_reentries"]
        return state

    def _private_attr_reentry_fields(*, reentry: bool) -> dict[str, Any]:
        if not reentry:
            return {}
        previous = _load_state(repo_root) or {}
        return {
            "reentry_private_attr_review": True,
            "reentry_findings": previous.get("reentry_findings"),
            "runtime_pre_push_failure_reentry": previous.get("runtime_pre_push_failure_reentry"),
        }

    def _continue_private_attr_supervisor_reentry(supervisor_step: str) -> dict[str, Any] | None:
        """Exchange completed review ownership for the actual latest findings."""
        native_late = (approved_private_attr_state is None
                       and (supervisor_step == "post_reentry_supervisor"
                            or (supervisor_step == "commit_ready_status_supervisor"
                                and native_status_refresh_owner is not None))
                       and isinstance(routing_record.get("native_stub_packet_contract"), dict)
                       and routing_record["native_stub_packet_contract"].get("required") is True)
        if approved_private_attr_state is None and not native_late:
            return None
        try:
            previous = _load_state(repo_root) if native_late else approved_private_attr_state
            native_status = native_late and supervisor_step == "commit_ready_status_supervisor"
            if native_status:
                if (native_status_refresh_owner is None
                        or previous != native_status_refresh_owner
                        or native_status_refresh_candidate is None):
                    raise PhaseBExecutorError("Native status supervisor completed owner changed during review")
                before = native_status_refresh_candidate
                if _native_status_refresh_candidate(repo_root, before["files"], routing_record, wave_id) != before:
                    raise PhaseBExecutorError("Native status supervisor candidate changed during review")
            identity, identity_error = _bridge_fix_active_identity(
                repo_root, routing_record=routing_record, plan=plan, plan_path=plan_path,
                wave_id=wave_id,
            )
            if identity_error or identity is None:
                raise PhaseBExecutorError(identity_error or "missing supervisor continuation identity")
            findings = result.get("pre_commit_summary") or "Fix required"
            if native_late or (saved_state or {}).get("native_supervisor_reentries"):
                findings = json.dumps(supervisor_parsed, ensure_ascii=False, sort_keys=True)
            checkpoint = {
                "plan_path": plan_path, "wave_id": wave_id,
                "completed_step": "needs_phase_b_reentry", "bridge_rounds": 0,
                "post_reentry_prior_bridge_rounds": result["bridge_rounds"],
                "bridge_scope_fingerprint": _bridge_scope_fingerprint(repo_root, changed_files),
                "deferred_packet_path": deferred_packet_path,
                "implementer_changed": sorted(implementer_changed),
                "executor_created": sorted(executor_created),
                "baseline_wave_files": sorted(baseline_wave_files),
                "all_non_blocking": all_non_blocking, "finding_history": finding_history,
                "reentry_findings": findings,
                "runtime_pre_push_failure_reentry": (
                    reentry_runtime_pre_push_failure
                    or _reentry_findings_indicate_runtime_pre_push_failure(findings)
                ),
                "supervisor_reentry_identity": identity,
            }
            if native_late:
                # One fresh repair cycle owns this late finding. Retain the
                # newest finding on exhaustion; never reset its budget on resume.
                prior = (saved_state or {}).get("native_supervisor_reentries", 0)
                checkpoint.update(native_supervisor_reentries=1,
                                  native_supervisor_reentry_exhausted=bool(prior))
                if native_status:
                    checkpoint.update(native_supervisor_step=supervisor_step,
                                      native_status_refresh_candidate=native_status_refresh_candidate)
            elif saved_state and "native_supervisor_reentries" in saved_state:
                checkpoint.update(native_supervisor_reentries=1,
                                  native_supervisor_reentry_exhausted=True)
            checkpoint["supervisor_reentry_sha256"] = _canonical_json_sha256(checkpoint)
            _save_bridge_fix_transition(repo_root, previous, checkpoint)
            exhausted = checkpoint.get("native_supervisor_reentry_exhausted") is True
            return {
                **result, "status": "needs_phase_b" if exhausted else "continue_phase_b",
                "step": "native_supervisor_reentry" if native_late else "private_attr_supervisor_reentry",
                "supervisor_step": supervisor_step, "wave_id": wave_id,
                **({"errors": ["Bounded latest-supervisor repair exhausted; newest findings retained"]} if exhausted else {}),
                "completed_step": checkpoint["completed_step"], "resume_after": checkpoint["completed_step"],
                "checkpoint_sha256": _sha256_bytes(_state_file_path(repo_root).read_bytes()),
                **{key: checkpoint[key] for key in (
                    "implementer_changed", "executor_created", "baseline_wave_files", "all_non_blocking", "finding_history",
                )},
            }
        except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            return {
                "status": "error", "step": "private_attr_supervisor_reentry",
                "authority_error": "continuation_save_failed", "errors": [str(exc)],
            }

    @contextmanager
    def _owned_implementer(
        prompt: str, *, kind: str, pre_files: set[str], completed_step: str,
        continuation: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Own the visible actor call, sealing its result before the caller continues."""
        nonlocal implementer_changed, changed_files
        previous = _load_state(repo_root)
        if previous and previous.get("completed_step") == "implementer_mutation":
            raise ImplementerOwnershipError("already_started", "a prior invocation still owns Phase B")
        checkpoint = _carry_bridge_fix_authority({
            "plan_path": plan_path, "wave_id": wave_id, "completed_step": completed_step,
            "bridge_rounds": result["bridge_rounds"], "deferred_packet_path": deferred_packet_path,
            "implementer_changed": sorted(implementer_changed), "executor_created": sorted(executor_created),
            "baseline_wave_files": sorted(baseline_wave_files), "all_non_blocking": all_non_blocking,
            "finding_history": finding_history,
            **(continuation or {}),
        })
        if kind == "private":
            checkpoint.update(_private_attr_reentry_fields(reentry=completed_step.startswith("reentry_")))
            checkpoint["private_attr_gate_test_files"] = sorted(set(result.get("private_attr_gate_test_files", [])))
            for field in (
                "reentry_findings", "last_reentry_bridge_decision", "last_bridge_decision",
                "runtime_pre_push_failure_reentry", "agent_review_report_path", "agent_review_status_path",
            ):
                if field in (previous or {}):
                    checkpoint[field] = previous[field]
        try:
            identity, error = _bridge_fix_active_identity(
                repo_root, routing_record=routing_record, plan=plan, plan_path=plan_path,
                wave_id=wave_id, refresh_plan=False,
            )
            if error or identity is None:
                raise ImplementerOwnershipError("invalid_identity", error or "missing invocation identity")
            context = {
                "kind": kind, "identity": identity, "plan": plan, "routing_record": routing_record,
                "checkpoint": checkpoint, "pre_files": sorted(pre_files), "prompt": prompt,
                "plan_declared_files": plan_declared_files, "exact_stage_scope_files": sorted(exact_stage_scope_files),
                "fenced_out_files": sorted(fenced_out_files), "pytest_gate_timeout": pytest_gate_timeout,
                "wave_class": wave_class, "reader": backend,
                "candidate_authority_kwargs": candidate_authority_package_kwargs,
            }
            in_flight = {
                "plan_path": plan_path, "wave_id": wave_id, "completed_step": "implementer_mutation",
                "bridge_rounds": result["bridge_rounds"],
                **_implementer_mutation_fields(context, "IN_FLIGHT"),
            }
            _save_bridge_fix_transition(repo_root, previous, in_flight)
        except ImplementerOwnershipError:
            raise
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ImplementerOwnershipError("save_failed", str(exc)) from exc
        # No actor-owned references survive the durable pre-invocation seal.
        context = in_flight["implementer_mutation_context"]
        invocation = {"prompt": context["prompt"], "result": None}
        try:
            yield invocation
        except Exception as exc:
            raise ImplementerOwnershipError("ambiguous_outcome", str(exc)) from exc
        actor_result = invocation["result"]
        if isinstance(actor_result, dict) and actor_result.get("status") == "success":
            issue = _bridge_fix_success_result_issue(actor_result)
            if issue:
                raise ImplementerOwnershipError("invalid_success", issue)
            outcome = "SUCCESS_PENDING_FINALIZE"
        elif _explicit_implementer_failure(actor_result):
            outcome = "FAILED"
        else:
            raise ImplementerOwnershipError("invalid_result", "actor did not return an explicit outcome")
        try:
            sealed = {**in_flight, **_implementer_mutation_fields(context, outcome, actor_result)}
            _save_bridge_fix_transition(repo_root, in_flight, sealed)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ImplementerOwnershipError("outcome_save_failed", str(exc)) from exc
        if outcome == "SUCCESS_PENDING_FINALIZE":
            finalized = _finalize_implementer_success(repo_root, sealed)
            implementer_changed = set(finalized["checkpoint"]["implementer_changed"])
            changed_files = finalized["changed_files"]
        invocation["result"] = sealed["implementer_mutation"]["result"]
    # Merge persisted dirty-wave scope with the current repo dirty baseline so
    # late follow-up fixes made after a saved checkpoint are not silently dropped
    # from supervisor packaging on resume.
    if not private_attr_prepared_recovery:
        baseline_wave_files |= (set(_collect_baseline_wave_files(repo_root, plan_path)) - fenced_out_files)
    baseline_wave_files = _restrict_baseline_to_exact_scope(
        baseline_wave_files,
        exact_stage_scope_files or None,
    )
    if exact_stage_scope_files:
        implementer_changed &= exact_stage_scope_files
        executor_created &= exact_stage_scope_files

    def _build_bridge_fix_prompt(round_num: int, bridge_decision: str, findings_for_impl: str) -> str:
        """Build the implementer prompt for a bridge-fix round."""
        return build_implementation_prompt(
            plan.get("content", "")
            + f"\n\n## Bridge Round {round_num} Findings ({bridge_decision})\n\n"
            + findings_for_impl,
            repo_root=repo_root,
            wave_id=wave_id,
            scope_hint=f"Fix {bridge_decision} findings from bridge round {round_num}",
            learning_context=_learning_context_for_new_prompt(),
        )

    def _build_reentry_fix_prompt(bridge_decision: str, findings_for_impl: str) -> str:
        """Build a re-entry prompt with authoritative non-GO decision context."""
        decision_suffix = (
            f" ({bridge_decision})"
            if bridge_decision in ("REQUEST_CHANGES", "NO_GO")
            else ""
        )
        return build_implementation_prompt(
            plan.get("content", "")
            + f"\n\n## Re-entry Findings{decision_suffix}\n\n"
            + findings_for_impl,
            repo_root=repo_root,
            wave_id=wave_id,
            scope_hint="Fix findings from bridge/supervisor review",
            learning_context=_learning_context_for_new_prompt(),
        )

    def _complete_bridge_fix(success_state: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal implementer_changed, changed_files
        finalized = _finalize_bridge_fix_success(repo_root, success_state)
        if finalized["status"] != "success":
            return finalized
        implementer_changed = set(finalized["checkpoint"]["implementer_changed"])
        changed_files = finalized["changed_files"]
        return None

    def _apply_bridge_fix(round_num: int, bridge_decision: str, findings_for_impl: str) -> dict[str, Any] | None:
        """Consume only a validated durable PENDING prompt, then persist completion."""
        nonlocal bridge_fix_authority_fields, bridge_fix_outcome_fields
        pending_state: dict[str, Any] = {}

        def _authority_failure(issue: tuple[str, str]) -> dict[str, Any]:
            error_type, detail = issue
            return {
                "status": "error",
                "step": "bridge_fix_authority",
                "authority_error": error_type,
                "errors": [
                    "Phase B bridge-fix actor authority rejected before invocation "
                    f"({error_type}): {detail}. Durable PENDING checkpoint preserved."
                ],
            }

        def _validated_prompt() -> tuple[str | None, dict[str, Any] | None]:
            nonlocal bridge_fix_authority_fields, pending_state
            durable_state = _load_state(repo_root)
            if durable_state is None:
                return None, _authority_failure(
                    ("missing", "durable bridge_fix_pending checkpoint is missing")
                )
            if _is_state_load_error(durable_state):
                return None, _state_load_error_result(durable_state)
            shape_error = _validate_resumable_state_shape(
                _state_file_path(repo_root),
                durable_state,
            )
            if shape_error is not None:
                return None, _state_load_error_result(shape_error)
            if durable_state.get("completed_step") != "bridge_fix_pending":
                return None, _authority_failure(
                    ("checkpoint_mismatch", "durable checkpoint is not bridge_fix_pending")
                )
            if durable_state["bridge_fix_mutation"]["state"] != "PENDING":
                return None, _bridge_fix_mutation_error(("already_started", "actor requires PENDING mutation"))
            if (
                durable_state.get("current_bridge_round") != round_num
                or durable_state.get("bridge_decision") != bridge_decision
                or durable_state.get("bridge_fix_findings") != findings_for_impl
            ):
                return None, _authority_failure(
                    (
                        "checkpoint_mismatch",
                        "invocation round, decision, or findings do not match the enclosing checkpoint",
                    )
                )
            active_identity, identity_error = _bridge_fix_active_identity(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                wave_id=wave_id,
            )
            if identity_error is not None or active_identity is None:
                return None, _authority_failure(
                    (
                        "active_context_mismatch",
                        identity_error or "active bridge-fix identity is unavailable",
                    )
                )
            context_issue = _bridge_fix_active_context_issue(
                durable_state,
                active_identity,
            )
            if context_issue is not None:
                return None, _authority_failure(context_issue)

            live_scope_files = _collect_wave_owned_files(
                repo_root,
                plan_path,
                plan_declared_files,
                implementer_changed or None,
                executor_created or None,
                baseline_wave_files or None,
            )
            live_scope_files = sorted(set(_bridge_review_scope_files(live_scope_files)))
            authority = durable_state["bridge_fix_plan_authority"]
            sealed_scope_files = authority["pre_actor_scope_files"]
            if live_scope_files != sealed_scope_files:
                return None, _authority_failure(
                    (
                        "scope_drift",
                        "live bridge-fix candidate file set differs from the sealed pre-actor set",
                    )
                )
            live_scope_fingerprint = _bridge_scope_fingerprint(repo_root, live_scope_files)
            if live_scope_fingerprint != authority["pre_actor_scope_fingerprint"]:
                return None, _authority_failure(
                    (
                        "scope_drift",
                        "live bridge-fix candidate bytes differ from the sealed pre-actor fingerprint",
                    )
                )
            bridge_fix_authority_fields = _bridge_fix_authority_carry_fields(durable_state)
            pending_state = durable_state
            return authority["prompt"], None

        # Validate once before emitting actor intent and once immediately before
        # the call, so neither recovery drift nor pager-side work can interpose
        # unreviewed candidate bytes.
        fix_prompt, authority_error = _validated_prompt()
        if authority_error is not None:
            return authority_error
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="phase_b_implementer_started",
                state="bridge_fix_started",
                transition_key=_phase_b_transition_key(f"round-{round_num}", "bridge_fix_started"),
                summary=f"Phase B implementer started bridge fix for round {round_num}",
                artifact_paths={"plan": plan_path},
            )
        except Exception as exc:
            return {
                "status": "error",
                "step": "phase_b_pager",
                "errors": [f"Phase B pager emission failed before bridge-fix implementer: {exc}"],
            }
        fix_prompt, authority_error = _validated_prompt()
        if authority_error is not None:
            return authority_error
        assert fix_prompt is not None
        pre_fix_files = set(_collect_changed_files(repo_root))
        context = {**pending_state["bridge_fix_mutation_context"], "pre_fix_files": sorted(pre_fix_files)}
        in_flight = {**pending_state, **_bridge_fix_mutation_fields(context, "IN_FLIGHT")}
        try:
            _save_bridge_fix_transition(repo_root, pending_state, in_flight)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return _bridge_fix_mutation_error(("save_failed", str(exc)))
        fix_result = invoke_implementer(
            repo_root, fix_prompt,
            backend=backend, model_override=model,
            timeout=timeout, verbose=verbose,
            bus_dir=_active_bus_dir(),
        )
        success_state: dict[str, Any] | None = None
        if isinstance(fix_result, dict) and fix_result.get("status") == "success":
            result_issue = _bridge_fix_success_result_issue(fix_result)
            if result_issue is not None:
                return _bridge_fix_mutation_error(("invalid_success", result_issue))
            try:
                success_state = {
                    **in_flight,
                    **_bridge_fix_mutation_fields(context, "SUCCESS_PENDING_FINALIZE", fix_result),
                }
                _save_bridge_fix_transition(repo_root, in_flight, success_state)
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                return _bridge_fix_mutation_error(("success_save_failed", str(exc)))
            bridge_fix_outcome_fields = {
                field: success_state[field] for field in BRIDGE_FIX_MUTATION_CARRY_FIELDS
            }
        elif not isinstance(fix_result, dict):
            return _bridge_fix_mutation_error(("invalid_result", "actor result must be an object"))
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="phase_b_implementer_completed",
                state=f"bridge_fix_{fix_result.get('status', 'completed')}",
                transition_key=_phase_b_transition_key(f"round-{round_num}", "bridge_fix_completed"),
                summary=(
                    "Phase B implementer completed bridge fix round "
                    f"{round_num} with {fix_result.get('status', 'unknown')}"
                ),
                artifact_paths={"plan": plan_path},
            )
        except Exception as exc:
            return {
                "status": "error",
                "step": "phase_b_pager",
                "errors": [f"Phase B pager emission failed after bridge-fix implementer: {exc}"],
            }
        if success_state is None:
            return _implementer_failure_result(
                step="implementer_bridge_fix",
                message=(f"Implementer failed during bridge fix round {round_num}: "
                         f"{fix_result.get('status')} (exit={fix_result.get('exit_code')})"),
                impl_result=fix_result,
            )
        return _complete_bridge_fix(success_state)

    def _start_bridge_fix(
        round_num: int,
        bridge_decision: str,
        findings_for_impl: str,
        scope_files: list[str],
        *,
        review_transition_identity: str,
        reentry: bool = False,
    ) -> dict[str, Any] | None:
        """Build one new prompt, seal it in PENDING, then consume that checkpoint."""
        nonlocal bridge_fix_authority_fields
        active_identity, identity_error = _bridge_fix_active_identity(
            repo_root,
            routing_record=routing_record,
            plan=plan,
            plan_path=plan_path,
            wave_id=wave_id,
        )
        if identity_error is not None or active_identity is None:
            return {
                "status": "error",
                "step": "bridge_fix_authority",
                "authority_error": "active_context_mismatch",
                "errors": [
                    "Cannot seal Phase B bridge-fix authority: "
                    + (identity_error or "active bridge-fix identity is unavailable")
                ],
            }
        sealed_scope_files = sorted(set(_bridge_review_scope_files(scope_files)))
        fix_prompt = _build_bridge_fix_prompt(
            round_num,
            bridge_decision,
            findings_for_impl,
        )
        try:
            bridge_fix_authority_fields = _build_bridge_fix_authority_fields(
                repo_root,
                active_identity=active_identity,
                round_num=round_num,
                bridge_decision=bridge_decision,
                bridge_findings=findings_for_impl,
                review_transition_identity=review_transition_identity,
                prompt=fix_prompt,
                scope_files=sealed_scope_files,
            )
        except (PhaseBExecutorError, TypeError, ValueError, UnicodeEncodeError) as exc:
            return {
                "status": "error",
                "step": "bridge_fix_authority",
                "authority_error": "malformed",
                "errors": [f"Cannot seal Phase B bridge-fix authority: {exc}"],
            }
        _checkpoint_bridge_fix_pending(
            repo_root,
            plan_path=plan_path,
            wave_id=wave_id,
            round_num=round_num,
            bridge_decision=bridge_decision,
            bridge_fix_findings=findings_for_impl,
            changed_files=sealed_scope_files,
            deferred_packet_path=deferred_packet_path,
            implementer_changed=implementer_changed,
            executor_created=executor_created,
            baseline_wave_files=baseline_wave_files,
            all_non_blocking=all_non_blocking,
            finding_history=finding_history,
            bridge_fix_authority_fields=bridge_fix_authority_fields,
            finalization_context={
                "plan": plan,
                "plan_declared_files": plan_declared_files,
                "exact_stage_scope_files": sorted(exact_stage_scope_files),
                "pytest_gate_timeout": pytest_gate_timeout,
            },
            reentry_context=_private_attr_reentry_fields(reentry=reentry),
        )
        return _apply_bridge_fix(round_num, bridge_decision, findings_for_impl)

    def _complete_reentry_fix(
        impl_result: dict[str, Any],
        pre_reentry_files: set[str],
        reentry_findings: str,
        pending_bridge_round: int,
    ) -> dict[str, Any] | None:
        """Record a re-entry implementer pass before the next bridge review."""
        nonlocal implementer_changed, changed_files

        log(f"Implementer re-entry: {impl_result['status']}")
        if impl_result["status"] != "success":
            _clear_state(repo_root)
            return _implementer_failure_result(
                step="implementer_reentry",
                message=f"Implementer re-entry failed: {impl_result['status']}",
                impl_result=impl_result,
            )

        # The owned invocation already sealed and finalized this success.
        return None

    def _bridge_review_scope_files(candidate_files: list[str]) -> list[str]:
        """Include the governing packet in bridge-reviewed/staged scope."""
        scoped = list(candidate_files)
        if plan_path and not plan_path.startswith("<") and plan_path not in scoped:
            scoped.append(plan_path)
        if exact_stage_scope_files:
            scoped = [path for path in scoped if path in exact_stage_scope_files]
        return scoped

    def _private_attr_pending_review_step(*, reentry: bool) -> str:
        return (
            "reentry_private_attr_remediation_pending_review"
            if reentry
            else "private_attr_remediation_pending_review"
        )

    def _private_attr_question_step(*, reentry: bool) -> str:
        return (
            "reentry_private_attr_remediation_question_for_founder"
            if reentry
            else "private_attr_remediation_question_for_founder"
        )

    def _save_private_attr_pending_review_state(
        candidate_files: list[str],
        *,
        reentry: bool,
        prepared: bool = False,
    ) -> list[str]:
        """Keep pre-preparation state distinct from sealed staged review authority."""
        scoped_files = sorted(set(_bridge_review_scope_files(candidate_files)))
        pending_state = _carry_bridge_fix_authority({
            "plan_path": plan_path,
            "completed_step": _private_attr_pending_review_step(reentry=reentry),
            "wave_id": wave_id,
            "bridge_rounds": result["bridge_rounds"],
            "bridge_scope_fingerprint": _bridge_scope_fingerprint(repo_root, scoped_files),
            "deferred_packet_path": deferred_packet_path,
            "implementer_changed": sorted(implementer_changed),
            "executor_created": sorted(executor_created),
            "baseline_wave_files": sorted(baseline_wave_files),
            "all_non_blocking": all_non_blocking,
            "finding_history": finding_history,
            "private_attr_gate_test_files": sorted(set(result.get("private_attr_gate_test_files", []))),
            **_private_attr_reentry_fields(reentry=reentry),
        })
        prior_state = _load_state(repo_root) or {}
        for field in IMPLEMENTER_MUTATION_CARRY_FIELDS:
            if field in prior_state:
                pending_state[field] = prior_state[field]
        for field in (
            "reentry_findings", "last_reentry_bridge_decision", "last_bridge_decision",
            "runtime_pre_push_failure_reentry", "agent_review_report_path", "agent_review_status_path",
        ):
            if field in prior_state:
                pending_state[field] = prior_state[field]
        if prepared:
            pending_state.update({
                "completed_step": (
                    "reentry_private_attr_remediation_prepared_pending_review" if reentry
                    else "private_attr_remediation_prepared_pending_review"
                ),
                "private_attr_review_files": scoped_files,
                "private_attr_review_round": result["bridge_rounds"] + 1,
                "private_attr_review_summary": (
                    ("Phase B re-entry" if reentry else "Phase B")
                    + f" private-attr remediation review R{result['bridge_rounds'] + 1} for {plan_path}"
                ),
                "private_attr_review_reader": backend,
            })
            pending_state["private_attr_prepared_authority"] = _private_attr_prepared_authority(
                repo_root, pending_state, routing_record=routing_record, plan=plan,
                plan_path=plan_path, wave_id=wave_id,
            )
            pending_state["private_attr_prepared_sha256"] = _canonical_json_sha256(pending_state)
        _save_state(repo_root, pending_state)
        return scoped_files

    def _run_private_attr_gate_with_remediation(
        candidate_files: list[str],
        *,
        reentry: bool = False,
    ) -> tuple[list[str], dict[str, Any] | None, bool]:
        """Run anti-cheat and feed failures through the implementer loop."""
        nonlocal implementer_changed, changed_files

        current_files = list(candidate_files)
        max_gate_rounds = max(1, max_bridge_rounds)
        step_name = "reentry_private_attr_gate" if reentry else "private_attr_gate"
        remediated = False
        for gate_round in range(1, max_gate_rounds + 1):
            gate_result = run_private_attr_gate(
                repo_root,
                current_files,
                timeout=pytest_gate_timeout,
            )
            if gate_result.get("skipped"):
                return current_files, None, remediated
            result["private_attr_gate_test_files"] = gate_result.get("test_files", [])
            if gate_result.get("passed"):
                log(
                    ("Re-entry " if reentry else "")
                    + "private-attr gate: PASSED for "
                    f"{len(gate_result.get('test_files') or [])} test file(s)"
                )
                return current_files, None, remediated

            failure_summary = private_attr_gate_summary(gate_result, reentry=reentry)
            if gate_round >= max_gate_rounds:
                return current_files, {
                    "status": "error",
                    "step": step_name,
                    "errors": [failure_summary],
                    "private_attr_gate": gate_result,
                }, remediated

            log(
                ("Re-entry " if reentry else "")
                + "private-attr gate failed; re-invoking implementer "
                f"(round {gate_round}/{max_gate_rounds})"
            )
            pre_gate_fix_files = set(_collect_changed_files(repo_root))
            fix_prompt = build_implementation_prompt(
                plan_content
                + "\n\n## Private Attribute Test Integrity Gate Failure\n\n"
                + failure_summary
                + "\n\nDo not weaken `tools/checks/linters/check_private_attr_access.py`, "
                "do not add allowlist entries, do not add `ANTICHEAT_OK`, and do not "
                "bypass `tools/hooks/pre-push-fast`. Fix the tests through a public seam "
                "or existing public commit-packet refresh path.",
                repo_root=repo_root,
                wave_id=wave_id,
                scope_hint="Fix private-attribute access in wave-owned Python tests",
                learning_context=_learning_context_for_new_prompt(),
            )
            with _owned_implementer(
                fix_prompt, kind="private", pre_files=pre_gate_fix_files,
                completed_step=_private_attr_pending_review_step(reentry=reentry),
            ) as invocation:
                invocation["result"] = invoke_implementer(
                    repo_root, invocation["prompt"], backend=backend, model_override=model,
                    timeout=timeout, verbose=verbose, bus_dir=_active_bus_dir(),
                )
            fix_result = invocation["result"]
            if fix_result["status"] != "success":
                return current_files, _implementer_failure_result(
                    step=step_name,
                    message=(
                        "Implementer failed while fixing private-attr test-integrity "
                        f"gate: {fix_result['status']} (exit={fix_result['exit_code']})"
                    ),
                    impl_result=fix_result,
                ), remediated

            current_files = changed_files
            remediated = True

        return current_files, {
            "status": "error",
            "step": step_name,
            "errors": ["private-attr gate did not converge before commit handoff"],
        }, remediated

    def _run_private_attr_remediation_bridge_review(
        candidate_files: list[str],
        *,
        reentry: bool = False,
        prepared_state: dict[str, Any] | None = None,
    ) -> tuple[list[str], dict[str, Any] | None]:
        """Freshly review implementer changes made by the private-attr gate."""
        nonlocal all_non_blocking, deferred_packet_path, changed_files, approved_private_attr_state, finding_history

        if prepared_state is not None and "private_attr_post_review" in prepared_state:
            if prepared_state["private_attr_review_reader"] != backend:
                return candidate_files, {"status": "error", "step": "private_attr_post_review_resume",
                                         "errors": ["Prepared reviewer reader identity changed"]}
            error = _validate_private_attr_prepared_state(repo_root, prepared_state,
                routing_record=routing_record, plan=plan, plan_path=plan_path, wave_id=wave_id)
            if error is not None:
                return candidate_files, error
            try:
                post = _spend_private_attr_post_review(repo_root, prepared_state)
            except (PhaseBExecutorError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                return candidate_files, {"status": "error", "step": "private_attr_post_review_resume", "errors": [str(exc)]}
            all_non_blocking = list(post["findings"])
            finding_history = dict(post["finding_history"])
            deferred_packet_path = post["report"]
            result.update(bridge_rounds=prepared_state["private_attr_review_round"],
                bridge_job_id=post["review"]["job_id"], deferred_packet_path=deferred_packet_path,
                bridge_stdout_path=post["review"].get("stdout_path"),
                bridge_stderr_path=post["review"].get("stderr_path"))
            if reentry:
                approved_private_attr_state = prepared_state
            changed_files = list(prepared_state["private_attr_review_files"])
            return changed_files, None

        current_files = (
            list(prepared_state["private_attr_review_files"]) if prepared_state is not None
            else _bridge_review_scope_files(candidate_files)
        )
        next_round = int(result.get("bridge_rounds") or 0) + 1
        private_attr_review_budget = max(1, max_bridge_rounds)
        private_attr_review_limit = max_bridge_rounds + private_attr_review_budget
        step_name = (
            "reentry_private_attr_bridge_review"
            if reentry
            else "private_attr_bridge_review"
        )
        if next_round > private_attr_review_limit:
            return current_files, {
                "status": "error",
                "step": step_name,
                "errors": [
                    "Private-attr remediation changed files after the bridge review "
                    "budget was exhausted and did not converge within the additional "
                    f"{private_attr_review_budget} private-attr review round(s); cannot "
                    "proceed to commit without fresh review."
                ],
            }
        if prepared_state is not None:
            preparation_error = _validate_private_attr_prepared_state(
                repo_root, prepared_state, routing_record=routing_record, plan=plan,
                plan_path=plan_path, wave_id=wave_id,
            )
            if preparation_error is not None:
                return current_files, preparation_error
            if prepared_state["private_attr_review_reader"] != backend:
                return current_files, {
                    "status": "error", "step": "private_attr_prepared_resume",
                    "authority_error": "reader_mismatch", "errors": ["Prepared reviewer reader identity changed"],
                }
        else:
            log(
                ("Re-entry " if reentry else "")
                + "private-attr remediation: preparing "
                f"{len(current_files)} wave-owned files before fresh bridge review..."
            )
            current_files, preparation_error = _prepare_phase_b_pre_review_package(
                repo_root,
                candidate_files=current_files,
                exact_stage_scope_files=exact_stage_scope_files,
                plan_path=plan_path,
                wave_id=wave_id,
                wave_class=wave_class,
                step_prefix=step_name,
                context="private-attr remediation bridge review",
                **candidate_authority_package_kwargs,
            )
            if preparation_error is not None:
                return current_files, preparation_error
            indicator_path = _phase_b_same_wave_indicator_path(wave_id)
            if indicator_path in current_files:
                executor_created.add(indicator_path)
            try:
                current_files = _save_private_attr_pending_review_state(
                    current_files, reentry=reentry, prepared=True,
                )
            except (PhaseBExecutorError, OSError, ValueError, TypeError) as exc:
                return current_files, {
                    "status": "error", "step": f"{step_name}_checkpoint",
                    "errors": [str(exc)],
                }
        changed_files = current_files
        bridge_job_id = (
            f"phase-b-reentry-private-attr-r{next_round}-{uuid.uuid4().hex[:8]}"
            if reentry
            else f"phase-b-private-attr-r{next_round}-{uuid.uuid4().hex[:8]}"
        )
        transition_key = _phase_b_review_transition_key(next_round, bridge_job_id)
        log(
            ("Re-entry " if reentry else "")
            + "private-attr remediation: fresh bridge review "
            f"{next_round}/{private_attr_review_limit} "
            f"(bridge budget={max_bridge_rounds}, "
            f"private-attr extra={private_attr_review_budget}, job={bridge_job_id})..."
        )
        review_checkpoint = _load_state(repo_root)
        try:
            bridge_result = run_scoped_bridge_review(
                repo_root,
                (
                    prepared_state["private_attr_review_summary"] if prepared_state is not None else
                    ("Phase B re-entry" if reentry else "Phase B")
                    + f" private-attr remediation review R{next_round} for {plan_path}"
                ),
                wave_id=wave_id,
                **candidate_authority_package_kwargs,
                job_id=bridge_job_id,
                reader_agent=backend,
                verbose=verbose,
                timeout=timeout,
                on_started=lambda: _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_reviewer_started",
                    state="reviewer_started",
                    transition_key=transition_key,
                    summary=(
                        "Phase B reviewer started after private-attr "
                        f"remediation for round {next_round}"
                    ),
                    artifact_paths={
                        "agent_review_report": str(result.get("agent_review_report_path") or ""),
                        "agent_review_status": str(result.get("agent_review_status_path") or ""),
                    },
                ),
            )
        except Exception as exc:
            return current_files, {
                "status": "error",
                "step": "phase_b_pager",
                "errors": [
                    "Phase B pager emission failed after private-attr "
                    f"remediation reviewer launch: {exc}"
                ],
            }

        result["bridge_rounds"] = next_round
        result["bridge_job_id"] = bridge_job_id
        result["bridge_stdout_path"] = bridge_result.get("stdout_path")
        result["bridge_stderr_path"] = bridge_result.get("stderr_path")
        if bridge_result.get("candidate_scope_error"):
            return current_files, _review_scope_failure(bridge_result, step_name + "_post_review")
        review_artifacts = bridge_result.get("review_artifact_files", [])
        executor_created.update(review_artifacts)
        current_files = sorted(set(current_files) | set(review_artifacts))
        changed_files = current_files
        bridge_decision = bridge_result.get("decision", "")
        _consume_implementer_review_continuation(repo_root, bridge_result)
        log(
            ("Re-entry " if reentry else "")
            + f"private-attr remediation bridge decision: {bridge_decision!r} "
            f"(exit={bridge_result['exit_code']})"
        )

        if bridge_result["exit_code"] in (-1, -2, -3):
            failure_label = {
                -1: "timed out",
                -2: "stale",
                -3: "aggregation hang",
            }[bridge_result["exit_code"]]
            return current_files, {
                "status": "error",
                "step": step_name,
                "errors": [
                    f"Bridge review {failure_label} after private-attr remediation. "
                    f"{bridge_result.get('stderr', '')}"
                ],
            }

        recovered_envelope: dict[str, Any] | None = None
        if prepared_state is not None:
            # Every decision, including QUESTION, must pass this boundary before
            # deferred-state sync, correction actors, or checkpoint replacement.
            try:
                recovered_envelope = _read_recovered_private_attr_envelope(
                    repo_root, bridge_job_id, bridge_result,
                )
            except (PhaseBExecutorError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
                return current_files, {
                    "status": "error", "step": "private_attr_recovered_review_material",
                    "errors": [str(exc)],
                    **_bridge_terminal_failure_fields(bridge_result, bridge_job_id),
                }
            preparation_error = _validate_private_attr_prepared_state(
                repo_root, prepared_state, routing_record=routing_record, plan=plan,
                plan_path=plan_path, wave_id=wave_id,
            )
            if preparation_error is not None:
                return current_files, preparation_error

        if (
            bridge_result["exit_code"] == 0
            and _is_go_bridge_decision(bridge_decision)
        ):
            render, raw_texts = (
                ("", ["BEGIN_AGENT_ENVELOPE\n" + json.dumps(recovered_envelope) + "\nEND_AGENT_ENVELOPE"])
                if recovered_envelope is not None
                else _read_bridge_review_material(repo_root, bridge_job_id)
            )
            parsed_findings = _parse_findings_from_render(render, raw_texts) if (render or raw_texts) else []
            blocking_findings, non_blocking_findings = _classify_findings(parsed_findings, finding_history)
            if blocking_findings:
                return current_files, {
                    "status": "error",
                    "step": step_name,
                    "errors": [
                        "Bridge returned GO after private-attr remediation but rendered "
                        f"transcript still contains {len(blocking_findings)} blocking finding(s). "
                        "Fail closed."
                    ],
                }
            preparation_error = _validate_private_attr_prepared_state(
                repo_root, review_checkpoint, routing_record=routing_record, plan=plan,
                plan_path=plan_path, wave_id=wave_id,
            )
            if preparation_error is not None:
                return current_files, preparation_error
            if render or raw_texts:
                prior_deferred_packet_path = deferred_packet_path
                all_non_blocking, deferred_packet_path = _sync_deferred_non_blocking_state(
                    repo_root,
                    wave_id,
                    all_non_blocking,
                    non_blocking_findings,
                    previous_packet_path=prior_deferred_packet_path,
                    executor_created=executor_created,
                    wave_class=wave_class,
                    target_gate_id=target_gate_id,
                )
                if deferred_packet_path is not None:
                    result["deferred_packet_path"] = deferred_packet_path
                else:
                    result.pop("deferred_packet_path", None)
                report = _canonical_deferred_packet_relpath(wave_id)
                old_report = next((row for row in review_checkpoint["private_attr_prepared_authority"]["index"]["blobs"]
                                   if row["path"] == report), None)
                live_report = repo_root / report
                live_sha = _sha256_bytes(live_report.read_bytes()) if live_report.is_file() else None
                if old_report is not None and old_report["sha256"] != live_sha:
                    try:
                        review_checkpoint = _seal_private_attr_post_review(
                            repo_root, review_checkpoint,
                            {key: bridge_result.get(key) for key in ("job_id", "decision", "exit_code", "stdout_path", "stderr_path")},
                            routing_record=routing_record, plan=plan, plan_path=plan_path, wave_id=wave_id,
                            findings=all_non_blocking, wave_class=wave_class, target_gate_id=target_gate_id,
                        )
                    except (PhaseBExecutorError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                        return current_files, {"status": "error", "step": "private_attr_post_review_seal", "errors": [str(exc)]}
            try:
                _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_bridge_completed",
                    state="reentry_private_attr_bridge_go" if reentry else "private_attr_bridge_go",
                    transition_key=_phase_b_transition_key(bridge_job_id, "private_attr_bridge_go"),
                    summary=(
                        "Phase B bridge GO after private-attr remediation "
                        f"for round {next_round}"
                    ),
                    artifact_paths={
                        "bridge_stdout": str(bridge_result.get("stdout_path") or ""),
                        "bridge_stderr": str(bridge_result.get("stderr_path") or ""),
                        "deferred_packet": str(deferred_packet_path or ""),
                    },
                )
            except Exception as exc:
                return current_files, {
                    "status": "error",
                    "step": "phase_b_pager",
                    "errors": [
                        "Phase B pager emission failed after private-attr "
                        f"remediation bridge GO: {exc}"
                    ],
                }
            if reentry:
                approved_private_attr_state = review_checkpoint
            changed_files = current_files
            return current_files, None

        if bridge_decision == "QUESTION":
            question_result: dict[str, Any] = {
                "status": "question_for_founder",
                "step": step_name,
                "bridge_rounds": next_round,
                "bridge_job_id": bridge_job_id,
                "bridge_stdout_path": bridge_result.get("stdout_path"),
                "bridge_stderr_path": bridge_result.get("stderr_path"),
                "errors": [
                    "Bridge returned QUESTION after private-attr remediation. "
                    "Founder input required."
                ],
            }
            render = (
                "\n\n".join((recovered_envelope["summary"], recovered_envelope["request_for_next_agent"]))
                if recovered_envelope is not None
                else _read_bridge_render(repo_root, bridge_job_id)
            )
            if recovered_envelope is not None:
                question_result["bridge_envelope"] = recovered_envelope
            if render:
                question_result["bridge_render"] = render[:2000]
            _save_state(repo_root, _carry_bridge_fix_authority({
                "plan_path": plan_path,
                "completed_step": _private_attr_question_step(reentry=reentry),
                "wave_id": wave_id,
                "bridge_rounds": next_round,
                "bridge_job_id": bridge_job_id,
                "bridge_decision": bridge_decision,
                "bridge_stdout_path": bridge_result.get("stdout_path"),
                "bridge_stderr_path": bridge_result.get("stderr_path"),
                "bridge_render": question_result.get("bridge_render", ""),
                "question_step": step_name,
                "terminal_identity": _terminal_question_identity(repo_root, plan_path, routing_record),
                **_private_attr_reentry_fields(reentry=reentry),
                "errors": list(question_result["errors"]),
                "terminal_result": question_result,
                "deferred_packet_path": deferred_packet_path,
                "implementer_changed": sorted(implementer_changed),
                "executor_created": sorted(executor_created),
                "baseline_wave_files": sorted(baseline_wave_files),
                "all_non_blocking": all_non_blocking,
                "finding_history": finding_history,
                "private_attr_gate_test_files": result.get("private_attr_gate_test_files", []),
            }))
            return current_files, question_result

        if bridge_result["exit_code"] == 0 and bridge_decision not in RECOGNIZED_BRIDGE_DECISIONS:
            return current_files, {
                "status": "error",
                "step": step_name,
                "errors": [
                    "Bridge returned unrecognized success decision after private-attr "
                    f"remediation: {bridge_decision!r}. Fail closed."
                ],
            }

        if bridge_decision in ("REQUEST_CHANGES", "NO_GO"):
            if bridge_result["exit_code"] not in (0, 1):
                return current_files, {
                    "status": "error",
                    "step": f"{step_name}_subprocess",
                    "errors": [
                        "Bridge subprocess failed after private-attr remediation "
                        f"(exit={bridge_result['exit_code']}, decision={bridge_decision}). "
                        "Unexpected exit with a recoverable review decision is not recoverable. "
                        f"stderr: {bridge_result.get('stderr', '')[:500]}"
                    ],
                    **_bridge_terminal_failure_fields(bridge_result, bridge_job_id),
                }

            render, raw_texts = (
                ("", ["BEGIN_AGENT_ENVELOPE\n" + json.dumps(recovered_envelope) + "\nEND_AGENT_ENVELOPE"])
                if recovered_envelope is not None
                else _read_bridge_review_material(repo_root, bridge_job_id)
            )
            parsed_findings = _parse_findings_from_render(render, raw_texts) if (render or raw_texts) else []
            blocking_findings, non_blocking_findings = _classify_findings(parsed_findings, finding_history)

            if blocking_findings and finding_history:
                unresolvable = [
                    _finding_key(f) for f in blocking_findings
                    if finding_history.get(_finding_key(f), 0) >= REPEAT_FINDING_CAP
                ]
                if unresolvable:
                    return current_files, {
                        "status": "error",
                        "step": step_name,
                        "errors": [
                            "Blocking finding(s) after private-attr remediation were "
                            f"unresolvable after {REPEAT_FINDING_CAP} rounds: "
                            + ", ".join(unresolvable[:5])
                        ],
                        "unresolvable_findings": blocking_findings,
                    }

            # A non-GO decision requires correction even when every parsed
            # finding is explicitly nonblocking. Preserve the review context;
            # none of this round's findings have been deferred.
            findings_for_impl = _bridge_correction_context(
                parsed_findings,
                render,
                raw_texts,
                bridge_result.get("stdout", ""),
            )

            log(
                ("Re-entry " if reentry else "")
                + "private-attr remediation bridge returned "
                f"{bridge_decision} — {len(blocking_findings)} blocking, "
                f"{len(non_blocking_findings)} non-blocking — re-invoking implementer"
            )
            bridge_fix_error = _start_bridge_fix(
                next_round,
                bridge_decision,
                findings_for_impl,
                current_files,
                review_transition_identity=transition_key,
                reentry=reentry,
            )
            if bridge_fix_error is not None:
                return current_files, bridge_fix_error

            current_files = _collect_wave_owned_files(
                repo_root,
                plan_path,
                plan_declared_files,
                implementer_changed or None,
                executor_created or None,
                baseline_wave_files or None,
            )
            current_files = _bridge_review_scope_files(current_files)
            changed_files = current_files
            current_files, gate_error, _gate_remediated = _run_private_attr_gate_with_remediation(
                current_files,
                reentry=reentry,
            )
            if gate_error is not None:
                return current_files, gate_error
            changed_files = current_files
            return _run_private_attr_remediation_bridge_review(
                current_files,
                reentry=reentry,
            )

        return current_files, {
            "status": "error",
            "step": step_name,
            "errors": [
                "Bridge did not approve the post-private-attr-remediation diff "
                f"(decision={bridge_decision!r}, exit={bridge_result['exit_code']})."
            ],
            **_bridge_terminal_failure_fields(bridge_result, bridge_job_id),
        }

    # A reentry-private correction owes its gate and fresh private review. It
    # must not enter the ordinary bridge loop or replay a sealed successful edit.
    reentry_private_fix_recovery = bool(
        saved_state and saved_state.get("reentry_private_attr_review") is True
        and resume_after in {"bridge_fix_pending", REENTRY_PRIVATE_ATTR_FIX_COMPLETE}
    )
    if reentry_private_fix_recovery:
        if resume_after == "bridge_fix_pending":
            bridge_fix_error = _apply_bridge_fix(
                saved_state["current_bridge_round"], saved_state["bridge_decision"],
                saved_state["bridge_fix_findings"],
            )
            if bridge_fix_error is not None:
                return bridge_fix_error
        else:
            changed_files = _collect_wave_owned_files(
                repo_root, plan_path, plan_declared_files, implementer_changed or None,
                executor_created or None, baseline_wave_files or None,
            )
        changed_files, gate_error, _ = _run_private_attr_gate_with_remediation(
            _bridge_review_scope_files(changed_files), reentry=True,
        )
        if gate_error is not None:
            return gate_error
        changed_files, review_error = _run_private_attr_remediation_bridge_review(changed_files, reentry=True)
        if review_error is not None:
            return review_error
        resume_after = REENTRY_PRIVATE_ATTR_FIX_COMPLETE

    # Consume the owed prepared review before branch, packet, gate or packaging
    # work. A validated decision then follows the existing continuation below.
    if private_attr_prepared_recovery:
        assert saved_state is not None
        changed_files, private_attr_resume_error = _run_private_attr_remediation_bridge_review(
            saved_state["private_attr_review_files"],
            reentry=resume_after.startswith("reentry_"),
            prepared_state=saved_state,
        )
        if private_attr_resume_error is not None:
            return private_attr_resume_error
        try:
            launch_tracker_restore_session, launch_tracker_routing_record = prepare_launch_tracker_restore(
                repo_root, plan=plan, plan_path=plan_path,
                wave_id=wave_id, routing_record=routing_record,
            )
        except LaunchTrackerRestoreError as exc:
            return _launch_tracker_restore_error_result(exc)

    # Determine which steps to skip based on resume state
    _RESUME_ORDER = [
        "implementer",
        "agent_review",
        "bridge_fix_pending",
        "bridge_converged",
        "private_attr_remediation_prepared_pending_review",
        "needs_phase_b_reentry",
        "reentry_private_attr_remediation_prepared_pending_review",
    ]
    _resume_private_attr_review = resume_after == "private_attr_remediation_prepared_pending_review"
    _resume_reentry_private_attr_review = (
        resume_after == "reentry_private_attr_remediation_prepared_pending_review"
    ) or reentry_private_fix_recovery
    _skip_to_reentry = resume_after == "needs_phase_b_reentry" or _resume_reentry_private_attr_review
    reentry_runtime_pre_push_failure = (
        saved_state["runtime_pre_push_failure_reentry"] if _resume_reentry_private_attr_review else
        bool((saved_state or {}).get("runtime_pre_push_failure_reentry"))
        or _reentry_findings_indicate_runtime_pre_push_failure(
            (saved_state or {}).get("reentry_findings") if saved_state else ""
        )
    )
    _resume_bridge_fix_pending = resume_after == "bridge_fix_pending"
    _skip_through_bridge = (
        resume_after.startswith("bridge_round_")
        or resume_after in {
            "bridge_fix_pending",
            "bridge_converged",
            *PRIVATE_ATTR_PREPARED_STEPS,
        }
        or _skip_to_reentry
    )
    _skip_through_implementer = resume_after in {"implementer", "agent_review"} or _skip_through_bridge

    # Step 2.5: Ensure we're on the feature branch (not dev)
    _branch_result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(repo_root), capture_output=True, text=True,
    )
    if _branch_result.returncode == 0:
        current_branch = _branch_result.stdout.strip()
        feature_branch = f"jabramsja/{wave_id}"
        if current_branch in ("dev", "main", "master") and current_branch != feature_branch:
            # Check if feature branch already exists
            branch_exists = subprocess.run(
                ["git", "rev-parse", "--verify", f"refs/heads/{feature_branch}"],
                cwd=str(repo_root), capture_output=True, text=True,
            ).returncode == 0
            branch_error = _checkout_feature_branch_from_protected_branch(
                repo_root,
                current_branch=current_branch,
                feature_branch=feature_branch,
                branch_exists=branch_exists,
                log=log,
            )
            if branch_error:
                return {"status": "error", "step": "ensure_feature_branch",
                        "errors": [f"{branch_error}. "
                                   f"Cannot invoke implementer on protected branch '{current_branch}'."]}
            result["feature_branch"] = feature_branch
        else:
            log(f"Step 2.5: Already on {current_branch} (OK)")
    else:
        log("Step 2.5: Not a git repo — skipping branch checkout")

    # Step 3: Invoke implementer agent
    if _skip_through_implementer:
        log(f"Step 3: SKIPPED (resume_after={resume_after})")
        result["implementer_invoked"] = True
        changed_files = _collect_wave_owned_files(
            repo_root,
            plan_path,
            plan_declared_files,
            implementer_changed or None,
            executor_created or None,
            baseline_wave_files or None,
        )
        if (
            launch_tracker_restore_session is not None
            and launch_tracker_restore_session["state"]["status"] == "captured"
        ):
            return _launch_tracker_restore_error_result(
                LaunchTrackerRestoreError(
                    "stale",
                    "Phase B resume checkpoint says the implementer completed, but "
                    "launch-tracker removal was never established",
                ),
                step="launch_tracker_restore",
            )
    else:
        # Snapshot dirty files before implementer runs
        pre_impl_files = set(_collect_changed_files(repo_root))
        log(f"Invoking implementer (backend={backend}, model_override={model}, timeout={timeout}s)...")
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="phase_b_implementer_started",
                state="implementer_started",
                transition_key=_phase_b_transition_key(wave_id, "implementer_started"),
                summary="Phase B implementer started",
                artifact_paths={"plan": plan_path},
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"] = [f"Phase B pager emission failed before implementer: {exc}"]
            return result
        if launch_tracker_restore_session is not None:
            try:
                remove_launch_tracker_note(repo_root, launch_tracker_restore_session)
            except (LaunchTrackerRestoreError, OSError) as exc:
                if not isinstance(exc, LaunchTrackerRestoreError):
                    exc = LaunchTrackerRestoreError(
                        "drifted",
                        f"cannot remove launch tracker note: {exc}",
                    )
                return _launch_tracker_restore_error_result(
                    exc,
                    step="launch_tracker_restore",
                )
        impl_prompt = build_implementation_prompt(
            plan.get("content", ""),
            repo_root=repo_root,
            wave_id=wave_id,
            learning_context=_learning_context_for_new_prompt(),
        )
        with _owned_implementer(
            impl_prompt, kind="initial", pre_files=pre_impl_files, completed_step="implementer",
        ) as invocation:
            invocation["result"] = invoke_implementer(
                repo_root, invocation["prompt"], backend=backend, model_override=model,
                timeout=timeout, verbose=verbose, bus_dir=_active_bus_dir(),
            )
        impl_result = invocation["result"]
        result["implementer_invoked"] = True
        result["implementer_status"] = impl_result["status"]
        result["model_override_applied"] = impl_result.get("model_override_applied", False)
        log(f"Implementer: {impl_result['status']} (exit={impl_result['exit_code']})")
        if launch_tracker_restore_session is None:
            try:
                _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_implementer_completed",
                    state=str(impl_result.get("status") or "implementer_completed"),
                    transition_key=_phase_b_transition_key(wave_id, "implementer_completed"),
                    summary=(
                        "Phase B implementer completed with "
                        f"{impl_result.get('status', 'unknown')}"
                    ),
                    artifact_paths={"plan": plan_path},
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"] = [f"Phase B pager emission failed after implementer: {exc}"]
                return result

        # FAIL CLOSED: any implementer failure is fatal, not just timeout
        if impl_result["status"] != "success":
            if launch_tracker_restore_session is not None:
                try:
                    restore_launch_tracker_note(repo_root, launch_tracker_restore_session)
                except (LaunchTrackerRestoreError, OSError) as exc:
                    if not isinstance(exc, LaunchTrackerRestoreError):
                        exc = LaunchTrackerRestoreError(
                            "drifted",
                            f"cannot restore launch tracker note: {exc}",
                        )
                    return _launch_tracker_restore_error_result(
                        exc,
                        step="launch_tracker_restore",
                    )
            result.update(_implementer_failure_result(
                step="implementer",
                message=(
                    f"Implementer failed: {impl_result['status']} "
                    f"(exit={impl_result['exit_code']}): {impl_result.get('stderr', '')[:500]}"
                ),
                impl_result=impl_result,
            ))
            result["implementer_invoked"] = True
            result["implementer_status"] = impl_result["status"]
            if launch_tracker_restore_session is not None:
                try:
                    _emit_phase_b_event(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        event_type="phase_b_implementer_completed",
                        state=str(impl_result.get("status") or "implementer_completed"),
                        transition_key=_phase_b_transition_key(wave_id, "implementer_completed"),
                        summary=(
                            "Phase B implementer completed with "
                            f"{impl_result.get('status', 'unknown')}"
                        ),
                        artifact_paths={"plan": plan_path},
                    )
                except Exception as exc:
                    result["status"] = "error"
                    result["step"] = "phase_b_pager"
                    result["errors"] = [f"Phase B pager emission failed after implementer: {exc}"]
            return result


    if launch_tracker_restore_session is not None:
        try:
            restore_launch_tracker_note(repo_root, launch_tracker_restore_session)
            # Restoration is one-time authority. Seal the completed implementer
            # checkpoint before the next review can be interrupted.
            restored_checkpoint = _load_state(repo_root)
            if (restored_checkpoint and restored_checkpoint.get("completed_step") == "implementer"
                    and "native_late_resume" not in restored_checkpoint):
                _save_state(repo_root, restored_checkpoint)
        except (LaunchTrackerRestoreError, OSError) as exc:
            if not isinstance(exc, LaunchTrackerRestoreError):
                exc = LaunchTrackerRestoreError(
                    "drifted",
                    f"cannot restore launch tracker note: {exc}",
                )
            return _launch_tracker_restore_error_result(
                exc,
                step="launch_tracker_restore",
            )

    if launch_tracker_restore_session is not None and not _skip_through_implementer:
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="phase_b_implementer_completed",
                state=str(impl_result.get("status") or "implementer_completed"),
                transition_key=_phase_b_transition_key(wave_id, "implementer_completed"),
                summary=f"Phase B implementer completed with {impl_result.get('status', 'unknown')}",
                artifact_paths={"plan": plan_path},
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"] = [f"Phase B pager emission failed after implementer: {exc}"]
            return result

    bridge_scope_fingerprint = _bridge_scope_fingerprint(repo_root, changed_files)
    if (
        saved_state is not None
        and not _skip_to_reentry
        and (
            resume_after == "bridge_converged"
            or resume_after.startswith("bridge_round_")
        )
    ):
        saved_bridge_scope_fingerprint = saved_state.get("bridge_scope_fingerprint")
        if saved_bridge_scope_fingerprint != bridge_scope_fingerprint:
            log(
                "Saved bridge checkpoint drifted or lacked scope fingerprint; "
                "re-running SDK review and bridge"
            )
            _skip_through_bridge = False
        else:
            log(
                f"Bridge checkpoint scope fingerprint matched "
                f"(resume_after={resume_after})"
            )

    # Step 4: Run SDK agents ONCE on live worktree changed files
    # FAIL CLOSED on nonzero exit (hard gate agents must pass)
    if _skip_through_bridge:
        log(f"Step 4: SKIPPED (resume_after={resume_after})")
        result["agent_review_ran"] = True
    elif not config.get("agent_review_enabled", True):
        log("Step 4: SDK agent review DISABLED via executor_config.json (agent_review_enabled=false)")
        result["agent_exit_code"] = 0
        result["agent_review_ran"] = False
        result["agent_review_warning_only"] = False
    else:
        review_depth = _resolve_review_depth(config, "phase_b")
        log(f"Running SDK agent review on changed files (depth={review_depth})...")
        agent_files = _select_sdk_review_files(changed_files) if changed_files else ["--pr"]
        if changed_files and not agent_files:
            log(
                "Skipping SDK agent review: no implementation files remain in the wave-owned "
                "changed set; report/doc residue will proceed to bridge without a second hard gate",
            )
            result["agent_review_skipped_reason"] = "no_implementation_files"
            result["agent_review_scope"] = []
        else:
            agent_scope_fingerprint = _agent_review_scope_fingerprint(
                repo_root,
                agent_files,
                depth=review_depth,
            )
            can_resume_agent_review = (
                resume_after == "agent_review"
                and saved_state is not None
                and saved_state.get("agent_review_scope_fingerprint") == agent_scope_fingerprint
                and saved_state.get("agent_exit_code", -1) >= 0
                and bool(saved_state.get("agent_review_report_path"))
                and bool(saved_state.get("agent_review_status_path"))
            )
            if changed_files and agent_files != changed_files:
                log(
                    f"SDK review scope narrowed to {len(agent_files)} implementation file(s) "
                    f"(excluded {len(changed_files) - len(agent_files)} report artifact(s))",
                )
            result["agent_review_ran"] = True
            result["agent_review_scope"] = agent_files
            if can_resume_agent_review:
                result["agent_exit_code"] = int(saved_state["agent_exit_code"])
                result["agent_review_report_path"] = saved_state.get("agent_review_report_path")
                result["agent_review_status_path"] = saved_state.get("agent_review_status_path")
                result["agent_review_stdout_path"] = saved_state.get("agent_review_stdout_path")
                result["agent_review_stderr_path"] = saved_state.get("agent_review_stderr_path")
                log("Step 4: SKIPPED (resume_after=agent_review, scope fingerprint matched)")
                log(f"Agent review exit code: {result['agent_exit_code']} (resumed)")
            else:
                if resume_after == "agent_review":
                    log(
                        "Saved agent review checkpoint drifted or was incomplete; "
                        "re-running SDK agent review"
                    )
                _receipt_path, authority_error = prepare_candidate_authority_if_configured(
                    repo_root,
                    wave_id=wave_id,
                    phase="phase_b",
                    review_round="sdk_agent_review",
                    context="SDK agent review",
                    required=candidate_authority_required,
                    trusted_metadata=candidate_authority_metadata,
                )
                if authority_error is not None:
                    _clear_state(repo_root)
                    return {
                        "status": "error",
                        "step": "sdk_candidate_authority",
                        "errors": [authority_error],
                    }
                agent_timeout = config.get("timeouts", {}).get("agent_review", 1500)
                pre_agent_state = _load_state(repo_root)
                agent_result = run_sdk_agents(
                    repo_root,
                    agent_files,
                    depth=review_depth,
                    verbose=verbose,
                    timeout=agent_timeout,
                )
                result["agent_exit_code"] = agent_result["exit_code"]
                result["agent_review_report_path"] = agent_result.get("report_path")
                result["agent_review_status_path"] = agent_result.get("status_path")
                result["agent_review_stdout_path"] = agent_result.get("stdout_path")
                result["agent_review_stderr_path"] = agent_result.get("stderr_path")
                log(f"Agent review exit code: {agent_result['exit_code']}")

                if agent_result["exit_code"] < 0 or agent_result["exit_code"] == 4:
                    # Negative exits (-1 timeout, -2 stale, -3 aggregation-hang)
                    # and exit=4 (INFRA_FAILURE_EXIT_CODE in run_review.py:351)
                    # mean the agent review NEVER COMPLETED — no findings to forward.
                    # Fail closed: re-running is safer than proceeding blind.
                    return {
                        "status": "error",
                        "step": "agent_review",
                        "errors": [
                            f"SDK agent review infrastructure failure (exit={agent_result['exit_code']}). "
                            "Review did not complete. "
                            f"stderr: {agent_result.get('stderr', '')[:500]}"
                        ],
                        "agent_review_ran": True,
                        "agent_exit_code": agent_result["exit_code"],
                    }
                if agent_result["exit_code"] not in (0, 1, 2):
                    # exit=3 (hard gate) means agents RAN and produced findings.
                    # Treat as WARNING — findings forwarded to bridge/implementer
                    # loop for contextual triage.  Agents run once; the bridge
                    # review is the real convergence gate.
                    log(
                        f"Agent review exit={agent_result['exit_code']}; "
                        "treating as warning (findings forwarded to bridge review)"
                    )

                agent_checkpoint = _carry_bridge_fix_authority({
                    "plan_path": plan_path,
                    "completed_step": "agent_review",
                    "wave_id": wave_id,
                    "bridge_rounds": 0,
                    "implementer_changed": sorted(implementer_changed),
                    "executor_created": sorted(executor_created),
                    "baseline_wave_files": sorted(baseline_wave_files),
                    "all_non_blocking": all_non_blocking,
                    "finding_history": finding_history,
                    "agent_review_scope": agent_files,
                    "agent_review_scope_fingerprint": agent_scope_fingerprint,
                    "agent_exit_code": agent_result["exit_code"],
                    "agent_review_report_path": agent_result.get("report_path"),
                    "agent_review_status_path": agent_result.get("status_path"),
                    "agent_review_stdout_path": agent_result.get("stdout_path"),
                    "agent_review_stderr_path": agent_result.get("stderr_path"),
                })
                if pre_agent_state and any(field in pre_agent_state for field in IMPLEMENTER_MUTATION_CARRY_FIELDS):
                    # SDK completion transfers the owed review; it does not consume
                    # implementer success. A bridge failure must retain that owner.
                    agent_checkpoint.update({
                        field: pre_agent_state[field] for field in IMPLEMENTER_MUTATION_CARRY_FIELDS
                        if field in pre_agent_state
                    })
                    try:
                        _save_bridge_fix_transition(repo_root, pre_agent_state, agent_checkpoint)
                    except (OSError, RuntimeError, TypeError, ValueError) as exc:
                        raise ImplementerOwnershipError("continuation_save_failed", str(exc)) from exc
                else:
                    _save_state(repo_root, agent_checkpoint)

            if result["agent_exit_code"] != 0:
                if result["agent_exit_code"] == 1:
                    log(
                        "Agent review returned semantic blocker findings exit=1; "
                        "continuing to bridge for contextual blocking/non-blocking classification"
                    )
                elif result["agent_exit_code"] == 2:
                    log("Agent review returned warnings-only exit=2; continuing to bridge review")
                else:
                    log(
                        f"Agent review exit={result['agent_exit_code']}; "
                        "findings forwarded as warnings to bridge review"
                    )
                result["agent_review_warning_only"] = True

    # Step 5: Bridge convergence loop (implementer-fix → bridge-review)
    # Each round: bridge reviews → if not GO, re-invoke implementer with findings → next round.
    # Decision parsed from stdout. Render read by exact job_id.
    # Classify findings by disposition; only GO may defer non-blockers, while
    # non-GO rounds retain the complete review context for bounded correction.
    bridge_converged = _skip_through_bridge and resume_after in (
        "bridge_converged",
        "needs_phase_b_reentry",
        *PRIVATE_ATTR_PREPARED_STEPS,
        REENTRY_PRIVATE_ATTR_FIX_COMPLETE,
    )
    deferred_packet_path: str | None = result.get("deferred_packet_path")

    # Resume from saved bridge round instead of restarting from 1
    _resume_bridge_round = 0
    if _skip_through_bridge and resume_after.startswith("bridge_round_"):
        _resume_bridge_round = saved_state.get("current_bridge_round", 0) if saved_state else 0
        log(f"Resuming bridge loop from round {_resume_bridge_round + 1}")
    if _resume_bridge_fix_pending:
        pending_round = saved_state.get("current_bridge_round", 0) if saved_state else 0
        pending_decision = saved_state.get("bridge_decision", "") if saved_state else ""
        pending_findings = saved_state.get("bridge_fix_findings", "") if saved_state else ""
        if pending_round <= 0 or not pending_findings:
            result["status"] = "error"
            result["step"] = "bridge_fix_resume"
            result["errors"] = [
                "Saved bridge-fix checkpoint was incomplete; missing round number or findings payload."
            ]
            return result
        log(f"Resuming pending bridge fix from round {pending_round} ({pending_decision})")
        result["bridge_rounds"] = pending_round
        bridge_fix_error = _apply_bridge_fix(
            pending_round,
            pending_decision,
            pending_findings,
        )
        if bridge_fix_error is not None:
            return bridge_fix_error
        _resume_bridge_round = pending_round

    bridge_decision = str(
        (saved_state or {}).get("last_bridge_decision")
        or (saved_state or {}).get("bridge_decision")
        or "unknown"
    )
    for round_num in range(1, max_bridge_rounds + 1):
        if bridge_converged:
            break  # Already converged (e.g. needs_phase_b_reentry resume) — skip initial loop
        if round_num <= _resume_bridge_round:
            continue  # Skip already-completed rounds on resume
        bridge_job_id = f"phase-b-r{round_num}-{uuid.uuid4().hex[:8]}"
        transition_key = _phase_b_review_transition_key(round_num, bridge_job_id)
        log(f"Bridge review round {round_num}/{max_bridge_rounds} (job={bridge_job_id})...")
        result["bridge_rounds"] = round_num

        changed_files = _collect_wave_owned_files(
            repo_root,
            plan_path,
            plan_declared_files,
            implementer_changed or None,
            executor_created or None,
            baseline_wave_files or None,
        )
        changed_files = _bridge_review_scope_files(changed_files)
        log(
            f"Preparing {len(changed_files)} wave-owned files before bridge review..."
        )
        changed_files, preparation_error = _prepare_phase_b_pre_review_package(
            repo_root,
            candidate_files=changed_files,
            exact_stage_scope_files=exact_stage_scope_files,
            plan_path=plan_path,
            wave_id=wave_id,
            wave_class=wave_class,
            step_prefix="bridge_pre_review",
            context=f"bridge review round {round_num}",
            **candidate_authority_package_kwargs,
        )
        if preparation_error is not None:
            _clear_state(repo_root)
            return preparation_error
        indicator_path = _phase_b_same_wave_indicator_path(wave_id)
        if indicator_path in changed_files:
            executor_created.add(indicator_path)

        # Build task summary — include deferred packet path if we have one
        task_summary = f"Phase B implementation review R{round_num} for {plan_path}"
        if deferred_packet_path:
            task_summary += f"\n\nAcknowledged deferred non-blocking findings: {deferred_packet_path}"
        if result.get("agent_review_report_path"):
            task_summary += (
                "\n\nOne-time Phase B SDK review artifacts:"
                f"\n- exit_code: {result.get('agent_exit_code')}"
                f"\n- report: {result.get('agent_review_report_path')}"
                f"\n- status: {result.get('agent_review_status_path')}"
                f"\n- stdout: {result.get('agent_review_stdout_path')}"
                "\nBridge must treat SDK findings as review inputs for contextual "
                "blocking/non-blocking classification. Semantic SDK negatives are "
                "not automatic current-step blockers by themselves."
            )

        try:
            bridge_result = run_scoped_bridge_review(
                repo_root,
                task_summary,
                wave_id=wave_id,
                **candidate_authority_package_kwargs,
                job_id=bridge_job_id,
                reader_agent=backend,
                verbose=verbose,
                timeout=timeout,
                on_result=lambda review: _journal_received_question(
                    repo_root, review, job_id=bridge_job_id, plan_path=plan_path,
                    routing_record=routing_record, result=result, round_num=round_num, reentry=False,
                ),
                on_started=lambda: _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_reviewer_started",
                    state="reviewer_started",
                    transition_key=transition_key,
                    summary=f"Phase B reviewer started for round {round_num}",
                    artifact_paths={
                        "agent_review_report": str(result.get("agent_review_report_path") or ""),
                        "agent_review_status": str(result.get("agent_review_status_path") or ""),
                    },
                ),
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"] = [f"Phase B pager emission failed after reviewer launch: {exc}"]
            _clear_state(repo_root)
            return result

        # Parse decision from bridge result
        result["bridge_job_id"] = bridge_job_id
        result["bridge_stdout_path"] = bridge_result.get("stdout_path")
        result["bridge_stderr_path"] = bridge_result.get("stderr_path")
        if bridge_result.get("candidate_scope_error"):
            return _review_scope_failure(bridge_result, "bridge_post_review")
        review_artifacts = bridge_result.get("review_artifact_files", [])
        executor_created.update(review_artifacts)
        changed_files = sorted(set(changed_files) | set(review_artifacts))
        bridge_decision = bridge_result.get("decision", "")
        _consume_implementer_review_continuation(repo_root, bridge_result)
        log(f"Bridge decision: {bridge_decision!r} (exit={bridge_result['exit_code']})")

        # Bridge supervision failures are hard errors — do not silently retry
        if bridge_result["exit_code"] in (-1, -2, -3):
            failure_label = {
                -1: "timed out",
                -2: "stale",
                -3: "aggregation hang",
            }[bridge_result["exit_code"]]
            result["status"] = "error"
            result["errors"] = [
                f"Bridge review {failure_label} in round {round_num}. "
                f"{bridge_result.get('stderr', '')}"
            ]
            _clear_state(repo_root)
            return result

        if (
            bridge_result["exit_code"] == 0
            and _is_go_bridge_decision(bridge_decision)
        ):
            render, raw_texts = _read_bridge_review_material(repo_root, bridge_job_id)
            parsed_findings = _parse_findings_from_render(render, raw_texts) if (render or raw_texts) else []
            blocking_findings, non_blocking_findings = _classify_findings(parsed_findings, finding_history)
            if blocking_findings:
                result["status"] = "error"
                result["step"] = "bridge_decision"
                result["errors"] = [
                    f"Bridge returned GO in round {round_num} but rendered transcript still contains "
                    f"{len(blocking_findings)} blocking finding(s). Fail closed."
                ]
                _clear_state(repo_root)
                return result
            if render or raw_texts:
                prior_deferred_packet_path = deferred_packet_path
                all_non_blocking, deferred_packet_path = _sync_deferred_non_blocking_state(
                    repo_root,
                    wave_id,
                    all_non_blocking,
                    non_blocking_findings,
                    previous_packet_path=prior_deferred_packet_path,
                    executor_created=executor_created,
                    wave_class=wave_class,
                    target_gate_id=target_gate_id,
                )
                if deferred_packet_path is not None:
                    result["deferred_packet_path"] = deferred_packet_path
                    log(f"Filed {len(non_blocking_findings)} non-blocking finding(s) from GO to {deferred_packet_path}")
                else:
                    result.pop("deferred_packet_path", None)
                    if prior_deferred_packet_path:
                        log("Cleared stale deferred non-blocking packet after GO")
            log("Bridge converged: GO")
            try:
                _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_bridge_completed",
                    state="bridge_go",
                    transition_key=_phase_b_transition_key(bridge_job_id, "bridge_go"),
                    summary=f"Phase B bridge GO for round {round_num}",
                    artifact_paths={
                        "bridge_stdout": str(bridge_result.get("stdout_path") or ""),
                        "bridge_stderr": str(bridge_result.get("stderr_path") or ""),
                        "deferred_packet": str(deferred_packet_path or ""),
                    },
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"] = [f"Phase B pager emission failed after bridge GO: {exc}"]
                _clear_state(repo_root)
                return result
            bridge_converged = True
            break

        if bridge_decision == "QUESTION":
            # QUESTION requires founder input, not code changes — fail closed
            received = _journal_received_question(
                repo_root, bridge_result, job_id=bridge_job_id, plan_path=plan_path,
                routing_record=routing_record, result=result, round_num=round_num, reentry=False,
            )
            if received is not None:
                received = _promote_received_question(repo_root, received)
            result["status"] = "question_for_founder"
            result["errors"] = [
                f"Bridge returned QUESTION (round {round_num}). "
                "Founder input required — cannot resolve mechanically.",
            ]
            try:
                render = _read_bridge_render(repo_root, bridge_job_id)
                if render:
                    result["bridge_render"] = render[:2000]
                    if received is not None:
                        _save_terminal_question_render(repo_root, received, render)
                _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_final_verdict",
                    state="question_for_founder",
                    transition_key=_phase_b_transition_key(bridge_job_id, "question_for_founder"),
                    summary=result["errors"][0],
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"].append(f"Phase B pager emission failed on QUESTION verdict: {exc}")
            return result

        if bridge_result["exit_code"] == 0 and bridge_decision not in RECOGNIZED_BRIDGE_DECISIONS:
            result["status"] = "error"
            result["step"] = "bridge_decision"
            result["errors"] = [
                f"Bridge returned unrecognized success decision in round {round_num}: "
                f"{bridge_decision!r}. Fail closed."
            ]
            _clear_state(repo_root)
            return result

        if bridge_decision in ("REQUEST_CHANGES", "NO_GO"):
            # bridge_supervisor.py review returns exit=1 for non-GO decisions.
            # Treat REQUEST_CHANGES/NO_GO as recoverable review outcomes when
            # the exit code matches that CLI contract; only unexpected codes
            # are infrastructure failures here.
            if bridge_result["exit_code"] not in (0, 1):
                log(f"Bridge subprocess failed (exit={bridge_result['exit_code']}) "
                    f"with decision {bridge_decision!r} — fail closed (not recoverable)")
                result["status"] = "error"
                result["step"] = "bridge_subprocess"
                result["errors"] = [
                    f"Bridge subprocess failed in round {round_num} "
                    f"(exit={bridge_result['exit_code']}, decision={bridge_decision}). "
                    f"Unexpected exit with {bridge_decision} is not recoverable. "
                    f"stderr: {bridge_result.get('stderr', '')[:500]}"
                ]
                result.update(_bridge_terminal_failure_fields(bridge_result, bridge_job_id))
                _clear_state(repo_root)
                return result

            # Read findings from the exact bridge material for this job.
            render, raw_texts = _read_bridge_review_material(repo_root, bridge_job_id)
            # Parse and classify findings by disposition
            parsed_findings = _parse_findings_from_render(render, raw_texts) if (render or raw_texts) else []
            blocking_findings, non_blocking_findings = _classify_findings(parsed_findings, finding_history)

            # Fail-closed: if any blocking finding has hit the repeat cap,
            # the implementer cannot resolve it — terminate as hard failure.
            if blocking_findings and finding_history:
                unresolvable = [
                    _finding_key(f) for f in blocking_findings
                    if finding_history.get(_finding_key(f), 0) >= REPEAT_FINDING_CAP
                ]
                if unresolvable:
                    log(f"HARD FAILURE: {len(unresolvable)} blocking finding(s) hit repeat cap "
                        f"({REPEAT_FINDING_CAP} rounds) — implementer cannot resolve")
                    result["status"] = "error"
                    result["step"] = "bridge_convergence"
                    result["errors"] = [
                        f"Blocking finding(s) unresolvable after {REPEAT_FINDING_CAP} rounds: "
                        + ", ".join(unresolvable[:5])
                    ]
                    result["unresolvable_findings"] = blocking_findings
                    _clear_state(repo_root)
                    return result

            # REQUEST_CHANGES/NO_GO is authoritative over disposition. Keep the
            # complete review context in the bounded correction path; none of
            # this round's findings are eligible for deferred state.
            findings_for_impl = _bridge_correction_context(
                parsed_findings,
                render,
                raw_texts,
                bridge_result.get("stdout", ""),
            )

            if round_num >= max_bridge_rounds:
                log(
                    f"Bridge: {bridge_decision} on final allowed round "
                    f"{round_num}/{max_bridge_rounds}; not re-invoking implementer"
                )
                break

            log(f"Bridge: {bridge_decision} — {len(blocking_findings)} blocking, "
                f"{len(non_blocking_findings)} non-blocking — re-invoking implementer")
            bridge_fix_error = _start_bridge_fix(
                round_num,
                bridge_decision,
                findings_for_impl,
                changed_files,
                review_transition_identity=transition_key,
            )
            if bridge_fix_error is not None:
                return bridge_fix_error
            continue

        if bridge_result["exit_code"] != 0:
            log(f"Bridge invocation failed (exit={bridge_result['exit_code']}), failing closed")
            result["status"] = "error"
            result["step"] = "bridge_subprocess"
            result["errors"] = [
                f"Bridge subprocess failed in round {round_num} "
                f"(exit={bridge_result['exit_code']}). "
                f"stderr: {bridge_result.get('stderr', '')[:500]}"
            ]
            result.update(_bridge_terminal_failure_fields(bridge_result, bridge_job_id))
            _clear_state(repo_root)
            return result

    if not bridge_converged:
        result["status"] = "max_rounds_reached"
        result["errors"] = [
            f"Bridge did not converge after {max_bridge_rounds} rounds. "
            f"Last bridge decision: {bridge_decision!r}."
        ]
        if all_non_blocking:
            result["deferred_non_blocking_count"] = len(all_non_blocking)
        log(f"Max bridge rounds ({max_bridge_rounds}) reached without convergence")
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="phase_b_final_verdict",
                state="max_rounds_reached",
                transition_key=_phase_b_transition_key("phase-b", "max_rounds_reached"),
                summary=result["errors"][0],
            )
            _emit_phase_b_hard_fail(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                state="max_rounds_reached",
                changed_files=changed_files,
                summary=result["errors"][0],
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"].append(
                f"Phase B pager emission failed on max_rounds_reached: {exc}"
            )
            _clear_state(repo_root)
            return result
        # Clear state to prevent stale resume — next invocation must start fresh
        _clear_state(repo_root)
        return result

    blocking_deferred_findings = _blocking_findings_in_deferred_convergence(all_non_blocking)
    if blocking_deferred_findings:
        result["status"] = "error"
        result["step"] = "blocking_finding_convergence"
        result["errors"] = [
            "Bridge convergence state contains effective blocking finding(s) "
            "inside deferred/non-blocking findings; refusing to proceed to "
            "final pytest, supervisor, or commit handoff."
        ]
        result["blocking_findings"] = blocking_deferred_findings
        _clear_state(repo_root)
        return result

    _normalize_control_packet_line_refs(
        repo_root,
        plan_path=plan_path,
        changed_files=changed_files,
    )
    line_ref_error = _control_packet_line_ref_lint_error(
        repo_root,
        plan_path=plan_path,
        changed_files=changed_files,
    )
    if line_ref_error is not None:
        result["status"] = "error"
        result["step"] = "control_packet_line_ref_lint"
        result["errors"] = [line_ref_error]
        _clear_state(repo_root)
        return result

    # Persist state after bridge convergence unless a stricter private-attr
    # remediation checkpoint is already the active resume authority.
    if not (
        _resume_private_attr_review
        or _resume_reentry_private_attr_review
        or _skip_to_reentry
    ):
        _save_state(repo_root, _carry_bridge_fix_authority({
            "plan_path": plan_path,
            "completed_step": "bridge_converged",
            "wave_id": wave_id,
            "bridge_rounds": result["bridge_rounds"],
            "bridge_scope_fingerprint": _bridge_scope_fingerprint(repo_root, changed_files),
            "deferred_packet_path": deferred_packet_path,
            "implementer_changed": sorted(implementer_changed),
            "executor_created": sorted(executor_created),
            "baseline_wave_files": sorted(baseline_wave_files),
            "all_non_blocking": all_non_blocking,
            "finding_history": finding_history,
        }))

    # Resume from NEEDS_PHASE_B re-entry: skip pytest gate + staging + supervisor,
    # jump directly into the re-entry loop below.
    supervisor_parsed: dict[str, Any] = {}
    refresh_reentry_findings = False
    skip_reentry_implementer_once = False
    pending_reentry_bridge_round = 0
    finalized_tracker_note_text = ""
    finalized_tracker_note_scope: list[str] = []
    if _skip_to_reentry:
        log("Resuming into NEEDS_PHASE_B re-entry (skipping supervisor)")
        changed_files = _collect_wave_owned_files(
            repo_root,
            plan_path,
            plan_declared_files,
            implementer_changed or None,
            executor_created or None,
            baseline_wave_files or None,
        )
        current_scope_fingerprint = _bridge_scope_fingerprint(repo_root, changed_files)
        saved_scope_fingerprint = (saved_state or {}).get("bridge_scope_fingerprint")
        refresh_reentry_findings = not _resume_reentry_private_attr_review and (bool(
            (saved_state or {}).get("refresh_reentry_findings")
        ) or saved_scope_fingerprint != current_scope_fingerprint)
        if refresh_reentry_findings:
            findings_for_impl = "Refresh bridge findings from the current worktree before re-invoking the implementer."
            log("NEEDS_PHASE_B resume checkpoint drifted or lacked scope fingerprint; refreshing bridge findings first")
        else:
            findings_for_impl = (saved_state or {}).get("reentry_findings", "Fix required (resumed)")
            skip_reentry_implementer_once = bool(
                (saved_state or {}).get("skip_reentry_implementer_once")
            )
            try:
                pending_reentry_bridge_round = int(
                    (saved_state or {}).get("pending_reentry_bridge_round") or 0
                )
            except (TypeError, ValueError):
                pending_reentry_bridge_round = 0
        result["pre_commit_summary"] = findings_for_impl
        decision = "NEEDS_PHASE_B"
        # Provide stubs for variables used in re-entry block
        deferred_packet_path = result.get("deferred_packet_path")
        supervisor_result = {"parsed": {"summary": findings_for_impl}}
        supervisor_parsed = supervisor_result["parsed"]
        scratch_dir = repo_root / ".scratch"
        scratch_dir.mkdir(exist_ok=True)
        package_path = scratch_dir / "phase_b_supervisor_package.json"
        wave_class, target_gate_id = _refresh_phase_b_package_governance(
            repo_root,
            plan,
            plan_path,
            routing_record,
        )
        # Build a COMPLETE supervisor package — not an empty dict.
        # The re-entry path at line ~1489 updates changed_files and bridge_status,
        # but validate_package_schema() requires all 11 fields present.
        blocker_paths: list[str] = []
        blocking_dir = repo_root / "reports" / "deferred" / "blocking"
        if blocking_dir.is_dir():
            blocker_paths = sorted(
                str(p.relative_to(repo_root))
                for p in blocking_dir.iterdir()
                if p.is_file() and p.suffix == ".md" and p.name != "README.md"
            )
        deferred_items = _collect_supervisor_deferred_items(
            changed_files,
            deferred_packet_path,
            repo_root=repo_root,
        )
        all_dirty_reentry = _collect_changed_files(repo_root)
        fenced_reentry = [f for f in all_dirty_reentry if f not in set(changed_files)]

        supervisor_package = {
            "task_id": routing_record.get("task_id", "[EXECUTOR-SURFACES]"),
            "wave_name": wave_id,
            "wave_class": wave_class,
            "lane": "hooks/agents/bridge control-surface",
            "changed_files": changed_files,
            "fenced_files": fenced_reentry,
            "scope_items": [plan_path],
            "fixes_implemented": ["Phase B implementation per locked plan (resumed from NEEDS_PHASE_B)"],
            "deferred_items": deferred_items,
            "bridge_status": _build_effective_bridge_status(
                repo_root,
                wave_id,
                plan_path,
                result.get("bridge_rounds", 0),
                reentry=True,
            ),
            "evidence_handles": _collect_supervisor_evidence_handles(repo_root, wave_id),
            "blocker_report_paths": blocker_paths,
            "current_judgment": "COMMIT_GO",
            # Stubs for the early skip-to-reentry NEEDS_PHASE_B package: pre_supervisor_tracker_note
            # is finalized only on the normal Step-7 path (line ~7759), which this path skips, so it
            # is not yet bound here. The re-entry refresh later sets the real tracker_note_text +
            # evidence_command from reentry_pre_supervisor_tracker_note before the supervisor runs.
            "tracker_note_text": "",
            "evidence_command": "",
        }
        receipt_path = ""
    else:
        decision = None  # will be set by supervisor below

    if not _skip_to_reentry:
        # Step 5b: Final pytest gate — failed tests MUST block commit_ready
        changed_files = _collect_wave_owned_files(
            repo_root,
            plan_path,
            plan_declared_files,
            implementer_changed or None,
            executor_created or None,
            baseline_wave_files or None,
        )
        _normalize_control_packet_line_refs(
            repo_root,
            plan_path=plan_path,
            changed_files=changed_files,
        )
        line_ref_error = _control_packet_line_ref_lint_error(
            repo_root,
            plan_path=plan_path,
            changed_files=changed_files,
        )
        if line_ref_error is not None:
            result["status"] = "error"
            result["step"] = "control_packet_line_ref_lint"
            result["errors"] = [line_ref_error]
            _clear_state(repo_root)
            return result
        if _resume_private_attr_review:
            private_attr_error, private_attr_remediated = None, False
        else:
            changed_files, private_attr_error, private_attr_remediated = _run_private_attr_gate_with_remediation(
                changed_files,
                reentry=False,
            )
        if private_attr_error is not None:
            return private_attr_error
        if private_attr_remediated:
            changed_files, private_attr_bridge_error = _run_private_attr_remediation_bridge_review(
                changed_files,
                reentry=False,
            )
            if private_attr_bridge_error is not None:
                return private_attr_bridge_error
            _normalize_control_packet_line_refs(
                repo_root,
                plan_path=plan_path,
                changed_files=changed_files,
            )
            line_ref_error = _control_packet_line_ref_lint_error(
                repo_root,
                plan_path=plan_path,
                changed_files=changed_files,
            )
            if line_ref_error is not None:
                result["status"] = "error"
                result["step"] = "control_packet_line_ref_lint"
                result["errors"] = [line_ref_error]
                _clear_state(repo_root)
                return result
        final_test_files = _select_pytest_gate_files(changed_files, repo_root)
        if final_test_files:
            log(f"Final pytest gate: running {len(final_test_files)} test file(s)...")
            bridge_job_for_pytest = str(result.get("bridge_job_id") or "").strip()
            try:
                _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_final_pytest_started",
                    state="final_pytest_started",
                    transition_key=_phase_b_transition_key(bridge_job_for_pytest, "final_pytest_started"),
                    summary=f"Phase B final pytest started for {len(final_test_files)} test file(s)",
                    artifact_paths={"test_files": ",".join(final_test_files)},
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"] = [f"Phase B pager emission failed before final pytest: {exc}"]
                _clear_state(repo_root)
                return result
            final_pytest = _run_pytest_on_files(repo_root, final_test_files, timeout=pytest_gate_timeout)
            hold = validation_hold_result(final_pytest, step="final_pytest_gate")
            if hold is not None:
                return hold
            if not final_pytest["passed"]:
                failure_summary = (
                    f"Final pytest gate FAILED (exit={final_pytest['exit_code']}). "
                    "Tests must pass before commit. "
                    + _summarize_pytest_failure(final_pytest)
                )
                try:
                    _emit_phase_b_pytest_failure(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        state="final_pytest_failed",
                        source_key=bridge_job_for_pytest,
                        changed_files=changed_files,
                        test_files=final_test_files,
                        summary=failure_summary,
                    )
                except Exception as exc:
                    result["status"] = "error"
                    result["step"] = "phase_b_pager"
                    result["errors"] = [
                        f"Phase B pager emission failed after final pytest failure: {exc}"
                    ]
                    _clear_state(repo_root)
                    return result
                return {
                    "status": "error",
                    "step": "final_pytest_gate",
                    "errors": [failure_summary],
                    "validation_budget_hold": final_pytest.get("validation_budget_hold", False),
                    "validation": final_pytest,
                }
            log("Final pytest gate: PASSED")
            try:
                _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_final_pytest_passed",
                    state="final_pytest_passed",
                    transition_key=_phase_b_transition_key(bridge_job_for_pytest, "final_pytest_passed"),
                    summary=f"Phase B final pytest passed for {len(final_test_files)} test file(s)",
                    artifact_paths={"test_files": ",".join(final_test_files)},
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"] = [f"Phase B pager emission failed after final pytest: {exc}"]
                _clear_state(repo_root)
                return result

        scratch_dir = repo_root / ".scratch"
        scratch_dir.mkdir(exist_ok=True)
        package_path = scratch_dir / "phase_b_supervisor_package.json"
        package_relpath = str(package_path.relative_to(repo_root))

        # Step 5b: Update tracked packet status before staging.
        # Advances from "Phase A" to a non-completed bridge-converged pending
        # state so the supervisor sees consistent state without making failed
        # pre-supervisor packages look completed to dispatcher reroute guards.
        # Guard: skip for planless mode where plan_path is a synthetic token
        # (P1 bot finding, 2026-04-06).
        if not plan_path.startswith("<"):
            update_plan_packet_status(
                repo_root,
                plan_path,
                PHASE_B_PRE_SUPERVISOR_PENDING_STATUS,
            )
            if plan_path not in changed_files:
                changed_files.append(plan_path)

        wave_class, target_gate_id = _refresh_phase_b_package_governance(
            repo_root,
            plan,
            plan_path,
            routing_record,
        )
        pre_supervisor_bridge_status = _build_effective_bridge_status(
            repo_root,
            wave_id,
            plan_path,
            result.get("bridge_rounds", 0),
        )
        pre_supervisor_raw_founder_override_token = _derive_phase_b_founder_override(
            plan_content=plan.get("content", ""),
            wave_id=wave_id,
            wave_class=wave_class,
            explicit_founder_override=plan.get("founder_override", ""),
        )
        pre_supervisor_founder_override_token = _supervisor_package_founder_override_token(
            pre_supervisor_raw_founder_override_token,
            wave_class=wave_class,
        )
        tracker_note_modified = False

        # Step 6: Stage files BEFORE running supervisor
        # This ensures the receipt staged_sha matches what commit_executor will use.
        # Scope to wave-owned files only — do not sweep unrelated dirty worktree files.
        if changed_files:
            if exact_stage_scope_files:
                reconciled_ok, reconciled_detail = _unstage_out_of_exact_scope(
                    repo_root,
                    exact_stage_scope_files,
                )
                if not reconciled_ok:
                    return {
                        "status": "error",
                        "step": "pre_supervisor_staging_scope_reconcile",
                        "stderr": reconciled_detail,
                        "errors": [
                            "Failed to reconcile exact staged scope before supervisor",
                            reconciled_detail,
                        ],
                    }
            log(f"Staging {len(changed_files)} wave-owned files before supervisor...")
            staged_ok, stage_detail = _stage_files_for_pipeline(repo_root, changed_files)
            if not staged_ok:
                return {
                    "status": "error",
                    "step": "staging",
                    "stderr": stage_detail,
                    "errors": [
                        "Failed to stage files before supervisor",
                        stage_detail,
                    ],
                }
            refreshed_changed_files = _collect_wave_owned_files(
                repo_root,
                plan_path,
                plan_declared_files,
                implementer_changed or None,
                executor_created or None,
                baseline_wave_files or None,
            )
            if refreshed_changed_files != changed_files:
                log(
                    "Post-stage package scope refreshed from "
                    f"{len(changed_files)} to {len(refreshed_changed_files)} file(s)"
                )
                changed_files = refreshed_changed_files
        indicator_path = ""
        should_collect_l4_indicator = _should_collect_l4_indicator_artifact(
            repo_root,
            wave_id=wave_id,
            wave_class=wave_class,
            tracker_note_modified=tracker_note_modified,
            founder_override_token=pre_supervisor_raw_founder_override_token,
            changed_files=changed_files,
        )
        if should_collect_l4_indicator:
            authority_guard_error = _guard_candidate_authority_scope_if_configured(
                repo_root,
                wave_id=wave_id,
                context="pre-supervisor L4 indicator collector",
                required=candidate_authority_required,
                trusted_metadata=candidate_authority_metadata,
            )
            if authority_guard_error is not None:
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "pre_supervisor_candidate_authority_scope",
                    "errors": [authority_guard_error],
                }
            indicator_path, indicator_error = _collect_and_stage_l4_indicator_artifact(
                repo_root,
                wave_id=wave_id,
            )
            if indicator_error is not None:
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "pre_supervisor_l4_indicator",
                    "errors": [indicator_error],
                }
            if indicator_path and indicator_path not in changed_files:
                changed_files.append(indicator_path)
                changed_files = sorted(set(changed_files))
            if indicator_path:
                packet_scope_modified, packet_scope_error = _refresh_phase_b_indicator_packet_scope(
                    repo_root,
                    plan_path=plan_path,
                    wave_id=wave_id,
                    indicator_path=indicator_path,
                    changed_files=changed_files,
                )
                if packet_scope_error is not None:
                    _clear_state(repo_root)
                    return {
                        "status": "error",
                        "step": "pre_supervisor_l4_indicator_scope",
                        "errors": [packet_scope_error],
                    }
                if packet_scope_modified and plan_path not in changed_files:
                    changed_files.append(plan_path)
                    changed_files = sorted(set(changed_files))
        package_changed_files = _collect_commit_bound_files(
            repo_root,
            changed_files,
            allowed_files=exact_stage_scope_files or None,
        )
        if package_changed_files != changed_files:
            log(
                "Supervisor package scope expanded to include "
                f"{len(package_changed_files) - len(changed_files)} staged commit-bound file(s)"
            )
            changed_files = package_changed_files
        if indicator_path:
            packet_scope_modified, packet_scope_error = _refresh_phase_b_indicator_packet_scope(
                repo_root,
                plan_path=plan_path,
                wave_id=wave_id,
                indicator_path=indicator_path,
                changed_files=changed_files,
            )
            if packet_scope_error is not None:
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "pre_supervisor_l4_indicator_scope",
                    "errors": [packet_scope_error],
                }
            if packet_scope_modified and plan_path not in changed_files:
                changed_files.append(plan_path)
                changed_files = sorted(set(changed_files))
        effective_wave_class = _effective_phase_b_tracker_wave_class(
            wave_class,
            plan_content=plan.get("content", ""),
            changed_files=changed_files,
        )
        if effective_wave_class != wave_class:
            log(
                "Phase B packaging class adjusted from "
                f"{wave_class} to {effective_wave_class} for package scope"
            )
            wave_class = effective_wave_class
        (
            pre_supervisor_tracker_note,
            pre_supervisor_raw_founder_override_token,
            pre_supervisor_founder_override_token,
            tracker_note_modified,
            changed_files,
            tracker_sync_error,
        ) = _finalize_phase_b_pre_supervisor_tracker_note(
            repo_root,
            wave_id=wave_id,
            task_id=routing_record.get("task_id", "[EXECUTOR-SURFACES]"),
            wave_class=wave_class,
            target_gate_id=target_gate_id,
            plan_path=plan_path,
            plan_content=plan.get("content", ""),
            changed_files=changed_files,
            test_files=final_test_files,
            receipt_path=package_relpath,
            bridge_status=pre_supervisor_bridge_status,
            reentry=False,
            founder_override=pre_supervisor_raw_founder_override_token,
            unblocks_wave_id=plan.get("unblocks_wave_id", ""),
            unblocks_runtime_blocker=plan.get("unblocks_runtime_blocker", ""),
            allowed_files=exact_stage_scope_files or None,
            launch_tracker_restore_session=launch_tracker_restore_session,
            packet_evidence_command=packet_evidence_command,
            routing_record=routing_record,
        )
        if tracker_sync_error is not None:
            _clear_state(repo_root)
            return {
                "status": "error",
                "step": "pre_supervisor_tracker_note",
                "errors": [tracker_sync_error],
            }
        finalized_tracker_note_text = pre_supervisor_tracker_note
        finalized_tracker_note_scope = list(changed_files)

        # Step 7: Build and run pre-commit supervisor via structured client
        log("Building supervisor package...")

        # Discover active blocking packets for honest acknowledgment
        blocker_paths: list[str] = []
        blocking_dir = repo_root / "reports" / "deferred" / "blocking"
        if blocking_dir.is_dir():
            blocker_paths = sorted(
                str(p.relative_to(repo_root))
                for p in blocking_dir.iterdir()
                if p.is_file() and p.suffix == ".md" and p.name != "README.md"
            )
        if blocker_paths:
            log(f"Acknowledging {len(blocker_paths)} active blocking packet(s)")
        deferred_items = _collect_supervisor_deferred_items(
            changed_files,
            deferred_packet_path,
            repo_root=repo_root,
        )

        # Fenced files: dirty in git but not commit-bound (from other waves)
        fenced = _collect_fenced_dirty_files(repo_root, changed_files)

        scope_items = [plan_path]
        for path in changed_files:
            if path.startswith("reports/l4_wave_indicators/") and path not in scope_items:
                scope_items.append(path)

        supervisor_package = {
            "task_id": routing_record.get("task_id", "[EXECUTOR-SURFACES]"),
            "wave_name": wave_id,
            "wave_class": wave_class,
            "lane": "hooks/agents/bridge control-surface",
            "changed_files": changed_files,
            "fenced_files": fenced,
            "scope_items": scope_items,
            "fixes_implemented": ["Phase B implementation per locked plan"],
            "deferred_items": deferred_items,
            "bridge_status": pre_supervisor_bridge_status,
            "evidence_handles": _collect_supervisor_evidence_handles(repo_root, wave_id),
            "blocker_report_paths": blocker_paths,
            "current_judgment": "COMMIT_GO",
            "tracker_note_text": pre_supervisor_tracker_note,
            "evidence_command": _tracker_evidence_command_value(pre_supervisor_tracker_note),
        }
        if pre_supervisor_founder_override_token:
            supervisor_package["founder_override_token"] = pre_supervisor_founder_override_token
        package_path.write_text(json.dumps(supervisor_package, indent=2) + "\n", encoding="utf-8")

        log("Running pre-commit supervisor...")
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="pre_commit_supervisor_started",
                state="started",
                transition_key=_phase_b_transition_key(str(package_path.relative_to(repo_root)), "supervisor_started"),
                summary="Pre-commit supervisor started from Phase B",
                artifact_paths={"supervisor_package": str(package_path.relative_to(repo_root))},
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"] = [f"Phase B pager emission failed before pre-commit supervisor: {exc}"]
            _clear_state(repo_root)
            return result
        supervisor_result = run_pre_commit_supervisor(
            repo_root, package_path, verbose=verbose, bus_dir=_active_bus_dir(),
        )
        hold = _supervisor_validation_hold(supervisor_result, "pre_commit_supervisor")
        if hold is not None:
            return hold
        supervisor_parsed = supervisor_result.get("parsed", {})
        result["pre_commit_decision"] = supervisor_parsed.get("decision")
        result["pre_commit_summary"] = _supervisor_reason_text(supervisor_parsed)
        receipt_path = supervisor_result.get("receipt_path", "")
        log(f"Supervisor decision: {result['pre_commit_decision']}, receipt: {receipt_path}")
        if result.get("pre_commit_summary"):
            log(f"Supervisor summary: {result['pre_commit_summary']}")

        decision = result["pre_commit_decision"]
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="pre_commit_supervisor_completed",
                state=str(decision or "unknown"),
                transition_key=_phase_b_transition_key(
                    str(receipt_path or package_path.relative_to(repo_root)),
                    f"supervisor_completed:{decision or 'unknown'}",
                ),
                summary=f"Pre-commit supervisor completed with {decision or 'unknown'}",
                artifact_paths={
                    "supervisor_package": str(package_path.relative_to(repo_root)),
                    "supervisor_receipt": str(receipt_path or ""),
                },
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"] = [f"Phase B pager emission failed after pre-commit supervisor: {exc}"]
            _clear_state(repo_root)
            return result
    if decision == "NEEDS_PHASE_B":
        # Re-entry: implementer fixes → bridge reviews → loop
        log("NEEDS_PHASE_B — re-invoking implementer then bridge loop")
        reentry_converged = _resume_reentry_private_attr_review
        bridge_decision = (
            ""
            if refresh_reentry_findings
            else str((saved_state or {}).get("last_reentry_bridge_decision") or "")
        )
        # Initial findings come from supervisor; subsequent rounds use bridge findings
        findings_for_impl = result.get("pre_commit_summary") or supervisor_parsed.get("summary", "Fix required")

        # Persist needs_phase_b_reentry state so crash-resume re-enters here.
        # Do not overwrite pending-review checkpoints; those stricter states
        # must survive until the fresh review runs. A sealed supervisor
        # continuation already owns these findings; keep it until the next
        # implementer takes ownership so pre-actor failures cannot permit replay.
        if not (
            _resume_reentry_private_attr_review
            or (_skip_to_reentry and skip_reentry_implementer_once)
            or "supervisor_reentry_identity" in (saved_state or {})
        ):
            _save_state(repo_root, _carry_bridge_fix_authority({
                "plan_path": plan_path,
                "completed_step": "needs_phase_b_reentry",
                "wave_id": wave_id,
                "bridge_rounds": result["bridge_rounds"],
                "bridge_scope_fingerprint": _bridge_scope_fingerprint(repo_root, changed_files),
                "deferred_packet_path": deferred_packet_path,
                "implementer_changed": sorted(implementer_changed),
                "executor_created": sorted(executor_created),
                "baseline_wave_files": sorted(baseline_wave_files),
                "all_non_blocking": all_non_blocking,
                "finding_history": finding_history,
                "reentry_findings": findings_for_impl,
                "last_reentry_bridge_decision": bridge_decision,
                "refresh_reentry_findings": refresh_reentry_findings,
                "runtime_pre_push_failure_reentry": reentry_runtime_pre_push_failure,
            }))

        reentry_start_round = result["bridge_rounds"] + 1
        if skip_reentry_implementer_once:
            # A post-implementer checkpoint means fixes are already in the
            # worktree and the next durable action is bridge review. Older
            # checkpoints did not record the pending round, so fall back to the
            # saved bridge_rounds value to review the same round rather than
            # skipping past the max-round boundary.
            reentry_start_round = pending_reentry_bridge_round or max(1, result["bridge_rounds"])

        for reentry_round in range(reentry_start_round, max_bridge_rounds + 1):
            if reentry_converged:
                break
            log(f"Re-entry round {reentry_round}/{max_bridge_rounds}...")
            result["bridge_rounds"] = reentry_round

            if refresh_reentry_findings:
                refresh_reentry_findings = False
                changed_files = _collect_wave_owned_files(
                    repo_root, plan_path, plan_declared_files,
                    implementer_changed or None, executor_created or None,
                    baseline_wave_files or None,
                )
                log("Re-entry: checkpoint drift detected; refreshing bridge findings before re-invoking implementer")
            elif skip_reentry_implementer_once:
                skip_reentry_implementer_once = False
                log("Re-entry: implementer already ran for the prior bridge findings; proceeding to review")
            else:
                log("Re-invoking implementer for fixes...")
                pre_reentry_files = set(_collect_changed_files(repo_root))
                reentry_prompt = _build_reentry_fix_prompt(
                    bridge_decision,
                    findings_for_impl,
                )
                try:
                    _emit_phase_b_event(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        event_type="phase_b_implementer_started",
                        state="reentry_started",
                        transition_key=_phase_b_reentry_implementer_transition_key(
                            reentry_round,
                            source_key="supervisor",
                            state="implementer_started",
                        ),
                        summary=f"Phase B re-entry implementer started for round {reentry_round}",
                        artifact_paths={"plan": plan_path},
                    )
                except Exception as exc:
                    return {
                        "status": "error",
                        "step": "phase_b_pager",
                        "errors": [f"Phase B pager emission failed before re-entry implementer: {exc}"],
                    }
                with _owned_implementer(
                    reentry_prompt, kind="reentry", pre_files=pre_reentry_files,
                    completed_step="needs_phase_b_reentry",
                    continuation={
                        "reentry_findings": findings_for_impl,
                        "last_reentry_bridge_decision": bridge_decision,
                        "runtime_pre_push_failure_reentry": reentry_runtime_pre_push_failure,
                        "skip_reentry_implementer_once": True,
                        "pending_reentry_bridge_round": reentry_round,
                    },
                ) as invocation:
                    invocation["result"] = invoke_implementer(
                        repo_root, invocation["prompt"], backend=backend, model_override=model,
                        timeout=timeout, verbose=verbose, bus_dir=_active_bus_dir(),
                    )
                impl_result = invocation["result"]
                try:
                    _emit_phase_b_event(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        event_type="phase_b_implementer_completed",
                        state=f"reentry_{impl_result.get('status', 'completed')}",
                        transition_key=_phase_b_reentry_implementer_transition_key(
                            reentry_round,
                            source_key="supervisor",
                            state="implementer_completed",
                        ),
                        summary=(
                            "Phase B re-entry implementer completed round "
                            f"{reentry_round} with {impl_result.get('status', 'unknown')}"
                        ),
                        artifact_paths={"plan": plan_path},
                    )
                except Exception as exc:
                    return {
                        "status": "error",
                        "step": "phase_b_pager",
                        "errors": [f"Phase B pager emission failed after re-entry implementer: {exc}"],
                    }
                reentry_fix_error = _complete_reentry_fix(
                    impl_result,
                    pre_reentry_files,
                    findings_for_impl,
                    reentry_round,
                )
                if reentry_fix_error is not None:
                    return reentry_fix_error

            changed_files = _bridge_review_scope_files(changed_files)
            log(
                "Re-entry: preparing "
                f"{len(changed_files)} wave-owned files before bridge review..."
            )
            changed_files, preparation_error = _prepare_phase_b_pre_review_package(
                repo_root,
                candidate_files=changed_files,
                exact_stage_scope_files=exact_stage_scope_files,
                plan_path=plan_path,
                wave_id=wave_id,
                wave_class=wave_class,
                step_prefix="reentry_bridge_pre_review",
                context="re-entry bridge review",
                **candidate_authority_package_kwargs,
            )
            if preparation_error is not None:
                _clear_state(repo_root)
                return preparation_error
            indicator_path = _phase_b_same_wave_indicator_path(wave_id)
            if indicator_path in changed_files:
                executor_created.add(indicator_path)

            # Bridge reviews the fix (bound to exact job_id)
            bridge_job_id = f"phase-b-reentry-r{reentry_round}-{uuid.uuid4().hex[:8]}"
            transition_key = _phase_b_review_transition_key(reentry_round, bridge_job_id)
            try:
                bridge_result = run_scoped_bridge_review(
                    repo_root,
                    f"Phase B re-entry R{reentry_round} after NEEDS_PHASE_B for {plan_path}",
                    wave_id=wave_id,
                    **candidate_authority_package_kwargs,
                    job_id=bridge_job_id,
                    reader_agent=backend,
                    verbose=verbose,
                    timeout=timeout,
                    on_result=lambda review: _journal_received_question(
                        repo_root, review, job_id=bridge_job_id, plan_path=plan_path,
                        routing_record=routing_record, result=result, round_num=reentry_round, reentry=True,
                    ),
                    on_started=lambda: _emit_phase_b_event(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        event_type="phase_b_reviewer_started",
                        state="reviewer_started",
                        transition_key=transition_key,
                        summary=f"Phase B reviewer started for round {reentry_round}",
                        artifact_paths={
                            "agent_review_report": str(result.get("agent_review_report_path") or ""),
                            "agent_review_status": str(result.get("agent_review_status_path") or ""),
                        },
                    ),
                )
            except Exception as exc:
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "phase_b_pager",
                    "errors": [f"Phase B pager emission failed after re-entry reviewer launch: {exc}"],
                }
            if bridge_result.get("candidate_scope_error"):
                return _review_scope_failure(bridge_result, "reentry_bridge_post_review")
            review_artifacts = bridge_result.get("review_artifact_files", [])
            executor_created.update(review_artifacts)
            changed_files = sorted(set(changed_files) | set(review_artifacts))
            bridge_decision = bridge_result.get("decision", "")
            _consume_implementer_review_continuation(repo_root, bridge_result)
            log(f"Reentry bridge decision: {bridge_decision!r}")

            # Bridge supervision failures are hard errors in re-entry too
            if bridge_result["exit_code"] in (-1, -2, -3):
                failure_label = {
                    -1: "timed out",
                    -2: "stale",
                    -3: "aggregation hang",
                }[bridge_result["exit_code"]]
                result["status"] = "error"
                result["errors"] = [
                    f"Bridge review {failure_label} during re-entry round {reentry_round}. "
                    f"{bridge_result.get('stderr', '')}"
                ]
                _clear_state(repo_root)
                return result

            if (
                bridge_result["exit_code"] == 0
                and _is_go_bridge_decision(bridge_decision)
            ):
                render, raw_texts = _read_bridge_review_material(repo_root, bridge_job_id)
                parsed_findings = _parse_findings_from_render(render, raw_texts) if (render or raw_texts) else []
                blocking_findings, non_blocking_findings = _classify_findings(parsed_findings)
                if blocking_findings:
                    result["status"] = "error"
                    result["step"] = "reentry_bridge_decision"
                    result["errors"] = [
                        f"Bridge returned GO during re-entry round {reentry_round} but rendered transcript still "
                        f"contains {len(blocking_findings)} blocking finding(s). Fail closed."
                    ]
                    _clear_state(repo_root)
                    return result
                if render or raw_texts:
                    prior_deferred_packet_path = deferred_packet_path
                    all_non_blocking, deferred_packet_path = _sync_deferred_non_blocking_state(
                        repo_root,
                        wave_id,
                        all_non_blocking,
                        non_blocking_findings,
                        previous_packet_path=prior_deferred_packet_path,
                        executor_created=executor_created,
                        wave_class=wave_class,
                        target_gate_id=target_gate_id,
                    )
                    if deferred_packet_path is not None:
                        result["deferred_packet_path"] = deferred_packet_path
                        log(f"Re-entry GO: filed {len(non_blocking_findings)} non-blocking finding(s)")
                    else:
                        result.pop("deferred_packet_path", None)
                        if prior_deferred_packet_path:
                            log("Re-entry GO cleared stale deferred non-blocking packet")
                log("Bridge re-entry converged: GO")
                result["bridge_job_id"] = bridge_job_id
                try:
                    _emit_phase_b_event(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        event_type="phase_b_bridge_completed",
                        state="reentry_bridge_go",
                        transition_key=_phase_b_transition_key(bridge_job_id, "reentry_bridge_go"),
                        summary=f"Phase B re-entry bridge GO for round {reentry_round}",
                        artifact_paths={
                            "bridge_stdout": str(bridge_result.get("stdout_path") or ""),
                            "bridge_stderr": str(bridge_result.get("stderr_path") or ""),
                            "deferred_packet": str(deferred_packet_path or ""),
                        },
                    )
                except Exception as exc:
                    result["status"] = "error"
                    result["step"] = "phase_b_pager"
                    result["errors"] = [f"Phase B pager emission failed after re-entry bridge GO: {exc}"]
                    _clear_state(repo_root)
                    return result
                reentry_converged = True
                break

            if bridge_decision == "QUESTION":
                # QUESTION in re-entry = fail closed, same as initial loop
                received = _journal_received_question(
                    repo_root, bridge_result, job_id=bridge_job_id, plan_path=plan_path,
                    routing_record=routing_record, result=result, round_num=reentry_round, reentry=True,
                )
                if received is not None:
                    received = _promote_received_question(repo_root, received)
                result["status"] = "question_for_founder"
                result["bridge_job_id"] = bridge_job_id
                result["bridge_stdout_path"] = bridge_result.get("stdout_path")
                result["bridge_stderr_path"] = bridge_result.get("stderr_path")
                result["errors"] = [
                    f"Bridge returned QUESTION during re-entry (round {reentry_round}). "
                    "Founder input required.",
                ]
                try:
                    render = _read_bridge_render(repo_root, bridge_job_id)
                    if render:
                        result["bridge_render"] = render[:2000]
                        if received is not None:
                            _save_terminal_question_render(repo_root, received, render)
                    _emit_phase_b_event(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        event_type="phase_b_final_verdict",
                        state="reentry_question_for_founder",
                        transition_key=_phase_b_transition_key(
                            bridge_job_id,
                            "reentry_question_for_founder",
                        ),
                        summary=result["errors"][0],
                    )
                except Exception as exc:
                    result["status"] = "error"
                    result["step"] = "phase_b_pager"
                    result["errors"].append(
                        f"Phase B pager emission failed on re-entry QUESTION verdict: {exc}"
                    )
                return result

            if bridge_result["exit_code"] == 0 and bridge_decision not in RECOGNIZED_BRIDGE_DECISIONS:
                result["status"] = "error"
                result["step"] = "reentry_bridge_decision"
                result["errors"] = [
                    f"Bridge returned unrecognized success decision during re-entry round {reentry_round}: "
                    f"{bridge_decision!r}. Fail closed."
                ]
                _clear_state(repo_root)
                return result

            if bridge_decision in ("REQUEST_CHANGES", "NO_GO"):
                # bridge_supervisor.py review returns exit=1 for non-GO decisions.
                # Treat REQUEST_CHANGES/NO_GO as recoverable review outcomes when
                # the exit code matches that CLI contract; only unexpected codes
                # are infrastructure failures here.
                if bridge_result["exit_code"] not in (0, 1):
                    log(f"Re-entry bridge subprocess failed (exit={bridge_result['exit_code']}) "
                        f"with decision {bridge_decision!r} — fail closed (not recoverable)")
                    result["status"] = "error"
                    result["step"] = "reentry_bridge_subprocess"
                    result["errors"] = [
                        f"Re-entry bridge subprocess failed in round {reentry_round} "
                        f"(exit={bridge_result['exit_code']}, decision={bridge_decision}). "
                        f"Unexpected exit with {bridge_decision} is not recoverable. "
                        f"stderr: {bridge_result.get('stderr', '')[:500]}"
                    ]
                    result.update(_bridge_terminal_failure_fields(bridge_result, bridge_job_id))
                    _clear_state(repo_root)
                    return result

                # Mirror the initial loop's parsing and repeat-cap checks.
                render, raw_texts = _read_bridge_review_material(repo_root, bridge_job_id)
                parsed_findings = _parse_findings_from_render(render, raw_texts) if (render or raw_texts) else []
                blocking_findings, non_blocking_findings = _classify_findings(parsed_findings, finding_history)

                if blocking_findings and finding_history:
                    unresolvable = [
                        _finding_key(f) for f in blocking_findings
                        if finding_history.get(_finding_key(f), 0) >= REPEAT_FINDING_CAP
                    ]
                    if unresolvable:
                        log(f"HARD FAILURE: re-entry blocking finding(s) hit repeat cap "
                            f"({REPEAT_FINDING_CAP} rounds) — implementer cannot resolve")
                        result["status"] = "error"
                        result["step"] = "reentry_bridge_convergence"
                        result["errors"] = [
                            f"Re-entry blocking finding(s) unresolvable after {REPEAT_FINDING_CAP} rounds: "
                            + ", ".join(unresolvable[:5])
                        ]
                        result["unresolvable_findings"] = blocking_findings
                        _clear_state(repo_root)
                        return result

                # A non-GO re-entry round remains nonconverged regardless of
                # finding dispositions. Preserve every finding for correction;
                # none of this round's findings have been deferred.
                findings_for_impl = _bridge_correction_context(
                    parsed_findings,
                    render,
                    raw_texts,
                    bridge_result.get("stdout", ""),
                )

                if reentry_round >= max_bridge_rounds:
                    log(
                        f"Reentry bridge: {bridge_decision} on final allowed round "
                        f"{reentry_round}/{max_bridge_rounds}; not re-invoking implementer"
                    )
                    break

                log(f"Reentry bridge: {bridge_decision} — {len(blocking_findings)} blocking, "
                    f"{len(non_blocking_findings)} non-blocking — will re-invoke implementer")
                changed_files = _collect_wave_owned_files(
                    repo_root,
                    plan_path,
                    plan_declared_files,
                    implementer_changed or None,
                    executor_created or None,
                    baseline_wave_files or None,
                )
                changed_files = _bridge_review_scope_files(changed_files)

                # Checkpoint re-entry state so crash-resume picks up new findings and round
                _save_state(repo_root, _carry_bridge_fix_authority({
                    "plan_path": plan_path,
                    "completed_step": "needs_phase_b_reentry",
                    "wave_id": wave_id,
                    "bridge_rounds": reentry_round,
                    "bridge_scope_fingerprint": _bridge_scope_fingerprint(repo_root, changed_files),
                    "deferred_packet_path": deferred_packet_path,
                    "implementer_changed": sorted(implementer_changed),
                    "executor_created": sorted(executor_created),
                    "baseline_wave_files": sorted(baseline_wave_files),
                    "all_non_blocking": all_non_blocking,
                    "finding_history": finding_history,
                    "reentry_findings": findings_for_impl,
                    "last_reentry_bridge_decision": bridge_decision,
                    "runtime_pre_push_failure_reentry": reentry_runtime_pre_push_failure,
                }))
                log("Re-entry: checkpointed bridge findings; re-invoking implementer in-branch")
                pre_reentry_files = set(_collect_changed_files(repo_root))
                reentry_prompt = _build_reentry_fix_prompt(
                    bridge_decision,
                    findings_for_impl,
                )
                try:
                    _emit_phase_b_event(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        event_type="phase_b_implementer_started",
                        state="reentry_started",
                        transition_key=_phase_b_reentry_implementer_transition_key(
                            reentry_round,
                            source_key=bridge_job_id,
                            state="implementer_started",
                        ),
                        summary=f"Phase B re-entry implementer started for round {reentry_round}",
                        artifact_paths={"plan": plan_path},
                    )
                except Exception as exc:
                    return {
                        "status": "error",
                        "step": "phase_b_pager",
                        "errors": [f"Phase B pager emission failed before re-entry implementer: {exc}"],
                    }
                with _owned_implementer(
                    reentry_prompt, kind="reentry", pre_files=pre_reentry_files,
                    completed_step="needs_phase_b_reentry",
                    continuation={
                        "reentry_findings": findings_for_impl,
                        "last_reentry_bridge_decision": bridge_decision,
                        "runtime_pre_push_failure_reentry": reentry_runtime_pre_push_failure,
                        "skip_reentry_implementer_once": True,
                        "pending_reentry_bridge_round": reentry_round + 1,
                    },
                ) as invocation:
                    invocation["result"] = invoke_implementer(
                        repo_root, invocation["prompt"], backend=backend, model_override=model,
                        timeout=timeout, verbose=verbose, bus_dir=_active_bus_dir(),
                    )
                impl_result = invocation["result"]
                try:
                    _emit_phase_b_event(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        event_type="phase_b_implementer_completed",
                        state=f"reentry_{impl_result.get('status', 'completed')}",
                        transition_key=_phase_b_reentry_implementer_transition_key(
                            reentry_round,
                            source_key=bridge_job_id,
                            state="implementer_completed",
                        ),
                        summary=(
                            "Phase B re-entry implementer completed round "
                            f"{reentry_round} with {impl_result.get('status', 'unknown')}"
                        ),
                        artifact_paths={"plan": plan_path},
                    )
                except Exception as exc:
                    return {
                        "status": "error",
                        "step": "phase_b_pager",
                        "errors": [f"Phase B pager emission failed after re-entry implementer: {exc}"],
                    }
                reentry_fix_error = _complete_reentry_fix(
                    impl_result,
                    pre_reentry_files,
                    findings_for_impl,
                    reentry_round + 1,
                )
                if reentry_fix_error is not None:
                    return reentry_fix_error
                skip_reentry_implementer_once = True
                continue

            # Fail closed: nonzero exit with unrecognized/empty decision
            if bridge_result["exit_code"] != 0:
                log(f"Re-entry bridge subprocess failed (exit={bridge_result['exit_code']}), failing closed")
                result["status"] = "error"
                result["step"] = "reentry_bridge_subprocess"
                result["errors"] = [
                    f"Bridge subprocess failed during re-entry round {reentry_round} "
                    f"(exit={bridge_result['exit_code']}). "
                    f"stderr: {bridge_result.get('stderr', '')[:500]}"
                ]
                result.update(_bridge_terminal_failure_fields(bridge_result, bridge_job_id))
                _clear_state(repo_root)
                return result

        if not reentry_converged:
            result["status"] = "max_rounds_reached"
            result["errors"] = [
                f"Bridge did not converge after {max_bridge_rounds} rounds (re-entry path). "
                f"Last bridge decision: {bridge_decision!r}."
            ]
            if all_non_blocking:
                result["deferred_non_blocking_count"] = len(all_non_blocking)
            try:
                _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_final_verdict",
                    state="reentry_max_rounds_reached",
                    transition_key=_phase_b_transition_key(
                        "phase-b-reentry",
                        "max_rounds_reached",
                    ),
                    summary=result["errors"][0],
                )
                _emit_phase_b_hard_fail(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    state="max_rounds_reached",
                    changed_files=changed_files,
                    summary=result["errors"][0],
                    reentry=True,
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"].append(
                    f"Phase B pager emission failed on re-entry max_rounds_reached: {exc}"
                )
                _clear_state(repo_root)
                return result
            # Clear state to prevent stale resume — next invocation must start fresh
            _clear_state(repo_root)
            return result

        blocking_deferred_findings = _blocking_findings_in_deferred_convergence(all_non_blocking)
        if blocking_deferred_findings:
            result["status"] = "error"
            result["step"] = "blocking_finding_convergence"
            result["errors"] = [
                "Re-entry bridge convergence state contains effective blocking "
                "finding(s) inside deferred/non-blocking findings; refusing to "
                "proceed to final pytest, supervisor, or commit handoff."
            ]
            result["blocking_findings"] = blocking_deferred_findings
            _clear_state(repo_root)
            return result

        # R7-3: mechanical pytest gate for re-entry path (mirrors initial path)
        changed_files = _collect_wave_owned_files(
            repo_root,
            plan_path,
            plan_declared_files,
            implementer_changed or None,
            executor_created or None,
            baseline_wave_files or None,
        )
        _normalize_control_packet_line_refs(
            repo_root,
            plan_path=plan_path,
            changed_files=changed_files,
        )
        line_ref_error = _control_packet_line_ref_lint_error(
            repo_root,
            plan_path=plan_path,
            changed_files=changed_files,
        )
        if line_ref_error is not None:
            result["status"] = "error"
            result["step"] = "control_packet_line_ref_lint"
            result["errors"] = [line_ref_error]
            _clear_state(repo_root)
            return result
        if _resume_reentry_private_attr_review:
            private_attr_error, private_attr_remediated = None, False
        else:
            changed_files, private_attr_error, private_attr_remediated = _run_private_attr_gate_with_remediation(
                changed_files,
                reentry=True,
            )
        if private_attr_error is not None:
            _clear_state(repo_root)
            return private_attr_error
        if private_attr_remediated:
            changed_files, private_attr_bridge_error = _run_private_attr_remediation_bridge_review(
                changed_files,
                reentry=True,
            )
            if private_attr_bridge_error is not None:
                return private_attr_bridge_error
            _normalize_control_packet_line_refs(
                repo_root,
                plan_path=plan_path,
                changed_files=changed_files,
            )
            line_ref_error = _control_packet_line_ref_lint_error(
                repo_root,
                plan_path=plan_path,
                changed_files=changed_files,
            )
            if line_ref_error is not None:
                result["status"] = "error"
                result["step"] = "control_packet_line_ref_lint"
                result["errors"] = [line_ref_error]
                _clear_state(repo_root)
                return result
        reentry_test_files = _select_pytest_gate_files(changed_files, repo_root)
        if reentry_test_files:
            log(f"Re-entry pytest gate: running {len(reentry_test_files)} test file(s)...")
            reentry_pytest = _run_pytest_on_files(repo_root, reentry_test_files, timeout=pytest_gate_timeout)
            hold = validation_hold_result(reentry_pytest, step="reentry_pytest_gate")
            if hold is not None:
                # Retain the converged checkpoint and its pending commit state.
                # A HOLD must not enter failure cleanup or actor recovery.
                return hold
            if not reentry_pytest["passed"]:
                failure_summary = (
                    f"Re-entry pytest gate FAILED (exit={reentry_pytest['exit_code']}). "
                    "Tests must pass before commit. "
                    + _summarize_pytest_failure(reentry_pytest)
                )
                try:
                    _emit_phase_b_pytest_failure(
                        repo_root,
                        routing_record=routing_record,
                        plan=plan,
                        plan_path=plan_path,
                        state="reentry_pytest_failed",
                        source_key=str(result.get("bridge_job_id") or "phase-b-reentry"),
                        changed_files=changed_files,
                        test_files=reentry_test_files,
                        summary=failure_summary,
                        reentry=True,
                    )
                except Exception as exc:
                    result["status"] = "error"
                    result["step"] = "phase_b_pager"
                    result["errors"] = [
                        f"Phase B pager emission failed after re-entry pytest failure: {exc}"
                    ]
                    _clear_state(repo_root)
                    return result
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "reentry_pytest_gate",
                    "errors": [failure_summary],
                }
            log("Re-entry pytest gate: PASSED")

        wave_class, target_gate_id = _refresh_phase_b_package_governance(
            repo_root,
            plan,
            plan_path,
            routing_record,
        )
        reentry_pre_supervisor_bridge_status = _build_effective_bridge_status(
            repo_root,
            wave_id,
            plan_path,
            result.get("bridge_rounds", 0),
            reentry=True,
        )
        reentry_pre_supervisor_raw_founder_override_token = _derive_phase_b_founder_override(
            plan_content=plan.get("content", ""),
            wave_id=wave_id,
            wave_class=wave_class,
            explicit_founder_override=plan.get("founder_override", ""),
        )
        reentry_pre_supervisor_founder_override_token = _supervisor_package_founder_override_token(
            reentry_pre_supervisor_raw_founder_override_token,
            wave_class=wave_class,
        )
        reentry_tracker_note_modified = False

        # Re-stage and re-run supervisor after re-entry convergence
        # FAIL CLOSED if restaging fails — do not run supervisor on stale state
        # Scope to wave-owned files only — do not sweep unrelated dirty worktree files.
        if changed_files:
            if exact_stage_scope_files:
                reconciled_ok, reconciled_detail = _unstage_out_of_exact_scope(
                    repo_root,
                    exact_stage_scope_files,
                )
                if not reconciled_ok:
                    _clear_state(repo_root)
                    return {
                        "status": "error",
                        "step": "reentry_staging_scope_reconcile",
                        "stderr": reconciled_detail,
                        "errors": [
                            "Failed to reconcile exact staged scope before re-entry supervisor",
                            reconciled_detail,
                        ],
                    }
            staged_ok, stage_detail = _stage_files_for_pipeline(repo_root, changed_files)
            if not staged_ok:
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "reentry_staging",
                    "stderr": stage_detail,
                    "errors": [
                        "Failed to stage files after re-entry convergence",
                        stage_detail,
                    ],
                }
            refreshed_changed_files = _collect_wave_owned_files(
                repo_root,
                plan_path,
                plan_declared_files,
                implementer_changed or None,
                executor_created or None,
                baseline_wave_files or None,
            )
            if refreshed_changed_files != changed_files:
                log(
                    "Re-entry: post-stage package scope refreshed from "
                    f"{len(changed_files)} to {len(refreshed_changed_files)} file(s)"
                )
                changed_files = refreshed_changed_files
        indicator_path = ""
        reentry_should_collect_l4_indicator = _should_collect_l4_indicator_artifact(
            repo_root,
            wave_id=wave_id,
            wave_class=wave_class,
            tracker_note_modified=reentry_tracker_note_modified,
            founder_override_token=reentry_pre_supervisor_raw_founder_override_token,
            changed_files=changed_files,
        )
        if reentry_should_collect_l4_indicator:
            authority_guard_error = _guard_candidate_authority_scope_if_configured(
                repo_root,
                wave_id=wave_id,
                context="re-entry pre-supervisor L4 indicator collector",
                required=candidate_authority_required,
                trusted_metadata=candidate_authority_metadata,
            )
            if authority_guard_error is not None:
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "reentry_pre_supervisor_candidate_authority_scope",
                    "errors": [authority_guard_error],
                }
            indicator_path, indicator_error = _collect_and_stage_l4_indicator_artifact(
                repo_root,
                wave_id=wave_id,
            )
            if indicator_error is not None:
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "reentry_pre_supervisor_l4_indicator",
                    "errors": [indicator_error],
                }
            if indicator_path and indicator_path not in changed_files:
                changed_files.append(indicator_path)
                changed_files = sorted(set(changed_files))
            if indicator_path:
                packet_scope_modified, packet_scope_error = _refresh_phase_b_indicator_packet_scope(
                    repo_root,
                    plan_path=plan_path,
                    wave_id=wave_id,
                    indicator_path=indicator_path,
                    changed_files=changed_files,
                )
                if packet_scope_error is not None:
                    _clear_state(repo_root)
                    return {
                        "status": "error",
                        "step": "reentry_pre_supervisor_l4_indicator_scope",
                        "errors": [packet_scope_error],
                    }
                if packet_scope_modified and plan_path not in changed_files:
                    changed_files.append(plan_path)
                    changed_files = sorted(set(changed_files))
        reentry_package_changed_files = _collect_commit_bound_files(
            repo_root,
            changed_files,
            allowed_files=exact_stage_scope_files or None,
        )
        if reentry_package_changed_files != changed_files:
            log(
                "Re-entry supervisor package scope expanded to include "
                f"{len(reentry_package_changed_files) - len(changed_files)} staged commit-bound file(s)"
            )
            changed_files = reentry_package_changed_files
        if indicator_path:
            packet_scope_modified, packet_scope_error = _refresh_phase_b_indicator_packet_scope(
                repo_root,
                plan_path=plan_path,
                wave_id=wave_id,
                indicator_path=indicator_path,
                changed_files=changed_files,
            )
            if packet_scope_error is not None:
                _clear_state(repo_root)
                return {
                    "status": "error",
                    "step": "reentry_pre_supervisor_l4_indicator_scope",
                    "errors": [packet_scope_error],
                }
            if packet_scope_modified and plan_path not in changed_files:
                changed_files.append(plan_path)
                changed_files = sorted(set(changed_files))
        if (
            reentry_runtime_pre_push_failure
            and _phase_b_declares_structural_runtime_intent(plan.get("content", ""), routing_record)
            and not _phase_b_scope_has_runtime_substrate_file(changed_files)
        ):
            result["status"] = "error"
            result["step"] = "reentry_runtime_pre_push_scope"
            result["errors"] = [
                "Refusing to convert a runtime pre-push failure re-entry for an "
                "L4_STRUCTURAL implementation wave into a control-only commit-ready package. "
                "Resume Phase B with a runtime/test structural fix or preserve the failure as a blocker."
            ]
            return result
        effective_wave_class = _effective_phase_b_tracker_wave_class(
            wave_class,
            plan_content=plan.get("content", ""),
            changed_files=changed_files,
        )
        if effective_wave_class != wave_class:
            log(
                "Re-entry Phase B packaging class adjusted from "
                f"{wave_class} to {effective_wave_class} for planning-only scope"
            )
            wave_class = effective_wave_class
        (
            reentry_pre_supervisor_tracker_note,
            reentry_pre_supervisor_raw_founder_override_token,
            reentry_pre_supervisor_founder_override_token,
            reentry_tracker_note_modified,
            changed_files,
            reentry_tracker_sync_error,
        ) = _finalize_phase_b_pre_supervisor_tracker_note(
            repo_root,
            wave_id=wave_id,
            task_id=routing_record.get("task_id", "[EXECUTOR-SURFACES]"),
            wave_class=wave_class,
            target_gate_id=target_gate_id,
            plan_path=plan_path,
            plan_content=plan.get("content", ""),
            changed_files=changed_files,
            test_files=reentry_test_files,
            receipt_path=str(package_path.relative_to(repo_root)),
            bridge_status=reentry_pre_supervisor_bridge_status,
            reentry=True,
            founder_override=reentry_pre_supervisor_raw_founder_override_token,
            unblocks_wave_id=plan.get("unblocks_wave_id", ""),
            unblocks_runtime_blocker=plan.get("unblocks_runtime_blocker", ""),
            allowed_files=exact_stage_scope_files or None,
            launch_tracker_restore_session=launch_tracker_restore_session,
            packet_evidence_command=packet_evidence_command,
            routing_record=routing_record,
        )
        if reentry_tracker_sync_error is not None:
            _clear_state(repo_root)
            return {
                "status": "error",
                "step": "reentry_pre_supervisor_tracker_note",
                "errors": [reentry_tracker_sync_error],
            }
        finalized_tracker_note_text = reentry_pre_supervisor_tracker_note
        finalized_tracker_note_scope = list(changed_files)

        # Refresh ALL supervisor package truth for re-entry
        supervisor_package["wave_class"] = wave_class
        supervisor_package["changed_files"] = changed_files
        supervisor_package["fenced_files"] = _collect_fenced_dirty_files(repo_root, changed_files)
        supervisor_package["deferred_items"] = _collect_supervisor_deferred_items(
            changed_files,
            deferred_packet_path,
            repo_root=repo_root,
        )
        scope_items = [plan_path]
        for path in changed_files:
            if path.startswith("reports/l4_wave_indicators/") and path not in scope_items:
                scope_items.append(path)
        supervisor_package["scope_items"] = scope_items
        supervisor_package["bridge_status"] = reentry_pre_supervisor_bridge_status
        supervisor_package["evidence_handles"] = _collect_supervisor_evidence_handles(
            repo_root,
            wave_id,
        )
        supervisor_package["tracker_note_text"] = reentry_pre_supervisor_tracker_note
        supervisor_package["evidence_command"] = _tracker_evidence_command_value(
            reentry_pre_supervisor_tracker_note
        )
        # Refresh blocker acknowledgment (may have changed during re-entry)
        blocking_dir = repo_root / "reports" / "deferred" / "blocking"
        if blocking_dir.is_dir():
            supervisor_package["blocker_report_paths"] = sorted(
                str(p.relative_to(repo_root))
                for p in blocking_dir.iterdir()
                if p.is_file() and p.suffix == ".md" and p.name != "README.md"
            )
        if reentry_pre_supervisor_founder_override_token:
            supervisor_package["founder_override_token"] = reentry_pre_supervisor_founder_override_token
        else:
            supervisor_package.pop("founder_override_token", None)
        package_path.write_text(json.dumps(supervisor_package, indent=2) + "\n", encoding="utf-8")

        log("Re-running supervisor after bridge re-entry...")
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="pre_commit_supervisor_started",
                state="reentry_started",
                transition_key=_phase_b_transition_key(
                    str(package_path.relative_to(repo_root)),
                    "reentry_supervisor_started",
                ),
                summary="Pre-commit supervisor re-started after Phase B re-entry",
                artifact_paths={"supervisor_package": str(package_path.relative_to(repo_root))},
            )
        except Exception as exc:
            _clear_state(repo_root)
            return {
                "status": "error",
                "step": "phase_b_pager",
                "errors": [f"Phase B pager emission failed before re-entry supervisor: {exc}"],
            }
        supervisor_result = run_pre_commit_supervisor(
            repo_root, package_path, verbose=verbose, bus_dir=_active_bus_dir(),
        )
        hold = _supervisor_validation_hold(supervisor_result, "post_reentry_supervisor")
        if hold is not None:
            return hold
        supervisor_parsed = supervisor_result.get("parsed", {})
        decision = supervisor_parsed.get("decision")
        receipt_path = supervisor_result.get("receipt_path", "")
        result["pre_commit_decision"] = decision
        result["pre_commit_summary"] = _supervisor_reason_text(supervisor_parsed)
        log(f"Post-reentry supervisor decision: {decision}")
        if result.get("pre_commit_summary"):
            log(f"Post-reentry supervisor summary: {result['pre_commit_summary']}")
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="pre_commit_supervisor_completed",
                state=f"reentry_{decision or 'unknown'}",
                transition_key=_phase_b_transition_key(
                    str(receipt_path or package_path.relative_to(repo_root)),
                    f"reentry_supervisor_completed:{decision or 'unknown'}",
                ),
                summary=f"Pre-commit supervisor re-entry completed with {decision or 'unknown'}",
                artifact_paths={
                    "supervisor_package": str(package_path.relative_to(repo_root)),
                    "supervisor_receipt": str(receipt_path or ""),
                },
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"] = [f"Phase B pager emission failed after re-entry supervisor: {exc}"]
            _clear_state(repo_root)
            return result

        if decision == "NEEDS_PHASE_B":
            changed_files = _collect_wave_owned_files(
                repo_root,
                plan_path,
                plan_declared_files,
                implementer_changed or None,
                executor_created or None,
                baseline_wave_files or None,
            )
            changed_files = _collect_commit_bound_files(
                repo_root,
                changed_files,
                allowed_files=exact_stage_scope_files or None,
            )
            changed_files = _bridge_review_scope_files(changed_files)
            continuation = _continue_private_attr_supervisor_reentry("post_reentry_supervisor")
            if continuation is not None:
                return continuation
            result["status"] = "needs_phase_b"
            result["step"] = "post_reentry_supervisor"
            detail = result.get("pre_commit_summary", "")
            message = "Supervisor returned NEEDS_PHASE_B after reentry convergence. Manual intervention required."
            if detail:
                message += f" {detail}"
            result["detail"] = message
            result["reason"] = message
            result["resume_after"] = "needs_phase_b_reentry"
            result["errors"] = [message]
            result["changed_files"] = sorted(changed_files)
            result["bridge_scope_fingerprint"] = _bridge_scope_fingerprint(repo_root, changed_files)
            result["implementer_changed"] = sorted(implementer_changed)
            result["executor_created"] = sorted(executor_created)
            result["baseline_wave_files"] = sorted(baseline_wave_files)
            result["all_non_blocking"] = all_non_blocking
            result["finding_history"] = finding_history
            try:
                _emit_phase_b_hard_fail(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    state="needs_phase_b",
                    changed_files=changed_files,
                    summary=message,
                    reentry=True,
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"].append(
                    f"Phase B pager emission failed on re-entry NEEDS_PHASE_B: {exc}"
                )
                _clear_state(repo_root)
                return result
            _clear_state(repo_root)
            return result
        elif decision not in ("COMMIT_GO", "COMMIT_GO_HOLD_PUSH"):
            result["status"] = "supervisor_rejected"
            result["step"] = "post_reentry_supervisor"
            detail = result.get("pre_commit_summary", "")
            message = f"Post-reentry supervisor returned {decision}"
            if detail:
                message += f". {detail}"
            result["errors"] = [message]
            try:
                _emit_phase_b_event(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    event_type="phase_b_final_verdict",
                    state="reentry_supervisor_rejected",
                    transition_key=_phase_b_transition_key(
                        str(receipt_path or "post-reentry-supervisor"),
                        f"supervisor_rejected:{decision or 'unknown'}",
                    ),
                    summary=message,
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"].append(
                    f"Phase B pager emission failed on re-entry supervisor verdict: {exc}"
                )
            _clear_state(repo_root)
            return result

    elif decision not in ("COMMIT_GO", "COMMIT_GO_HOLD_PUSH"):
        result["status"] = "supervisor_rejected"
        result["step"] = "pre_commit_supervisor"
        detail = result.get("pre_commit_summary", "")
        message = f"Supervisor returned {decision}, not COMMIT_GO"
        if detail:
            message += f". {detail}"
        result["errors"] = [message]
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="phase_b_final_verdict",
                state="supervisor_rejected",
                transition_key=_phase_b_transition_key(
                    str(receipt_path or "pre-commit-supervisor"),
                    f"supervisor_rejected:{decision or 'unknown'}",
                ),
                summary=message,
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"].append(
                f"Phase B pager emission failed on supervisor verdict: {exc}"
            )
        _clear_state(repo_root)
        return result

    # Step 8: Prepare commit handoff with explicit receipt path
    #
    # ONE GO: a supervisor go stands for the index it reviewed.  When this
    # pass's go receipt still covers the present index, hand over with that
    # receipt: no further review runs and the index stays untouched, so the
    # packet keeps the pre-supervisor status line it was reviewed with (it is
    # not completed, so it stays routable to commit_executor, which gives it
    # the final status before its first review).
    #
    # Otherwise (receipt unreadable, without a staged hash, or for another
    # index) refresh the packet status as before.  COMMIT_GO means the package
    # is implemented and must remain routable to commit_executor; dispatcher
    # intentionally rejects COMPLETED packets.  The status mutation is itself
    # part of the commit-bound packet.  Stage it and rerun the supervisor
    # before writing the handoff so the receipt's staged_sha authorizes the
    # exact index commit_executor will receive.
    if not plan_path.startswith("<") and not go_receipt_covers_index(
        repo_root, receipt_path, decision,
    ):
        update_plan_packet_status(
            repo_root, plan_path, "IMPLEMENTED - PIPELINE REPAIR PENDING COMMIT",
        )
        if plan_path not in changed_files:
            changed_files.append(plan_path)
            changed_files = sorted(set(changed_files))
        status_staged, status_stage_detail = _stage_files_for_pipeline(repo_root, [plan_path])
        if not status_staged:
            return {
                "status": "error",
                "step": "commit_handoff_packet_status_stage",
                "stderr": status_stage_detail,
                "errors": [
                    "Failed to stage final Phase B packet status before commit handoff",
                    status_stage_detail,
                ],
            }
        pre_status_refresh_scope = list(changed_files)
        changed_files = _collect_wave_owned_files(
            repo_root,
            plan_path,
            plan_declared_files,
            implementer_changed or None,
            executor_created or None,
            baseline_wave_files or None,
        )
        changed_files = _collect_commit_bound_files(
            repo_root,
            changed_files,
            allowed_files=exact_stage_scope_files or None,
        )
        changed_files = sorted({*pre_status_refresh_scope, *changed_files})
        changed_files = _phase_b_pre_supervisor_note_scope(changed_files)
        scope_items = [plan_path]
        for path in changed_files:
            if path.startswith("reports/l4_wave_indicators/") and path not in scope_items:
                scope_items.append(path)
        supervisor_package["changed_files"] = changed_files
        supervisor_package["fenced_files"] = _collect_fenced_dirty_files(repo_root, changed_files)
        supervisor_package["scope_items"] = scope_items
        supervisor_package["deferred_items"] = _collect_supervisor_deferred_items(
            changed_files,
            deferred_packet_path,
            repo_root=repo_root,
        )
        supervisor_package["evidence_handles"] = _collect_supervisor_evidence_handles(
            repo_root,
            wave_id,
        )
        package_path.write_text(json.dumps(supervisor_package, indent=2) + "\n", encoding="utf-8")

        # Preserve the original prepared evidence and advance authority in a
        # separate producer checkpoint before the fallible terminal review.
        prepared = _load_state(repo_root) or {}
        if (prepared.get("completed_step") == "private_attr_remediation_prepared_pending_review"
                and _candidate_authority_required_from_routing_record(routing_record)
                and routing_record.get("native_stub_packet_contract")):
            try:
                authority = commit_ready_resume_authority(repo_root)
                checkpoint = agent_bus_path(repo_root, _active_bus_dir(), "meta", "phase_b_commit_ready_checkpoint.json")
                with checkpoint.open("x", encoding="utf-8") as handle:
                    json.dump(authority, handle, indent=2, sort_keys=True)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except (PhaseBExecutorError, OSError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error) as exc:
                return {"status": "error", "step": "commit_ready_checkpoint", "errors": [str(exc)]}

        log("Re-running supervisor after commit-ready packet status refresh...")
        # Prepared private reviews retain their dedicated interruption/review
        # authority. Only the ordinary completed native lane gains this seal.
        if (approved_private_attr_state is None
                and prepared.get("completed_step") not in PRIVATE_ATTR_PREPARED_STEPS
                and isinstance(routing_record.get("native_stub_packet_contract"), dict)
                and routing_record["native_stub_packet_contract"].get("required") is True):
            try:
                native_status_refresh_owner = _load_state(repo_root)
                if (not native_status_refresh_owner
                        or native_status_refresh_owner.get("plan_path") != plan_path
                        or native_status_refresh_owner.get("wave_id") != wave_id
                        or native_status_refresh_owner.get("completed_step") not in {"bridge_converged", "needs_phase_b_reentry"}
                        or _validate_resumable_state_shape(_state_file_path(repo_root), native_status_refresh_owner) is not None):
                    raise PhaseBExecutorError("Native status supervisor requires a completed checkpoint owner")
                native_status_refresh_candidate = _native_status_refresh_candidate(
                    repo_root, changed_files, routing_record, wave_id,
                )
            except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
                return {"status": "error", "step": "native_supervisor_reentry", "errors": [str(exc)]}
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="pre_commit_supervisor_started",
                state="commit_ready_status_refresh_started",
                transition_key=_phase_b_transition_key(
                    str(package_path.relative_to(repo_root)),
                    "commit_ready_status_refresh_started",
                ),
                summary="Pre-commit supervisor re-started after commit-ready packet status refresh",
                artifact_paths={"supervisor_package": str(package_path.relative_to(repo_root))},
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"] = [
                f"Phase B pager emission failed before commit-ready status supervisor: {exc}"
            ]
            _clear_state(repo_root)
            return result
        supervisor_result = run_pre_commit_supervisor(
            repo_root, package_path, verbose=verbose, bus_dir=_active_bus_dir(),
        )
        hold = _supervisor_validation_hold(supervisor_result, "commit_ready_status_supervisor")
        if hold is not None:
            return hold
        supervisor_parsed = supervisor_result.get("parsed", {})
        decision = supervisor_parsed.get("decision")
        receipt_path = supervisor_result.get("receipt_path", "")
        result["pre_commit_decision"] = decision
        result["pre_commit_summary"] = _supervisor_reason_text(supervisor_parsed)
        log(f"Commit-ready status supervisor decision: {decision}, receipt: {receipt_path}")
        if result.get("pre_commit_summary"):
            log(f"Commit-ready status supervisor summary: {result['pre_commit_summary']}")
        try:
            _emit_phase_b_event(
                repo_root,
                routing_record=routing_record,
                plan=plan,
                plan_path=plan_path,
                event_type="pre_commit_supervisor_completed",
                state=f"commit_ready_status_refresh_{decision or 'unknown'}",
                transition_key=_phase_b_transition_key(
                    str(receipt_path or package_path.relative_to(repo_root)),
                    f"commit_ready_status_refresh_completed:{decision or 'unknown'}",
                ),
                summary=(
                    "Pre-commit supervisor commit-ready status refresh completed "
                    f"with {decision or 'unknown'}"
                ),
                artifact_paths={
                    "supervisor_package": str(package_path.relative_to(repo_root)),
                    "supervisor_receipt": str(receipt_path or ""),
                },
            )
        except Exception as exc:
            result["status"] = "error"
            result["step"] = "phase_b_pager"
            result["errors"] = [
                f"Phase B pager emission failed after commit-ready status supervisor: {exc}"
            ]
            _clear_state(repo_root)
            return result
        if decision == "NEEDS_PHASE_B":
            changed_files = _bridge_review_scope_files(changed_files)
            continuation = _continue_private_attr_supervisor_reentry("commit_ready_status_supervisor")
            if continuation is not None:
                return continuation
            message = (
                "Supervisor returned NEEDS_PHASE_B after commit-ready packet "
                "status refresh. Manual intervention required."
            )
            detail = result.get("pre_commit_summary", "")
            if detail:
                message += f" {detail}"
            result["status"] = "needs_phase_b"
            result["step"] = "commit_ready_status_supervisor"
            result["detail"] = message
            result["reason"] = message
            result["resume_after"] = "commit_ready_status_supervisor"
            result["errors"] = [message]
            result["changed_files"] = sorted(changed_files)
            result["bridge_scope_fingerprint"] = _bridge_scope_fingerprint(repo_root, changed_files)
            result["implementer_changed"] = sorted(implementer_changed)
            result["executor_created"] = sorted(executor_created)
            result["baseline_wave_files"] = sorted(baseline_wave_files)
            result["all_non_blocking"] = all_non_blocking
            result["finding_history"] = finding_history
            try:
                _emit_phase_b_hard_fail(
                    repo_root,
                    routing_record=routing_record,
                    plan=plan,
                    plan_path=plan_path,
                    state="needs_phase_b",
                    changed_files=changed_files,
                    summary=message,
                    reentry=bool("reentry_converged" in locals() and locals()["reentry_converged"]),
                )
            except Exception as exc:
                result["status"] = "error"
                result["step"] = "phase_b_pager"
                result["errors"].append(
                    f"Phase B pager emission failed on commit-ready status NEEDS_PHASE_B: {exc}"
                )
            _clear_state(repo_root)
            return result
        if decision not in ("COMMIT_GO", "COMMIT_GO_HOLD_PUSH"):
            result["status"] = "supervisor_rejected"
            result["step"] = "commit_ready_status_supervisor"
            detail = result.get("pre_commit_summary", "")
            message = f"Commit-ready status supervisor returned {decision}"
            if detail:
                message += f". {detail}"
            result["errors"] = [message]
            _clear_state(repo_root)
            return result

    # FAIL CLOSED if receipt_path is empty — supervisor must provide a valid path
    if not receipt_path or not receipt_path.strip():
        return {
            "status": "error",
            "step": "commit_handoff",
            "errors": ["Supervisor returned empty receipt_path — cannot produce commit_ready handoff. Fail closed."],
        }

    # Scope to wave-owned files only — do not sweep all dirty files
    if exact_stage_scope_files:
        reconciled_ok, reconciled_detail = _unstage_out_of_exact_scope(
            repo_root,
            exact_stage_scope_files,
        )
        if not reconciled_ok:
            return {
                "status": "error",
                "step": "commit_handoff_stage_scope_reconcile",
                "stderr": reconciled_detail,
                "errors": [
                    "Failed to reconcile exact staged scope before commit handoff",
                    reconciled_detail,
                ],
            }
    pre_handoff_scope = list(changed_files)
    wave_owned_files = _collect_wave_owned_files(
        repo_root,
        plan_path,
        plan_declared_files,
        implementer_changed or None,
        executor_created or None,
        baseline_wave_files or None,
    )
    wave_owned_files = _collect_commit_bound_files(
        repo_root,
        wave_owned_files,
        allowed_files=exact_stage_scope_files or None,
    )
    wave_owned_files = sorted({*pre_handoff_scope, *wave_owned_files})
    wave_owned_files = _phase_b_pre_supervisor_note_scope(wave_owned_files)
    if not wave_owned_files:
        return {
            "status": "error",
            "step": "commit_handoff",
            "errors": ["files_to_stage is empty — cannot produce a commit_ready handoff with no files"],
        }
    handoff_deferred_items = _collect_supervisor_deferred_items(
        wave_owned_files,
        deferred_packet_path,
        repo_root=repo_root,
    )
    handoff_files_to_stage, handoff_staged_deletions = _split_commit_handoff_stage_files(
        repo_root,
        wave_id,
        wave_owned_files,
    )
    if not handoff_files_to_stage:
        return {
            "status": "error",
            "step": "commit_handoff",
            "errors": [
                "files_to_stage is empty after staged-deletion reconciliation - "
                "cannot produce a commit_ready handoff with no add-able files"
            ],
        }
    handoff_bridge_status = _build_effective_bridge_status(
        repo_root,
        wave_id,
        plan_path,
        result.get("bridge_rounds", 0),
        reentry=bool("reentry_converged" in locals() and locals()["reentry_converged"]),
    )
    handoff_test_files = locals().get("reentry_test_files") or locals().get("final_test_files") or []
    if launch_tracker_restore_session is not None:
        try:
            authoritative_tracker_note_text = _restored_launch_tracker_note_text(
                repo_root,
                launch_tracker_restore_session,
                wave_id=wave_id,
            )
        except LaunchTrackerRestoreError as exc:
            result["status"] = "error"
            result["step"] = "commit_handoff_tracker_note"
            result["authority_error"] = exc.authority_error
            result["errors"] = [str(exc)]
            _clear_state(repo_root)
            return result
        if finalized_tracker_note_text != authoritative_tracker_note_text:
            result["status"] = "error"
            result["step"] = "commit_handoff_tracker_note"
            result["authority_error"] = "drifted"
            result["errors"] = [
                "finalized tracker note no longer matches restored launcher authority"
            ]
            _clear_state(repo_root)
            return result
        if supervisor_package.get("tracker_note_text") != authoritative_tracker_note_text:
            result["status"] = "error"
            result["step"] = "commit_handoff_tracker_note"
            result["authority_error"] = "drifted"
            result["errors"] = [
                "supervisor package tracker note no longer matches restored launcher authority"
            ]
            _clear_state(repo_root)
            return result
        if finalized_tracker_note_scope != wave_owned_files:
            result["status"] = "error"
            result["step"] = "commit_handoff_tracker_note_scope"
            result["authority_error"] = "drifted"
            result["errors"] = [
                "final commit handoff scope drifted after restored launcher tracker verification"
            ]
            _clear_state(repo_root)
            return result
        handoff_tracker_verify_error = _verify_phase_b_pre_supervisor_tracker_note(
            repo_root,
            wave_id=wave_id,
            expected_note_text=authoritative_tracker_note_text,
            changed_files=wave_owned_files,
        )
        if handoff_tracker_verify_error is not None:
            result["status"] = "error"
            result["step"] = "commit_handoff_tracker_note"
            result["authority_error"] = "drifted"
            result["errors"] = [handoff_tracker_verify_error]
            _clear_state(repo_root)
            return result
        tracker_note_text = authoritative_tracker_note_text
    else:
        try:
            tracker_note_text = build_phase_b_tracker_note(
                wave_id=wave_id,
                task_id=routing_record.get("task_id", "[EXECUTOR-SURFACES]"),
                wave_class=wave_class,
                target_gate_id=target_gate_id,
                plan_path=plan_path,
                plan_content=plan.get("content", ""),
                changed_files=wave_owned_files,
                test_files=handoff_test_files,
                receipt_path=receipt_path,
                bridge_rounds=_bridge_rounds_for_tracker_note(handoff_bridge_status),
                reentry=bool("reentry_converged" in locals() and locals()["reentry_converged"]),
                founder_override=plan.get("founder_override", ""),
                unblocks_wave_id=plan.get("unblocks_wave_id", ""),
                unblocks_runtime_blocker=plan.get("unblocks_runtime_blocker", ""),
                packet_evidence_command=packet_evidence_command,
                repo_root=repo_root,
                routing_record=routing_record,
            )
        except PhaseBExecutorError as exc:
            result["status"] = "error"
            result["step"] = "commit_handoff_tracker_note"
            result["errors"] = [str(exc)]
            return result
    handoff_scope_items = list(dict.fromkeys([plan_path, *handoff_staged_deletions]))
    log(
        "Preparing commit handoff "
        f"({len(wave_owned_files)} wave-owned files; {len(handoff_files_to_stage)} stage paths)..."
    )
    commit_target_branch: str | None = None
    commit_branch_prefix = "jabramsja"
    (
        routed_branch_prefix,
        routed_target_branch,
        routed_target_branch_error,
    ) = _launch_target_branch_authority_from_routing_record(
        routing_record,
        wave_id=wave_id,
    )
    if routed_target_branch_error is not None:
        result["status"] = "error"
        result["step"] = "commit_target_branch_authority"
        result["errors"] = [routed_target_branch_error]
        _clear_state(repo_root)
        return result
    if routed_target_branch:
        commit_branch_prefix = routed_branch_prefix
        commit_target_branch = routed_target_branch
    else:
        branch_result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
        )
        if branch_result.returncode == 0:
            observed_branch = branch_result.stdout.strip()
            if "/" in observed_branch and observed_branch not in ("dev", "main", "master", "HEAD"):
                observed_branch_prefix = observed_branch.split("/", 1)[0].strip() or "jabramsja"
                preserved_target_branch = _phase_b_target_branch_for_current_worktree(
                    observed_branch,
                    wave_id=wave_id,
                    wave_class=wave_class,
                    plan_content=str(plan.get("content") or ""),
                    branch_prefix=observed_branch_prefix,
                )
                if preserved_target_branch:
                    commit_branch_prefix = observed_branch_prefix
                    commit_target_branch = preserved_target_branch
    handoff_path = prepare_commit_handoff(
        repo_root,
        wave_id=wave_id,
        task_id=routing_record.get("task_id", "[EXECUTOR-SURFACES]"),
        wave_class=wave_class,
        target_gate_id=target_gate_id,
        branch_prefix=commit_branch_prefix,
        target_branch=commit_target_branch or None,
        tracker_note_text=tracker_note_text,
        fixes_implemented=["Phase B implementation per locked plan"],
        files_to_stage=handoff_files_to_stage,
        pre_commit_receipt_path=receipt_path,
        commit_message=f"feat: Phase B implementation for {wave_id}\n\nCo-Authored-By: Codex GPT-5.5 xhigh <noreply@openai.com>",
        pr_title=f"feat: Phase B - {wave_id}",
        pr_body=f"## Summary\nPhase B implementation per locked plan at {plan_path}",
        tracked_packet=plan_path if not plan_path.startswith("<") else None,
        supervisor_lane="hooks/agents/bridge control-surface",
        deferred_items=handoff_deferred_items,
        bridge_status=handoff_bridge_status,
        scope_items=handoff_scope_items,
        evidence_handles={"indicator": f"reports/l4_wave_indicators/{wave_id}.json"},
        pager_route=str(routing_record.get("pager_route") or "").strip() or None,
        bus_dir=_active_bus_dir(),
    )
    result["status"] = "commit_ready"
    result["handoff_path"] = str(handoff_path)
    result["pre_commit_decision"] = decision
    result["receipt_path"] = receipt_path
    try:
        _emit_phase_b_event(
            repo_root,
            routing_record=routing_record,
            plan=plan,
            plan_path=plan_path,
            event_type="phase_b_final_verdict",
            state=str(decision or "commit_ready"),
            transition_key=_phase_b_transition_key(str(receipt_path), "phase_b_final_verdict"),
            summary=f"Phase B final verdict {decision or 'COMMIT_GO'}",
            artifact_paths={
                "handoff": str(handoff_path),
                "supervisor_receipt": str(receipt_path),
            },
        )
        _emit_phase_b_event(
            repo_root,
            routing_record=routing_record,
            plan=plan,
            plan_path=plan_path,
            event_type="commit_ready",
            state="commit_ready",
            transition_key=_phase_b_transition_key(str(receipt_path or result.get("bridge_job_id") or ""), "commit_ready"),
            summary="Phase B reached commit_ready",
            artifact_paths={
                "handoff": str(handoff_path),
                "supervisor_receipt": str(receipt_path),
            },
        )
    except Exception as exc:
        result["status"] = "error"
        result["step"] = "phase_b_pager"
        result["errors"] = [f"Phase B pager emission failed at commit_ready: {exc}"]
        _clear_state(repo_root)
        return result
    # The terminal handoff consumes finalized ownership, never an in-flight actor.
    _clear_state(repo_root, terminal_success=True)
    log(f"Handoff written: {handoff_path}")
    return result


def implementer_failure_blocks_recovery(
    repo_root: Path, result: dict[str, Any], *, bus_dir: str | Path | None = None,
) -> bool:
    """Read selected-bus ownership for refusal only, including non-JSON exits."""
    if result.get("status") in ("success", "ready", "commit_ready", "continue_phase_b"):
        return False
    if result.get("step") in ("implementer_mutation", "implementer_finalize"):
        return True
    if result.get("step") == "load_state" and result.get("state_error") == "implementer_mutation":
        return True
    try:
        path = agent_bus_path(repo_root, bus_dir, "executors", STATE_FILE_NAME)
    except ExecutorCommonError:
        return False
    try:
        state = json.loads(path.read_bytes())
    except FileNotFoundError:
        return False
    except (OSError, ValueError, UnicodeError):
        # A torn/unreadable ownership container is never permission to retry.
        return True
    if not isinstance(state, dict):
        return True
    mutation = state.get("implementer_mutation")
    if state.get("completed_step") == "implementer_mutation" or any(key in state for key in IMPLEMENTER_MUTATION_CARRY_FIELDS):
        return not (
            isinstance(mutation, dict) and mutation.get("state") == "FAILED"
            and _implementer_mutation_issue(state) is None
        )
    return False


def _has_reentry_private_attr_checkpoint(state: dict[str, Any]) -> bool:
    """Recognize explicit private-reentry ownership for preservation only."""
    if (
        "reentry_private_attr_review" in state
        or "supervisor_reentry_identity" in state or "supervisor_reentry_sha256" in state
        or str(state.get("completed_step", "")).startswith("reentry_private_attr_")
    ):
        return True
    # A failed gate actor may still carry a completed findings-driven correction.
    # Preserve that earlier success without changing initial/private FAILED policy.
    context = state.get("implementer_mutation_context")
    checkpoint = context.get("checkpoint") if isinstance(context, dict) else None
    correction = checkpoint.get("bridge_fix_mutation_context") if isinstance(checkpoint, dict) else None
    source = correction.get("checkpoint") if isinstance(correction, dict) else None
    return (
        state.get("completed_step") == "implementer_mutation"
        and isinstance(source, dict) and "reentry_private_attr_review" in source
    )


def ordinary_bridge_fix_failure_blocks_recovery(
    repo_root: Path,
    result: dict[str, Any],
    *,
    bus_dir: str | Path | None = None,
) -> bool:
    """Shared native CLI/dispatcher refusal contract for ordinary outcomes."""
    if implementer_failure_blocks_recovery(repo_root, result, bus_dir=bus_dir):
        return True
    if result.get("status") in ("error", "failed", "timeout", "needs_phase_b"):
        try:
            state = json.loads(agent_bus_path(repo_root, bus_dir, "executors", STATE_FILE_NAME).read_bytes())
        except (OSError, ValueError, UnicodeError, ExecutorCommonError):
            state = None
        if isinstance(state, dict) and _has_reentry_private_attr_checkpoint(state):
            # The owed reentry-private review/guard is still authoritative on
            # failure or interruption, including a child without result JSON.
            return True
    if result.get("status") != "error":
        return False
    step = result.get("step")
    if step in (
        "bridge_fix_authority", "bridge_fix_mutation",
        "bridge_fix_finalize", "bridge_fix_finalize_pytest",
        "private_attr_supervisor_reentry",
    ):
        return True
    if step == "load_state" and result.get("state_error") in (
        "bridge_fix_authority", "bridge_fix_mutation",
    ):
        return True
    # These errors are shared with other lifecycles. Only an outstanding
    # ordinary checkpoint makes them protected here. In particular, explicit
    # implementer_bridge_fix failures keep their original recovery semantics.
    if step not in (
        "load_state", "load_plan", "load_routing_record", "validate_inputs", "phase_b_pager",
    ):
        return False
    try:
        state = json.loads(agent_bus_path(
            repo_root, bus_dir, "executors", STATE_FILE_NAME,
        ).read_bytes())
    except (OSError, ValueError, UnicodeError, ExecutorCommonError):
        return False
    # Incomplete checkpoint fields can still identify ownership for refusal.
    # This read neither grants replay authority nor adopts live plan bytes.
    if not isinstance(state, dict):
        return False
    completed_step = state.get("completed_step")
    if completed_step == "bridge_fix_pending":
        return True
    # Finalization hands the same ordinary checkpoint to the later invocation.
    # Shared pre-actor errors must retain that success too. Once a separately
    # owned lifecycle writes its checkpoint, a carried old outcome grants no
    # protection from that lifecycle's existing recovery behavior.
    mutation = state.get("bridge_fix_mutation")
    return (
        isinstance(mutation, dict)
        and mutation.get("state") == "SUCCESS_PENDING_FINALIZE"
        and isinstance(completed_step, str)
        and (completed_step == "bridge_converged" or re.fullmatch(r"bridge_round_[1-9][0-9]*", completed_step) is not None)
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Phase B executor: implement locked plan through bridge convergence",
    )
    parser.add_argument(
        "--plan",
        type=str,
        default=None,
        help="Path to locked plan packet (relative to repo root). "
             "If omitted, derives bounded context from routing record.",
    )
    parser.add_argument(
        "--routing-record",
        type=str,
        help="Routing record JSON string (from dispatcher)",
    )
    parser.add_argument(
        "--max-rounds",
        type=int,
        default=10,
        help="Max bridge convergence rounds (default: 10)",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON",
    )
    parser.add_argument(
        "--task-id",
        type=str,
        default=None,
        help="TASKS.md task ID (e.g., '[NEXT-CODEX-POST-REDTEAM]'). "
             "Overrides routing record task_id. Required for --bootstrap-exception "
             "when routing record has no task_id.",
    )
    parser.add_argument(
        "--bootstrap-exception",
        action="store_true",
        dest="bootstrap_exception",
        help="BOOTSTRAP_PHASE_B_EXCEPTION: override routing/validation when "
             "the wave modifies executor/implementer surfaces themselves. "
             "Not a generic bypass — see CLAUDE.md.",
    )
    parser.add_argument(
        "--dispatcher-owned-recovery",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--bus-dir",
        default=None,
        help="Active repo-root agent bus (.agent_bus or .agent_bus-<id>)",
    )
    # Keep --force as hidden alias for backward compatibility in tests
    parser.add_argument(
        "--force",
        action="store_true",
        dest="bootstrap_exception",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()

    try:
        repo_root = Path(subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True,
        ).stdout.strip())
    except subprocess.CalledProcessError:
        print("[error] Not in a git repository", file=sys.stderr)
        return 1

    routing_record_override = None
    if args.routing_record:
        try:
            routing_record_override = json.loads(args.routing_record)
        except json.JSONDecodeError as exc:
            print(json.dumps({
                "status": "error",
                "step": "parse_routing_record",
                "errors": [f"--routing-record is not valid JSON: {exc}"],
            }, indent=2) if args.json else f"[phase-b] Error: --routing-record is not valid JSON: {exc}")
            return 1
        if not isinstance(routing_record_override, dict):
            print(json.dumps({
                "status": "error",
                "step": "parse_routing_record",
                "errors": ["--routing-record must decode to a JSON object"],
            }, indent=2) if args.json else "[phase-b] Error: --routing-record must decode to a JSON object")
            return 1

    # Inject task_id into routing record override if provided via CLI.
    # Merge into existing override (if any) rather than replacing it,
    # so --task-id works both with and without --routing-record.
    if args.task_id:
        if routing_record_override is not None:
            routing_record_override["task_id"] = args.task_id
        else:
            # No full override — pass task_id for post-load merge in run_phase_b
            routing_record_override = {"_merge_task_id": args.task_id}

    result = run_phase_b(
        repo_root, args.plan,
        max_bridge_rounds=args.max_rounds,
        verbose=args.verbose,
        force=args.bootstrap_exception,
        routing_record_override=routing_record_override,
        bus_dir=args.bus_dir,
    )

    protected_ordinary_failure = ordinary_bridge_fix_failure_blocks_recovery(
        repo_root, result, bus_dir=args.bus_dir,
    )
    if protected_ordinary_failure and isinstance(result.get("state_path"), Path):
        # Preserve native JSON error output for rejected ordinary checkpoints.
        result = {**result, "state_path": str(result["state_path"])}

    if (
        result.get("status") not in ("success", "ready", "commit_ready", "continue_phase_b")
        and result.get("status") != "validation_budget_hold"
        and result.get("validation_budget_hold") is not True
        and not args.dispatcher_owned_recovery
        and not protected_ordinary_failure
    ):
        try:
            from recovery_gate import attempt_recovery
        except ImportError:
            _rg_path = SCRIPT_DIR / "recovery_gate.py"
            import importlib.util as _rg_ilu
            _rg_spec = _rg_ilu.spec_from_file_location("recovery_gate", str(_rg_path))
            _rg_mod = _rg_ilu.module_from_spec(_rg_spec)
            assert _rg_spec.loader is not None
            _rg_spec.loader.exec_module(_rg_mod)
            attempt_recovery = _rg_mod.attempt_recovery
        try:
            recovery_wave = str(
                result.get("wave_id")
                or (routing_record_override or {}).get("wave_name", "")
                or (routing_record_override or {}).get("wave_id", "")
                or (Path(args.plan).stem if args.plan else "wave-unknown")
            ).strip() or "wave-unknown"
            recovery = attempt_recovery(
                repo_root,
                result,
                normalize_wave_id(recovery_wave),
                bus_dir=args.bus_dir,
            )
            result["recovery"] = recovery
        except Exception as exc:
            if args.verbose or not args.json:
                print(f"[phase-b] Recovery gate unavailable in standalone: {exc}")

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"[phase-b] Status: {result.get('status')}")
        if result.get("errors"):
            for e in result["errors"]:
                print(f"[phase-b] Error: {e}")
        if result.get("recovery"):
            recovery = result["recovery"]
            print(f"[phase-b] Recovery: class={recovery.get('failure_class')} "
                  f"tier={recovery.get('tier')} recovered={recovery.get('recovered')}")

    if result.get("recovery", {}).get("recovered"):
        return 0
    return 0 if result.get("status") in ("success", "ready", "commit_ready", "continue_phase_b") else 1


if __name__ == "__main__":
    sys.exit(main())
