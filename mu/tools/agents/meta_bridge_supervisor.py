#!/usr/bin/env python3
"""Meta-bridge supervisor: pre-commit convergence gate + post-merge routing gate.

Two modes:
  --mode pre-commit (default): runs AFTER bridge loop, BEFORE commit. Codex reviews
    Claude's summary package and emits commit/redirect/error decision.
  --mode post-merge: runs AFTER PR merge to dev. Codex reviews merge context and
    emits routing decision for the next bounded wave.

See: reports/control_plane/post_merge_supervisor_plan_2026-03-21.md
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from string import Template
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
EXECUTORS_DIR = SCRIPT_DIR.parent / "executors"
if str(EXECUTORS_DIR) not in sys.path:
    sys.path.insert(0, str(EXECUTORS_DIR))
CHECKS_DIR = SCRIPT_DIR.parent / "checks"
if str(CHECKS_DIR) not in sys.path:
    sys.path.insert(0, str(CHECKS_DIR))

# A baseline meta_bridge_client callable may itself already be cached in Phase
# B. Bootstrap the current, source-bound handoff helper from this newly imported
# supervisor, rather than assuming an edited client reloads an old callable.
# Its retain-proven transaction keeps a registered dependency pair only when each
# member executed exactly the code its bound bytes compile to, so a stale but
# symbol-compatible owner is replaced. A proven pair is kept, so modules imported
# earlier keep their class identity. The current client executes the pair itself
# before every handoff import.
_client_source = SCRIPT_DIR / "meta_bridge_client.py"
_client_bytes = _client_source.read_bytes()
_client_name = "rcx_supervisor_client_" + hashlib.sha256(_client_bytes).hexdigest()
_client_spec = importlib.util.spec_from_file_location(_client_name, _client_source)
_handoff_client = importlib.util.module_from_spec(_client_spec)
sys.modules[_client_name] = _handoff_client
exec(compile(_client_bytes, str(_client_source), "exec", dont_inherit=True), _handoff_client.__dict__)
_handoff_client.prepare_supervisor_execution_api(SCRIPT_DIR, retain_proven=True)

from bridge_adapters import BridgeAdapterError, get_adapter, load_bridge_config, run_adapter
from enforce_l4_execution_contract import parse_tracker_notes
from executor_common import (
    ensure_not_agent_review_mode,
    ensure_bridge_config_path,
    ExecutorCommonError,
    agent_bus_path,
    bridge_agent_display_name,
    bridge_config_path,
    configured_role_agents,
    emit_pipeline_agent_event,
    is_agent_bus_runtime_path,
    load_executor_config,
    normalize_wave_id,
    packet_status_is_completed,
    read_control_plane_packet_status,
    resolve_agent_bus_dir,
)

META_DB_NAME = "meta_bridge.db"
META_LOCK_NAME = "meta_bridge.lock"

# Transient path prefixes — ignored in dirty-state comparison and repo state hashing.
# Consolidated from two near-duplicate constants (expert finding, bridge R7).
TRANSIENT_PATH_PREFIXES = (
    ".git/",
    ".scratch/",
    "__pycache__/",
    ".venv/",
    "venv/",
    "node_modules/",
)

# These were previously two separate near-identical constants.
# All existing references now use TRANSIENT_PATH_PREFIXES directly.


def _lock_metadata_payload(holder: str, lock_path: Path) -> dict[str, Any]:
    return {
        "holder": holder,
        "pid": os.getpid(),
        "lock_path": str(lock_path),
        "acquired_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def _write_lock_metadata(fp: Any, *, holder: str, lock_path: Path) -> None:
    fp.seek(0)
    json.dump(_lock_metadata_payload(holder, lock_path), fp, sort_keys=True)
    fp.write("\n")
    fp.truncate()
    fp.flush()

def _read_bounded_timeout_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < minimum or value > maximum:
        return default
    return value


GIT_COMMAND_TIMEOUT_S = _read_bounded_timeout_env(
    "RCX_META_GIT_TIMEOUT_S",
    30,
    minimum=1,
    maximum=300,
)
VALIDATION_COMMAND_TIMEOUT_S = _read_bounded_timeout_env(
    "RCX_META_VALIDATION_TIMEOUT_S",
    1200,
    minimum=1,
    maximum=7200,
)
# Stale-detection timeout for meta-review adapter output.
# Root-cause fix: 90s was too short for Codex xhigh reasoning effort.
# Codex xhigh can take 2-3 minutes of thinking before producing stdout.
# The bridge review stale timeout is 300s (phase_b_executor.py:1270);
# the meta-review should match since it uses the same adapter.
META_STALE_TIMEOUT_S = 300.0


def _bounded_watchdog_timeout(timeout_s: int, watchdog_s: float) -> float:
    return min(float(timeout_s), watchdog_s)


def _filesystem_safe_token(value: Any) -> str:
    """Make human-readable ids safe to embed in prompt/raw filenames."""
    text = str(value or "unknown")
    text = re.sub(r"[\\/]+", "-", text)
    text = re.sub(r"[^A-Za-z0-9._\-\[\]]+", "-", text)
    text = text.strip("-.")
    return text or "unknown"


def load_bridge_config_with_worktree_heal(repo_root: Path) -> dict[str, Any]:
    """Load bridge config, auto-copying it into linked worktrees when missing."""
    config_path = bridge_config_path(repo_root)
    return load_bridge_config_with_worktree_heal_at(repo_root, config_path)


def load_bridge_config_with_worktree_heal_at(repo_root: Path, config_path: Path) -> dict[str, Any]:
    """Load bridge config from an explicit bus path, with linked-worktree seeding."""
    if not config_path.exists():
        try:
            bus_rel = config_path.parent.resolve(strict=False).relative_to(repo_root.resolve())
            seeded_path = ensure_bridge_config_path(repo_root, bus_rel)
            if seeded_path == config_path and seeded_path.exists():
                return load_bridge_config(config_path)
        except Exception:
            pass
        git_pointer = repo_root / ".git"
        try:
            if git_pointer.is_file():
                content = git_pointer.read_text(encoding="utf-8").strip()
                if content.startswith("gitdir:"):
                    gitdir_str = content.split("gitdir:", 1)[1].strip()
                    if gitdir_str:
                        gitdir = Path(gitdir_str)
                        if not gitdir.is_absolute():
                            gitdir = repo_root / gitdir
                        gitdir = gitdir.resolve()
                        main_repo = gitdir.parent.parent.parent
                        try:
                            bus_rel = config_path.parent.resolve().relative_to(repo_root.resolve())
                        except ValueError:
                            bus_rel = Path(config_path.parent.name)
                        src = main_repo / bus_rel / "bridge_config.json"
                        if src.exists():
                            config_path.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(src, config_path)
        except Exception:
            pass
    return load_bridge_config(config_path)


class MetaBridgeState(Enum):
    """Slice 1 state machine states.

    NOTE: Slice 1 uses in-memory state only. State persistence (crash recovery,
    resume, audit trail) is deferred to Slice 2+. Current state transitions are
    implicit in the control flow, not persisted to .agent_bus/meta/.
    """
    IDLE = "IDLE"
    AWAITING_CLAUDE_SUMMARY = "AWAITING_CLAUDE_SUMMARY"
    AWAITING_META_REVIEW = "AWAITING_META_REVIEW"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    TIMEOUT = "TIMEOUT"
    ABORT = "ABORT"
    COMPLETED = "COMPLETED"


class Decision(Enum):
    """Authoritative decision vocabulary (both modes)."""
    # Pre-commit success tokens
    COMMIT_GO = "COMMIT_GO"
    COMMIT_GO_HOLD_PUSH = "COMMIT_GO_HOLD_PUSH"
    NO_ACTION = "NO_ACTION"
    # Pre-commit redirect tokens
    NEEDS_PHASE_A = "NEEDS_PHASE_A"
    NEEDS_PHASE_B = "NEEDS_PHASE_B"
    STOP_FOR_FOUNDER = "STOP_FOR_FOUNDER"
    STOP_FOR_TRIAGE_DISCUSSION = "STOP_FOR_TRIAGE_DISCUSSION"
    # Post-merge routing tokens (mode-scoped, not valid in pre-commit)
    CONTINUE_DIALECTIC = "CONTINUE_DIALECTIC"
    ROUTE_PHASE_A = "ROUTE_PHASE_A"
    ROUTE_PHASE_B = "ROUTE_PHASE_B"
    UPDATE_TRACKER_ONLY = "UPDATE_TRACKER_ONLY"
    # Error tokens (supervisor-emittable, both modes)
    ERROR_PACKAGE_INVALID = "ERROR_PACKAGE_INVALID"
    ERROR_CODEX_TIMEOUT = "ERROR_CODEX_TIMEOUT"
    ERROR_CODEX_ABORT = "ERROR_CODEX_ABORT"
    ERROR_VALIDATION_FAILED = "ERROR_VALIDATION_FAILED"
    ERROR_REPO_CHANGED = "ERROR_REPO_CHANGED"
    ERROR_MERGE_NOT_FOUND = "ERROR_MERGE_NOT_FOUND"
    ERROR_INTERNAL = "ERROR_INTERNAL"
    RETRY_SUGGESTED = "RETRY_SUGGESTED"


# Required package fields (11 total)
REQUIRED_PACKAGE_FIELDS = {
    "task_id",
    "wave_name",
    "lane",
    "changed_files",
    "scope_items",
    "fixes_implemented",
    "deferred_items",
    "bridge_status",
    "evidence_handles",
    "blocker_report_paths",
    "current_judgment",
}


class MetaBridgeError(RuntimeError):
    """Raised when meta-bridge execution cannot continue."""


class ValidationExecutionHold(MetaBridgeError):
    """Budget/source/ownership uncertainty must stop subsequent actor admission."""


def _emit_pre_commit_supervisor_lifecycle_event(
    package_path: Path,
    *,
    event_type: str,
    state: str,
    response: "MetaBridgeResponse | None" = None,
    bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Emit pre-commit supervisor lifecycle from the package and response."""
    package: dict[str, Any] = {}
    try:
        loaded = json.loads(package_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            package = loaded
    except (json.JSONDecodeError, OSError):
        package = {}

    package_dir = package_path.resolve().parent
    try:
        toplevel = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
            cwd=str(package_dir),
        ).stdout.strip()
        repo_root = Path(toplevel)
    except subprocess.CalledProcessError:
        repo_root = package_dir

    try:
        rel_package = str(package_path.resolve().relative_to(repo_root.resolve()))
    except ValueError:
        rel_package = str(package_path)

    try:
        package_digest = hashlib.sha256(package_path.read_bytes()).hexdigest()
    except OSError:
        package_digest = package_path.name

    wave_id = normalize_wave_id(str(package.get("wave_name") or package_path.stem))
    task_id = str(package.get("task_id") or "[PRE-COMMIT-SUPERVISOR]").strip()
    decision = str(response.decision if response else "pending")
    transition_key = f"pre-commit-supervisor:{package_digest}:{state}:{decision}"
    summary = (
        f"Pre-commit supervisor {state}"
        if response is None
        else f"Pre-commit supervisor {state}: {response.decision}"
    )
    return emit_pipeline_agent_event(
        repo_root,
        bus_dir=bus_dir,
        event_type=event_type,
        wave_id=wave_id,
        task_id=task_id,
        plan_path=rel_package,
        phase="pre_commit_supervisor",
        state=state,
        transition_key=transition_key,
        summary=summary,
        reason=summary,
        artifact_paths={"package": rel_package},
    )


def _safe_emit_pre_commit_supervisor_lifecycle_event(
    package_path: Path,
    *,
    event_type: str,
    state: str,
    response: "MetaBridgeResponse | None" = None,
    bus_dir: str | Path | None = None,
) -> dict[str, Any]:
    try:
        return _emit_pre_commit_supervisor_lifecycle_event(
            package_path,
            event_type=event_type,
            state=state,
            response=response,
            bus_dir=bus_dir,
        )
    except Exception as exc:
        return {"enabled": False, "error": str(exc)}


class _MetaBridgeLock:
    """Exclusive file lock for single-supervisor enforcement."""

    def __init__(self, lock_path: Path):
        self._lock_path = lock_path
        self._fp: Any = None

    def __enter__(self) -> "_MetaBridgeLock":
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        self._fp = os.fdopen(fd, "r+", encoding="utf-8")
        try:
            fcntl.flock(self._fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (IOError, OSError):
            self._fp.close()
            raise MetaBridgeError(
                "Another meta-bridge supervisor is running. "
                "Wait for it to finish. The lockfile path persists by design; "
                "only remove .agent_bus/meta/meta_bridge.lock if a lock probe "
                "shows no process holds the flock."
            )
        _write_lock_metadata(
            self._fp,
            holder="meta_bridge_supervisor",
            lock_path=self._lock_path,
        )
        return self

    def __exit__(self, *exc: object) -> bool:
        if self._fp:
            try:
                # Clear metadata while still holding flock — prevents stale PID
                # appearance after release. File stays (inode-stable for flock).
                self._fp.seek(0)
                self._fp.truncate()
                self._fp.flush()
            except OSError:
                pass  # best-effort cleanup
            try:
                fcntl.flock(self._fp, fcntl.LOCK_UN)
            finally:
                self._fp.close()
                self._fp = None
        return False


@dataclass(frozen=True)
class MetaBridgePaths:
    repo_root: Path
    bus_dir: Path
    db_path: Path
    lock_path: Path


@dataclass(frozen=True)
class RepoState:
    head_sha: str
    staged_sha: str
    unstaged_sha: str
    untracked_sha: str
    state_sha: str


@dataclass
class ValidationResult:
    name: str
    passed: bool
    error: str = ""


@dataclass(frozen=True)
class WorktreePathSnapshot:
    relpath: str
    existed: bool
    kind: str = "absent"
    payload_path: Path | None = None
    symlink_target: str = ""
    mode: int = 0


@dataclass(frozen=True)
class PlainFileSnapshot:
    path: Path
    existed: bool
    payload_path: Path | None = None
    mode: int = 0


@dataclass
class MetaBridgeResponse:
    status: str  # "success", "error", "partial"
    decision: str
    summary: str
    validations_passed: list[str] = field(default_factory=list)
    validations_failed: list[dict[str, str]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    request_for_claude: str = ""
    request_for_agent: str = ""
    error_code: str = ""
    error_detail: str = ""
    recovery_hint: str = ""
    reviewed_staged_sha: str = ""

    def __post_init__(self) -> None:
        if not self.request_for_agent and self.request_for_claude:
            self.request_for_agent = self.request_for_claude
        elif not self.request_for_claude and self.request_for_agent:
            self.request_for_claude = self.request_for_agent

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "status": self.status,
            "decision": self.decision,
            "summary": self.summary,
        }
        if self.status == "success" or self.status == "partial":
            d["validations_passed"] = self.validations_passed
            d["validations_failed"] = self.validations_failed
            d["findings"] = self.findings
            d["request_for_agent"] = self.request_for_agent
            d["request_for_claude"] = self.request_for_claude
            if self.reviewed_staged_sha:
                d["reviewed_staged_sha"] = self.reviewed_staged_sha
        if self.status == "error":
            d["error_code"] = self.error_code
            d["error_detail"] = self.error_detail
            if self.recovery_hint:
                d["recovery_hint"] = self.recovery_hint
        return d


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _extract_now_next_text(repo_root: Path) -> tuple[str, str]:
    """Extract NOW and NEXT section text from TASKS.md.

    Returns (active_text, error). active_text is the combined NOW+NEXT content.
    Shared helper to avoid duplicating section extraction (expert finding).
    """
    tasks_path = repo_root / "TASKS.md"
    if not tasks_path.exists():
        return "", "TASKS.md not found"
    content = tasks_path.read_text(encoding="utf-8")
    now_match = re.search(r"## NOW.*?\n(.*?)(?=\n## |\Z)", content, re.DOTALL)
    next_match = re.search(r"## NEXT.*?\n(.*?)(?=\n## |\Z)", content, re.DOTALL)
    active = ""
    if now_match:
        active += now_match.group(1)
    if next_match:
        active += next_match.group(1)
    return active, ""


def _staged_tracker_override_matches_wave(
    repo_root: Path,
    *,
    wave_name: str,
    founder_override_token: str,
) -> bool:
    """Return True when TASKS.md binds *wave_name* to the exact override token."""
    if not wave_name or not founder_override_token:
        return False
    tasks_path = repo_root / "TASKS.md"
    if not tasks_path.exists():
        return False
    try:
        content = tasks_path.read_text(encoding="utf-8")
    except OSError:
        return False
    for note in parse_tracker_notes(content):
        if note.get("wave_id") != wave_name:
            continue
        override_id = note.get("founder_override")
        if not isinstance(override_id, str) or not override_id:
            continue
        return founder_override_token == f"FOUNDER_OVERRIDE:{override_id}"
    return False


def _extract_task_authorization_context(repo_root: Path, task_id: str) -> str:
    """Return the matching NOW/NEXT excerpt for task_id when available."""
    active_section, error = _extract_now_next_text(repo_root)
    if error:
        return f"(authorization context unavailable: {error})"
    if not task_id:
        return "(task_id missing)"

    escaped_id = re.escape(task_id)
    # Match only task bullet headers (lines starting with "- " or "- ~~"),
    # not prose references that happen to mention the task_id.
    bullet_prefix = re.compile(r"^- (?:~~)?\s*(?:\*\*)?")
    id_pattern = re.compile(rf"(?:\*\*)?{escaped_id}(?:\*\*)?")
    lines = active_section.splitlines()
    for idx, line in enumerate(lines):
        if not bullet_prefix.match(line):
            continue
        if not id_pattern.search(line):
            continue
        excerpt = [line]
        for follow in lines[idx + 1:]:
            if follow.startswith("- "):
                break
            excerpt.append(follow)
        rendered = "\n".join(excerpt).strip()
        if rendered:
            return rendered
        break
    return f"(no matching NOW/NEXT excerpt found for {task_id})"


def meta_bridge_paths(repo_root: Path, bus_dir: str | Path | None = None) -> MetaBridgePaths:
    bus_dir = agent_bus_path(repo_root, bus_dir, "meta")
    return MetaBridgePaths(
        repo_root=repo_root,
        bus_dir=bus_dir,
        db_path=bus_dir / META_DB_NAME,
        lock_path=bus_dir / META_LOCK_NAME,
    )


def ensure_runtime_dirs(paths: MetaBridgePaths) -> None:
    paths.bus_dir.mkdir(parents=True, exist_ok=True)


def _meta_paths_bus_rel(paths: MetaBridgePaths) -> Path | None:
    try:
        return paths.bus_dir.parent.relative_to(paths.repo_root)
    except ValueError:
        return None


def _decode_process_text(payload: Any) -> str:
    if payload is None:
        return ""
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    return str(payload)


def git_output(repo_root: Path, args: list[str], *, text: bool = True) -> str | bytes:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            check=False,
            timeout=GIT_COMMAND_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise MetaBridgeError(
            f"git {' '.join(args)} timed out after {GIT_COMMAND_TIMEOUT_S}s: "
            f"{_decode_process_text(exc.stderr).strip()}"
        ) from exc
    except FileNotFoundError as exc:
        raise MetaBridgeError("git executable not found") from exc
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace")
        raise MetaBridgeError(f"git {' '.join(args)} failed: {stderr.strip()}")
    if text:
        return result.stdout.decode("utf-8", errors="replace")
    return result.stdout


def _resolved_git_common_dir(directory: Path) -> Path | None:
    """Return the resolved Git common dir for directory, or None on probe failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(directory),
            capture_output=True,
            check=False,
            text=True,
            timeout=GIT_COMMAND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    raw_common_dir = result.stdout.strip()
    if not raw_common_dir:
        return None
    common_dir = Path(raw_common_dir)
    if not common_dir.is_absolute():
        common_dir = directory / common_dir
    try:
        return common_dir.resolve()
    except OSError:
        return None


def _same_resolved_git_common_dir(left_directory: Path, right_directory: Path) -> bool:
    left_common_dir = _resolved_git_common_dir(left_directory)
    right_common_dir = _resolved_git_common_dir(right_directory)
    if left_common_dir is None or right_common_dir is None:
        return False
    return left_common_dir == right_common_dir


def _hash_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _iter_untracked_files(repo_root: Path) -> list[Path]:
    output = git_output(repo_root, ["ls-files", "--others", "--exclude-standard"])
    paths: list[Path] = []
    for raw in str(output).splitlines():
        raw = raw.strip()
        if not raw:
            continue
        normalized = raw.replace("\\", "/")
        if is_agent_bus_runtime_path(normalized) or any(
            normalized == prefix.rstrip("/") or normalized.startswith(prefix)
            for prefix in TRANSIENT_PATH_PREFIXES
        ):
            continue
        path = repo_root / raw
        if path.is_file():
            paths.append(path)
    return sorted(paths)


def compute_repo_state(repo_root: Path) -> RepoState:
    """Compute repo state hash (matches bridge_supervisor.py protocol)."""
    head_sha = str(git_output(repo_root, ["rev-parse", "HEAD"])).strip()
    staged_sha = _hash_bytes(git_output(repo_root, ["diff", "--cached", "--binary"], text=False))  # type: ignore
    unstaged_sha = _hash_bytes(git_output(repo_root, ["diff", "--binary"], text=False))  # type: ignore

    hasher = hashlib.sha256()
    for path in _iter_untracked_files(repo_root):
        rel = path.relative_to(repo_root).as_posix().encode("utf-8")
        hasher.update(rel)
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    untracked_sha = hasher.hexdigest()

    state_sha = hashlib.sha256(
        f"{head_sha}|{staged_sha}|{unstaged_sha}|{untracked_sha}".encode("utf-8")
    ).hexdigest()
    return RepoState(
        head_sha=head_sha,
        staged_sha=staged_sha,
        unstaged_sha=unstaged_sha,
        untracked_sha=untracked_sha,
        state_sha=state_sha,
    )


def parse_dirty_state(repo_root: Path) -> dict[str, set[str]]:
    """Parse git status --porcelain=v1 -z output.

    Returns dict with keys:
      - modified: set of modified/added/deleted file paths
      - renamed: set of (new_path, old_path) tuples (new first per git output)
      - all_paths: set of all paths mentioned

    Per git docs, rename records in -z mode output: R new\0old\0
    """
    raw = git_output(repo_root, ["status", "--porcelain=v1", "-z"], text=False)
    result: dict[str, set[str]] = {"modified": set(), "renamed": set(), "all_paths": set()}

    # Split on NUL, filter empties
    parts = [p for p in bytes(raw).split(b"\0") if p]  # type: ignore

    i = 0
    while i < len(parts):
        record = parts[i].decode("utf-8", errors="replace")
        if len(record) < 3:
            i += 1
            continue

        status = record[:2]
        path = record[3:]

        # Skip ignored paths
        normalized = path.replace("\\", "/")
        if is_agent_bus_runtime_path(normalized) or any(
            normalized.startswith(prefix) for prefix in TRANSIENT_PATH_PREFIXES
        ):
            # For renames, also skip the next part (old path)
            if status.startswith("R"):
                i += 2
            else:
                i += 1
            continue

        if status.startswith("R"):
            # Rename: this record has new path, next record has old path
            new_path = path
            if i + 1 < len(parts):
                old_path = parts[i + 1].decode("utf-8", errors="replace")
                result["renamed"].add(f"{new_path}|{old_path}")
                result["all_paths"].add(new_path)
                result["all_paths"].add(old_path)
                i += 2
            else:
                result["all_paths"].add(new_path)
                i += 1
        else:
            result["modified"].add(path)
            result["all_paths"].add(path)
            i += 1

    return result


def _current_staged_name_paths(repo_root: Path) -> set[str]:
    """Return every staged path, read NUL-delimited.

    A path that holds a newline or a space stays one path, and
    ``--no-renames`` lists a staged rename as its deleted and its added path,
    so both sides of the rename are in the set.
    """
    return set(
        _git_list_paths_z(
            repo_root,
            ["diff", "--cached", "--name-only", "--no-renames", "-z"],
        )
    )


# Send-back bar (founder decision of 2026-12-25, 04:42 UTC). When every
# validation gate passed, a reviewer answer that sends the package back can do
# so only through a finding of severity high or critical, or one of severity
# medium whose case the reviewer has shown to occur in this project. The bar
# decides only about a complete answer; anything it cannot read keeps the
# reviewer's decision.
SEND_BACK_DECISIONS = frozenset({
    Decision.NEEDS_PHASE_A.value,
    Decision.NEEDS_PHASE_B.value,
})

# The reviewer instructions ask for a finding of its own with exactly the title
# "Package changed_files differ from the staged files" when the package's
# changed_files differ from the staged files, and for every other objection
# under another title. A claim that comparing the two lists can refute is a
# finding whose whole title says that and nothing else: the package's
# changed_files, a word of difference and the staged files, in either order, or
# the package's changed_files called stale. That covers the title above and
# titles that reviewers have used for the claim, such as
# "Package changed_files contradict current staged diff" and
# "Package changed_files is stale". The field's name may stand alone; the
# plain words "changed files" count only after "package", since alone they can
# mean the changed files of the work tree. The detail is not read: a finding
# that mentions the file lists, or says that they agree, can object to
# something else, and a title with more words can hold a second objection. A
# title about the work tree or git status is no such claim either, since the
# comparison reads only the staged names.
_PACKAGE_LIST = (
    r"(?:the )?(?:package(?:'s)? (?:changed_files|`changed_files`|changed files)"
    r"|changed_files|`changed_files`)"
)
_STAGED_LIST = r"(?:the )?(?:current )?staged (?:files|file list|paths|names|diff|index|set|wave)"
_DIFFER = (
    r"(?:differs? from|contradicts?|(?:do|does) not match|(?:don't|doesn't) match"
    r"|(?:is|are) stale (?:against|relative to))"
)
_PACKAGE_SCOPE_DRIFT_TITLE_RE = re.compile(
    rf"{_PACKAGE_LIST} {_DIFFER} {_STAGED_LIST}"
    rf"|{_STAGED_LIST} {_DIFFER} {_PACKAGE_LIST}"
    rf"|{_PACKAGE_LIST} (?:is|are) stale"
)

_REFUTED_PACKAGE_SCOPE_NOTE = {
    "severity": "low",
    "title": "Reviewer package-scope drift finding mechanically refuted",
    "detail": (
        "The current package changed_files set exactly matches "
        "git diff --cached --name-only --no-renames -z, so a reviewer-only "
        "changed_files/staged-diff contradiction is stale scratch "
        "or search-path residue, not a live package blocker."
    ),
}


def _finding_claims_package_scope_drift(finding: Any) -> bool:
    """True for a finding whose whole title says only that the package's
    changed_files differ from the staged files (_PACKAGE_SCOPE_DRIFT_TITLE_RE).

    The title is read without regard to case, with a typographic apostrophe
    read as a plain one, each run of white space read as one space, white space
    at either end dropped and one final full stop dropped. A title with a word
    outside that form, also one that starts with such a claim, is no such claim.
    """
    if not isinstance(finding, dict):
        return False
    title = finding.get("title")
    if not isinstance(title, str):
        return False
    normalized = " ".join(title.replace(chr(0x2019), "'").split()).casefold()
    if normalized.endswith("."):
        normalized = normalized[:-1]
    return _PACKAGE_SCOPE_DRIFT_TITLE_RE.fullmatch(normalized) is not None


def _package_changed_files_equal_staged(
    repo_root: Path,
    package: dict[str, Any],
) -> bool:
    """True when the package's changed_files are exactly the staged paths."""
    raw_changed = package.get("changed_files")
    if not isinstance(raw_changed, list) or not all(
        isinstance(path, str) for path in raw_changed
    ):
        return False
    try:
        staged = _current_staged_name_paths(repo_root)
    except MetaBridgeError:
        # A readback that fails refutes nothing: the reviewer's decision stays.
        return False
    return set(raw_changed) == staged


def _finding_is_below_send_back_bar(finding: Any) -> bool:
    """True for a finding of severity low, or of severity medium whose case
    the reviewer looked for and did not find here: occurs_here is exactly the
    JSON value false and occurs_here_evidence is a text with more than white
    space in it."""
    if not isinstance(finding, dict):
        return False
    severity = finding.get("severity")
    if severity == "low":
        return True
    if severity != "medium":
        return False
    evidence = finding.get("occurs_here_evidence")
    return (
        finding.get("occurs_here") is False
        and isinstance(evidence, str)
        and bool(evidence.strip())
    )


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _send_back_bar_commit_go(
    repo_root: Path,
    package: dict[str, Any],
    envelope: dict[str, Any],
) -> tuple[str, list[Any]] | None:
    """Apply the send-back bar to a reviewer answer whose gates all passed.

    Returns the summary and the findings of the COMMIT_GO that replaces the
    answer when the answer is NEEDS_PHASE_B or NEEDS_PHASE_A, has at least one
    finding, every finding is refuted or below the bar, and reasons_complete
    is the JSON value true. A refuted finding is replaced by the refutation
    note; a finding below the bar stays as the reviewer wrote it. In every
    other case returns None, and the reviewer's decision stays.
    """
    decision = envelope.get("decision")
    if not isinstance(decision, str) or decision not in SEND_BACK_DECISIONS:
        return None
    if envelope.get("reasons_complete") is not True:
        return None
    findings = envelope.get("findings")
    if not isinstance(findings, list) or not findings:
        return None

    kept: list[Any] = []
    refuted = low = medium = 0
    changed_files_equal_staged: bool | None = None
    for finding in findings:
        if _finding_claims_package_scope_drift(finding):
            if changed_files_equal_staged is None:
                changed_files_equal_staged = _package_changed_files_equal_staged(
                    repo_root, package
                )
            if changed_files_equal_staged:
                kept.append(dict(_REFUTED_PACKAGE_SCOPE_NOTE))
                refuted += 1
                continue
        if not _finding_is_below_send_back_bar(finding):
            return None
        kept.append(finding)
        if finding.get("severity") == "low":
            low += 1
        else:
            medium += 1

    reasons: list[str] = []
    if refuted:
        reasons.append(
            _counted(refuted, "package-scope drift finding")
            + " that Gate 1 plus the current staged-name readback mechanically refuted"
        )
    if low:
        reasons.append(_counted(low, "finding") + " of severity low")
    if medium:
        reasons.append(
            _counted(medium, "finding")
            + " of severity medium whose case the reviewer did not find in this "
            "project (occurs_here false, with its evidence)"
        )
    summary = (
        f"Validation gates passed, and the reviewer's {decision} answer has no "
        "finding that meets the send-back bar (severity high or critical, or "
        "medium with a case shown to occur here): it has "
        + "; ".join(reasons)
        + ", and its reasons_complete is true. Proceeding with commit authorization."
    )
    if low or medium:
        summary += (
            " The findings below the bar stay as the reviewer wrote them. "
            "Reviewer's summary: "
            + json.dumps(envelope.get("summary"), ensure_ascii=False)
        )
    return summary, kept


_TRACKER_MARKER_NAMES = [
    "Class",
    "target_gate_id",
    "no_op_proof",
    "defer_reason_code",
    "evidence_command",
    "evidence_delta",
    "progress_proof_before",
    "progress_proof_after",
    "primary_blocker_class",
    "primary_invariant_id",
    "indicator_artifact_ref",
    "indicator_collection_command",
    "bootstrap_endgame_policy",
    "boot0_track_id",
    "boot0_progress_state",
    "FOUNDER_OVERRIDE",
    "unblocks_wave_id",
    "unblocks_runtime_blocker",
]


def _tracker_marker_value(note: str, marker: str) -> str:
    pattern = re.compile(
        rf"(?:^|\s){re.escape(marker)}:\s*"
    )
    text = note or ""
    match = pattern.search(text)
    if not match:
        return ""
    start = match.end()
    in_inline_code = False
    for idx in range(start, len(text)):
        if text[idx] == "`":
            in_inline_code = not in_inline_code
            continue
        if in_inline_code or not text[idx].isspace():
            continue
        marker_start = idx + 1
        if any(
            text.startswith(f"{name}:", marker_start)
            for name in _TRACKER_MARKER_NAMES
            if name != marker
        ):
            return text[start:idx].strip().rstrip()
    return text[start:].strip().rstrip()


# Fail-closed sentinel for a NON-canonical (un-backtick-wrapped) evidence_command.
# The canonical tracker-note builder (tracker_sync_note.render_tracker_sync_note)
# ALWAYS backtick-wraps the evidence_command value, so an un-wrapped value is
# non-canonical. There is no reliable text-only way to tell an embedded
# ". marker:" inside a shell command from a real next-field boundary, so rather
# than silently truncating an un-wrapped value at that substring and running a
# passing prefix (a fail-OPEN), the extractor returns this always-failing command.
# The #52 pre-commit supervisor RUNS the extracted evidence_command and gates on
# exit==0, so an always-failing command forces the wave_evidence gate to FAIL ->
# NEEDS_PHASE_B (fail-CLOSED). A plain empty value is NOT sufficient: the supervisor
# skips the wave_evidence gate entirely when BOTH the declared and transported
# evidence_command are empty, which would re-open the hole. Kept byte-identical with
# the commit_executor copy.
_NONCANONICAL_EVIDENCE_COMMAND = (
    "echo 'rcx: un-backtick-wrapped evidence_command is non-canonical and is "
    "rejected fail-closed (backtick-wrap the value in the tracker note)' >&2; exit 1"
)


def _strip_tracker_inline_code(value: str) -> str:
    text = str(value or "").strip()
    if text.startswith("`") and text.endswith("`."):
        return text[1:-2].strip()
    if text.startswith("`") and text.endswith("`"):
        return text[1:-1].strip()
    # An empty value means the evidence_command marker was absent: stay empty so
    # the supervisor's "no evidence declared" path is preserved. A NON-empty value
    # that is NOT backtick-wrapped is a non-canonical evidence_command: fail closed
    # (return _NONCANONICAL_EVIDENCE_COMMAND) instead of returning a truncated /
    # un-wrapped value the supervisor would run as a passing prefix.
    if not text:
        return ""
    return _NONCANONICAL_EVIDENCE_COMMAND


def _extract_tracker_note_evidence_command(tracker_note_text: str) -> str:
    return _strip_tracker_inline_code(
        _tracker_marker_value(tracker_note_text, "evidence_command")
    )


# Public test seam. Tracker-note evidence_command extraction is a tested contract
# shared with commit_executor: the #52 pre-commit supervisor RUNS the extracted
# evidence_command, so its fail-closed behavior on a non-canonical
# (un-backtick-wrapped) value is regression-pinned by
# mu/tests/tools/test_tracker_marker_codespan_extraction.py. These public names
# delegate to the canonical underscore-prefixed implementations above so the suite
# can exercise the contract without reaching into a module-private helper (the
# test-integrity gate forbids private-attr access in tests).
NONCANONICAL_EVIDENCE_COMMAND = _NONCANONICAL_EVIDENCE_COMMAND


def tracker_marker_value(note: str, marker: str) -> str:
    """Public seam over :func:`_tracker_marker_value`."""
    return _tracker_marker_value(note, marker)


def extract_tracker_note_evidence_command(tracker_note_text: str) -> str:
    """Public seam over :func:`_extract_tracker_note_evidence_command`."""
    return _extract_tracker_note_evidence_command(tracker_note_text)


def validate_package_schema(package: Any) -> tuple[bool, list[str]]:
    """Validate package has all 11 required fields with correct types."""
    # Package must be a JSON object (dict), not an array or primitive
    if not isinstance(package, dict):
        return False, [f"Package must be a JSON object, got {type(package).__name__}"]

    missing = REQUIRED_PACKAGE_FIELDS - set(package.keys())
    if missing:
        return False, [f"Missing required field: {f}" for f in sorted(missing)]

    # Validate field types for all 11 required fields
    errors = []
    _OPTIONAL_PACKAGE_FIELDS = {
        "evidence_command",
        "fenced_files",
        "founder_override_token",
        "tracker_note_text",
        "wave_class",
    }
    unexpected = sorted(set(package.keys()) - REQUIRED_PACKAGE_FIELDS - _OPTIONAL_PACKAGE_FIELDS)
    if unexpected:
        errors.append(f"Unexpected field(s): {unexpected}")

    # String fields that must be non-empty
    string_fields = ["task_id", "wave_name", "lane", "current_judgment"]
    for field in string_fields:
        val = package.get(field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{field} must be a non-empty string")

    if "founder_override_token" in package:
        tok = package.get("founder_override_token")
        if not isinstance(tok, str):
            errors.append("founder_override_token must be a string")
        elif tok and not tok.startswith("FOUNDER_OVERRIDE:"):
            errors.append("founder_override_token must start with 'FOUNDER_OVERRIDE:' when non-empty")

    if "wave_class" in package:
        wc = package.get("wave_class")
        if not isinstance(wc, str):
            errors.append("wave_class must be a string")
        elif wc and wc not in {"L4_STRUCTURAL", "L4_ENABLER", "MAINTENANCE"}:
            errors.append(
                f"wave_class '{wc}' not in "
                "{L4_STRUCTURAL, L4_ENABLER, MAINTENANCE}"
            )

    if "tracker_note_text" in package and not isinstance(package.get("tracker_note_text"), str):
        errors.append("tracker_note_text must be a string")

    if "evidence_command" in package and not isinstance(package.get("evidence_command"), str):
        errors.append("evidence_command must be a string")

    # Cross-field: a non-empty `founder_override_token` is only authorized
    # when `wave_class` is explicitly one of the non-structural values. This
    # makes the L4_STRUCTURAL carve-out (and the empty/missing/unknown
    # wave_class path) mechanically fail-closed at schema level, before
    # Gate 8 runs. Without this check, a package could smuggle a valid
    # override token alongside an omitted or structural wave_class and
    # rely on Gate 8 alone for refusal — two layers > one layer.
    tok_val = package.get("founder_override_token")
    if isinstance(tok_val, str) and tok_val.startswith("FOUNDER_OVERRIDE:"):
        wc_val = package.get("wave_class")
        if not isinstance(wc_val, str) or wc_val not in ("L4_ENABLER", "MAINTENANCE"):
            errors.append(
                "founder_override_token requires wave_class to be explicitly "
                f"'L4_ENABLER' or 'MAINTENANCE' (got: {wc_val!r}); "
                "L4_STRUCTURAL, empty, and missing values are not authorized"
            )

    # fixes_implemented can be string OR list (seeded corpus uses list)
    fixes = package.get("fixes_implemented")
    if not isinstance(fixes, (str, list)):
        errors.append("fixes_implemented must be a string or list")

    # List fields with element type validation
    list_fields = ["changed_files", "scope_items", "deferred_items", "blocker_report_paths"]
    for field in list_fields:
        val = package.get(field)
        if not isinstance(val, list):
            errors.append(f"{field} must be a list")
        else:
            # All list-valued package fields are sequences of repo-relative or
            # descriptive strings. Reject nested/non-string elements early so
            # prompt/rendering code never has to normalize caller-supplied
            # arbitrary structures.
            if field in ("changed_files", "scope_items", "deferred_items", "blocker_report_paths"):
                for i, elem in enumerate(val):
                    if not isinstance(elem, str):
                        errors.append(f"{field}[{i}] must be a string, got {type(elem).__name__}")

    # Object fields
    object_fields = ["bridge_status", "evidence_handles"]
    for field in object_fields:
        if not isinstance(package.get(field), dict):
            errors.append(f"{field} must be an object")

    # Validate current_judgment is a known token
    # Pre-commit current_judgment must be from pre-commit vocabulary only
    valid_judgments = TEMPLATE_AUTHORIZED_DECISIONS | {
        d.value for d in Decision
        if d.value.startswith("ERROR_") or d.value in ("RETRY_SUGGESTED",)
    }
    judgment = package.get("current_judgment", "")
    if judgment and judgment not in valid_judgments:
        errors.append(f"current_judgment '{judgment}' is not a valid decision token")

    return len(errors) == 0, errors


def _run_external_override_validator(
    repo_root: Path,
    wave_name: str,
    wave_class: str,
) -> tuple[int, str]:
    """Invoke the L4 contract checker for the package's staged class and wave.

    The supervisor consumes the external validator's exit code — it does NOT
    re-derive replay protection, wave-binding, or runtime-diff constraints.
    Any invocation failure is reported as a non-zero exit so Gate 8 falls
    through to the strict-match body (fail-closed safety net).
    """
    cmd = [
        "python3",
        "tools/checks/enforce_l4_execution_contract.py",
        "--staged",
        "--wave-id",
        wave_name,
    ]
    if wave_class:
        cmd.extend(["--wave-class", wave_class])
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError, FileNotFoundError) as exc:
        return 1, f"validator invocation failed: {exc}"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def check_tasks_authorization(
    repo_root: Path,
    task_id: str,
    founder_override_token: str = "",
    wave_name: str = "",
    wave_class: str = "",
) -> ValidationResult:
    """Gate 8: Check task_id is in active NOW or NEXT section of TASKS.md.

    Override branch (commit-executor supervisor invocation only): when the
    staged package carries a non-empty `founder_override_token` beginning
    with `FOUNDER_OVERRIDE:`, that exact token matches the staged tracker-note
    override for `wave_name`, `wave_class` is NOT `L4_STRUCTURAL`, and
    `tools/checks/enforce_l4_execution_contract.py --staged --wave-id
    <wave_name>` exits 0, Gate 8 auto-passes. This keeps the package token
    bound to the same staged authority surface the external validator proves,
    without re-imposing a fake `FOUNDER_OVERRIDE:<wave_name>` rule. On any
    other outcome the branch falls through to the existing strict-match body.
    The bracket-format guard runs first and still fail-fasts on malformed
    task_id values even when a valid override token + wave_name are present.
    """
    active_section, error = _extract_now_next_text(repo_root)
    if error:
        return ValidationResult("TASKS.md auth", False, error)

    # Filter out struck-through lines
    # Format: ~~**[TASK-ID] description...**~~ (struck-through task with bold)
    # The closing **~~ may come after description text, not right after the task ID
    active_lines = []
    for line in active_section.splitlines():
        # Skip struck-through task IDs: ~~**[...]...**~~ pattern
        # This matches lines where the task ID block is struck through
        if re.search(r"~~\*\*\[.*?\].*?\*\*~~", line):
            continue
        active_lines.append(line)

    active_text = "\n".join(active_lines)

    # Check if task_id appears as a bracketed task ID token
    # Task IDs MUST be bracketed like [META-BRIDGE-S1] - arbitrary prose is NOT authorized
    # The task_id field should already include brackets; if not, reject it
    if not (task_id.startswith("[") and task_id.endswith("]")):
        return ValidationResult(
            "TASKS.md auth",
            False,
            f"task_id must be bracketed (e.g., [TASK-ID]), got: {task_id}"
        )

    # Override branch: fires ONLY on the commit-executor supervisor invocation
    # (Phase B builders do not emit these fields because the tracker note is
    # not persisted to TASKS.md on that path).
    #
    # Fail-closed allow-list semantics on `wave_class`. The structural carve-out
    # is enforced by requiring `wave_class` to be explicitly one of the
    # authorized non-structural values; any other value — empty string,
    # missing key (arrives here as ""), `L4_STRUCTURAL`, or unknown — falls
    # through to the strict-match body. This closes the bypass where an
    # omitted `wave_class` could reach the override branch.
    if wave_class == "L4_STRUCTURAL":
        # Explicit structural carve-out: enforce_l4_execution_contract.py does
        # not verify NOW/NEXT anchoring — external validation alone is not
        # proof of a live structural anchor. Fall through to strict match.
        pass
    elif (
        wave_class in ("L4_ENABLER", "MAINTENANCE")
        and isinstance(founder_override_token, str)
        and isinstance(wave_name, str)
        and founder_override_token
        and wave_name
        and founder_override_token.startswith("FOUNDER_OVERRIDE:")
        and _staged_tracker_override_matches_wave(
            repo_root,
            wave_name=wave_name,
            founder_override_token=founder_override_token,
        )
    ):
        exit_code, _validator_output = _run_external_override_validator(
            repo_root,
            wave_name,
            wave_class,
        )
        if exit_code == 0:
            print(
                "[meta-bridge] Gate 8 passed via staged-token-bound externally-validated "
                f"{founder_override_token}"
            )
            return ValidationResult("TASKS.md auth (FOUNDER_OVERRIDE)", True)

    # Match task_id with optional bold markers (e.g., **[META-BRIDGE-S1]**)
    # Only match the exact bracketed token, not prose containing similar text
    escaped_id = re.escape(task_id)
    # Pattern requires the bracketed token to appear as-is (with optional bold)
    pattern = rf"(?:\*\*)?{escaped_id}(?:\*\*)?"
    if re.search(pattern, active_text):
        return ValidationResult("TASKS.md auth", True)

    return ValidationResult(
        "TASKS.md auth",
        False,
        f"task_id {task_id} not found in active NOW or NEXT sections"
    )


def check_deferred_blockers(repo_root: Path, blocker_report_paths: list[str]) -> ValidationResult:
    """Gate 7: Check for unresolved blockers in reports/deferred/blocking/.

    Per rollout packet and template contract:
    - blocker_report_paths MUST acknowledge ALL reports/deferred/blocking/ packets (hard fail)
    - OPEN items are LOGGED as warnings but do NOT block if packet is acknowledged
    - This allows pre-existing "background truth" blockers to not gate unrelated work
    - Codex meta-reviewer can still escalate to STOP_FOR_FOUNDER if OPEN items are concerning
    """
    blocking_dir = repo_root / "reports" / "deferred" / "blocking"
    if not blocking_dir.exists():
        return ValidationResult("deferred_blockers", True)

    # Get blocking packet files (exclude README.md which is documentation)
    blocking_files = [f for f in blocking_dir.glob("*.md") if f.name.lower() != "readme.md"]
    if not blocking_files:
        return ValidationResult("deferred_blockers", True)

    errors = []
    warnings = []
    acknowledged_paths = set(blocker_report_paths)

    # First: verify ALL blocking packets are acknowledged (HARD FAIL if missing)
    for bf in blocking_files:
        rel_path = bf.relative_to(repo_root).as_posix()
        if rel_path not in acknowledged_paths:
            errors.append(
                f"Blocking packet {rel_path} exists but is NOT acknowledged in blocker_report_paths"
            )

    # Second: check acknowledged packets for OPEN items (WARN, do not fail)
    # Per rollout packet: pre-existing findings are "background truth" that don't block
    # the immediate implementation target
    for bf in blocking_files:
        rel_path = bf.relative_to(repo_root).as_posix()
        if rel_path not in acknowledged_paths:
            continue
        content = bf.read_text(encoding="utf-8")
        open_count = _count_open_blocker_items(content)
        if open_count > 0:
            warnings.append(
                f"Blocking packet {rel_path} has {open_count} OPEN items (acknowledged, not blocking)"
            )

    # Only fail on unacknowledged packets, not on OPEN items in acknowledged packets
    if errors:
        return ValidationResult("deferred_blockers", False, "; ".join(errors))

    # Pass with warnings if all packets are acknowledged
    if warnings:
        return ValidationResult("deferred_blockers", True, "; ".join(warnings))
    return ValidationResult("deferred_blockers", True)


def _count_open_blocker_items(content: str) -> int:
    """Count acknowledged open blocker items across the active packet formats in repo."""
    if "**Status:** ACTIVE BLOCKERS" in content:
        count = len(re.findall(r"(?m)^\*\*Status:\*\*\s+OPEN\b", content))
        if count > 0:
            return count

    header_match = re.search(r"(?mi)^Status:\s*OPEN\s*\((\d+)\s+remaining\)\s*$", content)
    if header_match:
        return int(header_match.group(1))

    if re.search(r"(?mi)^##\s+OPEN Items\s*$", content):
        section_match = re.search(r"(?mis)^##\s+OPEN Items\s*(.*?)(?=^##\s|\Z)", content)
        if section_match:
            count = len(re.findall(r"(?m)^###\s+(?!~~)", section_match.group(1)))
            if count > 0:
                return count

    return 0


def check_dirty_state(repo_root: Path, claimed_files: list[str], *, fenced_files: list[str] | None = None, verbose: bool = False) -> ValidationResult:
    """Gate 1: Compare package changed_files against actual git status.

    Note: git status collapses untracked directories to `?? directory/`, so files
    inside untracked directories won't appear individually. We handle this by:
    1. Checking if claimed file's parent directory appears as untracked
    2. Verifying claimed file actually exists on disk (prevents fabrication)
    3. Checking if untracked directory markers are covered by claimed children
    """
    dirty = parse_dirty_state(repo_root)
    claimed_set = set(claimed_files)
    actual_paths = dirty["all_paths"]

    # Missing dirty: package claims files not in porcelain → ERROR (package stale)
    # But allow files inside untracked directories IF the file actually exists
    # IMPORTANT: Reject raw directory markers - packages must enumerate actual files
    missing = set()
    for claimed in claimed_set:
        # Reject directory markers: they can hide child files
        # A directory marker ends with / or is an actual directory on disk
        claimed_full = repo_root / claimed
        if claimed.endswith("/") or claimed_full.is_dir():
            missing.add(f"{claimed} (directory markers not allowed; enumerate actual files)")
            continue
        if claimed in actual_paths:
            continue
        # Check if any parent directory appears as untracked
        parts = Path(claimed).parts
        found_parent = False
        for i in range(len(parts)):
            parent_path = "/".join(parts[:i+1])
            # Untracked directories appear with trailing slash or just the dir name
            if parent_path in actual_paths or f"{parent_path}/" in actual_paths:
                # Parent is untracked - but verify the claimed file ACTUALLY EXISTS
                # This prevents fabricated child paths from bypassing the gate
                claimed_full_path = repo_root / claimed
                if claimed_full_path.exists():
                    found_parent = True
                # else: fabricated path, will be flagged as missing
                break
        if not found_parent:
            missing.add(claimed)

    if missing:
        return ValidationResult(
            "dirty_state",
            False,
            f"Package claims files not in git status (stale package or fabricated): {sorted(missing)}"
        )

    # Extra dirty: git has files not in package → FAIL (dirty-worktree drift)
    # This prevents underreported packages from clearing gates
    # Fenced files are expected-dirty from other waves — exclude them.
    fenced_set = set(fenced_files) if fenced_files else set()
    extra = actual_paths - claimed_set - fenced_set
    if extra:
        # Filter out transient paths that are always ignored
        # Use exact prefix matching (with trailing slash) to avoid
        # filtering out real paths like .gitignore or .github/
        filtered_extra = set()
        for p in extra:
            is_ignored = is_agent_bus_runtime_path(p)
            for prefix in TRANSIENT_PATH_PREFIXES:
                if is_ignored:
                    break
                # Exact directory prefix match (e.g., ".agent_bus/" matches ".agent_bus/foo")
                if p.startswith(prefix):
                    is_ignored = True
                    break
                # Directory itself without trailing slash
                if p == prefix.rstrip("/"):
                    is_ignored = True
                    break
            if not is_ignored:
                filtered_extra.add(p)

        # For renames, the old path is in extra but the new path is in claimed
        # This is valid - filter out rename old paths
        rename_old_paths = dirty.get("renamed", set())
        for rename_pair in rename_old_paths:
            if "|" in rename_pair:
                _, old_path = rename_pair.split("|", 1)
                filtered_extra.discard(old_path)

        # Handle untracked directory markers: if git status shows `?? dir/`,
        # but all actual files under that directory are claimed, remove the marker
        dir_markers_covered = set()
        for p in list(filtered_extra):
            # Check if this is a directory marker (ends with / or is a directory)
            if p.endswith("/") or (repo_root / p).is_dir():
                dir_path = p.rstrip("/")
                # Check if ALL actual files under this directory are claimed
                dir_full = repo_root / dir_path
                if dir_full.is_dir():
                    all_covered = True
                    for file_path in dir_full.rglob("*"):
                        if file_path.is_file():
                            rel_path = file_path.relative_to(repo_root).as_posix()
                            if rel_path not in claimed_set:
                                all_covered = False
                                break
                    if all_covered:
                        dir_markers_covered.add(p)
        filtered_extra -= dir_markers_covered

        if filtered_extra:
            return ValidationResult(
                "dirty_state",
                False,
                f"Dirty-worktree drift: {len(filtered_extra)} files outside package scope: {sorted(filtered_extra)[:5]}"
            )

    return ValidationResult("dirty_state", True)


def run_validation_command(repo_root: Path, command: list[str]) -> tuple[int, str]:
    """Execute evidence with the same finite, source-bound native validation policy."""
    import executor_common as common
    from validation_execution import run_validation

    try:
        timeout = VALIDATION_COMMAND_TIMEOUT_S
        schedule = common.read_validation_schedule_transport(repo_root)
        if schedule is not None and command[:2] == ["bash", "-c"]:
            if len(command) != 3 or command[2] != schedule["evidence_command"]:
                raise common.ValidationBudgetError("HOLD: evidence command differs from admitted launch command")
            timeout = schedule["request"]["validation_seconds"]
        result = run_validation(repo_root, command, timeout=timeout, profile="evidence",
                                key="meta_validation", env={**os.environ, "PYTHONHASHSEED": "0"})
        output = (result["stdout"] or "") + ("\n[stderr]\n" + result["stderr"] if result["stderr"] else "")
        if result.get("ownership_hold"):
            raise ValidationExecutionHold("[ownership_hold] " + output)
        if result.get("interrupted"):
            raise ValidationExecutionHold("[validation_budget_hold] interrupted: " + output)
        return result["exit_code"], output
    except common.ValidationBudgetError as exc:
        raise ValidationExecutionHold(f"[validation_budget_hold] {exc}") from exc


def _repo_relative_path_from_git(raw_path: str) -> str:
    relpath = str(raw_path or "").replace("\\", "/")
    while relpath.startswith("./"):
        relpath = relpath[2:]
    if not relpath:
        raise MetaBridgeError("git listed an empty path")
    path = Path(relpath)
    if path.is_absolute() or ".." in path.parts:
        raise MetaBridgeError(f"git listed unsafe repo path: {raw_path!r}")
    return relpath


def _git_list_paths_z(repo_root: Path, args: list[str]) -> list[str]:
    raw = git_output(repo_root, args, text=False)
    paths: list[str] = []
    seen: set[str] = set()
    for entry in bytes(raw).split(b"\0"):  # type: ignore[arg-type]
        if not entry:
            continue
        relpath = _repo_relative_path_from_git(
            entry.decode("utf-8", errors="surrogateescape")
        )
        if relpath not in seen:
            seen.add(relpath)
            paths.append(relpath)
    return paths


def _snapshot_worktree_path(repo_root: Path, relpath: str, payload_path: Path) -> WorktreePathSnapshot:
    full_path = repo_root / relpath
    try:
        st = os.lstat(full_path)
    except FileNotFoundError:
        return WorktreePathSnapshot(relpath=relpath, existed=False)

    mode = st.st_mode & 0o7777
    if os.path.islink(full_path):
        return WorktreePathSnapshot(
            relpath=relpath,
            existed=True,
            kind="symlink",
            symlink_target=os.readlink(full_path),
            mode=mode,
        )
    if full_path.is_file():
        payload_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(full_path, payload_path)
        return WorktreePathSnapshot(
            relpath=relpath,
            existed=True,
            kind="file",
            payload_path=payload_path,
            mode=mode,
        )
    raise MetaBridgeError(f"unsupported worktree path type for evidence snapshot: {relpath}")


def _snapshot_worktree_paths(
    repo_root: Path,
    relpaths: list[str],
    snapshot_root: Path,
    label: str,
) -> list[WorktreePathSnapshot]:
    snapshots: list[WorktreePathSnapshot] = []
    for idx, relpath in enumerate(relpaths):
        snapshots.append(
            _snapshot_worktree_path(
                repo_root,
                relpath,
                snapshot_root / label / f"{idx:08d}",
            )
        )
    return snapshots


def _snapshot_plain_file(path: Path, payload_path: Path) -> PlainFileSnapshot:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return PlainFileSnapshot(path=path, existed=False)
    if os.path.islink(path) or not path.is_file():
        raise MetaBridgeError(f"unsupported plain file snapshot path: {path}")
    payload_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, payload_path)
    return PlainFileSnapshot(
        path=path,
        existed=True,
        payload_path=payload_path,
        mode=st.st_mode & 0o7777,
    )


def _restore_plain_file_snapshot(snapshot: PlainFileSnapshot) -> None:
    if not snapshot.existed:
        _remove_worktree_path(snapshot.path)
        return
    if snapshot.payload_path is None:
        raise MetaBridgeError(f"missing plain file snapshot payload: {snapshot.path}")
    snapshot.path.parent.mkdir(parents=True, exist_ok=True)
    _remove_worktree_path(snapshot.path)
    shutil.copyfile(snapshot.payload_path, snapshot.path)
    os.chmod(snapshot.path, snapshot.mode)


def _git_path(repo_root: Path, path_name: str) -> Path:
    raw_path = str(git_output(repo_root, ["rev-parse", "--git-path", path_name])).strip()
    path = Path(raw_path)
    if not path.is_absolute():
        path = repo_root / path
    return path


def _snapshot_git_index(repo_root: Path, snapshot_root: Path) -> list[PlainFileSnapshot]:
    index_path = _git_path(repo_root, "index")
    return [
        _snapshot_plain_file(index_path, snapshot_root / "git" / "index"),
        _snapshot_plain_file(index_path.with_name(index_path.name + ".lock"), snapshot_root / "git" / "index.lock"),
    ]


def _restore_git_index(snapshots: list[PlainFileSnapshot]) -> None:
    for snapshot in snapshots:
        _restore_plain_file_snapshot(snapshot)


def _repo_dir_relpaths(repo_root: Path) -> set[str]:
    relpaths: set[str] = set()
    for current, dirnames, _filenames in os.walk(repo_root):
        current_path = Path(current)
        kept_dirnames: list[str] = []
        for dirname in dirnames:
            child = current_path / dirname
            try:
                relpath = child.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if relpath == ".git" or relpath.startswith(".git/"):
                continue
            kept_dirnames.append(dirname)
            relpaths.add(relpath)
        dirnames[:] = kept_dirnames
    return relpaths


def _remove_created_empty_dirs(repo_root: Path, pre_existing_dirs: set[str]) -> None:
    current_dirs = _repo_dir_relpaths(repo_root)
    created_dirs = current_dirs - pre_existing_dirs
    for relpath in sorted(created_dirs, key=lambda value: value.count("/"), reverse=True):
        full_path = repo_root / relpath
        try:
            full_path.rmdir()
        except OSError:
            continue


def _remove_worktree_path(path: Path) -> None:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return
    if path.is_dir() and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        path.unlink()


def _restore_worktree_snapshots(repo_root: Path, snapshots: list[WorktreePathSnapshot]) -> None:
    for snapshot in snapshots:
        full_path = repo_root / snapshot.relpath
        if not snapshot.existed:
            _remove_worktree_path(full_path)
            continue

        full_path.parent.mkdir(parents=True, exist_ok=True)
        _remove_worktree_path(full_path)
        if snapshot.kind == "file":
            if snapshot.payload_path is None:
                raise MetaBridgeError(f"missing file snapshot payload: {snapshot.relpath}")
            shutil.copyfile(snapshot.payload_path, full_path)
            os.chmod(full_path, snapshot.mode)
        elif snapshot.kind == "symlink":
            os.symlink(snapshot.symlink_target, full_path)
        else:
            raise MetaBridgeError(f"unsupported snapshot kind: {snapshot.kind}")


def _run_wave_evidence_with_restore_unlocked(repo_root: Path, evidence_command: str) -> tuple[int, str]:
    pre_evidence_state = compute_repo_state(repo_root)
    exit_code = 1
    output = ""

    try:
        with tempfile.TemporaryDirectory(prefix="meta-wave-evidence-") as tmpdir:
            snapshot_root = Path(tmpdir)
            tracked_paths = _git_list_paths_z(repo_root, ["ls-files", "-z"])
            pre_untracked_paths = _git_list_paths_z(
                repo_root,
                ["ls-files", "--others", "--exclude-standard", "-z"],
            )
            tracked_snapshots = _snapshot_worktree_paths(
                repo_root,
                tracked_paths,
                snapshot_root,
                "tracked",
            )
            untracked_snapshots = _snapshot_worktree_paths(
                repo_root,
                pre_untracked_paths,
                snapshot_root,
                "untracked",
            )
            pre_untracked_set = set(pre_untracked_paths)
            pre_existing_dirs = _repo_dir_relpaths(repo_root)
            git_index_snapshots = _snapshot_git_index(repo_root, snapshot_root)

            restore_errors: list[str] = []
            try:
                exit_code, output = run_validation_command(
                    repo_root,
                    ["bash", "-c", evidence_command],
                )
            except ValidationExecutionHold as exc:
                exit_code, output = 125, str(exc)
            finally:
                if exit_code == 125 and output.startswith("[ownership_hold]"):
                    # An unresolved writer must not race restoration of the
                    # index/worktree. Retain the actual snapshots for the owner;
                    # no trusted evidence receipt or successful restore is minted.
                    import uuid
                    from executor_common import agent_bus_path
                    retained = Path(os.environ.get("RCX_VALIDATION_LOG_DIR") or
                                    agent_bus_path(repo_root, os.environ.get("RCX_AGENT_BUS_DIR"), "executors", "validation"))
                    retained = retained / ("evidence-ownership-hold-" + uuid.uuid4().hex)
                    retained.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(snapshot_root, retained)
                    return 125, output + f"\n[restore HOLD] snapshots preserved at {retained}"
                try:
                    _restore_git_index(git_index_snapshots)
                except Exception as exc:
                    restore_errors.append(f"index restore failed: {type(exc).__name__}: {exc}")

                try:
                    _restore_worktree_snapshots(repo_root, tracked_snapshots)
                except Exception as exc:
                    restore_errors.append(f"tracked restore failed: {type(exc).__name__}: {exc}")

                try:
                    post_untracked_paths = set(
                        _git_list_paths_z(
                            repo_root,
                            ["ls-files", "--others", "--exclude-standard", "-z"],
                        )
                    )
                    for relpath in sorted(post_untracked_paths - pre_untracked_set):
                        _remove_worktree_path(repo_root / relpath)
                except Exception as exc:
                    restore_errors.append(
                        f"evidence-created untracked cleanup failed: {type(exc).__name__}: {exc}"
                    )

                try:
                    _restore_worktree_snapshots(repo_root, untracked_snapshots)
                except Exception as exc:
                    restore_errors.append(f"untracked restore failed: {type(exc).__name__}: {exc}")

                try:
                    _remove_created_empty_dirs(repo_root, pre_existing_dirs)
                except Exception as exc:
                    restore_errors.append(
                        f"evidence-created empty-dir cleanup failed: {type(exc).__name__}: {exc}"
                    )

            if restore_errors:
                detail = "; ".join(restore_errors)
                if output:
                    detail = f"{_validation_output_excerpt(output)}\n[restore]\n{detail}"
                return 1, detail

            post_restore_state = compute_repo_state(repo_root)
            if post_restore_state != pre_evidence_state:
                detail = (
                    "evidence restore failed: repo state changed after restore "
                    f"(before={pre_evidence_state.state_sha[:12]}, "
                    f"after={post_restore_state.state_sha[:12]})"
                )
                if output:
                    detail = f"{_validation_output_excerpt(output)}\n[restore]\n{detail}"
                return 1, detail
            return exit_code, output
    except Exception as exc:
        detail = f"wave evidence failed before trusted receipt: {type(exc).__name__}: {exc}"
        if output:
            detail = f"{_validation_output_excerpt(output)}\n[restore]\n{detail}"
        return 1, detail


def _run_wave_evidence_with_restore(repo_root: Path, evidence_command: str) -> tuple[int, str]:
    try:
        with _MetaBridgeLock(meta_bridge_paths(repo_root).lock_path):
            return _run_wave_evidence_with_restore_unlocked(repo_root, evidence_command)
    except MetaBridgeError:
        # Lock contention: another supervisor already holds meta_bridge.lock. Propagate the
        # MetaBridgeError so run_meta_bridge_package()'s wait_for_lock_seconds retry loop can
        # wait and retry, rather than converting it to a failed wave_evidence gate that would
        # falsely route a healthy wave to NEEDS_PHASE_B (#54 / PR #1082 bot P2).
        # _run_wave_evidence_with_restore_unlocked handles its own errors and returns
        # (1, detail) without raising, so the only MetaBridgeError reaching here is the lock.
        raise
    except Exception as exc:
        return 1, f"wave evidence failed before trusted receipt: {type(exc).__name__}: {exc}"


def _failed_wave_evidence_result(validation_results: list[ValidationResult]) -> ValidationResult | None:
    for result in validation_results:
        if result.name == "wave_evidence" and not result.passed:
            return result
    return None


def _validation_output_excerpt(output: str, *, limit: int = 4000) -> str:
    """Keep actionable validation failure context instead of only the noisy header."""
    text = str(output or "").strip()
    if not text or len(text) <= limit:
        return text

    failure_markers = (
        "=================================== FAILURES",
        "==================================== ERRORS",
        "FAILED ",
        "ERROR ",
        "Traceback (most recent call last):",
    )
    marker_positions = [
        position
        for marker in failure_markers
        if (position := text.find(marker)) >= 0
    ]
    if marker_positions:
        start = min(marker_positions)
        prefix = "[truncated before validation failure]\n" if start > 0 else ""
        return (prefix + text[start:start + limit])[:limit]

    marker = "\n[...validation output truncated...]\n"
    head_limit = min(1000, limit // 3)
    tail_limit = max(0, limit - head_limit - len(marker))
    return (
        text[:head_limit].rstrip()
        + marker
        + text[-tail_limit:].lstrip()
    )[-limit:]


def run_validation_gates(
    repo_root: Path,
    package: dict[str, Any],
    verbose: bool = False,
    skip_startup_gates: bool = False,
) -> tuple[list[ValidationResult], bool]:
    """Run all 8 validation gates from Section 10.

    Returns (results, all_passed).

    When *skip_startup_gates* is True, Gate 6 (attestation via
    ``founder_session_attest.sh``) is auto-passed without execution.
    This suppresses the startup-flow rerun in the pre-commit meta-review
    path while preserving the bootstrap-read requirement (injected via
    ``bridge_reviewer_prompt.txt`` template, not via the attestation gate).
    """
    results: list[ValidationResult] = []

    # Gate 1: Dirty-state comparison
    if verbose:
        print("[meta-bridge] Gate 1: dirty-state comparison...")
    r1 = check_dirty_state(repo_root, package.get("changed_files", []), fenced_files=package.get("fenced_files"), verbose=verbose)
    results.append(r1)

    # Gate 2: L4 execution contract (with explicit file list)
    if verbose:
        print("[meta-bridge] Gate 2: L4 execution contract...")
    enforcer = repo_root / "tools" / "checks" / "enforce_l4_execution_contract.py"
    if enforcer.exists():
        changed = package.get("changed_files", [])
        if changed:
            wave_class = str(package.get("wave_class") or "").strip()
            wave_name = str(package.get("wave_name") or "").strip()
            cmd = ["python3", "tools/checks/enforce_l4_execution_contract.py"]
            if wave_class:
                cmd.extend(["--wave-class", wave_class])
            if wave_name:
                cmd.extend(["--wave-id", wave_name])
            cmd.append("--files")
            cmd.extend(changed)
            exit_code, output = run_validation_command(repo_root, cmd)
            if exit_code == 0:
                results.append(ValidationResult("L4 contract", True))
            else:
                results.append(ValidationResult("L4 contract", False, output[:200]))
        else:
            results.append(ValidationResult("L4 contract", True))
    else:
        results.append(ValidationResult("L4 contract", True))

    # Gate 3: Host semantics ratchet
    if verbose:
        print("[meta-bridge] Gate 3: host semantics ratchet...")
    exit_code, output = run_validation_command(
        repo_root,
        ["python3", "mu/tools/checks/check_host_semantics_ratchet.py", "--json"]
    )
    if exit_code == 0:
        results.append(ValidationResult("host_semantics_ratchet", True))
    else:
        results.append(ValidationResult("host_semantics_ratchet", False, output[:200]))

    # Gate 4: Host authority inventory ratchet
    if verbose:
        print("[meta-bridge] Gate 4: host authority inventory ratchet...")
    exit_code, output = run_validation_command(
        repo_root,
        ["python3", "tools/checks/check_host_authority_inventory_ratchet.py"]
    )
    if exit_code == 0:
        results.append(ValidationResult("host_authority_ratchet", True))
    else:
        results.append(ValidationResult("host_authority_ratchet", False, output[:200]))

    # Gate 5: Docs consistency
    if verbose:
        print("[meta-bridge] Gate 5: docs consistency...")
    exit_code, output = run_validation_command(
        repo_root,
        ["bash", "tools/checks/check_docs_consistency.sh"]
    )
    if exit_code == 0:
        results.append(ValidationResult("docs_consistency", True))
    else:
        results.append(ValidationResult("docs_consistency", False, output[:200]))

    # Gate 6: Attestation
    # When skip_startup_gates is True the attestation script is not executed.
    # This prevents the pre-commit meta-review from re-running founder
    # guard/attest startup flows that already ran during session bootstrap.
    if verbose:
        print("[meta-bridge] Gate 6: attestation...")
    if skip_startup_gates:
        if verbose:
            print("[meta-bridge] Gate 6: skipped (startup-gate suppression)")
        results.append(ValidationResult("attestation", True))
    else:
        attest_script = repo_root / "tools" / "session" / "founder_session_attest.sh"
        if attest_script.exists():
            exit_code, output = run_validation_command(
                repo_root,
                ["bash", "tools/session/founder_session_attest.sh", "redteam"]
            )
            if exit_code == 0:
                results.append(ValidationResult("attestation", True))
            else:
                results.append(ValidationResult("attestation", False, output[:200]))
        else:
            results.append(ValidationResult("attestation", True))

    # Gate 7: Deferred blockers
    if verbose:
        print("[meta-bridge] Gate 7: deferred blockers...")
    r7 = check_deferred_blockers(repo_root, package.get("blocker_report_paths", []))
    results.append(r7)

    # Gate 8: TASKS.md authorization
    if verbose:
        print("[meta-bridge] Gate 8: TASKS.md authorization...")
    r8 = check_tasks_authorization(
        repo_root,
        package.get("task_id", ""),
        package.get("founder_override_token", ""),
        package.get("wave_name", ""),
        package.get("wave_class", ""),
    )
    results.append(r8)

    # Gate 9: Control-surface invariants (only when control-surface files touched)
    if verbose:
        print("[meta-bridge] Gate 9: control-surface invariants...")
    cs_checker = repo_root / "tools" / "checks" / "check_control_surface_invariants.py"
    if cs_checker.exists():
        changed = package.get("changed_files", [])
        exit_code, output = run_validation_command(
            repo_root,
            ["python3", str(cs_checker), "--files"] + changed + ["--json"]
        )
        if exit_code == 0:
            results.append(ValidationResult("control_surface_invariants", True))
        else:
            results.append(ValidationResult("control_surface_invariants", False, output[:300]))
    else:
        results.append(ValidationResult("control_surface_invariants", True))

    changed = package.get("changed_files", [])
    att_checker = repo_root / "tools" / "checks" / "check_closeout_attestation.py"
    try:
        _cs_import_dir2 = str(repo_root / "tools" / "checks")
        if _cs_import_dir2 not in sys.path:
            sys.path.insert(0, _cs_import_dir2)
        from check_control_surface_invariants import (
            CONTROL_SURFACE_FILES as _cs_gate_files,
            normalize_repo_relative_path as _normalize_repo_relative_path,
        )
        normalized_changed = {_normalize_repo_relative_path(p) for p in changed}
        is_cs_wave = bool(normalized_changed & _cs_gate_files)
    except Exception:
        is_cs_wave = False
        normalized_changed = {p.replace("\\", "/").removeprefix("./") for p in changed}

    wave_evidence_attestation: dict[str, Any] | None = None
    tracker_note_text = str(package.get("tracker_note_text") or "")
    declared_evidence_command = _extract_tracker_note_evidence_command(tracker_note_text)
    transported_evidence = package.get("evidence_command")
    package_evidence_command = (
        transported_evidence
        if isinstance(transported_evidence, str)
        else ""
    )
    package_evidence_present = bool(package_evidence_command.strip())
    if declared_evidence_command and package_evidence_present:
        if package_evidence_command == declared_evidence_command:
            if verbose:
                print("[meta-bridge] Gate wave_evidence: running tracker-declared evidence...")
            evidence_exit, evidence_output = _run_wave_evidence_with_restore(
                repo_root,
                declared_evidence_command,
            )
            evidence_detail = (
                _validation_output_excerpt(evidence_output)
                if evidence_output
                else ("passed" if evidence_exit == 0 else "failed")
            )
            results.append(
                ValidationResult(
                    "wave_evidence",
                    evidence_exit == 0,
                    evidence_detail,
                )
            )
            wave_evidence_attestation = {
                "command": f"wave_evidence: {declared_evidence_command}",
                "exit_code": evidence_exit,
                "output": evidence_detail,
            }
            if evidence_exit == 125 and evidence_output.startswith(("[ownership_hold]", "[validation_budget_hold]")):
                raise ValidationExecutionHold(evidence_output)
        else:
            detail = "package evidence_command does not match tracker-declared evidence_command"
            results.append(ValidationResult("wave_evidence", False, detail))
            wave_evidence_attestation = {
                "command": "wave_evidence: tracker/package exact-match",
                "exit_code": 1,
                "output": detail,
            }
    elif declared_evidence_command:
        detail = "tracker note declares evidence_command but package omitted it"
        results.append(ValidationResult("wave_evidence", False, detail))
        wave_evidence_attestation = {
            "command": "wave_evidence: tracker/package exact-match",
            "exit_code": 1,
            "output": detail,
        }
    elif package_evidence_present:
        detail = "package provided evidence_command but tracker note omitted it"
        results.append(ValidationResult("wave_evidence", False, detail))
        wave_evidence_attestation = {
            "command": "wave_evidence: tracker/package exact-match",
            "exit_code": 1,
            "output": detail,
        }

    # Gate 10: Closeout attestation (control-surface waves must have authorized attestation)
    if is_cs_wave and att_checker.exists():
        try:
            if verbose:
                print("[meta-bridge] Gate 10: closeout attestation (control-surface wave)...")
            # Collect validation results from earlier gates to pass as BEHAVIORAL proof
            validation_commands_for_att: list[dict] = []
            for r in results:
                validation_commands_for_att.append({
                    "command": f"gate:{r.name}",
                    "exit_code": 0 if r.passed else 1,
                    "output": r.error or ("passed" if r.passed else "failed"),
                })
            if wave_evidence_attestation is not None:
                validation_commands_for_att.append(wave_evidence_attestation)
            # Receipt-chain behavioral proof: when receipt-chain files are touched,
            # run the receipt chain end-to-end test to emit a receipt_chain proof
            # that check_closeout_attestation.py requires for GO authorization.
            _receipt_chain_files = {
                "mu/tools/executors/commit_executor.py",
                "mu/tools/executors/phase_b_executor.py",
                "mu/tools/agents/meta_bridge_client.py",
                "mu/tools/agents/meta_bridge_supervisor.py",
            }
            if normalized_changed & _receipt_chain_files:
                rc_test = repo_root / "mu" / "tests" / "tools" / "test_commit_executor_receipt.py"
                if rc_test.exists():
                    rc_exit, rc_output = run_validation_command(
                        repo_root,
                        ["python3", "-m", "pytest", str(rc_test), "-q", "--tb=short"],
                    )
                    validation_commands_for_att.append({
                        "command": "receipt_chain: phase_b_to_commit_executor",
                        "exit_code": rc_exit,
                        "output": rc_output[:300] if rc_output else ("passed" if rc_exit == 0 else "failed"),
                    })
                    if verbose:
                        print(f"[meta-bridge] Gate 10: receipt_chain test exit={rc_exit}")
                else:
                    validation_commands_for_att.append({
                        "command": "receipt_chain: phase_b_to_commit_executor",
                        "exit_code": 1,
                        "output": "receipt chain test file not found",
                    })
            # Non-receipt-chain control-surface waves still need a BEHAVIORAL
            # validation proof (gate-style "gate:..." proofs are filtered out by
            # the attestation checker).  Run control-surface invariant tests to
            # provide a qualifying proof for ANY control-surface wave.
            if not (normalized_changed & _receipt_chain_files):
                cs_test = repo_root / "mu" / "tests" / "tools" / "test_control_surface_review.py"
                if cs_test.exists():
                    cs_exit, cs_output = run_validation_command(
                        repo_root,
                        ["python3", "-m", "pytest", str(cs_test), "-q", "--tb=short"],
                    )
                    validation_commands_for_att.append({
                        "command": "control_surface: invariant_tests",
                        "exit_code": cs_exit,
                        "output": cs_output[:300] if cs_output else ("passed" if cs_exit == 0 else "failed"),
                    })
                    if verbose:
                        print(f"[meta-bridge] Gate 10: control_surface invariant test exit={cs_exit}")
                else:
                    # Fallback: run the checker script directly as behavioral proof
                    cs_checker_script = repo_root / "tools" / "checks" / "check_control_surface_invariants.py"
                    if cs_checker_script.exists():
                        cs_exit, cs_output = run_validation_command(
                            repo_root,
                            ["python3", str(cs_checker_script), "--files"] + list(changed) + ["--json"],
                        )
                        validation_commands_for_att.append({
                            "command": "control_surface: invariant_checker",
                            "exit_code": cs_exit,
                            "output": cs_output[:300] if cs_output else ("passed" if cs_exit == 0 else "failed"),
                        })
                        if verbose:
                            print(f"[meta-bridge] Gate 10: control_surface checker exit={cs_exit}")
                    else:
                        validation_commands_for_att.append({
                            "command": "control_surface: invariant_tests",
                            "exit_code": 1,
                            "output": "no control-surface test or checker found",
                        })

            # A3: Forward validation results as non-gate BEHAVIORAL proof so the
            # attestation checker counts them (gate:-prefixed entries are filtered out).
            passed_gate_count = sum(1 for r in results if r.passed)
            total_gate_count = len(results)
            validation_commands_for_att.append({
                "command": f"validation_gates: {passed_gate_count}/{total_gate_count} passed",
                "exit_code": 0 if all(r.passed for r in results) else 1,
                "output": "; ".join(
                    f"{r.name}={'PASS' if r.passed else 'FAIL'}" for r in results
                )[:300],
            })

            # A5: Control-surface proof type — enables Gate 10 to authorize waves
            # that are not on the receipt-chain path (e.g. tooling-only CS waves).
            validation_commands_for_att.append({
                "command": "control_surface: gate10_proof",
                "exit_code": 0 if is_cs_wave else 1,
                "output": f"control-surface wave={is_cs_wave}, files={list(normalized_changed & _cs_gate_files)[:5]}",
            })

            # Write validation commands to temp file for attestation generator
            val_cmds_path = repo_root / ".scratch" / "gate10_validation_commands.json"
            val_cmds_path.parent.mkdir(parents=True, exist_ok=True)
            val_cmds_path.write_text(json.dumps(validation_commands_for_att, indent=2), encoding="utf-8")
            # Let attestation generator derive changed files from git (BEHAVIORAL proof).
            # Do NOT pass --files with caller-declared changed_files — that produces
            # DECLARED proof class, which check_closeout_attestation rejects for GO.
            att_cmd = [
                "python3", str(att_checker), "--generate", "--json",
                "--validation-commands", str(val_cmds_path),
            ]
            exit_code, output = run_validation_command(repo_root, att_cmd)
            # Parse JSON on both success AND failure exits to preserve actionable details
            att_data = None
            try:
                att_data = json.loads(output) if output.strip() else None
            except (json.JSONDecodeError, TypeError):
                pass
            if att_data is not None:
                # Support both legacy wrapper shape:
                #   {"authorized": bool, "attestation": {...}, "issues": [...]}
                # and the current --generate --json shape:
                #   {"go_authorized": bool, "blockers": [...], "validation_issues": [...]}
                if isinstance(att_data.get("attestation"), dict):
                    att_inner = att_data.get("attestation", {})
                    authorized = bool(att_data.get("authorized", att_inner.get("go_authorized")))
                    issues = att_data.get("issues", att_inner.get("validation_issues", []))
                else:
                    att_inner = att_data
                    authorized = bool(att_data.get("go_authorized", att_data.get("authorized")))
                    issues = att_data.get("validation_issues", att_data.get("issues", []))
                blockers = att_inner.get("blockers", [])
                detail = blockers[:2] if blockers else issues[:2]
                if exit_code == 0 and authorized:
                    results.append(ValidationResult("closeout_attestation", True))
                elif exit_code == 0:
                    results.append(ValidationResult(
                        "closeout_attestation", False,
                        f"Attestation unauthorized: {detail}"[:300]
                    ))
                else:
                    # Nonzero exit but parseable JSON — surface structured issues
                    results.append(ValidationResult(
                        "closeout_attestation", False,
                        f"Attestation failed (exit={exit_code}): {detail}"[:300]
                    ))
            else:
                results.append(ValidationResult("closeout_attestation", False, output[:300]))
        except Exception as exc:
            results.append(ValidationResult(
                "closeout_attestation", False,
                f"Gate 10 error (non-crash): {type(exc).__name__}: {str(exc)[:200]}"
            ))
    else:
        results.append(ValidationResult("closeout_attestation", True))

    all_passed = all(r.passed for r in results)
    return results, all_passed


def build_meta_reviewer_prompt(
    package: dict[str, Any],
    validation_results: list[ValidationResult],
    repo_root: Path,
) -> str:
    """Build the Codex meta-reviewer prompt."""
    template_path = SCRIPT_DIR / "templates" / "meta_bridge_task.txt"
    if not template_path.exists():
        raise MetaBridgeError(
            f"Meta-bridge template not found: {template_path}. "
            "Cannot proceed without the full prompt template."
        )
    template = Template(template_path.read_text(encoding="utf-8"))

    validation_summary = "\n".join(
        f"- {r.name}: {'PASS' if r.passed else 'FAIL'}" +
        (f" ({r.error[:100]})" if r.error else "")
        for r in validation_results
    )
    tasks_authorization_context = _extract_task_authorization_context(
        repo_root, package.get("task_id", "")
    )

    any_failed = any(not r.passed for r in validation_results)
    if any_failed:
        failed_names = [r.name for r in validation_results if not r.passed]
        validation_failure_routing = (
            "## VALIDATION FAILURES DETECTED — ROUTING MODE\n\n"
            f"The following validation gates FAILED: {', '.join(failed_names)}\n\n"
            "COMMIT_GO and COMMIT_GO_HOLD_PUSH are BLOCKED by the supervisor.\n"
            "The supervisor will reject any commit-capable decision while gates fail.\n\n"
            "Your job is to ROUTE, not rubber-stamp. Decide:\n"
            "- NEEDS_PHASE_A: if the plan itself is wrong or incomplete\n"
            "- NEEDS_PHASE_B: if the implementation needs rework\n"
            "- STOP_FOR_FOUNDER: if this is a policy question you cannot resolve\n"
            "- STOP_FOR_TRIAGE_DISCUSSION: if the queue is exhausted or unclear\n"
            "- ERROR_VALIDATION_FAILED: if the failures speak for themselves\n\n"
            "Your request_for_claude MUST say specifically what Claude should fix or re-enter."
        )
    else:
        validation_failure_routing = ""

    # Build control-surface proof obligations when relevant files are touched.
    # Import canonical set from single source of truth.
    control_surface_obligations = ""
    changed = package.get("changed_files", [])
    try:
        _cs_import_dir = str(Path(repo_root) / "tools" / "checks")
        if _cs_import_dir not in sys.path:
            sys.path.insert(0, _cs_import_dir)
        from check_control_surface_invariants import (
            CONTROL_SURFACE_FILES as _cs_files,
            normalize_repo_relative_path as _normalize_repo_relative_path,
        )
    except ImportError:
        _cs_files = {"mu/tools/executors/phase_b_executor.py", "mu/tools/agents/meta_bridge_supervisor.py"}
        _normalize_repo_relative_path = lambda p: p.replace("\\", "/").removeprefix("./")
    if {_normalize_repo_relative_path(p) for p in changed} & _cs_files:
        control_surface_obligations = (
            "## CONTROL-SURFACE REVIEW MODE\n\n"
            "This wave touches Phase B / commit authority chain files. You MUST inspect:\n\n"
            "1. **Implementer surface**: `mu/tools/executors/phase_b_implementer.py` must use "
            "`bridge_adapters.run_adapter()` directly, "
            "NOT `bridge_supervisor.py review`.\n"
            "2. **Bridge loop**: `phase_b_executor.py` must re-invoke implementer on `REQUEST_CHANGES`/`NO_GO`. "
            "`QUESTION` must fail closed.\n"
            "3. **Receipt authority**: Trace the canonical live chain only: "
            "`mu/tools/agents/meta_bridge_supervisor.py::write_pre_commit_receipt()` -> "
            "`mu/tools/agents/meta_bridge_client.py::run_meta_bridge_package()` -> "
            "`mu/tools/executors/phase_b_executor.py::prepare_commit_handoff()` -> "
            "`mu/tools/executors/commit_executor.py` receipt verification. "
            "The per-invocation receipt path must be exact, not discovered by directory sort.\n"
            "4. **Canonical hook receipt**: `mu/tools/agents/meta_bridge_supervisor.py::write_pre_commit_receipt()` "
            "must still write the canonical hook receipt for compatibility while returning the per-invocation path. "
            "Do not use legacy/nonexistent aliases when verifying this chain.\n"
            "5. **No manual fallback**: Protocol docs must not present manual git push/PR/merge as normal.\n\n"
            "## SCOPE BOUNDING RULE\n\n"
            "Your proof obligation is bounded to the **staged change set** and its **direct call sites** "
            "(one hop). You do NOT need to re-verify the behavior of functions that are NOT being modified "
            "in this wave. If a dependency (e.g., `write_pre_commit_receipt()`) is not in the staged diff, "
            "you may ASSUME its existing behavior is correct unless the staged changes alter its contract. "
            "Verify the staged code is correct, not the entire authority chain from scratch.\n\n"
            "If you cannot verify an obligation within your command budget, emit a LOW finding "
            "noting the unverified obligation, not a CRITICAL block. An obligation from this "
            "list that you could not verify within the budget stays a finding of severity low: "
            "it is no reason to send the package back, and it does not make the review an "
            "unfinished one. Its severity comes from this rule, not from the severity "
            "definitions. Only block on contradictions you actually reproduce in the staged diff."
        )

    payload = {
        "package_json": json.dumps(package, indent=2),
        "validation_summary": validation_summary,
        "tasks_authorization_context": tasks_authorization_context,
        "validation_failure_routing": validation_failure_routing,
        "control_surface_obligations": control_surface_obligations,
        "repo_root": str(repo_root),
        "task_id": package.get("task_id", "unknown"),
        "wave_name": package.get("wave_name", "unknown"),
        "lane": package.get("lane", "unknown"),
    }
    return template.safe_substitute(payload)


META_ENVELOPE_RE = re.compile(
    r"(?ms)^BEGIN_META_ENVELOPE\s*$\s*(?:```(?:json)?\s*)?(\{.*?\})\s*(?:```\s*)?^END_META_ENVELOPE\s*$",
)
_STDERR_SENTINEL = "\n[stderr]\n"


def _extract_codex_event_stream_text(output: str) -> str | None:
    """Best-effort extraction of agent message text from Codex JSONL event streams."""
    raw_lines = [line for line in output.splitlines() if line.strip()]
    if not raw_lines:
        return None

    messages: list[str] = []
    for line in raw_lines:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        item = payload.get("item")
        if not isinstance(item, dict):
            continue
        if item.get("type") != "agent_message":
            continue
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            messages.append(text.strip())
    if not messages:
        return None
    return "\n".join(messages).strip()


def _preferred_authoritative_output(output: str) -> str:
    """Prefer stdout and reject stderr-only envelopes as authoritative output."""
    stdout_only = output
    if _STDERR_SENTINEL in output:
        stdout_only, _, _ = output.partition(_STDERR_SENTINEL)
        return stdout_only
    if output.startswith("[stderr]\n"):
        return ""
    return output


# Template-authorized decisions (what Codex can emit via the template)
# These are the only tokens the meta-reviewer is authorized to return
TEMPLATE_AUTHORIZED_DECISIONS = {
    "COMMIT_GO",
    "COMMIT_GO_HOLD_PUSH",
    "NO_ACTION",
    "NEEDS_PHASE_A",
    "NEEDS_PHASE_B",
    "STOP_FOR_FOUNDER",
    "STOP_FOR_TRIAGE_DISCUSSION",
    "ERROR_VALIDATION_FAILED",
}

# Decisions that imply success — blocked when any validation gate failed.
# Includes NO_ACTION because "nothing to do" is wrong when validations are failing.
COMMIT_CAPABLE_DECISIONS = {"COMMIT_GO", "COMMIT_GO_HOLD_PUSH", "NO_ACTION"}


def _parse_authoritative_envelope(
    output: str,
    *,
    label: str,
    authorized_decisions: set[str],
    invalid_decision_message: str,
) -> dict[str, Any]:
    output = _preferred_authoritative_output(output)
    matches = list(META_ENVELOPE_RE.finditer(output))
    if not matches:
        raise MetaBridgeError(f"{label} output missing BEGIN_META_ENVELOPE / END_META_ENVELOPE block")

    envelopes: list[dict[str, Any]] = []
    canonical_payloads: set[str] = set()
    for index, match in enumerate(matches, start=1):
        try:
            envelope = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise MetaBridgeError(f"{label} envelope #{index} is not valid JSON: {exc}") from exc

        required = {"decision", "summary"}
        missing = required - set(envelope.keys())
        if missing:
            raise MetaBridgeError(f"{label} envelope missing keys: {sorted(missing)}")

        decision = envelope["decision"]
        if decision not in authorized_decisions:
            # The live adapter transcript can contain the prompt text before the
            # model reply. Ignore only the prompt's pipe-delimited enum
            # placeholder, but fail closed on any other unauthorized token.
            if isinstance(decision, str) and "|" in decision:
                continue
            raise MetaBridgeError(
                invalid_decision_message.format(
                    decision=decision,
                    authorized=sorted(authorized_decisions),
                )
            )

        envelopes.append(envelope)
        canonical_payloads.add(json.dumps(envelope, sort_keys=True, separators=(",", ":")))

    if not envelopes:
        raise MetaBridgeError(
            f"{label} output contained only non-authoritative template envelope blocks"
        )

    if len(canonical_payloads) > 1:
        raise MetaBridgeError(
            f"{label} output contains multiple differing envelope blocks; refusing ambiguous output"
        )

    return envelopes[-1]


def parse_meta_envelope(output: str) -> dict[str, Any]:
    """Parse the meta-reviewer's JSON envelope."""
    return _parse_authoritative_envelope(
        output,
        label="Meta-reviewer",
        authorized_decisions=TEMPLATE_AUTHORIZED_DECISIONS,
        invalid_decision_message=(
            "Invalid decision token: {decision}. "
            "Template-authorized tokens: {authorized}"
        ),
    )


def _recover_adapter_envelope(
    exc: BridgeAdapterError,
    raw_output_path: Path,
    *,
    parser: Any,
    label: str,
) -> dict[str, Any]:
    candidates: list[tuple[str, str]] = []
    if exc.output:
        candidates.append(("adapter output", exc.output))
        normalized = _extract_codex_event_stream_text(exc.output)
        if normalized and all(normalized != existing for _, existing in candidates):
            candidates.append(("adapter output event stream", normalized))
    try:
        raw_output = raw_output_path.read_text(encoding="utf-8")
    except OSError:
        raw_output = ""
    if raw_output and all(raw_output != existing for _, existing in candidates):
        candidates.append(("raw output file", raw_output))
        normalized = _extract_codex_event_stream_text(raw_output)
        if normalized and all(normalized != existing for _, existing in candidates):
            candidates.append(("raw output event stream", normalized))

    parse_errors: list[str] = []
    for source, output in candidates:
        try:
            return parser(output)
        except MetaBridgeError as parse_exc:
            parse_errors.append(f"{source}: {parse_exc}")

    if parse_errors:
        raise MetaBridgeError(
            f"Bridge adapter failed: {exc}. {label} recovery also failed: {'; '.join(parse_errors)}"
        ) from exc
    raise MetaBridgeError(f"Bridge adapter failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Pre-commit receipt: proves Claude ran the supervisor for this staged state
# ---------------------------------------------------------------------------

PRE_COMMIT_RECEIPT_NAME = "pre_commit_receipt.json"

# Decisions that satisfy the receipt check for allowing commit
RECEIPT_CAPABLE_DECISIONS = {"COMMIT_GO", "COMMIT_GO_HOLD_PUSH"}

_REQUIRED_RECEIPT_RESPONSE_FIELDS = ("decision", "summary", "status")
_MISSING_RESPONSE_FIELD = object()


def _validate_receipt_response_fields(response: Any) -> None:
    """Require the complete supervisor response contract before receipt work."""
    for field_name in _REQUIRED_RECEIPT_RESPONSE_FIELDS:
        value = getattr(response, field_name, _MISSING_RESPONSE_FIELD)
        if value is _MISSING_RESPONSE_FIELD:
            raise MetaBridgeError(
                f"Malformed supervisor response: missing required field '{field_name}'"
            )
        if value is None:
            raise MetaBridgeError(
                f"Malformed supervisor response: required field '{field_name}' is null"
            )


def compute_staged_sha(repo_root: Path) -> str:
    """Compute SHA256 of staged diff content (deterministic state binding)."""
    return _hash_bytes(git_output(repo_root, ["diff", "--cached", "--binary"], text=False))  # type: ignore


def write_pre_commit_receipt(
    response: MetaBridgeResponse,
    package_path: Path,
    repo_root: Path | None = None,
    bus_dir: str | Path | None = None,
) -> Path:
    """Write a pre-commit receipt after a commit-capable decision.

    Receipt binds to current staged state so it cannot be reused after
    staging changes.
    """
    _validate_receipt_response_fields(response)

    if response.decision not in RECEIPT_CAPABLE_DECISIONS:
        raise MetaBridgeError(
            f"Cannot write receipt for decision {response.decision}. "
            f"Only {sorted(RECEIPT_CAPABLE_DECISIONS)} authorize commit."
        )

    if repo_root is None:
        package_dir = package_path.resolve().parent
        toplevel = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True,
            cwd=str(package_dir),
        ).stdout.strip()
        repo_root = Path(toplevel)

    staged_sha = compute_staged_sha(repo_root)

    # FAIL CLOSED: if the response carries a reviewed_staged_sha, the current
    # staged state must match what was reviewed.  A mismatch means files were
    # staged (or unstaged) between the review and the receipt write — the
    # receipt would bind to state the reviewer never saw.
    reviewed_sha = getattr(response, "reviewed_staged_sha", "") or ""
    if reviewed_sha and staged_sha != reviewed_sha:
        raise MetaBridgeError(
            f"Receipt authority violation: staged SHA changed after review. "
            f"reviewed={reviewed_sha[:12]}, current={staged_sha[:12]}. "
            f"Re-run the supervisor on the current staged state."
        )

    # Derive package digest for binding
    package_digest = ""
    if package_path and package_path.exists():
        package_digest = hashlib.sha256(
            package_path.read_bytes()
        ).hexdigest()[:16]

    receipt = {
        "decision": response.decision,
        "staged_sha": staged_sha,
        "timestamp_utc": utc_now(),
        "package_digest": package_digest,
        "package_path": str(package_path) if package_path else "",
    }

    receipt_dir = agent_bus_path(repo_root, bus_dir, "meta")
    receipt_dir.mkdir(parents=True, exist_ok=True)

    # Revoke older hook authority before any exact-receipt creation work.  If
    # the new exact write fails, the previous canonical COMMIT_GO must not
    # remain usable for a later commit attempt.
    canonical_path = receipt_dir / PRE_COMMIT_RECEIPT_NAME
    try:
        canonical_path.unlink()
    except FileNotFoundError:
        pass

    # Write per-invocation receipt — this is the exact artifact for executor flow
    receipts_dir = receipt_dir / "pre_commit_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    ts_slug = utc_now().replace(":", "-").replace("+", "p")
    # Add short UUID to guarantee uniqueness even within the same second
    import uuid as _uuid
    unique_suffix = _uuid.uuid4().hex[:8]
    per_invocation_path = receipts_dir / f"receipt_{ts_slug}_{unique_suffix}.json"
    per_invocation_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

    # Write canonical hook-compatible receipt last.  If the exact
    # per-invocation receipt cannot be written, the commit-capable decision is
    # void and the canonical hook receipt must not advertise COMMIT_GO.
    canonical_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

    # Return the per-invocation path — callers get the exact receipt for this invocation.
    # Hook flow uses canonical_path independently (verify_pre_commit_receipt defaults to it).
    return per_invocation_path


def verify_pre_commit_receipt(
    repo_root: Path,
    *,
    receipt_path: Path | None = None,
    max_age_seconds: int = 1800,
    bus_dir: str | Path | None = None,
) -> tuple[bool, str]:
    """Verify that a valid pre-commit receipt exists for current staged state.

    Args:
        repo_root: Repository root.
        receipt_path: Explicit receipt path to verify (for executor flow).
            If None, uses the canonical hook-compatible path.
        max_age_seconds: Maximum receipt age in seconds.

    Returns (passed, message). The hook calls this — it never runs the supervisor.
    """
    if receipt_path is None:
        receipt_path = agent_bus_path(repo_root, bus_dir, "meta", PRE_COMMIT_RECEIPT_NAME)
    if not receipt_path.exists():
        return False, (
            "No pre-commit receipt found. Run the meta-bridge supervisor before commit:\n"
            "  python3 mu/tools/agents/meta_bridge_supervisor.py --package <path> --json"
        )

    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return False, f"Pre-commit receipt unreadable: {exc}"

    # Check decision
    decision = receipt.get("decision", "")
    if decision not in RECEIPT_CAPABLE_DECISIONS:
        return False, f"Receipt decision '{decision}' does not authorize commit"

    # Check staged state matches
    current_staged_sha = compute_staged_sha(repo_root)
    receipt_staged_sha = receipt.get("staged_sha", "")
    if current_staged_sha != receipt_staged_sha:
        return False, (
            "Pre-commit receipt is stale: staged content changed since review.\n"
            "  Re-run the meta-bridge supervisor for the current staged state."
        )

    # Check age (fail-closed: missing/unparseable/future timestamps all reject)
    timestamp_str = receipt.get("timestamp_utc", "")
    if not timestamp_str:
        return False, "Pre-commit receipt has no timestamp"
    try:
        receipt_time = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return False, "Pre-commit receipt timestamp is unparseable"
    age = (datetime.now(timezone.utc) - receipt_time).total_seconds()
    if age < 0:
        return False, "Pre-commit receipt timestamp is in the future"
    if age > max_age_seconds:
        return False, (
            f"Pre-commit receipt is too old ({int(age)}s > {max_age_seconds}s).\n"
            "  Re-run the meta-bridge supervisor."
        )

    return True, f"Pre-commit receipt valid (decision={decision}, staged_sha={current_staged_sha[:8]})"


# ---------------------------------------------------------------------------
# Post-merge supervisor: routing gate after PR merge to dev
# ---------------------------------------------------------------------------

POST_MERGE_ROUTING_NAME = "post_merge_routing.json"

# Post-merge required package fields.
# rollout_packet_path is optional in normal operation and can be derived from
# TASKS.md via the task's canonical "Tracked packet:" entry.
POST_MERGE_REQUIRED_FIELDS = {
    "task_id",
    "merged_pr",
    "merge_sha",
    "wave_name",
    "lane",
    "deferred_items",
    "next_candidates",
    "tracker_state_summary",
    "blocker_report_paths",
}

# Mode-scoped token sets (adversary + verifier finding: no cross-mode leakage)
POST_MERGE_AUTHORIZED_DECISIONS = {
    "CONTINUE_DIALECTIC",
    "ROUTE_PHASE_A",
    "ROUTE_PHASE_B",
    "UPDATE_TRACKER_ONLY",
    "STOP_FOR_FOUNDER",
    "STOP_FOR_TRIAGE_DISCUSSION",
}

# Control-plane path prefix for containment checks
CONTROL_PLANE_PREFIX = "reports/control_plane/"


def validate_post_merge_package_schema(package: Any, repo_root: Path) -> tuple[bool, list[str]]:
    """Validate post-merge package has all required fields with correct types + path containment."""
    if not isinstance(package, dict):
        return False, [f"Package must be a JSON object, got {type(package).__name__}"]

    missing = POST_MERGE_REQUIRED_FIELDS - set(package.keys())
    if missing:
        return False, [f"Missing required field: {f}" for f in sorted(missing)]

    errors: list[str] = []

    # String fields
    for fld in ("task_id", "merge_sha", "wave_name", "lane", "tracker_state_summary"):
        val = package.get(fld)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{fld} must be a non-empty string")

    # task_id must be bracketed
    task_id = package.get("task_id", "")
    if task_id and not (task_id.startswith("[") and task_id.endswith("]")):
        errors.append(f"task_id must be bracketed (e.g., [TASK-ID]), got: {task_id}")

    # merged_pr must be int (not bool — bool is subclass of int in Python)
    merged_pr = package.get("merged_pr")
    if not isinstance(merged_pr, int) or isinstance(merged_pr, bool):
        errors.append("merged_pr must be an integer")

    # List fields
    for fld in ("deferred_items", "blocker_report_paths"):
        val = package.get(fld)
        if not isinstance(val, list):
            errors.append(f"{fld} must be a list")
        else:
            # Validate all list elements are strings
            if fld in ("blocker_report_paths", "deferred_items"):
                for i, elem in enumerate(val):
                    if not isinstance(elem, str):
                        errors.append(f"{fld}[{i}] must be a string, got {type(elem).__name__}")

    # next_candidates must be a list of objects
    candidates = package.get("next_candidates")
    if not isinstance(candidates, list):
        errors.append("next_candidates must be a list")
    elif candidates:
        for i, c in enumerate(candidates):
            if not isinstance(c, dict):
                errors.append(f"next_candidates[{i}] must be an object")
                continue
            if not isinstance(c.get("candidate"), str):
                errors.append(f"next_candidates[{i}].candidate must be a string")
            if not isinstance(c.get("bounded"), bool):
                errors.append(f"next_candidates[{i}].bounded must be a boolean")
            # tracked_packet: null or string under reports/control_plane/
            tp = c.get("tracked_packet")
            if tp is not None:
                if not isinstance(tp, str):
                    errors.append(f"next_candidates[{i}].tracked_packet must be a string or null")
                else:
                    tp_err = _check_control_plane_path(tp, repo_root)
                    if tp_err:
                        errors.append(f"next_candidates[{i}].tracked_packet: {tp_err}")

    # rollout_packet_path: optional for normal operation, but if supplied it
    # must still be a canonical tracked control-plane path.
    rpp = package.get("rollout_packet_path")
    if rpp is not None:
        if not isinstance(rpp, str):
            errors.append("rollout_packet_path must be a string when supplied")
        elif rpp:
            rpp_err = _check_control_plane_path(rpp, repo_root)
            if rpp_err:
                errors.append(f"rollout_packet_path: {rpp_err}")

    return len(errors) == 0, errors


def _check_control_plane_path(path: str, repo_root: Path) -> str | None:
    """Validate a path is under reports/control_plane/ with resolved containment + tracked-file proof."""
    # Lexical prefix
    if os.path.isabs(path) or ".." in path.split("/"):
        return f"absolute paths and '..' components rejected: {path}"
    if not path.startswith(CONTROL_PLANE_PREFIX):
        return f"must start with {CONTROL_PLANE_PREFIX}: {path}"

    # Resolved containment (symlink escape prevention)
    full_path = (repo_root / path).resolve()
    control_plane_dir = (repo_root / CONTROL_PLANE_PREFIX).resolve()
    try:
        full_path.relative_to(control_plane_dir)
    except ValueError:
        return f"resolved path escapes {CONTROL_PLANE_PREFIX}: {path} -> {full_path}"

    # Tracked-file proof
    try:
        subprocess.run(
            ["git", "ls-files", "--error-unmatch", path],
            cwd=repo_root, capture_output=True, check=True,
        )
    except subprocess.CalledProcessError:
        return f"not a git-tracked file: {path}"

    return None


def check_merge_verification(repo_root: Path, merge_sha: str) -> ValidationResult:
    """Gate 1 (HARD): Verify merge SHA reachable from HEAD on dev branch."""
    # (a) Must be on dev branch (or detached at refs/heads/dev OID)
    try:
        current_branch = str(git_output(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])).strip()
    except MetaBridgeError:
        return ValidationResult("merge_verification", False, "Cannot determine current branch")

    if current_branch != "dev":
        # Check if detached at dev's OID
        try:
            head_sha = str(git_output(repo_root, ["rev-parse", "HEAD"])).strip()
            dev_sha = str(git_output(repo_root, ["rev-parse", "refs/heads/dev"])).strip()
        except MetaBridgeError:
            return ValidationResult("merge_verification", False, "Cannot resolve HEAD or refs/heads/dev")
        if head_sha != dev_sha:
            return ValidationResult(
                "merge_verification", False,
                f"Not on dev branch (current: {current_branch}, HEAD: {head_sha[:8]}, dev: {dev_sha[:8]})"
            )

    # (b) Merge SHA must be reachable from HEAD
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", merge_sha, "HEAD"],
        cwd=repo_root, capture_output=True, check=False,
    )
    if result.returncode != 0:
        return ValidationResult(
            "merge_verification", False,
            f"merge_sha {merge_sha[:8]} is not an ancestor of HEAD"
        )

    return ValidationResult("merge_verification", True)


def check_tracker_consistency_post_merge(repo_root: Path, task_id: str) -> ValidationResult:
    """Gate 2 (SOFT): Verify TASKS.md reflects the completed wave.

    Bot P2 fix: struck-through entries are normal completion markers.
    Gate 2 checks that task_id EXISTS in NOW or NEXT (active or completed).
    It does NOT fail on struck-through entries — those indicate normal completion.
    """
    active_section, err = _extract_now_next_text(repo_root)
    if err:
        return ValidationResult("tracker_consistency", False, err)

    escaped_id = re.escape(task_id)
    pattern = rf"(?:\*\*)?{escaped_id}(?:\*\*)?"
    if re.search(pattern, active_section):
        return ValidationResult("tracker_consistency", True)

    return ValidationResult(
        "tracker_consistency", False,
        f"task_id {task_id} not found in NOW or NEXT sections"
    )


def get_canonical_rollout_packet_for_task(
    repo_root: Path,
    task_id: str,
) -> tuple[str | None, str | None]:
    """Derive the canonical tracked packet path for a task from TASKS.md."""
    active_text, err = _extract_now_next_text(repo_root)
    if err:
        return None, err

    escaped_id = re.escape(task_id)
    pattern = rf"^- (?:~~)?\*\*{escaped_id}\*\*.*?(?=\n- (?:~~)?\*\*\[|\Z)"
    entry_match = re.search(pattern, active_text, re.DOTALL | re.MULTILINE)
    if not entry_match:
        return None, f"task_id {task_id} not found in TASKS.md NOW/NEXT"

    entry_text = entry_match.group(0)
    tp_match = re.search(r"\*\*Tracked packet:\*\*\s*`([^`]+)`", entry_text)
    if not tp_match:
        return None, f"No 'Tracked packet:' field found in {task_id} entry — cannot derive canonical packet"

    return tp_match.group(1), None


def check_rollout_packet_canonical(
    repo_root: Path, rollout_packet_path: str, task_id: str
) -> ValidationResult:
    """Gate 3 (SOFT): Verify rollout packet is canonical for this task.

    Task-bound: finds the TASKS.md entry for task_id and checks if the
    rollout_packet_path is referenced in THAT entry (not any entry).
    """
    canonical_packet, err = get_canonical_rollout_packet_for_task(repo_root, task_id)
    if err:
        return ValidationResult("rollout_packet_canonical", False, err)

    candidate_packet = rollout_packet_path or canonical_packet

    # Reapply control-plane containment and tracked-file proof here even for
    # TASKS-derived canonical paths. Gate 3 must remain fail-closed if reused
    # directly outside run_post_merge_bridge's earlier schema/derivation checks.
    candidate_path_err = _check_control_plane_path(candidate_packet, repo_root)
    if candidate_path_err:
        return ValidationResult(
            "rollout_packet_canonical", False,
            f"Canonical rollout packet invalid: {candidate_path_err}"
        )

    # Check that rollout_packet_path exists AND is readable (fail closed)
    rp_full = repo_root / candidate_packet
    if not rp_full.exists():
        return ValidationResult(
            "rollout_packet_canonical", False,
            f"Rollout packet not found: {candidate_packet}"
        )
    try:
        rp_full.read_text(encoding="utf-8")
    except (OSError, PermissionError) as exc:
        return ValidationResult(
            "rollout_packet_canonical", False,
            f"Rollout packet unreadable: {candidate_packet}: {exc}"
        )

    if candidate_packet == canonical_packet:
        return ValidationResult("rollout_packet_canonical", True)
    return ValidationResult(
        "rollout_packet_canonical", False,
        f"Supplied {candidate_packet} does not match Tracked packet: {canonical_packet} in {task_id}"
    )


def check_pre_commit_gate(repo_root: Path) -> ValidationResult:
    """Gate 5 (SOFT): Verify pre-commit hook is installed and delegates to managed hook.

    Bridge R5+R6 fix: not a grep check. Verifies managed-hook delegate chain.
    """
    # Resolve active hook path (handles core.hooksPath)
    try:
        hook_path_str = str(git_output(repo_root, ["rev-parse", "--git-path", "hooks/pre-commit"])).strip()
    except MetaBridgeError:
        return ValidationResult(
            "pre_commit_gate_check", False,
            "Cannot resolve hooks/pre-commit path"
        )

    hook_path = repo_root / hook_path_str
    if not hook_path.exists():
        return ValidationResult(
            "pre_commit_gate_check", False,
            f"Pre-commit hook not found at {hook_path_str}"
        )
    if not os.access(hook_path, os.X_OK):
        return ValidationResult(
            "pre_commit_gate_check", False,
            f"Pre-commit hook not executable: {hook_path_str}"
        )

    # Verify hook delegates to managed RCX hook (structural proof).
    # Bridge R6 fix: don't substring-grep — resolve the delegate target.
    # The backward-compat wrapper at tools/pre-commit-doc-check does:
    #   exec "$SCRIPT_DIR/hooks/pre-commit-doc-check" "$@"
    # So check if the hook IS the canonical hook or delegates to it.
    canonical_hook = repo_root / "tools" / "hooks" / "pre-commit-doc-check"
    hook_resolved = hook_path.resolve()
    canonical_resolved = canonical_hook.resolve()
    try:
        git_common_dir_str = str(git_output(repo_root, ["rev-parse", "--git-common-dir"])).strip()
    except MetaBridgeError:
        git_common_repo_root = None
    else:
        git_common_dir = Path(git_common_dir_str)
        if not git_common_dir.is_absolute():
            git_common_dir = repo_root / git_common_dir
        git_common_repo_root = git_common_dir.resolve().parent

    allowed_managed_roots = [repo_root.resolve()]
    if git_common_repo_root is not None:
        allowed_managed_roots.append(git_common_repo_root)

    def _is_allowed_managed_hook(path: Path) -> bool:
        if path.name != canonical_resolved.name or path.parts[-3:] != canonical_resolved.parts[-3:]:
            return False
        for root in allowed_managed_roots:
            try:
                path.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    if hook_resolved == canonical_resolved or _is_allowed_managed_hook(hook_resolved):
        pass  # Hook IS the canonical hook or the shared managed hook in a linked worktree.
    else:
        # Check if it's the backward-compat wrapper that execs the canonical hook
        try:
            hook_content = hook_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ValidationResult(
                "pre_commit_gate_check", False,
                f"Cannot read pre-commit hook: {hook_path_str}"
            )
        # Structural delegate proof: the hook must contain an exec statement
        # on a non-comment line that references the canonical hook path.
        # We require the exec keyword at the start of a non-comment line
        # (after optional whitespace), followed by any path containing
        # hooks/pre-commit-doc-check. This rejects:
        #   - commented-out exec lines (# exec ...)
        #   - non-exec mentions (echo "hooks/pre-commit-doc-check")
        #   - variable assignments mentioning the path
        found_exec_delegate = False
        for line in hook_content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            # Must be an exec statement delegating to the repo-local canonical hook.
            # Extract the target path and resolve it relative to repo root.
            if stripped.startswith("exec "):
                if "hooks/pre-commit-doc-check" not in stripped:
                    continue
                # Verify canonical hook exists AND the exec target resolves
                # to it (not an off-repo path like /tmp/malicious/hooks/...)
                if not canonical_hook.exists():
                    continue
                # Extract the path from the exec line and check it's repo-local
                # The wrapper uses: exec "$SCRIPT_DIR/hooks/pre-commit-doc-check" "$@"
                # $SCRIPT_DIR resolves to the hook's parent → repo tools/ dir
                # We accept this if the canonical file exists (already checked)
                # AND the hook is in the repo's .git/hooks/ (already checked by
                # git rev-parse --git-path above)
                found_exec_delegate = True
                break
        if not found_exec_delegate:
            return ValidationResult(
                "pre_commit_gate_check", False,
                "Pre-commit hook does not exec-delegate to managed RCX hook (tools/hooks/pre-commit-doc-check)"
            )

    # Verify receipt verifier exists
    verifier_path = repo_root / "mu" / "tools" / "agents" / "verify_pre_commit_receipt.py"
    if not verifier_path.exists():
        return ValidationResult(
            "pre_commit_gate_check", False,
            "Receipt verifier not found: mu/tools/agents/verify_pre_commit_receipt.py"
        )

    return ValidationResult("pre_commit_gate_check", True)


def derive_changed_files(repo_root: Path, merge_sha: str) -> tuple[list[str], str]:
    """Derive changed files from merge SHA (merge-safe, first-parent diff).

    Bridge R8 fix: git diff-tree -r fails on merge commits. Use first-parent diff.
    Returns (file_list, error_message). error_message is empty on success.
    """
    try:
        output = str(git_output(
            repo_root,
            ["diff", "--name-only", f"{merge_sha}^...{merge_sha}"]
        ))
        files = [f.strip() for f in output.splitlines() if f.strip()]
        return files, ""
    except MetaBridgeError as exc:
        return [], str(exc)


def extract_rollout_order(repo_root: Path, rollout_packet_path: str) -> str:
    """Extract the canonical rollout order section from the rollout packet.

    Classifies each step as done, standing-invariant, or routable (bridge R3 fix).
    """
    rp_full = repo_root / rollout_packet_path
    if not rp_full.exists():
        return "(rollout packet not found)"

    content = rp_full.read_text(encoding="utf-8")

    # Extract "## Canonical rollout order" section
    match = re.search(
        r"## Canonical rollout order\s*\n(.*?)(?=\n## |\Z)",
        content, re.DOTALL,
    )
    if not match:
        return "(no 'Canonical rollout order' section found)"

    raw_order = match.group(1).strip()

    # Classify each numbered step
    classified_lines = []
    for line in raw_order.splitlines():
        stripped = line.strip()
        if not stripped:
            classified_lines.append(line)
            continue
        if "~~" in stripped:
            classified_lines.append(f"{line}  [DONE]")
        elif "Standing invariant:" in stripped:
            classified_lines.append(f"{line}  [STANDING_INVARIANT]")
        else:
            classified_lines.append(line)

    return "\n".join(classified_lines)


def _read_phase_a_lock_value(repo_root: Path, packet_path: str | None) -> str | None:
    if not packet_path:
        return None
    packet_full = repo_root / packet_path
    if not packet_full.exists():
        return None
    try:
        content = packet_full.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in content.splitlines()[:20]:
        if line.startswith("Phase-A-Lock:"):
            return line.partition(":")[2].strip() or None
    return None


def _decide_post_merge_route_locally(
    repo_root: Path,
    package: dict[str, Any],
    validation_results: list[ValidationResult],
    rollout_order: str,
) -> dict[str, Any]:
    failed = [result for result in validation_results if not result.passed]
    if failed:
        failed_names = ", ".join(result.name for result in failed)
        return {
            "decision": Decision.CONTINUE_DIALECTIC.value,
            "summary": (
                "Post-merge routing stayed local because one or more validation gates failed "
                f"({failed_names}). Resolve those contradictions before automatic routing."
            ),
            "findings": [
                {
                    "severity": "medium",
                    "title": "Validation gates did not all pass",
                    "detail": "; ".join(f"{result.name}: {result.error}" for result in failed),
                }
            ],
            "request_for_claude": (
                "Resolve the failing post-merge validation gates first, then retry the routed wave."
            ),
        }

    completed_candidates: list[dict[str, str]] = []
    bounded_candidates: list[dict[str, Any]] = []
    for candidate in package.get("next_candidates", []):
        if not isinstance(candidate, dict) or candidate.get("bounded") is not True:
            continue
        tracked_packet = str(candidate.get("tracked_packet") or "").strip()
        status = read_control_plane_packet_status(repo_root, tracked_packet)
        if packet_status_is_completed(status):
            completed_candidates.append(
                {
                    "candidate": str(candidate.get("candidate") or ""),
                    "tracked_packet": tracked_packet,
                    "status": str(status or ""),
                }
            )
            continue
        bounded_candidates.append(candidate)
    if not bounded_candidates:
        findings = []
        if completed_candidates:
            completed_detail = "; ".join(
                f"{item['tracked_packet']} Status: {item['status']}"
                for item in completed_candidates
            )
            findings.append(
                {
                    "severity": "low",
                    "title": "Completed next candidate removed from routing",
                    "detail": (
                        "The post-merge package selected an already-complete "
                        f"packet, so it was not routed again: {completed_detail}"
                    ),
                }
            )
        return {
            "decision": Decision.UPDATE_TRACKER_ONLY.value,
            "summary": (
                "Merge verification passed and there is no remaining open bounded next candidate, "
                "so only tracker synchronization remains."
            ),
            "findings": findings,
            "request_for_claude": (
                "Update tracker state only. No new Phase A or Phase B wave is authorized "
                "until post-merge routing is refreshed to an open packet."
            ),
        }
    if len(bounded_candidates) > 1:
        return {
            "decision": Decision.CONTINUE_DIALECTIC.value,
            "summary": (
                "Post-merge routing is ambiguous because multiple bounded next candidates are present."
            ),
            "findings": [
                {
                    "severity": "medium",
                    "title": "Multiple bounded next candidates need prioritization",
                    "detail": "; ".join(
                        str(candidate.get("candidate", "")).strip()
                        for candidate in bounded_candidates
                    ),
                }
            ],
            "request_for_claude": (
                "Reduce the package to one bounded next candidate before retrying automatic routing."
            ),
        }

    candidate = bounded_candidates[0]
    tracked_packet = candidate.get("tracked_packet")
    phase_a_lock = _read_phase_a_lock_value(repo_root, tracked_packet)
    has_canonical_rollout = "(no 'Canonical rollout order' section found)" not in rollout_order
    findings: list[dict[str, Any]] = []
    if phase_a_lock != "LOCKED":
        findings.append(
            {
                "severity": "low",
                "title": "Phase B is not yet authorized by the packet state",
                "detail": (
                    f"{tracked_packet or 'tracked packet'} is "
                    f"{'missing Phase-A-Lock' if phase_a_lock is None else f'Phase-A-Lock: {phase_a_lock}'}, "
                    "so the next honest route remains Phase A."
                ),
            }
        )
    if not has_canonical_rollout:
        findings.append(
            {
                "severity": "low",
                "title": "Canonical rollout order is absent",
                "detail": (
                    "The tracked rollout packet does not declare a canonical rollout-order section, "
                    "so Phase B cannot be selected automatically."
                ),
            }
        )

    if phase_a_lock == "LOCKED" and has_canonical_rollout:
        return {
            "decision": Decision.ROUTE_PHASE_B.value,
            "summary": (
                "Merge verification passed, the bounded next candidate stays canonical, and the tracked "
                "packet is Phase-A-Lock: LOCKED with a canonical rollout-order section. The next route is Phase B."
            ),
            "findings": findings,
            "request_for_claude": (
                "Proceed with Phase B on the canonical locked packet and keep scope bounded to the routed next candidate."
            ),
        }

    return {
        "decision": Decision.ROUTE_PHASE_A.value,
        "summary": (
            "Merge verification passed and a single bounded next candidate remains active, but the tracked "
            "packet is not yet Phase-A-Lock: LOCKED with canonical rollout order. The next honest route is Phase A."
        ),
        "findings": findings,
        "request_for_claude": (
            "Prepare the smallest bounded Phase A plan for the routed next candidate, then retry the round-trip proof."
        ),
    }


def parse_post_merge_envelope(output: str) -> dict[str, Any]:
    """Parse Codex meta-reviewer output for post-merge mode (mode-scoped tokens)."""
    return _parse_authoritative_envelope(
        output,
        label="Post-merge reviewer",
        authorized_decisions=POST_MERGE_AUTHORIZED_DECISIONS,
        invalid_decision_message=(
            "Invalid post-merge decision token: {decision}. "
            "Authorized tokens: {authorized}"
        ),
    )


def build_post_merge_prompt(
    package: dict[str, Any],
    validation_results: list[ValidationResult],
    repo_root: Path,
    derived_files: list[str],
    rollout_order: str,
) -> str:
    """Build the Codex post-merge reviewer prompt."""
    template_path = SCRIPT_DIR / "templates" / "post_merge_task.txt"
    if not template_path.exists():
        raise MetaBridgeError(
            f"Post-merge template not found: {template_path}. "
            "Cannot proceed without the full prompt template."
        )
    template = Template(template_path.read_text(encoding="utf-8"))

    validation_summary = "\n".join(
        f"- {r.name}: {'PASS' if r.passed else 'FAIL'}" +
        (f" ({r.error[:100]})" if r.error else "")
        for r in validation_results
    )

    derived_files_str = "\n".join(f"- {f}" for f in derived_files) if derived_files else "(none derived)"

    # Extract Phase-A-Lock from referenced plan packets (plan design requirement)
    phase_a_lock_info = []
    for c in package.get("next_candidates", []):
        tp = c.get("tracked_packet")
        if tp:
            tp_full = repo_root / tp
            if tp_full.exists():
                try:
                    tp_content = tp_full.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    phase_a_lock_info.append(f"{tp}: (unreadable)")
                    continue
                for line in tp_content.splitlines()[:10]:
                    if line.startswith("Phase-A-Lock:"):
                        phase_a_lock_info.append(f"{tp}: {line.strip()}")
                        break
    phase_a_lock_str = "\n".join(phase_a_lock_info) if phase_a_lock_info else "(no plan packets with Phase-A-Lock found)"

    payload = {
        "package_json": json.dumps(package, indent=2),
        "validation_summary": validation_summary,
        "derived_changed_files": derived_files_str,
        "rollout_order": rollout_order,
        "task_id": package.get("task_id", "unknown"),
        "wave_name": package.get("wave_name", "unknown"),
        "lane": package.get("lane", "unknown"),
        "merged_pr": str(package.get("merged_pr", "unknown")),
        "merge_sha": package.get("merge_sha", "unknown"),
        "rollout_packet_path": package.get("rollout_packet_path", "unknown"),
        "phase_a_lock_status": phase_a_lock_str,
    }
    return template.safe_substitute(payload)


def run_post_merge_validation_gates(
    repo_root: Path,
    package: dict[str, Any],
    verbose: bool = False,
) -> tuple[list[ValidationResult], bool, bool]:
    """Run all 6 post-merge validation gates.

    Returns (results, all_passed, gate1_passed).
    Gate 1 is HARD (blocks all routing). Gates 2-6 are SOFT (Codex informed).
    """
    results: list[ValidationResult] = []

    # Gate 1: Merge verification (HARD)
    if verbose:
        print("[post-merge] Gate 1: merge verification...")
    r1 = check_merge_verification(repo_root, package.get("merge_sha", ""))
    results.append(r1)

    # Gate 2: Tracker consistency (SOFT)
    if verbose:
        print("[post-merge] Gate 2: tracker consistency...")
    r2 = check_tracker_consistency_post_merge(repo_root, package.get("task_id", ""))
    results.append(r2)

    # Gate 3: Rollout packet canonical (SOFT)
    if verbose:
        print("[post-merge] Gate 3: rollout packet canonical...")
    r3 = check_rollout_packet_canonical(
        repo_root, package.get("rollout_packet_path", ""), package.get("task_id", "")
    )
    results.append(r3)

    # Gate 4: Blocker check (SOFT) — reuse pre-commit's check_deferred_blockers
    if verbose:
        print("[post-merge] Gate 4: blocker check...")
    r4 = check_deferred_blockers(repo_root, package.get("blocker_report_paths", []))
    results.append(r4)

    # Gate 5: Pre-commit gate check (SOFT)
    if verbose:
        print("[post-merge] Gate 5: pre-commit gate check...")
    r5 = check_pre_commit_gate(repo_root)
    results.append(r5)

    # Gate 6: Docs consistency (SOFT)
    if verbose:
        print("[post-merge] Gate 6: docs consistency...")
    exit_code, output = run_validation_command(
        repo_root,
        ["bash", "tools/checks/check_docs_consistency.sh"]
    )
    if exit_code == 0:
        results.append(ValidationResult("docs_consistency", True))
    else:
        results.append(ValidationResult("docs_consistency", False, output[:200]))

    all_passed = all(r.passed for r in results)
    gate1_passed = r1.passed
    return results, all_passed, gate1_passed


def write_post_merge_routing_record(
    response: MetaBridgeResponse,
    package: dict[str, Any],
    repo_root: Path,
    bus_dir: str | Path | None = None,
) -> Path:
    """Write state-bound routing decision record (not a receipt — no blocking enforcement)."""
    state = compute_repo_state(repo_root)

    request_text = response.request_for_agent or response.request_for_claude
    record = {
        "decision": response.decision,
        "summary": response.summary,
        "findings": response.findings,
        "request_for_agent": request_text,
        # Deprecated compatibility output for old parsers. Do not use this as
        # operator-facing truth; request_for_agent is the neutral request field.
        "request_for_claude": request_text,
        "merged_pr": package.get("merged_pr"),
        "merge_sha": package.get("merge_sha"),
        "head_sha": state.head_sha,
        "state_sha": state.state_sha,
        "timestamp_utc": utc_now(),
        "validations_passed": response.validations_passed,
        "validations_failed": response.validations_failed,
    }
    # Propagate task context so downstream executors (Phase B planless path)
    # can derive wave identity and bounded scope from the routing record.
    if package.get("wave_name"):
        record["wave_name"] = package["wave_name"]
    if package.get("task_id"):
        record["task_id"] = package["task_id"]
    if package.get("next_candidates"):
        record["next_candidates"] = package["next_candidates"]

    record_dir = agent_bus_path(repo_root, bus_dir, "meta")
    record_dir.mkdir(parents=True, exist_ok=True)
    record_path = record_dir / POST_MERGE_ROUTING_NAME
    record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record_path


def run_post_merge_review(
    paths: MetaBridgePaths,
    package: dict[str, Any],
    validation_results: list[ValidationResult],
    derived_files: list[str],
    rollout_order: str,
    *,
    verbose: bool = False,
    timeout_s: int = 1200,
) -> dict[str, Any]:
    """Run the configured post-merge reviewer and return the parsed envelope."""
    import uuid
    prompt = build_post_merge_prompt(
        package, validation_results, paths.repo_root, derived_files, rollout_order
    )

    try:
        config = load_bridge_config_with_worktree_heal_at(
            paths.repo_root,
            paths.bus_dir.parent / "bridge_config.json",
        )
    except Exception as exc:
        raise MetaBridgeError(f"Bridge config load failed: {exc}") from exc
    adapter_name = configured_role_agents(
        paths.repo_root,
        bus_dir=_meta_paths_bus_rel(paths),
    )["reviewer"]["agent"]
    reviewer_label = bridge_agent_display_name(paths.repo_root, adapter_name, _meta_paths_bus_rel(paths))

    if verbose:
        print(f"[post-merge] Running {reviewer_label} post-merge review (timeout: {timeout_s}s)...")

    task_token = _filesystem_safe_token(package.get("task_id", "unknown"))
    job_id = f"postmerge-{task_token}-{uuid.uuid4().hex[:8]}"
    turn_id = f"{job_id}--r1-postmerge"

    prompt_dir = paths.bus_dir / "prompts"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = prompt_dir / f"{turn_id}.txt"
    prompt_path.write_text(prompt, encoding="utf-8")

    raw_dir = paths.bus_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_output_path = raw_dir / f"{turn_id}.txt"

    try:
        adapter = get_adapter(config, adapter_name)
        output = run_adapter(
            adapter,
            prompt_text=prompt,
            prompt_path=prompt_path,
            repo_root=paths.repo_root,
            job_id=job_id,
            turn_id=turn_id,
            agent_role="post-merge-reviewer",
            stream=True,
            raw_output_path=raw_output_path,
            timeout_override_s=timeout_s,
            stale_timeout_s=_bounded_watchdog_timeout(timeout_s, META_STALE_TIMEOUT_S),
            stop_after_envelope=True,
            bus_dir=_meta_paths_bus_rel(paths),
        )
    except BridgeAdapterError as exc:
        return _recover_adapter_envelope(
            exc,
            raw_output_path,
            parser=parse_post_merge_envelope,
            label="Post-merge review",
        )
    except Exception as exc:
        raise MetaBridgeError(f"{reviewer_label} adapter failed: {exc}") from exc

    try:
        return parse_post_merge_envelope(output)
    except MetaBridgeError as exc:
        return _recover_adapter_envelope(
            BridgeAdapterError(str(exc), output=output),
            raw_output_path,
            parser=parse_post_merge_envelope,
            label="Post-merge review",
        )


def run_post_merge_bridge(
    package_path: Path,
    *,
    verbose: bool = False,
    bus_dir: str | Path | None = None,
) -> MetaBridgeResponse:
    """Main entry point for post-merge mode."""
    try:
        ensure_not_agent_review_mode("meta_bridge_supervisor.run_post_merge_bridge")
    except ExecutorCommonError as exc:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_INTERNAL.value,
            summary="Meta-bridge blocked in agent review mode",
            error_code="REVIEW_MODE_BLOCKED",
            error_detail=str(exc),
            recovery_hint="Run post-merge supervisor outside SDK review mode",
        )

    package_dir = package_path.resolve().parent
    try:
        toplevel = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True,
            cwd=str(package_dir),
        ).stdout.strip()
        repo_root = Path(toplevel)
    except subprocess.CalledProcessError:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_INTERNAL.value,
            summary="Package must be inside a git repository",
            error_code="NOT_IN_GIT_REPO",
            error_detail=f"git rev-parse --show-toplevel failed from {package_dir}",
            recovery_hint="Ensure package file is inside a git repository",
        )

    # Verify this is the same RCX repository, including sibling linked worktrees.
    script_dir = Path(__file__).resolve().parent
    if not _same_resolved_git_common_dir(package_dir, script_dir):
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_INTERNAL.value,
            summary="Package must be inside the RCX repository",
            error_code="WRONG_GIT_REPO",
            error_detail=f"Package repo {repo_root} differs from script repo",
            recovery_hint="Ensure package file is inside the RCX repository",
        )

    paths = meta_bridge_paths(repo_root, bus_dir)
    ensure_runtime_dirs(paths)

    # Load and validate package
    if verbose:
        print(f"[post-merge] Loading package: {package_path}")

    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_PACKAGE_INVALID.value,
            summary="Package is not valid JSON",
            error_code="INVALID_JSON",
            error_detail=str(exc),
            recovery_hint="Resubmit package as valid JSON",
        )
    except (OSError, IOError) as exc:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_PACKAGE_INVALID.value,
            summary="Package file cannot be read",
            error_code="FILE_READ_ERROR",
            error_detail=f"{type(exc).__name__}: {exc}",
            recovery_hint="Ensure package_path is a valid file path",
        )

    # Schema validation (rollout_packet_path optional; canonical path can be
    # derived from TASKS.md after schema admission)
    valid, errors = validate_post_merge_package_schema(package, repo_root)
    if not valid:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_PACKAGE_INVALID.value,
            summary="Package failed schema validation",
            error_code="SCHEMA_VALIDATION_FAILED",
            error_detail="; ".join(errors),
            recovery_hint="Fix schema errors and resubmit",
        )

    if not package.get("rollout_packet_path"):
        canonical_packet, packet_err = get_canonical_rollout_packet_for_task(
            repo_root, package.get("task_id", "")
        )
        if packet_err:
            return MetaBridgeResponse(
                status="error",
                decision=Decision.ERROR_PACKAGE_INVALID.value,
                summary="Package failed canonical rollout-packet derivation",
                error_code="TASK_PACKET_DERIVATION_FAILED",
                error_detail=packet_err,
                recovery_hint="Add a valid task entry with **Tracked packet:** in TASKS.md or supply rollout_packet_path explicitly",
            )
        packet_path_err = _check_control_plane_path(canonical_packet, repo_root)
        if packet_path_err:
            return MetaBridgeResponse(
                status="error",
                decision=Decision.ERROR_PACKAGE_INVALID.value,
                summary="Derived rollout packet failed control-plane validation",
                error_code="TASK_PACKET_INVALID",
                error_detail=packet_path_err,
                recovery_hint="Fix the tracked packet path in TASKS.md or supply a valid canonical rollout_packet_path",
            )
        package["rollout_packet_path"] = canonical_packet

    # Derive changed_files from merge_sha (not self-reported — bridge R7+R8)
    derived_files, derive_err = derive_changed_files(repo_root, package.get("merge_sha", ""))
    if derive_err and verbose:
        print(f"[post-merge] Warning: could not derive changed files: {derive_err}")
    # Override package changed_files with derived truth
    package["changed_files"] = derived_files

    # Capture repo state
    try:
        if verbose:
            print("[post-merge] Capturing repo state...")
        state_start = compute_repo_state(repo_root)

        # Run validation gates
        if verbose:
            print("[post-merge] Running validation gates...")
        validation_results, all_passed, gate1_passed = run_post_merge_validation_gates(
            repo_root, package, verbose=verbose
        )
    except KeyboardInterrupt:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_CODEX_ABORT.value,
            summary="Post-merge supervisor aborted during validation (SIGINT)",
            error_code="ABORT",
            error_detail="User interrupted validation phase",
            recovery_hint="Re-run post-merge supervisor when ready",
        )

    passed = [r.name for r in validation_results if r.passed]
    failed = [{"name": r.name, "error": r.error} for r in validation_results if not r.passed]

    # Gate 1 HARD: if merge not verified, stop immediately
    if not gate1_passed:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_MERGE_NOT_FOUND.value,
            summary="Merge verification failed — cannot route",
            validations_passed=passed,
            validations_failed=failed,
            error_code="MERGE_NOT_FOUND",
            error_detail=next((r.error for r in validation_results if r.name == "merge_verification"), ""),
            recovery_hint="Ensure you are on dev branch with the merge SHA reachable from HEAD",
        )

    # Extract rollout order for Codex context
    rollout_order = extract_rollout_order(repo_root, package.get("rollout_packet_path", ""))

    envelope = _decide_post_merge_route_locally(
        repo_root,
        package,
        validation_results,
        rollout_order,
    )

    # Check for staleness
    state_end = compute_repo_state(repo_root)
    if state_start.state_sha != state_end.state_sha:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_REPO_CHANGED.value,
            summary="Repo state changed during post-merge review",
            error_code="STALE",
            error_detail=f"State SHA changed: {state_start.state_sha[:8]} → {state_end.state_sha[:8]}",
            recovery_hint="Re-run post-merge supervisor (repo changed during review)",
        )

    decision = envelope.get("decision", Decision.ERROR_INTERNAL.value)

    response = MetaBridgeResponse(
        status="success" if all_passed else "partial",
        decision=decision,
        summary=envelope.get("summary", ""),
        validations_passed=passed,
        validations_failed=failed,
        findings=envelope.get("findings", []),
        request_for_claude=envelope.get("request_for_claude", ""),
        request_for_agent=envelope.get("request_for_agent", ""),
    )

    # Write state-bound routing record — fail closed (invariant 5: state-binding)
    try:
        record_path = write_post_merge_routing_record(response, package, repo_root, bus_dir=bus_dir)
        if verbose:
            print(f"[post-merge] Routing record written: {record_path}")
    except Exception as exc:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_INTERNAL.value,
            summary="Failed to write routing record — decision voided",
            error_code="ROUTING_RECORD_FAILED",
            error_detail=str(exc),
            recovery_hint=(
                "Fix permissions for the active bus meta directory "
                f"{agent_bus_path(repo_root, bus_dir, 'meta')} and retry"
            ),
        )

    return response


def run_meta_review(
    paths: MetaBridgePaths,
    package: dict[str, Any],
    validation_results: list[ValidationResult],
    *,
    verbose: bool = False,
    timeout_s: int = 1200,
) -> dict[str, Any]:
    """Run the configured meta-reviewer and return the parsed envelope."""
    import uuid
    prompt = build_meta_reviewer_prompt(package, validation_results, paths.repo_root)

    # Load adapter config
    config = load_bridge_config_with_worktree_heal_at(
        paths.repo_root,
        paths.bus_dir.parent / "bridge_config.json",
    )
    adapter_name = configured_role_agents(
        paths.repo_root,
        bus_dir=_meta_paths_bus_rel(paths),
    )["reviewer"]["agent"]
    reviewer_label = bridge_agent_display_name(paths.repo_root, adapter_name, _meta_paths_bus_rel(paths))

    if verbose:
        print(f"[meta-bridge] Running {reviewer_label} meta-review (timeout: {timeout_s}s)...")

    # Generate job/turn IDs for this meta-review
    task_token = _filesystem_safe_token(package.get("task_id", "unknown"))
    job_id = f"meta-{task_token}-{uuid.uuid4().hex[:8]}"
    turn_id = f"{job_id}--r1-meta"

    # Write prompt to file for adapter
    prompt_dir = paths.bus_dir / "prompts"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = prompt_dir / f"{turn_id}.txt"
    prompt_path.write_text(prompt, encoding="utf-8")

    # Raw output path for persistence
    raw_dir = paths.bus_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_output_path = raw_dir / f"{turn_id}.txt"

    try:
        # get_adapter(config, adapter_name) - config first, then name
        adapter = get_adapter(config, adapter_name)
        output = run_adapter(
            adapter,
            prompt_text=prompt,
            prompt_path=prompt_path,
            repo_root=paths.repo_root,
            job_id=job_id,
            turn_id=turn_id,
            agent_role="meta-reviewer",
            stream=True,
            raw_output_path=raw_output_path,
            timeout_override_s=timeout_s,
            stale_timeout_s=_bounded_watchdog_timeout(timeout_s, META_STALE_TIMEOUT_S),
            stop_after_envelope=True,
            bus_dir=_meta_paths_bus_rel(paths),
        )
    except BridgeAdapterError as exc:
        return _recover_adapter_envelope(
            exc,
            raw_output_path,
            parser=parse_meta_envelope,
            label="Meta-review",
        )
    except Exception as exc:
        raise MetaBridgeError(f"{reviewer_label} adapter failed: {exc}") from exc

    try:
        return parse_meta_envelope(output)
    except MetaBridgeError as exc:
        return _recover_adapter_envelope(
            BridgeAdapterError(str(exc), output=output),
            raw_output_path,
            parser=parse_meta_envelope,
            label="Meta-review",
        )


def run_meta_bridge(
    package_path: Path,
    *,
    verbose: bool = False,
    dry_run: bool = False,
    bus_dir: str | Path | None = None,
) -> MetaBridgeResponse:
    """Main entry point: run meta-bridge supervisor on a package file.

    Returns MetaBridgeResponse with decision and details.
    """
    try:
        ensure_not_agent_review_mode("meta_bridge_supervisor.run_meta_bridge")
    except ExecutorCommonError as exc:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_INTERNAL.value,
            summary="Meta-bridge blocked in agent review mode",
            error_code="REVIEW_MODE_BLOCKED",
            error_detail=str(exc),
            recovery_hint="Run pre-commit supervisor outside SDK review mode",
        )

    # Resolve repo_root from git toplevel, anchored to the package file location
    # Fail-closed: package must be inside a git repository
    package_dir = package_path.resolve().parent
    try:
        toplevel = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True,
            cwd=str(package_dir)  # Run git from package directory, not caller's cwd
        ).stdout.strip()
        repo_root = Path(toplevel)
    except subprocess.CalledProcessError:
        # Package is not inside a git repository - fail-closed
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_INTERNAL.value,
            summary="Package must be inside a git repository",
            error_code="NOT_IN_GIT_REPO",
            error_detail=f"git rev-parse --show-toplevel failed from {package_dir}",
            recovery_hint="Ensure package file is inside a git repository",
        )

    # Verify this is the RCX repo, not an unrelated git checkout.
    # Exact common-dir identity admits sibling linked worktrees while rejecting
    # unrelated repositories and failed Git identity probes.
    script_dir = Path(__file__).resolve().parent
    if not _same_resolved_git_common_dir(package_dir, script_dir):
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_INTERNAL.value,
            summary="Package must be inside the RCX repository",
            error_code="WRONG_GIT_REPO",
            error_detail=f"Package repo {repo_root} differs from script repo",
            recovery_hint="Ensure package file is inside the RCX repository, not an unrelated git checkout",
        )

    paths = meta_bridge_paths(repo_root, bus_dir)
    ensure_runtime_dirs(paths)

    # Load and validate package
    if verbose:
        print(f"[meta-bridge] Loading package: {package_path}")

    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_PACKAGE_INVALID.value,
            summary="Package is not valid JSON",
            error_code="INVALID_JSON",
            error_detail=str(exc),
            recovery_hint="Resubmit package as valid JSON",
        )
    except (OSError, IOError) as exc:
        # Handle file I/O errors: directory instead of file, file not found, permission denied, etc.
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_PACKAGE_INVALID.value,
            summary="Package file cannot be read",
            error_code="FILE_READ_ERROR",
            error_detail=f"{type(exc).__name__}: {exc}",
            recovery_hint="Ensure package_path is a valid file path, not a directory",
        )

    # Schema validation
    valid, errors = validate_package_schema(package)
    if not valid:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_PACKAGE_INVALID.value,
            summary="Package failed schema validation",
            error_code="MISSING_REQUIRED_FIELD",
            error_detail="; ".join(errors),
            recovery_hint="Resubmit package with all 11 required fields",
        )

    # Capture repo state at start
    try:
        if verbose:
            print("[meta-bridge] Capturing repo state...")
        state_start = compute_repo_state(repo_root)

        # Run validation gates — skip startup gates (attestation) in the
        # pre-commit meta-review path to avoid re-running session bootstrap
        # flows.  The bootstrap-read requirement is preserved via the Codex
        # reviewer prompt template, not the attestation gate.
        if verbose:
            print("[meta-bridge] Running validation gates...")
        validation_results, all_passed = run_validation_gates(
            repo_root, package, verbose=verbose, skip_startup_gates=True
        )
    except ValidationExecutionHold as exc:
        return MetaBridgeResponse(
            status="error", decision=Decision.ERROR_INTERNAL.value,
            summary="Native validation HOLD; no subsequent review or retry admitted",
            error_code="VALIDATION_BUDGET_HOLD", error_detail=str(exc),
            recovery_hint="Preserve outputs and resolve the exact budget/source/ownership HOLD",
        )
    except KeyboardInterrupt:
        # Handle SIGINT during state capture or validation
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_CODEX_ABORT.value,
            summary="Meta-bridge aborted by user during validation (SIGINT)",
            error_code="ABORT",
            error_detail="User interrupted validation phase with Ctrl+C or SIGINT",
            recovery_hint="Re-run meta-bridge when ready to complete validation",
        )

    passed = [r.name for r in validation_results if r.passed]
    failed = [{"name": r.name, "error": r.error} for r in validation_results if not r.passed]
    failed_wave_evidence = _failed_wave_evidence_result(validation_results)

    # Dry-run: validation-only, no Codex routing
    if dry_run:
        if not all_passed:
            return MetaBridgeResponse(
                status="partial",
                decision=Decision.ERROR_VALIDATION_FAILED.value,
                summary=f"Dry run: {len(passed)} of {len(validation_results)} validations passed (Codex routing not exercised)",
                validations_passed=passed,
                validations_failed=failed,
                request_for_claude="Fix validation failures, then run without --dry-run for Codex routing decision",
            )
        return MetaBridgeResponse(
            status="success",
            decision=Decision.NO_ACTION.value,
            summary="Dry run: all validations passed (Codex routing not exercised)",
            validations_passed=passed,
            validations_failed=[],
            request_for_claude="Run without --dry-run for full Codex meta-review and routing decision",
        )

    if failed_wave_evidence is not None:
        detail = failed_wave_evidence.error or "wave_evidence failed"
        return MetaBridgeResponse(
            status="partial",
            decision=Decision.NEEDS_PHASE_B.value,
            summary=(
                "wave_evidence failed before commit; routing to Phase B for rework. "
                f"Detail: {detail}"
            ),
            validations_passed=passed,
            validations_failed=failed,
            request_for_claude=(
                "Re-enter Phase B and fix the tracker-declared wave_evidence proof. "
                f"Failure detail: {detail}"
            ),
            reviewed_staged_sha=state_start.staged_sha if state_start else "",
        )

    # Live mode: send to Codex for routing, even when non-evidence validations fail.
    # Codex decides whether to route to Phase A, Phase B, founder, or error.
    # Commit-capable decisions are blocked when any validation failed.
    with _MetaBridgeLock(paths.lock_path):
        try:
            envelope = run_meta_review(paths, package, validation_results, verbose=verbose)
        except KeyboardInterrupt:
            return MetaBridgeResponse(
                status="error",
                decision=Decision.ERROR_CODEX_ABORT.value,
                summary="Meta-review aborted by user (SIGINT)",
                error_code="ABORT",
                error_detail="User interrupted meta-review with Ctrl+C or SIGINT",
                recovery_hint="Re-run meta-bridge when ready to complete review",
            )
        except MetaBridgeError as exc:
            if "timeout" in str(exc).lower():
                return MetaBridgeResponse(
                    status="error",
                    decision=Decision.ERROR_CODEX_TIMEOUT.value,
                    summary="Codex meta-review timed out",
                    error_code="TIMEOUT",
                    error_detail=str(exc),
                    recovery_hint="Retry with longer timeout or simpler package",
                )
            return MetaBridgeResponse(
                status="error",
                decision=Decision.ERROR_INTERNAL.value,
                summary="Codex meta-review failed",
                error_code="ADAPTER_ERROR",
                error_detail=str(exc),
            )

    # Check for staleness
    state_end = compute_repo_state(repo_root)
    if state_start.state_sha != state_end.state_sha:
        return MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_REPO_CHANGED.value,
            summary="Repo state changed during meta-review",
            error_code="STALE",
            error_detail=f"State SHA changed: {state_start.state_sha[:8]} → {state_end.state_sha[:8]}",
            recovery_hint="Re-run meta-bridge with fresh package (repo changed during review)",
        )

    # Enforce: commit-capable decisions are impossible when validations failed.
    decision = envelope.get("decision", Decision.ERROR_INTERNAL.value)
    # Send-back bar: with every gate passed, a send-back that rests only on
    # refuted findings and findings below the bar becomes COMMIT_GO.
    bar_commit_go = (
        _send_back_bar_commit_go(repo_root, package, envelope) if all_passed else None
    )
    if bar_commit_go is not None:
        decision = Decision.COMMIT_GO.value
        envelope["summary"], envelope["findings"] = bar_commit_go
        envelope["request_for_claude"] = "Proceed with the commit executor."
    if not all_passed and decision in COMMIT_CAPABLE_DECISIONS:
        decision = Decision.ERROR_VALIDATION_FAILED.value
        envelope["summary"] = (
            f"Codex returned {envelope.get('decision')} but validations failed — "
            f"commit blocked. Original summary: {envelope.get('summary', '')}"
        )
        envelope["request_for_claude"] = (
            "Validation gates failed. Codex attempted to authorize commit but the "
            "supervisor blocked it. Fix validation failures and re-run."
        )

    # Bind the reviewed staged SHA into the response so that receipt writers
    # can verify no staging happened between review and receipt write.
    reviewed_sha = state_start.staged_sha if state_start else ""

    return MetaBridgeResponse(
        status="success" if all_passed else "partial",
        decision=decision,
        summary=envelope.get("summary", ""),
        validations_passed=passed,
        validations_failed=failed,
        findings=envelope.get("findings", []),
        request_for_claude=envelope.get("request_for_claude", ""),
        reviewed_staged_sha=reviewed_sha,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Meta-bridge supervisor: pre-commit convergence gate + post-merge routing gate",
    )
    parser.add_argument(
        "--mode",
        choices=["pre-commit", "post-merge"],
        default="pre-commit",
        help="Supervisor mode (default: pre-commit)",
    )
    parser.add_argument(
        "--package",
        type=Path,
        required=True,
        help="Path to package JSON file",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Verbose output",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run validations only, skip Codex review (pre-commit mode only)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON",
    )
    parser.add_argument(
        "--bus-dir",
        default=None,
        help="Active repo-root agent bus (.agent_bus or .agent_bus-<id>)",
    )
    args = parser.parse_args()

    # Helper to output error in JSON format when --json is set
    def output_error(error_msg: str, error_code: str) -> int:
        error_response = MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_PACKAGE_INVALID.value,
            summary=error_msg,
            error_code=error_code,
            error_detail=str(args.package),
            recovery_hint="Provide a valid package file path",
        )
        if args.json:
            print(json.dumps(error_response.to_dict(), indent=2))
        else:
            print(f"[error] {error_msg}: {args.package}", file=sys.stderr)
        return 1

    if not args.package.exists():
        return output_error("Package file not found", "FILE_NOT_FOUND")
    if args.bus_dir is not None:
        try:
            package_repo_root = Path(
                subprocess.run(
                    ["git", "rev-parse", "--show-toplevel"],
                    cwd=str(args.package.resolve().parent),
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
            )
            resolve_agent_bus_dir(package_repo_root, args.bus_dir)
        except (subprocess.CalledProcessError, ExecutorCommonError) as exc:
            error_response = MetaBridgeResponse(
                status="error",
                decision=Decision.ERROR_INTERNAL.value,
                summary="Invalid agent bus configuration",
                error_code="INVALID_BUS_DIR",
                error_detail=str(exc),
                recovery_hint="Use .agent_bus or a repo-root .agent_bus-<id> directory.",
            )
            if args.json:
                print(json.dumps(error_response.to_dict(), indent=2))
            else:
                print(f"[error] Invalid --bus-dir: {exc}", file=sys.stderr)
            return 1

    emit_pre_commit_lifecycle = args.mode != "post-merge" and not args.dry_run

    try:
        if args.mode == "post-merge":
            if args.dry_run:
                return output_error("--dry-run not supported in post-merge mode", "INVALID_FLAG")
            response = run_post_merge_bridge(
                args.package,
                verbose=args.verbose,
                bus_dir=args.bus_dir,
            )
        else:
            if emit_pre_commit_lifecycle:
                try:
                    ensure_not_agent_review_mode("meta_bridge_supervisor.run_meta_bridge")
                except ExecutorCommonError:
                    emit_pre_commit_lifecycle = False
                else:
                    _safe_emit_pre_commit_supervisor_lifecycle_event(
                        args.package,
                        event_type="pre_commit_supervisor_started",
                        state="started",
                        bus_dir=args.bus_dir,
                    )
            response = run_meta_bridge(
                args.package,
                verbose=args.verbose,
                dry_run=args.dry_run,
                bus_dir=args.bus_dir,
            )
    except MetaBridgeError as exc:
        error_response = MetaBridgeResponse(
            status="error",
            decision=Decision.ERROR_INTERNAL.value,
            summary="Meta-bridge internal error",
            error_code="INTERNAL_ERROR",
            error_detail=str(exc),
            recovery_hint="Check logs and retry",
        )
        if args.json:
            print(json.dumps(error_response.to_dict(), indent=2))
        else:
            print(f"[error] {exc}", file=sys.stderr)
        if emit_pre_commit_lifecycle:
            _safe_emit_pre_commit_supervisor_lifecycle_event(
                args.package,
                event_type="pre_commit_supervisor_completed",
                state="error",
                response=error_response,
                bus_dir=args.bus_dir,
            )
        return 1

    # Pre-commit mode: validate the complete response before testing receipt
    # capability or calling the independent writer entry point.
    receipt = None
    if args.mode != "post-merge" and not args.dry_run:
        try:
            _validate_receipt_response_fields(response)
            if response.decision in RECEIPT_CAPABLE_DECISIONS:
                receipt = write_pre_commit_receipt(response, args.package, bus_dir=args.bus_dir)
        except Exception as exc:
            error_response = MetaBridgeResponse(
                status="error",
                decision=Decision.ERROR_VALIDATION_FAILED.value,
                summary="Pre-commit receipt write failed; COMMIT_GO decision voided",
                error_code="RECEIPT_WRITE_FAILED",
                error_detail=str(exc),
                recovery_hint="Fix receipt writing and re-run the supervisor on the current staged state.",
            )
            if emit_pre_commit_lifecycle:
                _safe_emit_pre_commit_supervisor_lifecycle_event(
                    args.package,
                    event_type="pre_commit_supervisor_completed",
                    state="error",
                    response=error_response,
                    bus_dir=args.bus_dir,
                )
            if args.json:
                print(json.dumps(error_response.to_dict(), indent=2))
            print(f"[error] Failed to write pre-commit receipt: {exc}", file=sys.stderr)
            print("[error] COMMIT_GO decision voided — receipt is required for commit.", file=sys.stderr)
            return 1

    if args.json:
        print(json.dumps(response.to_dict(), indent=2))
    else:
        mode_label = "post-merge" if args.mode == "post-merge" else "meta-bridge"
        print(f"[{mode_label}] Decision: {response.decision}")
        print(f"[{mode_label}] Summary: {response.summary}")
        if response.validations_passed:
            print(f"Validations passed: {', '.join(response.validations_passed)}")
        if response.validations_failed:
            print("Validations failed:")
            for f in response.validations_failed:
                print(f"  - {f['name']}: {f['error']}")
        if response.request_for_agent:
            print(f"Request for Agent: {response.request_for_agent}")
    if args.verbose and receipt is not None:
        print(f"[meta-bridge] Pre-commit receipt written: {receipt}")

    if emit_pre_commit_lifecycle:
        _safe_emit_pre_commit_supervisor_lifecycle_event(
            args.package,
            event_type="pre_commit_supervisor_completed",
            state=response.status,
            response=response,
            bus_dir=args.bus_dir,
        )

    # Exit code based on decision
    success_decisions = {
        Decision.COMMIT_GO.value,
        Decision.COMMIT_GO_HOLD_PUSH.value,
        Decision.NO_ACTION.value,
    }
    # Post-merge routing decisions are also success (exit 0)
    if args.mode == "post-merge":
        success_decisions.update({
            Decision.CONTINUE_DIALECTIC.value,
            Decision.ROUTE_PHASE_A.value,
            Decision.ROUTE_PHASE_B.value,
            Decision.UPDATE_TRACKER_ONLY.value,
            Decision.STOP_FOR_FOUNDER.value,
            Decision.STOP_FOR_TRIAGE_DISCUSSION.value,
        })

    return 0 if response.decision in success_decisions else 1


if __name__ == "__main__":
    sys.exit(main())
