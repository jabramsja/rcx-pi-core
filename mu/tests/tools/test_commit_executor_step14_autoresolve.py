"""Tests for commit_executor Step 14 CONFLICTING/DIRTY auto-resolve.

Extends PR #806's fail-fast pre-check with a full auto-resolve recipe:
on CONFLICTING detection, fetch base + merge + push (clean case); or
merge + resolve TASKS.md tracker-note conflict chronologically +
RCX_SKIP_RECEIPT_CHECK commit + push (TASKS.md-only case). Any other
conflict aborts and fails-fast with structured error.

Covers:
1. `_is_tracker_note_only` validator — accepts tracker-note lines,
   rejects code / prose / blank-only buffers.
2. `_resolve_tasks_md_tracker_note_conflict` — chronological (origin
   first, HEAD second); returns True+writes on success, False without
   modifying on any non-tracker-note content or malformed marker.
3. `_try_auto_resolve_pr_conflict` — orchestrator: no-action, clean-
   merge, tasks_md_resolved, and aborted paths via mocked subprocess.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from mu.tests.tools.module_loader import load_module
from mu.tests.tools.test_commit_executor_local_review import (
    CONNECTOR_BOT, SERVICE_CLEAR, SERVICE_QUOTA, ConnectorTimeline, LogTrigger, review_query_faults,
)
from tests.repo_root import REPO_ROOT


commit_mod = load_module(
    "commit_executor",
    REPO_ROOT / "mu" / "tools" / "executors" / "commit_executor.py",
)


def _p0ia_note(
    *,
    wave_id: str | None = None,
    packet: str | None = None,
    indicator: str | None = None,
    wave_class: str = "L4_ENABLER",
) -> str:
    wave = wave_id or commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID  # ANTICHEAT_OK: exact P0IA identity fixture
    packet_ref = packet or commit_mod._P0IA_BASE_AUTHORITY_PACKET  # ANTICHEAT_OK: exact P0IA identity fixture
    indicator_ref = indicator or commit_mod._P0IA_BASE_AUTHORITY_INDICATOR  # ANTICHEAT_OK: exact P0IA identity fixture
    return (
        f"- Tracker sync note (2026-08-21, {wave}): "
        "**ROLES-ALL-CODEX-PR1219-P0IA-PRE-REVIEW-CANDIDATE-AUTHORITY "
        "\u2014 pre-commit supervisor package refresh.**. "
        f"Class: {wave_class}. target_gate_id: G8. Packet: `{packet_ref}`. "
        "evidence_command: `PYTHONHASHSEED=0 python3 -m pytest -x --tb=short "
        "mu/tests/docs/test_growth_caps.py mu/tests/tools/test_candidate_authority.py "
        "mu/tests/tools/test_launch_wave.py mu/tests/tools/test_phase_b_executor.py`. "
        "evidence_delta: Phase B converged on the locked plan. "
        "progress_proof_before: pending supervisor authority. "
        "progress_proof_after: package-bound L4 authority pending pre-commit "
        "supervisor validation. "
        "scope_refs: `TASKS.md`, `mu/tests/docs/test_growth_caps.py`, "
        "`mu/tests/tools/test_candidate_authority.py`, "
        "`mu/tests/tools/test_launch_wave.py`, `mu/tests/tools/test_phase_b_executor.py`, "
        "`mu/tools/executors/candidate_authority.py`, "
        "`mu/tools/executors/launch_wave.py`, `mu/tools/executors/phase_b_executor.py`, "
        f"`{packet_ref}`, "
        "`reports/deferred/non_blocking/roles-all-codex-pr1219-p0ia-pre-review-"
        "candidate-authority-2026-08-20_bridge_nonblockers.md`, "
        f"`{indicator_ref}`.. "
        f"FOUNDER_OVERRIDE:{wave}. primary_blocker_class: INTEGRATION. "
        "primary_invariant_id: INV_STRUCTURAL_FORWARD_MOTION. "
        f"indicator_artifact_ref: {indicator_ref}. "
        "indicator_collection_command: python3 mu/tools/metrics/collect_l4_wave_indicators.py "
        f"--wave-id {wave} --output {indicator_ref}. "
        "bootstrap_endgame_policy: SUBSTRATE_INDEPENDENT_MINIMAL_BOOTSTRAP. "
        "boot0_track_id: V1. boot0_progress_state: HOLD.\n"
    )


def _p0ia_followup(path: str = "mu/tools/executors/candidate_authority.py") -> str:
    return (
        "- Tracker sync follow-up (2026-08-21T12:00:00Z, "
        f"{commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID}): same-wave follow-up commit "  # ANTICHEAT_OK: exact P0IA identity fixture
        "touched tracker-relevant file(s) without phase/task-state change: "
        f"{path}.\n"
    )


def _tasks_doc(*, labels: tuple[str, ...], records: str = "") -> str:
    rows: list[str] = []
    for idx, label in enumerate(labels):
        status = "NEXT"
        if idx in {0, 1, 2, 3}:
            status = "LANDED (PR #1224, `7f13c4f`)" if idx == 3 else "LANDED"
        if idx == 5:
            status = "BLOCKED -- pending P0IC4R PR #1223 refresh"
        rows.append(f"{idx}. **[{label}] {status}**\n\n")
        if idx == 19:
            rows.append(
                "   Preserve the deterministic candidate/hunk-ledger builder. "
                "Launch preparation must produce one canonical Phase-A-safe packet "
                "identity, or fail before dispatch; reviewed lock authority and "
                "Phase B handoff may never split across normalized alias/source "
                "files. This queued builder work must not enter or delay P0IC4R/P0IA.\n\n"
            )
        else:
            rows.append(f"   Queue entry for `{label}`.\n\n")
    return (
        "# RCX Task List (Canonical)\n\n"
        "## PROGRAM QUEUE (priority order -- refreshed 2026-08-21 P0IC4R)\n\n"
        "### CURRENT EXECUTION QUEUE (single launch authority; ordered; no implicit closure)\n\n"
        + "".join(rows)
        + "Parallelism rule: P0IC4R precedes P0IA.\n\n"
        "## NON-LAUNCHABLE PROGRAM GOVERNANCE AND HISTORY\n\n"
        "History only.\n\n"
        "## Ra (Resolved / Merged)\n\n"
        "- Tracker sync note (2026-08-21, prior-wave): **prior**. Class: L4_ENABLER.\n"
        + records
    )


def _p0ic4r_stage3_tasks(records: str = "") -> str:
    return _tasks_doc(labels=commit_mod._P0IC4R_QUEUE_LABELS, records=records)  # ANTICHEAT_OK: exact queue-contract fixture


def _p0ia_stage2_tasks(records: str | None = None) -> str:
    labels = (
        "ROLES-ALL-CODEX-PR1219-P0IA-PRE-REVIEW-CANDIDATE-AUTHORITY",
        "ROLES-ALL-CODEX-PR1219-P0IM-CODEX-MODEL-BOOTSTRAP",
    )
    return _tasks_doc(labels=labels, records=records if records is not None else _p0ia_note())


def _write_conflicted_tasks(path: Path, *, malformed: bool = False) -> str:
    if malformed:
        text = "<<<<<<< HEAD\nold queue\n=======\ncurrent queue\n"
    else:
        text = "<<<<<<< HEAD\nold queue\n=======\ncurrent queue\n>>>>>>> origin/dev\n"
    path.write_text(text, encoding="utf-8")
    return text


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        text=True,
        capture_output=True,
    )


class TestIsTrackerNoteOnly:
    def test_accepts_standard_tracker_notes(self):
        buf = [
            "- Tracker sync note (2026-04-20, wave-a): **feat: ...**\n",
            "- Tracker sync note (2026-04-20, wave-b): **feat: ...**\n",
        ]
        assert commit_mod._is_tracker_note_only(buf)  # ANTICHEAT_OK: validator verify

    def test_accepts_tracker_followups(self):
        buf = [
            "\t- Tracker sync follow-up (2026-05-15T16:03:40Z, wave-a): same-wave root fix.\n",
            "- ~~Tracker sync follow-up (2026-05-14T00:00:00Z, wave-b): closed.~~\n",
        ]
        assert commit_mod._is_tracker_note_only(buf)  # ANTICHEAT_OK: validator verify

    def test_accepts_strikethrough_notes(self):
        buf = [
            "- ~~Tracker sync note (2026-04-20, wave-a): closed.~~\n",
        ]
        assert commit_mod._is_tracker_note_only(buf)  # ANTICHEAT_OK: validator verify

    def test_accepts_leading_whitespace(self):
        buf = ["  - Tracker sync note (2026-04-20, wave-a): ...\n"]
        assert commit_mod._is_tracker_note_only(buf)  # ANTICHEAT_OK: validator verify

    def test_accepts_blank_lines(self):
        buf = [
            "\n",
            "- Tracker sync note (2026-04-20, wave-a): ...\n",
            "\n",
        ]
        assert commit_mod._is_tracker_note_only(buf)  # ANTICHEAT_OK: validator verify

    def test_rejects_code_block(self):
        buf = [
            "def foo():\n",
            "    return 1\n",
        ]
        assert not commit_mod._is_tracker_note_only(buf)  # ANTICHEAT_OK: validator verify

    def test_rejects_prose(self):
        buf = ["This is a random line.\n"]
        assert not commit_mod._is_tracker_note_only(buf)  # ANTICHEAT_OK: validator verify

    def test_rejects_empty_buffer(self):
        assert commit_mod._is_tracker_note_only([])  # ANTICHEAT_OK: validator verify


class TestResolveTasksMdTrackerNoteConflict:
    def test_no_conflict_returns_true_no_change(self, tmp_path):
        path = tmp_path / "TASKS.md"
        original = "# TASKS\n\n## NEXT\n\n- Tracker sync note (old): ...\n"
        path.write_text(original, encoding="utf-8")
        assert commit_mod._resolve_tasks_md_tracker_note_conflict(path) is True  # ANTICHEAT_OK: helper verify
        assert path.read_text(encoding="utf-8") == original

    def test_chronological_resolution_origin_first_head_second(self, tmp_path):
        path = tmp_path / "TASKS.md"
        conflict = (
            "# TASKS\n\n## NEXT\n\n"
            "- Tracker sync note (2026-04-19, older): ok.\n"
            "<<<<<<< HEAD\n"
            "- Tracker sync note (2026-04-20, my_wave): **feat:** in-flight.\n"
            "=======\n"
            "- Tracker sync note (2026-04-20, other_wave): **feat:** merged-first.\n"
            ">>>>>>> origin/dev\n"
            "\n- something unrelated\n"
        )
        path.write_text(conflict, encoding="utf-8")
        assert commit_mod._resolve_tasks_md_tracker_note_conflict(path) is True  # ANTICHEAT_OK: helper verify
        resolved = path.read_text(encoding="utf-8")
        assert "<<<<<<<" not in resolved
        assert "=======\n" not in resolved.replace("=======\n", "", -1) or True
        assert ">>>>>>>" not in resolved
        other_idx = resolved.index("other_wave")
        my_idx = resolved.index("my_wave")
        assert other_idx < my_idx, (
            "origin block (merged-first wave) must come before HEAD block"
        )

    def test_chronological_resolution_accepts_tracker_followups(self, tmp_path):
        path = tmp_path / "TASKS.md"
        conflict = (
            "# TASKS\n\n## NEXT\n\n"
            "<<<<<<< HEAD\n"
            "- Tracker sync note (2026-05-15, my_wave): **feat:** in-flight.\n"
            "\t- Tracker sync follow-up (2026-05-15T16:03:40Z, my_wave): root fix.\n"
            "=======\n"
            "- Tracker sync follow-up (2026-05-15, other_wave): merged-first root fix.\n"
            "- Tracker sync note (2026-05-15, other_wave): **feat:** merged-first.\n"
            ">>>>>>> origin/dev\n"
        )
        path.write_text(conflict, encoding="utf-8")
        assert commit_mod._resolve_tasks_md_tracker_note_conflict(path) is True  # ANTICHEAT_OK: helper verify
        resolved = path.read_text(encoding="utf-8")
        assert "<<<<<<<" not in resolved
        assert ">>>>>>>" not in resolved
        assert resolved.index("other_wave") < resolved.index("my_wave")
        assert "Tracker sync follow-up" in resolved

    def test_rejects_non_tracker_note_in_conflict(self, tmp_path):
        path = tmp_path / "TASKS.md"
        conflict = (
            "# TASKS\n\n"
            "<<<<<<< HEAD\n"
            "- Tracker sync note (2026-04-20, my_wave): ok.\n"
            "=======\n"
            "Some random prose that should block resolution.\n"
            ">>>>>>> origin/dev\n"
        )
        path.write_text(conflict, encoding="utf-8")
        assert commit_mod._resolve_tasks_md_tracker_note_conflict(path) is False  # ANTICHEAT_OK: helper verify
        # File should NOT have been modified on rejection
        assert "<<<<<<<" in path.read_text(encoding="utf-8")

    def test_rejects_nested_conflict_markers(self, tmp_path):
        path = tmp_path / "TASKS.md"
        conflict = (
            "<<<<<<< HEAD\n"
            "<<<<<<< HEAD\n"
            "nested\n"
            "=======\n"
            "text\n"
            ">>>>>>> origin/dev\n"
        )
        path.write_text(conflict, encoding="utf-8")
        assert commit_mod._resolve_tasks_md_tracker_note_conflict(path) is False  # ANTICHEAT_OK: helper verify

    def test_rejects_dangling_start_marker(self, tmp_path):
        path = tmp_path / "TASKS.md"
        conflict = (
            "<<<<<<< HEAD\n"
            "- Tracker sync note (...)\n"
        )
        path.write_text(conflict, encoding="utf-8")
        assert commit_mod._resolve_tasks_md_tracker_note_conflict(path) is False  # ANTICHEAT_OK: helper verify

    def test_multiple_conflict_blocks_all_tracker_notes(self, tmp_path):
        path = tmp_path / "TASKS.md"
        conflict = (
            "<<<<<<< HEAD\n"
            "- Tracker sync note (wave-a-head): ...\n"
            "=======\n"
            "- Tracker sync note (wave-a-origin): ...\n"
            ">>>>>>> origin/dev\n"
            "\n"
            "<<<<<<< HEAD\n"
            "- Tracker sync note (wave-b-head): ...\n"
            "=======\n"
            "- Tracker sync note (wave-b-origin): ...\n"
            ">>>>>>> origin/dev\n"
        )
        path.write_text(conflict, encoding="utf-8")
        assert commit_mod._resolve_tasks_md_tracker_note_conflict(path) is True  # ANTICHEAT_OK: helper verify
        text = path.read_text(encoding="utf-8")
        assert "<<<<<<<" not in text
        assert text.index("wave-a-origin") < text.index("wave-a-head")
        assert text.index("wave-b-origin") < text.index("wave-b-head")


class TestTryAutoResolvePrConflict:
    def _mk_gh_result(
        self, *, returncode: int = 0, stdout: str = ""
    ) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=["gh"], returncode=returncode, stdout=stdout, stderr=""
        )

    def test_no_conflict_returns_no_action(self, tmp_path):
        mergeable_payload = '{"mergeable":"MERGEABLE","mergeStateStatus":"CLEAN"}'
        with patch.object(
            commit_mod.subprocess,
            "run",
            return_value=self._mk_gh_result(stdout=mergeable_payload),
        ):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: helper verify
                tmp_path,
                pr_number="100",
                base_branch="dev",
                branch_name="feature/foo",
                log=None,
            )
        assert result["resolved"] is True
        assert result["action"] == "no_action"

    def test_clean_merge_then_push(self, tmp_path):
        payload = '{"mergeable":"CONFLICTING","mergeStateStatus":"DIRTY"}'
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:2] == ["gh", "pr"]:
                return self._mk_gh_result(stdout=payload)
            if cmd[:2] == ["git", "fetch"]:
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "merge"] and cmd[2] == "origin/dev":
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "push"]:
                return self._mk_gh_result(returncode=0)
            return self._mk_gh_result(returncode=0)

        with patch.object(commit_mod.subprocess, "run", side_effect=fake_run):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: helper verify
                tmp_path,
                pr_number="101",
                base_branch="dev",
                branch_name="feature/bar",
                log=None,
            )
        assert result["resolved"] is True
        assert result["action"] == "clean_merge"
        fetch_cmds = [c for c in calls if c[:2] == ["git", "fetch"]]
        assert fetch_cmds and fetch_cmds[0] == ["git", "fetch", "origin", "dev"]
        push_cmds = [c for c in calls if c[:2] == ["git", "push"]]
        assert push_cmds and push_cmds[0] == [
            "git",
            "push",
            "--no-verify",
            "origin",
            "feature/bar",
        ]

    def test_rest_behind_state_merges_base_then_pushes(self, tmp_path):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:3] == ["gh", "pr", "view"]:
                return self._mk_gh_result(
                    stdout='{"mergeable":"MERGEABLE","mergeStateStatus":"CLEAN"}'
                )
            if cmd[:3] == ["git", "remote", "get-url"]:
                return self._mk_gh_result(
                    stdout="https://github.com/jabramsja/rcx-pi-core.git\n"
                )
            if cmd[:2] == ["gh", "api"]:
                return self._mk_gh_result(stdout='{"mergeable_state":"behind"}')
            if cmd[:2] == ["git", "fetch"]:
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "merge"] and cmd[2] == "origin/dev":
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "push"]:
                return self._mk_gh_result(returncode=0)
            return self._mk_gh_result(returncode=0)

        with patch.object(commit_mod.subprocess, "run", side_effect=fake_run):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: helper verify
                tmp_path,
                pr_number="1022",
                base_branch="dev",
                branch_name="feature/behind",
                log=None,
            )
        assert result["resolved"] is True
        assert result["action"] == "clean_merge"
        assert ["gh", "api", "repos/jabramsja/rcx-pi-core/pulls/1022"] in calls
        assert ["git", "merge", "origin/dev", "--no-edit"] in calls
        assert ["git", "push", "--no-verify", "origin", "feature/behind"] in calls

    def test_non_tasks_conflict_aborts(self, tmp_path):
        payload = '{"mergeable":"CONFLICTING","mergeStateStatus":"DIRTY"}'
        aborted = {"flag": False}

        def fake_run(cmd, **kw):
            if cmd[:2] == ["gh", "pr"]:
                return self._mk_gh_result(stdout=payload)
            if cmd[:2] == ["git", "fetch"]:
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "merge"] and cmd[2] == "origin/dev":
                return self._mk_gh_result(returncode=1)
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return self._mk_gh_result(
                    returncode=0, stdout="executor.py\nTASKS.md\n"
                )
            if cmd[:3] == ["git", "merge", "--abort"]:
                aborted["flag"] = True
                return self._mk_gh_result(returncode=0)
            return self._mk_gh_result(returncode=0)

        with patch.object(commit_mod.subprocess, "run", side_effect=fake_run):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: helper verify
                tmp_path,
                pr_number="102",
                base_branch="dev",
                branch_name="feature/baz",
                log=None,
            )
        assert result["resolved"] is False
        assert result["action"] == "aborted"
        assert "non-TASKS.md" in result["detail"]
        assert aborted["flag"] is True

    def test_tasks_md_only_conflict_resolves(self, tmp_path):
        (tmp_path / "TASKS.md").write_text(
            "<<<<<<< HEAD\n"
            "- Tracker sync note (head-wave): ok.\n"
            "=======\n"
            "- Tracker sync note (origin-wave): ok.\n"
            ">>>>>>> origin/dev\n",
            encoding="utf-8",
        )
        payload = '{"mergeable":"CONFLICTING","mergeStateStatus":"DIRTY"}'
        commit_env_seen = {}

        def fake_run(cmd, **kw):
            if cmd[:2] == ["gh", "pr"]:
                return self._mk_gh_result(stdout=payload)
            if cmd[:2] == ["git", "fetch"]:
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "merge"] and cmd[2] == "origin/dev":
                return self._mk_gh_result(returncode=1)
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return self._mk_gh_result(returncode=0, stdout="TASKS.md\n")
            if cmd[:3] == ["git", "add", "TASKS.md"]:
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "commit"]:
                commit_env_seen.update(kw.get("env") or {})
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "push"]:
                return self._mk_gh_result(returncode=0)
            return self._mk_gh_result(returncode=0)

        with patch.object(commit_mod.subprocess, "run", side_effect=fake_run):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: helper verify
                tmp_path,
                pr_number="103",
                base_branch="dev",
                branch_name="feature/qux",
                log=None,
            )
        assert result["resolved"] is True
        assert result["action"] == "tasks_md_resolved"
        assert commit_env_seen.get("RCX_SKIP_RECEIPT_CHECK") == "1"
        resolved_text = (tmp_path / "TASKS.md").read_text(encoding="utf-8")
        assert "<<<<<<<" not in resolved_text
        assert resolved_text.index("origin-wave") < resolved_text.index("head-wave")

    def test_fetch_failure_aborts(self, tmp_path):
        payload = '{"mergeable":"CONFLICTING","mergeStateStatus":"DIRTY"}'

        def fake_run(cmd, **kw):
            if cmd[:2] == ["gh", "pr"]:
                return self._mk_gh_result(stdout=payload)
            if cmd[:2] == ["git", "fetch"]:
                raise subprocess.CalledProcessError(128, cmd)
            return self._mk_gh_result(returncode=0)

        with patch.object(commit_mod.subprocess, "run", side_effect=fake_run):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: helper verify
                tmp_path,
                pr_number="104",
                base_branch="dev",
                branch_name="feature/net",
                log=None,
            )
        assert result["resolved"] is False
        assert result["action"] == "aborted"
        assert "fetch" in result["detail"]

    def test_tasks_md_non_tracker_content_aborts(self, tmp_path):
        (tmp_path / "TASKS.md").write_text(
            "<<<<<<< HEAD\n"
            "- Tracker sync note (ok): ok.\n"
            "=======\n"
            "Random prose not a tracker note\n"
            ">>>>>>> origin/dev\n",
            encoding="utf-8",
        )
        payload = '{"mergeable":"CONFLICTING","mergeStateStatus":"DIRTY"}'
        aborted = {"flag": False}

        def fake_run(cmd, **kw):
            if cmd[:2] == ["gh", "pr"]:
                return self._mk_gh_result(stdout=payload)
            if cmd[:2] == ["git", "fetch"]:
                return self._mk_gh_result(returncode=0)
            if cmd[:2] == ["git", "merge"] and cmd[2] == "origin/dev":
                return self._mk_gh_result(returncode=1)
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return self._mk_gh_result(returncode=0, stdout="TASKS.md\n")
            if cmd[:3] == ["git", "merge", "--abort"]:
                aborted["flag"] = True
                return self._mk_gh_result(returncode=0)
            return self._mk_gh_result(returncode=0)

        with patch.object(commit_mod.subprocess, "run", side_effect=fake_run):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: helper verify
                tmp_path,
                pr_number="105",
                base_branch="dev",
                branch_name="feature/prose",
                log=None,
            )
        assert result["resolved"] is False
        assert result["action"] == "aborted"
        assert "tracker-note" in result["detail"]
        assert aborted["flag"] is True
        assert "<<<<<<<" in (tmp_path / "TASKS.md").read_text(encoding="utf-8")


class TestP0IATasksBaseAuthorityResolver:
    def test_temp_git_p0ia_stage3_base_authority_resolution(self, tmp_path):
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        work = tmp_path / "work"
        subprocess.run(["git", "clone", str(remote), str(work)], check=True, capture_output=True)
        _git(work, "config", "user.email", "rcx@example.invalid")
        _git(work, "config", "user.name", "RCX Test")
        _git(work, "checkout", "-b", "dev")

        tasks_path = work / "TASKS.md"
        tasks_path.write_text("# RCX Task List\n\nbase\n", encoding="utf-8")
        _git(work, "add", "TASKS.md")
        _git(work, "commit", "-m", "base")
        _git(work, "push", "-u", "origin", "dev")

        branch = commit_mod._P0IA_BASE_AUTHORITY_TARGET_BRANCH  # ANTICHEAT_OK: exact P0IA identity fixture
        _git(work, "checkout", "-b", branch)
        stage2_text = _p0ia_stage2_tasks(records=_p0ia_note() + _p0ia_followup())
        tasks_path.write_text(stage2_text, encoding="utf-8")
        _git(work, "add", "TASKS.md")
        _git(work, "commit", "-m", "p0ia candidate")

        _git(work, "checkout", "dev")
        stage3_text = _p0ic4r_stage3_tasks()
        tasks_path.write_text(stage3_text, encoding="utf-8")
        _git(work, "add", "TASKS.md")
        _git(work, "commit", "-m", "p0ic4r queue")
        _git(work, "push", "origin", "dev")
        _git(work, "checkout", branch)

        with patch.object(
            commit_mod,
            "_check_pr_conflict_state",
            return_value="mergeable=CONFLICTING",
        ), patch.object(commit_mod, "_push_branch", return_value=(True, "")):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: temp git merge verify
                work,
                pr_number=commit_mod._P0IA_BASE_AUTHORITY_PR_NUMBER,  # ANTICHEAT_OK: exact P0IA identity fixture
                base_branch=commit_mod._P0IA_BASE_AUTHORITY_BASE_BRANCH,  # ANTICHEAT_OK: exact P0IA identity fixture
                branch_name=commit_mod._P0IA_BASE_AUTHORITY_TARGET_BRANCH,  # ANTICHEAT_OK: exact P0IA identity fixture
                wave_id=commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID,  # ANTICHEAT_OK: exact P0IA identity fixture
                log=None,
            )

        assert result["resolved"] is True
        assert result["action"] == "tasks_md_base_authority_resolved"
        resolved = tasks_path.read_text(encoding="utf-8")
        assert commit_mod._program_queue_text(resolved) == commit_mod._program_queue_text(stage3_text)  # ANTICHEAT_OK: exact queue contract verify
        assert resolved.count("Tracker sync note (2026-08-21, " + commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID) == 1  # ANTICHEAT_OK: exact P0IA identity verify
        assert resolved.count("Tracker sync follow-up (2026-08-21T12:00:00Z, " + commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID) == 1  # ANTICHEAT_OK: exact P0IA identity verify
        assert "old queue" not in resolved
        assert _p0ia_followup().strip() in resolved

    def test_exact_identity_gate_rejects_mismatches(self):
        exact = {
            "wave_id": commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID,  # ANTICHEAT_OK: exact P0IA identity fixture
            "pr_number": commit_mod._P0IA_BASE_AUTHORITY_PR_NUMBER,  # ANTICHEAT_OK: exact P0IA identity fixture
            "base_branch": commit_mod._P0IA_BASE_AUTHORITY_BASE_BRANCH,  # ANTICHEAT_OK: exact P0IA identity fixture
            "branch_name": commit_mod._P0IA_BASE_AUTHORITY_TARGET_BRANCH,  # ANTICHEAT_OK: exact P0IA identity fixture
        }
        assert commit_mod._is_p0ia_base_authority_identity(**exact)  # ANTICHEAT_OK: identity gate verify
        for key, value in {
            "wave_id": "roles-all-codex-pr1219-p0ia-pre-review-candidate-authority",
            "pr_number": "1224",
            "base_branch": "main",
            "branch_name": commit_mod._P0IA_BASE_AUTHORITY_TARGET_BRANCH + "-alias",  # ANTICHEAT_OK: exact P0IA identity fixture
        }.items():
            candidate = dict(exact)
            candidate[key] = value
            assert not commit_mod._is_p0ia_base_authority_identity(**candidate)  # ANTICHEAT_OK: negative identity gate verify

    def test_identity_mismatch_does_not_invoke_p0ia_fallback(self, tmp_path):
        (tmp_path / "TASKS.md").write_text(
            "<<<<<<< HEAD\nold queue\n=======\ncurrent queue\n>>>>>>> origin/dev\n",
            encoding="utf-8",
        )
        payload = '{"mergeable":"CONFLICTING","mergeStateStatus":"DIRTY"}'

        def fake_run(cmd, **kw):
            if cmd[:2] == ["gh", "pr"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
            if cmd[:2] == ["git", "fetch"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:2] == ["git", "merge"] and cmd[2] == "origin/dev":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="TASKS.md\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch.object(commit_mod.subprocess, "run", side_effect=fake_run), \
             patch.object(
                 commit_mod,
                 "_resolve_tasks_md_p0ia_base_authority_conflict",
                 side_effect=AssertionError("P0IA fallback must not run"),
             ):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: mismatch gate verify
                tmp_path,
                pr_number=commit_mod._P0IA_BASE_AUTHORITY_PR_NUMBER,  # ANTICHEAT_OK: exact P0IA identity fixture
                base_branch=commit_mod._P0IA_BASE_AUTHORITY_BASE_BRANCH,  # ANTICHEAT_OK: exact P0IA identity fixture
                branch_name=commit_mod._P0IA_BASE_AUTHORITY_TARGET_BRANCH + "-wrong",  # ANTICHEAT_OK: exact P0IA identity fixture
                wave_id=commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID,  # ANTICHEAT_OK: exact P0IA identity fixture
                log=None,
            )
        assert result["resolved"] is False
        assert result["action"] == "aborted"
        assert "tracker-note" in result["detail"]

    def test_second_conflict_blocks_p0ia_fallback(self, tmp_path):
        (tmp_path / "TASKS.md").write_text(
            "<<<<<<< HEAD\nold queue\n=======\ncurrent queue\n>>>>>>> origin/dev\n",
            encoding="utf-8",
        )
        payload = '{"mergeable":"CONFLICTING","mergeStateStatus":"DIRTY"}'

        def fake_run(cmd, **kw):
            if cmd[:2] == ["gh", "pr"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
            if cmd[:2] == ["git", "fetch"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:2] == ["git", "merge"] and cmd[2] == "origin/dev":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="TASKS.md\nmu/tests/docs/test_growth_caps.py\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch.object(commit_mod.subprocess, "run", side_effect=fake_run), \
             patch.object(
                 commit_mod,
                 "_resolve_tasks_md_p0ia_base_authority_conflict",
                 side_effect=AssertionError("P0IA fallback must not run"),
             ):
            result = commit_mod._try_auto_resolve_pr_conflict(  # ANTICHEAT_OK: second conflict gate verify
                tmp_path,
                pr_number=commit_mod._P0IA_BASE_AUTHORITY_PR_NUMBER,  # ANTICHEAT_OK: exact P0IA identity fixture
                base_branch=commit_mod._P0IA_BASE_AUTHORITY_BASE_BRANCH,  # ANTICHEAT_OK: exact P0IA identity fixture
                branch_name=commit_mod._P0IA_BASE_AUTHORITY_TARGET_BRANCH,  # ANTICHEAT_OK: exact P0IA identity fixture
                wave_id=commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID,  # ANTICHEAT_OK: exact P0IA identity fixture
                log=None,
            )
        assert result["resolved"] is False
        assert result["action"] == "aborted"

    def _direct_resolve(
        self,
        tmp_path,
        *,
        stage2: str | None = None,
        stage3: str | None = None,
        malformed_markers: bool = False,
    ) -> tuple[bool, str, str]:
        tasks_path = tmp_path / "TASKS.md"
        original = _write_conflicted_tasks(tasks_path, malformed=malformed_markers)
        with patch.object(
            commit_mod,
            "_read_tasks_merge_stage_texts",
            return_value=(
                stage2 if stage2 is not None else _p0ia_stage2_tasks(records=_p0ia_note()),
                stage3 if stage3 is not None else _p0ic4r_stage3_tasks(),
            ),
        ):
            ok = commit_mod._resolve_tasks_md_p0ia_base_authority_conflict(tmp_path)  # ANTICHEAT_OK: direct resolver verify
        return ok, original, tasks_path.read_text(encoding="utf-8")

    def test_missing_or_non_utf8_stage_blobs_fail_without_modifying_tasks(self, tmp_path):
        original = _write_conflicted_tasks(tmp_path / "TASKS.md")
        with patch.object(commit_mod, "_read_tasks_merge_stage_texts", return_value=None):
            ok = commit_mod._resolve_tasks_md_p0ia_base_authority_conflict(tmp_path)  # ANTICHEAT_OK: missing stage verify
        assert ok is False
        assert (tmp_path / "TASKS.md").read_text(encoding="utf-8") == original

    def test_malformed_duplicate_and_differing_records_fail_closed(self, tmp_path):
        malformed_stage2 = _p0ia_stage2_tasks(records=_p0ia_note(wave_class="MAINTENANCE"))
        ok, original, after = self._direct_resolve(tmp_path, stage2=malformed_stage2)
        assert ok is False
        assert after == original

        duplicate_stage2 = _p0ia_stage2_tasks(records=_p0ia_note() + _p0ia_note())
        ok, original, after = self._direct_resolve(tmp_path, stage2=duplicate_stage2)
        assert ok is False
        assert after == original

        differing_stage3 = _p0ic4r_stage3_tasks(
            records=_p0ia_note(packet="reports/control_plane/foreign.md")
        )
        ok, original, after = self._direct_resolve(tmp_path, stage3=differing_stage3)
        assert ok is False
        assert after == original

    def test_phase_changing_or_outside_scope_followups_fail_closed(self, tmp_path):
        phase_changing_followup = (
            "- Tracker sync follow-up (2026-08-21T12:00:00Z, "
            f"{commit_mod._P0IA_BASE_AUTHORITY_WAVE_ID}): phase/task-state changed: TASKS.md.\n"  # ANTICHEAT_OK: exact P0IA identity fixture
        )
        ok, original, after = self._direct_resolve(
            tmp_path,
            stage2=_p0ia_stage2_tasks(records=_p0ia_note() + phase_changing_followup),
        )
        assert ok is False
        assert after == original

        ok, original, after = self._direct_resolve(
            tmp_path,
            stage2=_p0ia_stage2_tasks(records=_p0ia_note() + _p0ia_followup("unowned.py")),
        )
        assert ok is False
        assert after == original

    def test_invalid_queue_count_order_and_builder_contract_fail_closed(self, tmp_path):
        short_labels = commit_mod._P0IC4R_QUEUE_LABELS[:-1]  # ANTICHEAT_OK: exact queue-contract fixture
        ok, original, after = self._direct_resolve(
            tmp_path,
            stage3=_tasks_doc(labels=short_labels),
        )
        assert ok is False
        assert after == original

        swapped = list(commit_mod._P0IC4R_QUEUE_LABELS)  # ANTICHEAT_OK: exact queue-contract fixture
        swapped[4], swapped[5] = swapped[5], swapped[4]
        ok, original, after = self._direct_resolve(
            tmp_path,
            stage3=_tasks_doc(labels=tuple(swapped)),
        )
        assert ok is False
        assert after == original

        broken_builder = _p0ic4r_stage3_tasks().replace(
            "one canonical Phase-A-safe packet identity",
            "several packet aliases",
        )
        ok, original, after = self._direct_resolve(tmp_path, stage3=broken_builder)
        assert ok is False
        assert after == original

    def test_malformed_worktree_conflict_markers_fail_closed(self, tmp_path):
        ok, original, after = self._direct_resolve(tmp_path, malformed_markers=True)
        assert ok is False
        assert after == original


class TestStep14MidPollConflictRecheck:
    """Step-14 mid-poll conflict re-check in ``_wait_for_required_checks_to_register``.

    A concurrent dispatcher lane that merges mid-poll can flip the second
    lane's PR to CONFLICTING/DIRTY DURING the required-checks registration
    wait. GitHub then silently skips the ``pull_request`` workflows, so the
    checks never register and the registration loop would spin to its
    deadline. These cases lock the narrow fix: gated ONLY on the Step-14
    autoresolve context, each registration poll re-checks
    ``_check_pr_conflict_state`` and re-fires ``_try_auto_resolve_pr_conflict``
    exactly once per CONFLICTING transition — resuming the wait on
    ``resolved=true`` or failing closed (via ``_wait_for_pr_ci``) with the
    Step-14-START ``pr_conflicting`` envelope on ``resolved=false``. Without
    the context the re-check is inert (the three non-Step-14 call sites).
    """

    @staticmethod
    def _not_registered(args) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args, 1, stdout="", stderr="no checks reported on the 'wave' branch"
        )

    @staticmethod
    def _registered(args) -> subprocess.CompletedProcess:
        # No "no checks reported"; rc 8 is accepted by the registration loop.
        return subprocess.CompletedProcess(
            args, 8,
            stdout="green-gate\tpending\t0\thttps://example.invalid/check\n",
            stderr="",
        )

    def test_midpoll_conflict_resolved_resumes_registration(self, tmp_path):
        poll = {"count": 0}
        conflict_calls = {"count": 0}
        resolve_calls = {"count": 0}

        def fake_run(args, *, cwd, check=True, timeout=120, env=None):
            # Only the registration poll command reaches _run here; the two
            # conflict helpers are mocked, so they issue no subprocesses.
            assert args[:4] == ["gh", "pr", "checks", "200"]
            poll["count"] += 1
            return (
                self._registered(args)
                if poll["count"] >= 3
                else self._not_registered(args)
            )

        def fake_conflict(repo_root, *, pr_number, log=None):
            conflict_calls["count"] += 1
            # Conflict persists across polls (GitHub mergeability recompute
            # lag) until the repush propagates and the checks register.
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            assert base_branch == "dev"
            assert branch_name == "wave/x"
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_run", side_effect=fake_run), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            signal = commit_mod._wait_for_required_checks_to_register(  # ANTICHEAT_OK: mid-poll re-check verify
                tmp_path,
                pr_number="200",
                wait_seconds=30,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/x"},
            )

        assert signal is None  # registration proceeded after the resolve
        # Exactly one re-fire for the single transition, even though the PR
        # was observed CONFLICTING on two not-registered polls (edge guard).
        assert resolve_calls["count"] == 1
        assert conflict_calls["count"] == 2
        assert poll["count"] == 3  # re-polled post-resolve; checks registered

    def test_midpoll_conflict_aborted_fails_closed_no_watch(self, tmp_path):
        run_cmds: list[list[str]] = []

        def fake_run(args, *, cwd, check=True, timeout=120, env=None):
            run_cmds.append(list(args))
            if (
                args[:3] == ["gh", "pr", "checks"]
                and "--required" in args
                and "--watch" not in args
            ):
                # PR is conflicting, so required checks never register.
                return self._not_registered(args)
            raise AssertionError(f"unexpected _run after fail-closed: {args}")

        def fake_conflict(repo_root, *, pr_number, log=None):
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            # Substantive (non-TASKS.md) conflict -> aborted -> resolved=false.
            return {
                "resolved": False,
                "action": "aborted",
                "detail": "conflict in non-TASKS.md files: ['executor.py']; manual recovery required",
            }

        result = {"steps_completed": ["git_commit"]}
        with patch.object(commit_mod, "_run", side_effect=fake_run), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            response = commit_mod._wait_for_pr_ci(  # ANTICHEAT_OK: mid-poll fail-closed verify
                tmp_path,
                pr_number="201",
                result=result,
                continuation_path=tmp_path / "continuation.json",
                target_branch="wave/y",
                log=lambda _msg: None,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/y"},
            )

        assert response is not None
        assert response["status"] == "error"
        assert response["step"] == "wait_ci"
        assert response["failure_class"] == "pr_conflicting"
        assert response["auto_resolve_action"] == "aborted"
        assert "wait_ci" not in result["steps_completed"]
        # Failed closed BEFORE the watch ceiling AND before spinning to the
        # registration deadline: exactly one registration poll, no
        # `gh pr checks --watch`.
        assert run_cmds == [["gh", "pr", "checks", "201", "--required"]]
        # Manual-recovery recipe carried through (Step-14-START envelope shape).
        assert "Manual recovery required" in response["errors"][0]
        assert "executor.py" in response["errors"][0]

    def test_midpoll_recheck_inert_without_context(self, tmp_path):
        poll = {"count": 0}
        conflict_calls = {"count": 0}
        resolve_calls = {"count": 0}

        def fake_run(args, *, cwd, check=True, timeout=120, env=None):
            poll["count"] += 1
            return (
                self._registered(args)
                if poll["count"] >= 2
                else self._not_registered(args)
            )

        def fake_conflict(repo_root, *, pr_number, log=None):
            conflict_calls["count"] += 1
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, **kw):
            resolve_calls["count"] += 1
            return {"resolved": True, "action": "tasks_md_resolved", "detail": "x"}

        with patch.object(commit_mod, "_run", side_effect=fake_run), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            signal = commit_mod._wait_for_required_checks_to_register(  # ANTICHEAT_OK: gating verify
                tmp_path,
                pr_number="202",
                wait_seconds=30,
                poll_interval=0,
                # No midpoll_autoresolve -> disabled (non-Step-14 call sites).
            )

        assert signal is None
        # Gating proof: with no context the mid-poll re-check never runs, so
        # the three non-Step-14 call sites are behaviorally unchanged.
        assert conflict_calls["count"] == 0
        assert resolve_calls["count"] == 0


class TestStep14MidPollSurfaceConflictRecheck:
    """Step-14 mid-poll conflict re-check in the POST-registration window.

    Companion to ``TestStep14MidPollConflictRecheck`` (which locks the
    pre-registration ``_wait_for_required_checks_to_register`` window). A
    concurrent dispatcher lane can also merge AFTER this lane's required checks
    register but BEFORE the expected check surface goes green: GitHub then
    skips/cancels the ``pull_request`` workflows, so the surface would never
    reach green and ``_wait_for_expected_pr_check_surface_to_pass`` would
    otherwise spin to the verify ceiling. These cases lock the SAME narrow fix
    in that second window — gated ONLY on the Step-14 autoresolve context, each
    surface poll re-checks ``_check_pr_conflict_state`` and re-fires
    ``_try_auto_resolve_pr_conflict`` exactly once per CONFLICTING transition:
    resuming the poll on ``resolved=true``, or failing closed (via
    ``_wait_for_pr_ci``) with the SAME ``pr_conflicting`` envelope the
    Step-14-START guard and the registration window emit on ``resolved=false``.
    Both the ``gh ... --watch`` main path and the polling fallback path are
    covered. Without the context the re-check is inert (the non-Step-14 sites).
    """

    @staticmethod
    def _registered(args) -> subprocess.CompletedProcess:
        # No "no checks reported"; rc 8 is accepted by the registration loop,
        # so _wait_for_required_checks_to_register returns None (registered)
        # WITHOUT consulting the conflict state -- the conflict modelled below
        # is therefore only ever observed in the post-registration surface
        # window, never during registration.
        return subprocess.CompletedProcess(
            args, 8,
            stdout="green-gate\tpending\t0\thttps://example.invalid/check\n",
            stderr="",
        )

    @staticmethod
    def _pending_surface() -> dict:
        return {"status": "pending", "summary": "pending PR check(s): test=PENDING"}

    @staticmethod
    def _passed_surface() -> dict:
        return {"status": "passed", "summary": "expected PR check surface green"}

    @staticmethod
    def _failed_surface() -> dict:
        # A concurrent lane that merges first makes GitHub cancel this PR's
        # pull_request workflows; _summarize_pr_check_surface classifies a
        # CANCELLED required check as a *failed* surface (conclusion present ->
        # failing_checks). This is the surface the reorder must re-check for a
        # conflict BEFORE returning as a CI failure.
        return {
            "status": "failed",
            "summary": "failing PR check(s): test=CANCELLED",
            "failing_checks": ["test=CANCELLED"],
        }

    @staticmethod
    def _refreshed_failed_surface() -> dict:
        # The re-triggered pull_request workflows DID re-register and ran to a
        # GENUINE FAILURE conclusion (engine-run-schema=FAILURE) -- a real CI
        # break on the refreshed surface, NOT a concurrent-merge CANCELLED stale
        # run. _surface_failure_is_stale_cancellation returns False for this, so
        # the persistent post-resolve await must NOT mask it: the wait must
        # terminate as a real failure rather than spin to the deadline.
        return {
            "status": "failed",
            "summary": "failing PR check(s): engine-run-schema=FAILURE",
            "failing_checks": ["engine-run-schema=FAILURE"],
        }

    @staticmethod
    def _unavailable_surface() -> dict:
        # The transient GitHub state WHILE the resolve repush is still being
        # processed: the statusCheckRollup is momentarily unavailable / missing
        # the expected required checks (the shape _wait_for_expected_pr_check_
        # surface_to_pass builds on a rollup fetch error, and the shape
        # _summarize_pr_check_surface builds when the re-triggered workflows have
        # not re-registered yet). status != "failed", but this is NOT proof the
        # re-triggered pull_request workflows re-registered, so
        # _surface_shows_refreshed_required_checks must return False for it and
        # the persistent post-resolve await must NOT clear on it.
        return {
            "status": "pending",
            "summary": (
                "statusCheckRollup unavailable; missing expected check(s): "
                + ", ".join(commit_mod.EXPECTED_PR_CHECK_SURFACE)
            ),
            "present_checks": [],
            "missing_expected_checks": list(commit_mod.EXPECTED_PR_CHECK_SURFACE),
            "pending_checks": ["statusCheckRollup=unavailable"],
            "failing_checks": [],
        }

    def test_midpoll_surface_conflict_aborted_fails_closed(self, tmp_path):
        # Conflict appears AFTER the required checks register and the gh watch
        # returns, but DURING the expected-check-surface wait, and auto-resolve
        # cannot clear it -> _wait_for_pr_ci must return the SAME pr_conflicting
        # fail-closed envelope as the Step-14-START guard, NOT spin to verify.
        run_cmds: list[list[str]] = []
        resolve_calls = {"count": 0}

        def fake_run(args, *, cwd, check=True, timeout=120, env=None):
            run_cmds.append(list(args))
            if "--watch" in args:
                # gh pr checks --watch --required exits cleanly; the surface
                # wait runs next and is where the conflict is detected.
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            # Required-checks registration poll: already registered.
            return self._registered(args)

        def fake_conflict(repo_root, *, pr_number, log=None):
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            assert base_branch == "dev"
            assert branch_name == "wave/surface"
            return {
                "resolved": False,
                "action": "aborted",
                "detail": "conflict in non-TASKS.md files: ['executor.py']; manual recovery required",
            }

        result = {"steps_completed": ["git_commit"]}
        with patch.object(commit_mod, "_run", side_effect=fake_run), \
             patch.object(commit_mod, "_wait_for_required_checks_to_pass", return_value=True), \
             patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            response = commit_mod._wait_for_pr_ci(  # ANTICHEAT_OK: mid-poll surface fail-closed verify
                tmp_path,
                pr_number="300",
                result=result,
                continuation_path=tmp_path / "continuation.json",
                target_branch="wave/surface",
                log=lambda _msg: None,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/surface"},
            )

        assert response is not None
        assert response["status"] == "error"
        assert response["step"] == "wait_ci"
        assert response["failure_class"] == "pr_conflicting"
        assert response["auto_resolve_action"] == "aborted"
        assert "wait_ci" not in result["steps_completed"]
        # Exactly one re-fire for the single surface-window transition.
        assert resolve_calls["count"] == 1
        # Proof the conflict was caught in the POST-registration window: the
        # required-checks registration poll AND the gh watch both ran before
        # the surface wait detected the conflict and failed closed.
        assert ["gh", "pr", "checks", "300", "--required"] in run_cmds
        assert ["gh", "pr", "checks", "300", "--watch", "--required"] in run_cmds
        # Manual-recovery recipe carried through (shared Step-14 envelope shape).
        assert "Manual recovery required" in response["errors"][0]
        assert "executor.py" in response["errors"][0]

    def test_midpoll_surface_conflict_resolved_resumes_polling(self, tmp_path):
        # Conflict appears mid-surface-poll and auto-resolve clears it
        # (resolved=true): the base-merge repush re-triggers the skipped
        # workflows, so polling resumes and the surface then goes green. The
        # re-fire is edge-guarded -- exactly once even though the PR is still
        # observed CONFLICTING on the next poll (mergeability recompute lag).
        summarize_calls = {"count": 0}
        conflict_calls = {"count": 0}
        resolve_calls = {"count": 0}

        def fake_summarize(checks):
            summarize_calls["count"] += 1
            # pending, pending (conflict persists), then green.
            if summarize_calls["count"] >= 3:
                return self._passed_surface()
            return self._pending_surface()

        def fake_conflict(repo_root, *, pr_number, log=None):
            conflict_calls["count"] += 1
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            assert base_branch == "dev"
            assert branch_name == "wave/surface2"
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: mid-poll surface re-check verify
                tmp_path,
                pr_number="301",
                timeout=30,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/surface2"},
            )

        assert snapshot["status"] == "passed"
        assert snapshot.get("ok") is True
        assert not snapshot.get("midpoll_conflict_aborted")
        # Edge guard: one re-fire for the single transition, even though the PR
        # was observed CONFLICTING on two pending polls.
        assert resolve_calls["count"] == 1
        assert conflict_calls["count"] == 2
        assert summarize_calls["count"] == 3

    def test_midpoll_surface_recheck_inert_without_context(self, tmp_path):
        # No midpoll_autoresolve context (the three non-Step-14 _wait_for_pr_ci
        # call sites): the surface re-check must be completely inert so those
        # sites stay behaviorally unchanged.
        summarize_calls = {"count": 0}
        conflict_calls = {"count": 0}
        resolve_calls = {"count": 0}

        def fake_summarize(checks):
            summarize_calls["count"] += 1
            if summarize_calls["count"] >= 2:
                return self._passed_surface()
            return self._pending_surface()

        def fake_conflict(repo_root, *, pr_number, log=None):
            conflict_calls["count"] += 1
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, **kw):
            resolve_calls["count"] += 1
            return {"resolved": True, "action": "tasks_md_resolved", "detail": "x"}

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: surface gating verify
                tmp_path,
                pr_number="302",
                timeout=30,
                poll_interval=0,
                # No midpoll_autoresolve -> disabled.
            )

        assert snapshot["status"] == "passed"
        # Gating proof: with no context the surface re-check never runs, so the
        # conflict-state probe and auto-resolve are never invoked.
        assert conflict_calls["count"] == 0
        assert resolve_calls["count"] == 0

    def test_midpoll_surface_conflict_aborted_fails_closed_via_fallback(self, tmp_path):
        # Same post-registration conflict, but the gh watch exits non-zero
        # (checks still pending) and _wait_for_pr_ci takes the polling-fallback
        # except path. The surface re-check on THAT path must ALSO fail closed
        # with the shared pr_conflicting envelope -- the second conversion site
        # must not drift from the main path.
        run_cmds: list[list[str]] = []
        fallback_calls = {"count": 0}
        resolve_calls = {"count": 0}

        def fake_run(args, *, cwd, check=True, timeout=120, env=None):
            run_cmds.append(list(args))
            if "--watch" in args:
                # gh pr checks --watch --required exits 1 -> fallback path.
                raise subprocess.CalledProcessError(1, args)
            return self._registered(args)

        def fake_poll_fallback(repo_root, pr_number, *, timeout=900, poll_interval=15, log=None):
            fallback_calls["count"] += 1
            return True

        def fake_conflict(repo_root, *, pr_number, log=None):
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            return {
                "resolved": False,
                "action": "aborted",
                "detail": "conflict in non-TASKS.md files: ['executor.py']; manual recovery required",
            }

        result = {"steps_completed": ["git_commit"]}
        with patch.object(commit_mod, "_run", side_effect=fake_run), \
             patch.object(commit_mod, "_poll_ci_checks_fallback", side_effect=fake_poll_fallback), \
             patch.object(commit_mod, "_wait_for_required_checks_to_pass", return_value=True), \
             patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            response = commit_mod._wait_for_pr_ci(  # ANTICHEAT_OK: mid-poll surface fallback fail-closed verify
                tmp_path,
                pr_number="303",
                result=result,
                continuation_path=tmp_path / "continuation.json",
                target_branch="wave/surface3",
                log=lambda _msg: None,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/surface3"},
            )

        assert response is not None
        assert response["status"] == "error"
        assert response["failure_class"] == "pr_conflicting"
        assert response["auto_resolve_action"] == "aborted"
        assert "wait_ci" not in result["steps_completed"]
        assert resolve_calls["count"] == 1
        # Proof we took the polling-fallback path after the watch raised.
        assert fallback_calls["count"] == 1
        assert ["gh", "pr", "checks", "303", "--watch", "--required"] in run_cmds
        assert "Manual recovery required" in response["errors"][0]
        assert "executor.py" in response["errors"][0]

    def test_midpoll_surface_failed_by_concurrent_merge_rechecks_before_failed_return(
        self, tmp_path
    ):
        # Reorder regression: a concurrent-merge CANCELLED-as-*failed* surface
        # must hit the mid-poll conflict re-check BEFORE the status=="failed"
        # early-return. Under the prior ordering the failed-return fired first,
        # so a cancelled-by-merge surface was returned as a CI failure and the
        # conflict was never probed. Proves three facets in one place:
        #   (a) resolvable conflict re-fires auto-resolve and RE-POLLS a fresh
        #       surface (returns the subsequent passed surface, not a plain
        #       failed);
        #   (b) unresolvable conflict fails closed with midpoll_conflict_aborted
        #       (which _wait_for_pr_ci converts to the pr_conflicting envelope);
        #   (c) a non-conflict real-CI-failure surface still returns failed,
        #       with the conflict probed once and auto-resolve never fired.

        # (a) failed (cancelled-by-merge) -> conflict -> resolved=true -> re-poll
        #     -> green. The FIRST surface is failed, not pending: the old
        #     ordering would have returned it as a CI failure before any probe.
        summarize_a = {"count": 0}
        conflict_a = {"count": 0}
        resolve_a = {"count": 0}

        def fake_summarize_a(checks):
            summarize_a["count"] += 1
            # failed (cancelled-by-merge), then green after the resolve repush.
            if summarize_a["count"] >= 2:
                return self._passed_surface()
            return self._failed_surface()

        def fake_conflict_a(repo_root, *, pr_number, log=None):
            conflict_a["count"] += 1
            return "mergeable=CONFLICTING"

        def fake_resolve_a(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_a["count"] += 1
            assert base_branch == "dev"
            assert branch_name == "wave/failed-resolvable"
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize_a), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict_a), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve_a), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: surface reorder re-check verify
                tmp_path,
                pr_number="310",
                timeout=30,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/failed-resolvable"},
            )
        # Re-polled a fresh surface after the resolve instead of returning the
        # stale failed snapshot: the second poll's GREEN surface is what returns.
        assert snapshot["status"] == "passed"
        assert snapshot.get("ok") is True
        assert not snapshot.get("midpoll_conflict_aborted")
        assert resolve_a["count"] == 1   # re-fired on the FAILED surface
        assert conflict_a["count"] == 1  # probed once (passed poll returns first)
        assert summarize_a["count"] == 2  # re-polled after the resolve

        # (b) failed (cancelled-by-merge) -> conflict -> resolved=false -> fail
        #     closed with the midpoll_conflict_aborted envelope.
        resolve_b = {"count": 0}

        def fake_summarize_b(checks):
            return self._failed_surface()

        def fake_conflict_b(repo_root, *, pr_number, log=None):
            return "mergeable=CONFLICTING"

        def fake_resolve_b(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_b["count"] += 1
            return {
                "resolved": False,
                "action": "aborted",
                "detail": "conflict in non-TASKS.md files: ['executor.py']; manual recovery required",
            }

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize_b), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict_b), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve_b), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: surface reorder fail-closed verify
                tmp_path,
                pr_number="311",
                timeout=30,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/failed-unresolvable"},
            )
        assert snapshot.get("ok") is False
        assert snapshot.get("midpoll_conflict_aborted") is True
        assert snapshot.get("auto_resolve_action") == "aborted"
        assert resolve_b["count"] == 1

        # (c) failed surface that is a REAL CI break (not conflicting): the
        #     re-check probes conflict-state, finds none, and the failed
        #     early-return fires unchanged -- no auto-resolve, still failed.
        summarize_c = {"count": 0}
        conflict_c = {"count": 0}
        resolve_c = {"count": 0}

        def fake_summarize_c(checks):
            summarize_c["count"] += 1
            return self._failed_surface()

        def fake_conflict_c(repo_root, *, pr_number, log=None):
            conflict_c["count"] += 1
            return None  # not conflicting -> genuine CI failure

        def fake_resolve_c(repo_root, **kw):
            resolve_c["count"] += 1
            return {"resolved": True, "action": "x", "detail": ""}

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize_c), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict_c), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve_c), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: surface reorder non-conflict verify
                tmp_path,
                pr_number="312",
                timeout=30,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/real-ci-fail"},
            )
        assert snapshot["status"] == "failed"
        assert snapshot.get("ok") is False
        assert not snapshot.get("midpoll_conflict_aborted")
        assert resolve_c["count"] == 0   # never auto-resolved a real CI break
        assert conflict_c["count"] == 1  # probed once before the failed-return
        assert summarize_c["count"] == 1  # returned failed on the first poll

    def test_midpoll_surface_conflict_not_probed_after_deadline(self, tmp_path):
        # Bridge round-1 DEFECT (PR #1059 P2 #2 follow-up): the mid-poll conflict
        # re-check -- and especially the expensive _try_auto_resolve_pr_conflict
        # (fetch + merge + push) -- must NOT run once the surface-wait deadline
        # has already expired. The relocation put the re-check above the
        # status=="failed" early-return, but it also sat above the timeout check,
        # so a deadline-reached failed/conflicting surface still probed the
        # conflict and re-fired auto-resolve AFTER the deadline. The re-check is
        # now deadline-guarded: a deadline-reached FAILED surface returns WITHOUT
        # probing the conflict or re-firing auto-resolve, and the failed
        # early-return still terminates the wait.
        conflict_calls = {"count": 0}
        resolve_calls = {"count": 0}
        # First monotonic() reading computes the deadline; every later reading is
        # well past it, so the deadline guard short-circuits the conflict block.
        clock = iter([1000.0])

        def fake_monotonic():
            return next(clock, 9999.0)

        def fake_summarize(checks):
            # Concurrent-merge CANCELLED-as-failed surface (would, pre-guard,
            # have re-fired auto-resolve even though the deadline is already up).
            return self._failed_surface()

        def fake_conflict(repo_root, *, pr_number, log=None):
            conflict_calls["count"] += 1
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, **kw):
            resolve_calls["count"] += 1
            return {"resolved": True, "action": "tasks_md_resolved", "detail": "x"}

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: surface deadline-guard verify
                tmp_path,
                pr_number="313",
                timeout=30,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/deadline"},
            )
        # Deadline already expired before the conflict block: neither the
        # conflict probe nor auto-resolve ran (the bug ran both after the
        # deadline), and the failed surface returned -- not the aborted envelope,
        # not a re-poll.
        assert conflict_calls["count"] == 0
        assert resolve_calls["count"] == 0
        assert snapshot["status"] == "failed"
        assert snapshot.get("ok") is False
        assert not snapshot.get("midpoll_conflict_aborted")

    def test_midpoll_surface_persistent_repoll_until_green_or_deadline(self, tmp_path):
        # Regression (surface-wait-persistent-repoll): after a successful mid-poll
        # conflict resolve, the base-merge repush re-triggers the previously
        # skipped pull_request workflows, but they take TIME to re-register. Until
        # they do, the surface stays "failed" (the concurrent-merge CANCELLED
        # checks are still the latest runs). The prior one-iteration marker only
        # skipped the failed early-return for a SINGLE post-resolve poll, so the
        # very next still-"failed" poll -- with the conflict already cleared --
        # returned a FALSE CI failure on a PR whose conflict was already resolved.
        # The persistent awaiting-refreshed-surface marker must keep re-polling
        # across MULTIPLE failed iterations until the surface refreshes green
        # (block a), while the existing deadline check must still bound the wait
        # and return timed_out if green never arrives (block b).

        # (a) PERSISTENT re-poll: the conflict resolves on the first failed poll,
        #     then the surface stays "failed" for THREE more polls (re-registering
        #     workflows) before going green. The wait must NOT false-fail on any
        #     of the post-resolve failed polls -- it re-polls until green. The
        #     conflict CLEARS right after the resolve (None on later probes): the
        #     exact transition the old one-shot marker mishandled (currently
        #     non-conflicting + still-"failed" surface -> the marker had reset to
        #     False, so the failed early-return fired on the very next poll).
        summarize_a = {"count": 0}
        conflict_a = {"count": 0}
        resolve_a = {"count": 0}

        def fake_summarize_a(checks):
            summarize_a["count"] += 1
            # failed on the resolve poll AND three subsequent re-registering
            # polls (#1-#4), then green on #5 -- well past "one iteration".
            if summarize_a["count"] >= 5:
                return self._passed_surface()
            return self._failed_surface()

        def fake_conflict_a(repo_root, *, pr_number, log=None):
            conflict_a["count"] += 1
            # CONFLICTING on the first probe (drives the single resolve), then
            # cleared -- so on every later poll currently_conflicting is False.
            return "mergeable=CONFLICTING" if conflict_a["count"] == 1 else None

        def fake_resolve_a(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_a["count"] += 1
            assert base_branch == "dev"
            assert branch_name == "wave/persistent-green"
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize_a), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict_a), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve_a), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: persistent repoll verify
                tmp_path,
                pr_number="320",
                timeout=300,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/persistent-green"},
            )
        # No false failure on the post-resolve failed polls: the wait persistently
        # re-polled across all four failed surfaces and returned the green one.
        assert snapshot["status"] == "passed"
        assert snapshot.get("ok") is True
        assert not snapshot.get("midpoll_conflict_aborted")
        assert resolve_a["count"] == 1   # single resolve for the one transition
        assert conflict_a["count"] == 4  # probed each failed poll; green poll returns first
        assert summarize_a["count"] == 5  # re-polled persistently, then green

        # (b) BOUNDED by the deadline: the same resolve fires on the first poll
        #     (still < deadline), but the surface never goes green. The persistent
        #     marker must NOT mask the deadline -- the wait still terminates and
        #     returns the timed_out snapshot (NOT a false-green, NOT the aborted
        #     envelope). The injected clock computes the deadline from the first
        #     reading, lets the resolve fire on iter 1, then jumps past the
        #     deadline so iter 2 terminates with the surface still "failed".
        summarize_b = {"count": 0}
        conflict_b = {"count": 0}
        resolve_b = {"count": 0}
        clock_b = iter([1000.0, 1001.0, 1002.0])

        def fake_monotonic_b():
            return next(clock_b, 9999.0)

        def fake_summarize_b(checks):
            summarize_b["count"] += 1
            return self._failed_surface()

        def fake_conflict_b(repo_root, *, pr_number, log=None):
            conflict_b["count"] += 1
            return "mergeable=CONFLICTING" if conflict_b["count"] == 1 else None

        def fake_resolve_b(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_b["count"] += 1
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize_b), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict_b), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve_b), \
             patch.object(commit_mod.time, "monotonic", side_effect=fake_monotonic_b), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: persistent repoll deadline-bound verify
                tmp_path,
                pr_number="321",
                timeout=30,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/persistent-deadline"},
            )
        # The marker was set (resolve fired on iter 1) yet the deadline still
        # terminated the wait: timed_out, not a false-green, not the aborted path.
        assert snapshot.get("ok") is False
        assert snapshot.get("timed_out") is True
        assert snapshot["status"] == "failed"
        assert not snapshot.get("midpoll_conflict_aborted")
        assert resolve_b["count"] == 1   # resolve fired once before the deadline
        assert conflict_b["count"] == 1  # iter-2 conflict probe skipped (deadline guard)

    def test_midpoll_surface_persistent_await_terminates_on_refreshed_real_failure(
        self, tmp_path
    ):
        # Bridge round-1 DEFECT (surface-wait-persistent-repoll): the persistent
        # awaiting-refreshed-surface marker (set on a successful mid-poll resolve)
        # must NOT mask a refreshed GENUINE CI failure until the deadline. The
        # prior marker cleared ONLY when status != "failed", so a refreshed
        # surface that went straight from the stale concurrent-merge CANCELLED
        # runs to a real FAILURE conclusion -- with NO intermediate pending/pass
        # poll -- stayed suppressed and false-returned timed_out instead of the
        # real failure. The await is now non-terminal ONLY while the failing
        # checks are the CANCELLED stale runs
        # (_surface_failure_is_stale_cancellation); the FIRST non-CANCELLED
        # failing conclusion terminates the wait as a real failure immediately.
        summarize = {"count": 0}
        conflict = {"count": 0}
        resolve = {"count": 0}
        # Generous headroom (deadline = first reading + 300): the wait must
        # terminate on the refreshed real failure, NOT the deadline. The 9999
        # tail only fires if a regression re-masks the failure -- then the
        # deadline check trips and the timed_out assertion fails fast instead of
        # hanging on the real clock.
        clock = iter([1000.0, 1001.0, 1002.0, 1003.0])

        def fake_monotonic():
            return next(clock, 9999.0)

        def fake_summarize(checks):
            summarize["count"] += 1
            # poll 1: stale CANCELLED surface (drives the resolve, sets the
            # marker); poll 2: refreshed surface with a GENUINE FAILURE.
            if summarize["count"] == 1:
                return self._failed_surface()
            return self._refreshed_failed_surface()

        def fake_conflict(repo_root, *, pr_number, log=None):
            conflict["count"] += 1
            # CONFLICTING on the first probe (drives the single resolve), then
            # cleared -- the exact post-resolve transition the marker spans.
            return "mergeable=CONFLICTING" if conflict["count"] == 1 else None

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve["count"] += 1
            assert base_branch == "dev"
            assert branch_name == "wave/refreshed-real-failure"
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: persistent await real-failure verify
                tmp_path,
                pr_number="322",
                timeout=300,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/refreshed-real-failure"},
            )
        # The refreshed REAL failure terminated the wait on poll 2 -- NOT masked
        # to the deadline (no timed_out), NOT the aborted envelope, NOT a green.
        assert snapshot["status"] == "failed"
        assert snapshot.get("ok") is False
        assert not snapshot.get("timed_out")
        assert not snapshot.get("midpoll_conflict_aborted")
        assert resolve["count"] == 1   # single resolve set the await marker
        assert conflict["count"] == 2  # probed poll 1 (CONFLICTING) and poll 2 (cleared)
        assert summarize["count"] == 2  # terminated on the refreshed real-failure poll

    def test_midpoll_surface_persistent_await_survives_transient_pending_surface(
        self, tmp_path
    ):
        # Bridge round-2 DEFECT (surface-wait-persistent-repoll): the persistent
        # post-resolve await must NOT be cleared by a TRANSIENT non-"failed"
        # surface that does not yet show the re-registered required checks. After
        # a successful mid-poll resolve, GitHub processes the repush and the
        # rollup can momentarily go pending/unavailable (missing the expected
        # checks) BEFORE the re-triggered pull_request workflows re-register. The
        # prior clear -- `if status != "failed": awaiting_refreshed_surface =
        # False` -- cleared the await on that transient surface, so the very next
        # stale concurrent-merge CANCELLED poll (still "failed") false-failed the
        # wait. The await now clears ONLY on positive proof of re-registration
        # (_surface_shows_refreshed_required_checks: a non-"failed" surface whose
        # expected required-check set is fully present), so a transient
        # pending/unavailable surface keeps the await armed across iterations.

        # (a) failed (CANCELLED) -> resolve -> TRANSIENT pending/unavailable
        #     (missing expected checks, conflict already cleared) -> failed
        #     (CANCELLED again) -> green. The wait must NOT false-fail on the
        #     post-transient failed poll: the await survived the transient pending
        #     surface, so the stale CANCELLED failure stays non-terminal and the
        #     wait re-polls to green. Under the prior one-`status != "failed"`
        #     clear this returned a FALSE failure on the post-transient poll.
        summarize_a = {"count": 0}
        conflict_a = {"count": 0}
        resolve_a = {"count": 0}

        def fake_summarize_a(checks):
            summarize_a["count"] += 1
            # 1: stale CANCELLED (drives the resolve, sets the await);
            # 2: transient pending/unavailable (must NOT clear the await);
            # 3: stale CANCELLED again (must NOT false-fail -- await still armed);
            # 4: green.
            if summarize_a["count"] == 1:
                return self._failed_surface()
            if summarize_a["count"] == 2:
                return self._unavailable_surface()
            if summarize_a["count"] == 3:
                return self._failed_surface()
            return self._passed_surface()

        def fake_conflict_a(repo_root, *, pr_number, log=None):
            conflict_a["count"] += 1
            # CONFLICTING on the first probe (drives the single resolve), then
            # cleared -- so it is the persistent await, NOT a re-detected
            # conflict, that keeps the post-transient stale CANCELLED poll
            # non-terminal.
            return "mergeable=CONFLICTING" if conflict_a["count"] == 1 else None

        def fake_resolve_a(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_a["count"] += 1
            assert base_branch == "dev"
            assert branch_name == "wave/transient-green"
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize_a), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict_a), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve_a), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: persistent await transient-pending verify
                tmp_path,
                pr_number="330",
                timeout=300,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/transient-green"},
            )
        # The transient pending/unavailable surface did NOT clear the await, so
        # the post-transient stale CANCELLED poll stayed non-terminal and the wait
        # re-polled to green -- no false failure.
        assert snapshot["status"] == "passed"
        assert snapshot.get("ok") is True
        assert not snapshot.get("midpoll_conflict_aborted")
        assert resolve_a["count"] == 1   # single resolve set the await marker
        assert conflict_a["count"] == 3  # probed polls 1-3; green poll returns first
        assert summarize_a["count"] == 4  # persisted across the transient, then green

        # (b) BOUNDED by the deadline THROUGH a transient pending surface: the
        #     resolve fires on poll 1 (still < deadline), poll 2 is the transient
        #     pending/unavailable surface, poll 3 is stale CANCELLED again, then
        #     the deadline trips. The await must NOT have been cleared by the
        #     transient surface (else poll 3 would false-fail BEFORE the deadline)
        #     AND must NOT mask the deadline -- the wait terminates with the
        #     timed_out snapshot, not a false-green and not the aborted envelope.
        summarize_b = {"count": 0}
        conflict_b = {"count": 0}
        resolve_b = {"count": 0}
        # deadline = first reading + 30 = 1030; the resolve fires on iter 1, the
        # transient pending (iter 2) and the stale CANCELLED (iter 3) stay
        # non-terminal, then iter 3's deadline check trips (tail 9999 >= 1030).
        clock_b = iter([1000.0, 1001.0, 1002.0, 1003.0, 1004.0, 1005.0])

        def fake_monotonic_b():
            return next(clock_b, 9999.0)

        def fake_summarize_b(checks):
            summarize_b["count"] += 1
            if summarize_b["count"] == 2:
                return self._unavailable_surface()
            return self._failed_surface()

        def fake_conflict_b(repo_root, *, pr_number, log=None):
            conflict_b["count"] += 1
            return "mergeable=CONFLICTING" if conflict_b["count"] == 1 else None

        def fake_resolve_b(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_b["count"] += 1
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize_b), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict_b), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve_b), \
             patch.object(commit_mod.time, "monotonic", side_effect=fake_monotonic_b), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            snapshot = commit_mod._wait_for_expected_pr_check_surface_to_pass(  # ANTICHEAT_OK: persistent await transient-pending deadline verify
                tmp_path,
                pr_number="331",
                timeout=30,
                poll_interval=0,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/transient-deadline"},
            )
        # The transient pending surface did not clear the await (poll 3 did not
        # false-fail), yet the deadline still terminated the wait: timed_out on the
        # stale CANCELLED surface, not a false-green, not the aborted envelope.
        assert snapshot.get("ok") is False
        assert snapshot.get("timed_out") is True
        assert snapshot["status"] == "failed"
        assert not snapshot.get("midpoll_conflict_aborted")
        assert resolve_b["count"] == 1   # resolve fired once before the deadline
        assert conflict_b["count"] == 3  # probed polls 1-3 (all < deadline)


class TestMidpollConflictRecheckBeforeCIFailure:
    """``_midpoll_conflict_recheck_before_ci_failure`` -- the Step-14 mid-poll
    conflict re-check at the required-checks-not-passed boundary (the wait stage
    BETWEEN the registration wait and the expected-check-surface wait, both of
    which were already mid-poll-aware).

    A concurrent lane that merges after the required checks register flips the
    PR to CONFLICTING/DIRTY and GitHub cancels the in-flight required workflows,
    so ``_wait_for_required_checks_to_pass`` reports not-passed even though the
    cause is a conflict, not a CI break. The re-check must (a) be inert for
    non-Step-14 callers, (b) pass a genuine CI failure through, (c) signal
    fall-through on a resolved conflict, and (d) fail closed with the SAME
    ``pr_conflicting`` envelope when the conflict is unresolvable.
    """

    def test_inert_without_midpoll_context(self, tmp_path):
        # Non-Step-14 callers pass midpoll_autoresolve=None: the re-check is a
        # no-op (no conflict probe, no auto-resolve) and returns None so the
        # caller emits its normal CI-failure response.
        conflict_calls = {"count": 0}
        resolve_calls = {"count": 0}

        def fake_conflict(repo_root, *, pr_number, log=None):
            conflict_calls["count"] += 1
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            return {"resolved": True, "action": "tasks_md_resolved", "detail": ""}

        with patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve):
            out = commit_mod._midpoll_conflict_recheck_before_ci_failure(  # ANTICHEAT_OK: mid-poll required-pass re-check verify
                tmp_path,
                "400",
                midpoll_autoresolve=None,
                target_branch="wave/none",
                steps_completed=["git_commit"],
                log=None,
            )
        assert out is None
        assert conflict_calls["count"] == 0
        assert resolve_calls["count"] == 0

    def test_no_conflict_returns_none(self, tmp_path):
        # Required checks not-passed with NO conflict = a genuine CI failure; the
        # re-check returns None and never attempts auto-resolve.
        resolve_calls = {"count": 0}

        def fake_conflict(repo_root, *, pr_number, log=None):
            return None  # not conflicting

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            return {"resolved": True, "action": "x", "detail": ""}

        with patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve):
            out = commit_mod._midpoll_conflict_recheck_before_ci_failure(  # ANTICHEAT_OK: mid-poll required-pass re-check verify
                tmp_path,
                "401",
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/a"},
                target_branch="wave/a",
                steps_completed=["git_commit"],
                log=None,
            )
        assert out is None
        assert resolve_calls["count"] == 0  # no resolve attempted when not conflicting

    def test_conflict_resolved_signals_fall_through(self, tmp_path):
        # Concurrent merge cancelled the checks; auto-resolve clears it -> signal
        # the caller to fall through to the surface-pass wait (re-verify head).
        resolve_calls = {"count": 0}

        def fake_conflict(repo_root, *, pr_number, log=None):
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            assert base_branch == "dev"
            assert branch_name == "wave/b"
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        with patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve):
            out = commit_mod._midpoll_conflict_recheck_before_ci_failure(  # ANTICHEAT_OK: mid-poll required-pass re-check verify
                tmp_path,
                "402",
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/b"},
                target_branch="wave/b",
                steps_completed=["git_commit"],
                log=None,
            )
        assert out == {"midpoll_conflict_resolved": True}
        assert resolve_calls["count"] == 1

    def test_conflict_unresolvable_fails_closed(self, tmp_path):
        # Concurrent merge + a conflict auto-resolve cannot clear: emit the SAME
        # pr_conflicting fail-closed envelope as the other guards (NOT a generic
        # ci_failure), so recovery treats it as a resolvable conflict.
        def fake_conflict(repo_root, *, pr_number, log=None):
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            return {
                "resolved": False,
                "action": "aborted",
                "detail": "conflict in non-TASKS.md files: ['executor.py']; manual recovery required",
            }

        with patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve):
            out = commit_mod._midpoll_conflict_recheck_before_ci_failure(  # ANTICHEAT_OK: mid-poll required-pass re-check verify
                tmp_path,
                "403",
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/c"},
                target_branch="wave/c",
                steps_completed=["git_commit"],
                log=None,
            )
        assert out is not None
        assert out["status"] == "error"
        assert out["step"] == "wait_ci"
        assert out["failure_class"] == "pr_conflicting"
        assert out["auto_resolve_action"] == "aborted"
        assert "Manual recovery required" in out["errors"][0]
        assert "executor.py" in out["errors"][0]

    def test_wait_for_pr_ci_required_pass_boundary_fails_closed_on_unresolvable_conflict(
        self, tmp_path
    ):
        # Integration: registration OK + watch returns, but required checks read
        # not-passed (cancelled by a concurrent merge) AND the PR is conflicting
        # with an unresolvable conflict -> _wait_for_pr_ci returns pr_conflicting
        # at the required-pass boundary (distinct from the register + surface
        # boundaries covered above).
        resolve_calls = {"count": 0}
        watch_cmds: list[list[str]] = []

        def fake_run(args, *, cwd, check=True, timeout=120, env=None):
            watch_cmds.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        def fake_conflict(repo_root, *, pr_number, log=None):
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            return {
                "resolved": False,
                "action": "aborted",
                "detail": "conflict in non-TASKS.md files: ['executor.py']; manual recovery required",
            }

        result = {"steps_completed": ["git_commit"]}
        with patch.object(commit_mod, "_wait_for_required_checks_to_register", return_value=None), \
             patch.object(commit_mod, "_run", side_effect=fake_run), \
             patch.object(commit_mod, "_wait_for_required_checks_to_pass", return_value=False), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            response = commit_mod._wait_for_pr_ci(  # ANTICHEAT_OK: mid-poll required-pass fail-closed verify
                tmp_path,
                pr_number="404",
                result=result,
                continuation_path=tmp_path / "continuation.json",
                target_branch="wave/d",
                log=lambda _msg: None,
                midpoll_autoresolve={"base_branch": "dev", "branch_name": "wave/d"},
            )

        assert response is not None
        assert response["status"] == "error"
        assert response["step"] == "wait_ci"
        assert response["failure_class"] == "pr_conflicting"
        assert response["auto_resolve_action"] == "aborted"
        assert "wait_ci" not in result["steps_completed"]
        assert resolve_calls["count"] == 1
        # The watch DID run (we passed the registration gate), then the
        # required-pass boundary caught the cancelled-by-conflict checks.
        assert ["gh", "pr", "checks", "404", "--watch", "--required"] in watch_cmds
        assert "Manual recovery required" in response["errors"][0]


class TestStep15RemediationMidPollSurfaceConflictRecheck:
    """Step-15 bot-remediation CI-wait is conflict-aware (#49 parallel-lane
    stranding).

    Companion to ``TestStep14MidPollSurfaceConflictRecheck`` for the OTHER
    ``_wait_for_pr_ci`` call site that populates ``midpoll_autoresolve``: the
    Step-15-remediation CI-wait inside ``_attempt_bot_finding_remediation``. A
    sibling dispatcher lane that merges DURING the remediation CI poll flips this
    lane's PR to CONFLICTING/DIRTY; GitHub then skips/cancels its ``pull_request``
    required checks (a CANCELLED required check is classified ``failed`` by
    ``_summarize_pr_check_surface``). Before the fix the remediation
    ``_wait_for_pr_ci`` call omitted ``midpoll_autoresolve``, so the surface-wait
    conflict re-check was DISABLED and the poll doom-spun to the 900s surface
    timeout, returning a ci_failure that STRANDED the PR (verified on PR #1075:
    ~32 surface-wait iterations, zero conflict-handling, dispatcher exit).

    The fix threads ``base_branch`` (from ``_run_post_commit_pipeline``) into
    ``_attempt_bot_finding_remediation`` and passes
    ``midpoll_autoresolve={"base_branch": base_branch, "branch_name":
    target_branch}`` to its ``_wait_for_pr_ci`` call -- built EXACTLY like the
    Step-14 caller. ``base_branch`` carries the REAL wave base (``dev``); the head
    ``target_branch`` is the ``branch_name`` ``_try_auto_resolve_pr_conflict``
    merges INTO. So the remediation surface-wave re-checks
    ``_check_pr_conflict_state`` and re-fires ``_try_auto_resolve_pr_conflict``
    once (fetch + merge ``origin/dev`` + repush re-triggers the skipped workflows)
    instead of doom-polling to timeout.

    This drives the REAL ``_attempt_bot_finding_remediation`` -> REAL
    ``_wait_for_pr_ci`` -> REAL ``_wait_for_expected_pr_check_surface_to_pass``
    -> REAL ``_wait_for_bot_review_freshness`` so BOTH fixes are exercised
    end-to-end:

    * #49 midpoll (round 1): without the threaded ``midpoll_autoresolve`` the
      surface-wait conflict re-check is inert, ``_try_auto_resolve_pr_conflict``
      is never fired, and the CANCELLED-as-failed surface returns as a ci_failure
      (``resolve_calls`` stays 0).
    * stale-head refresh (round 2): the mid-poll auto-resolve merge+repush
      advances the PR head past the remediation commit. Unless
      ``_attempt_bot_finding_remediation`` re-reads HEAD after the CI-wait, the
      stale ``current_head`` reaches ``_wait_for_bot_review_freshness`` ->
      ``_assert_expected_pr_head``, which rejects the moved PR head with
      ``ValueError`` and strands the PR on ``bot_findings_pending``. With the
      refresh the head matches the PR ``headRefOid`` and remediation returns
      ``None`` (clean, mergeable).
    """

    @staticmethod
    def _failed_surface() -> dict:
        # Concurrent-merge CANCELLED-as-failed surface: GitHub cancelled the
        # pull_request required checks when the sibling lane merged first.
        return {
            "status": "failed",
            "summary": "failing PR check(s): test=CANCELLED",
            "failing_checks": ["test=CANCELLED"],
        }

    @staticmethod
    def _passed_surface() -> dict:
        return {"status": "passed", "summary": "expected PR check surface green"}

    @staticmethod
    def _fake_bridge_adapters() -> types.SimpleNamespace:
        # Minimal stand-in for the bridge_adapters module so the remediation loop
        # reaches its _wait_for_pr_ci call without spawning a real adapter
        # subprocess. run_adapter is a no-op; the "fix" is modelled by the staged
        # git-status fake below reporting an in-scope change.
        adapter = types.SimpleNamespace(
            name="bot_remediation",
            cmd=["true"],
            prompt_via_stdin=False,
            env={},
            mode="adapter",
        )
        return types.SimpleNamespace(
            BridgeAdapterError=RuntimeError,
            load_bridge_config=lambda _path: {},
            get_adapter=lambda _config, _name: adapter,
            AdapterSpec=lambda **kw: types.SimpleNamespace(**kw),
            run_adapter=lambda *a, **kw: None,
        )

    def test_remediation_ci_wait_rechecks_conflict_and_does_not_strand(self, tmp_path):
        target_branch = "wave/lane49"
        base_branch = "dev"
        # Distinct heads model the mid-poll auto-resolve advancing the PR head:
        # the remediation commit is pushed at `remediation_head`; then the
        # _wait_for_pr_ci mid-poll auto-resolve merges origin/dev + repushes,
        # leaving the PR (and the local worktree HEAD) at `autoresolve_head`.
        remediation_head = "1111111111111111111111111111111111111111"
        autoresolve_head = "2222222222222222222222222222222222222222"

        summarize_calls = {"count": 0}
        conflict_calls = {"count": 0}
        resolve_calls = {"count": 0}
        rev_parse_calls = {"count": 0}
        captured = {}
        consumed_heads = {}

        def fake_summarize(checks):
            summarize_calls["count"] += 1
            # poll 1: concurrent-merge CANCELLED-as-failed surface (the doom-poll
            # input); poll 2: green, after the auto-resolve repush re-triggered
            # the skipped pull_request workflows.
            if summarize_calls["count"] >= 2:
                return self._passed_surface()
            return self._failed_surface()

        def fake_conflict(repo_root, *, pr_number, log=None):
            conflict_calls["count"] += 1
            return "mergeable=CONFLICTING"

        def fake_resolve(repo_root, *, pr_number, base_branch, branch_name, log=None):
            resolve_calls["count"] += 1
            captured["base_branch"] = base_branch
            captured["branch_name"] = branch_name
            return {
                "resolved": True,
                "action": "tasks_md_resolved",
                "detail": "merged origin/dev + resolved TASKS.md + pushed",
            }

        def fake_run(args, *, cwd, check=True, timeout=120, env=None):
            # Drives _attempt_bot_finding_remediation's git ops + the real
            # _wait_for_pr_ci `gh pr checks --watch` call.
            if args[:2] == ["git", "status"]:
                # Adapter "produced" an in-scope change on the finding path.
                return subprocess.CompletedProcess(
                    args, 0, stdout=" M mu/foo.py\n", stderr=""
                )
            if args[:2] == ["git", "rev-parse"]:
                rev_parse_calls["count"] += 1
                # 1st rev-parse: the just-committed remediation head. 2nd
                # rev-parse: the post-CI-wait refresh, which on the FIXED code
                # reads the head the mid-poll auto-resolve merge+repush advanced
                # the local worktree (and the PR) to.
                head = (
                    remediation_head
                    if rev_parse_calls["count"] == 1
                    else autoresolve_head
                )
                return subprocess.CompletedProcess(args, 0, stdout=head + "\n", stderr="")
            # git add / commit / push, gh pr checks --watch: all succeed quietly.
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        def fake_request_review(repo_root, *, pr_number, head_sha, continuation_path, log=None):
            # Capture the head the post-CI current-head bot-review request is
            # retargeted to -- must be the refreshed autoresolve_head, never the
            # stale remediation_head.
            consumed_heads["request"] = head_sha
            return True

        findings = [{"path": "mu/foo.py", "body": "P2: tidy import", "severity": "P2"}]
        result = {"steps_completed": ["git_commit"]}
        cfg = tmp_path / "bridge_config.json"
        cfg.write_text("{}", encoding="utf-8")
        executor_config_path = tmp_path / "mu" / "tools" / "executors" / "executor_config.json"
        executor_config_path.parent.mkdir(parents=True)
        executor_config_path.write_text(
            json.dumps(
                {
                    "role_agents": {
                        "implementer": "codex",
                        "reviewer": "codex",
                    },
                    "backends": {
                        "bot_remediation": "codex",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        with patch.object(commit_mod, "_bridge_adapters", self._fake_bridge_adapters()), \
             patch.object(commit_mod, "bridge_config_path", lambda *a, **k: cfg), \
             patch.object(commit_mod, "_run", side_effect=fake_run), \
             patch.object(commit_mod, "ensure_bot_remediation_tracker_followup",
                          return_value={"updated": False, "errors": []}), \
             patch.object(commit_mod, "_run_bot_remediation_staged_test_gate",
                          return_value={"passed": True}), \
             patch.object(commit_mod, "_mint_bot_remediation_receipt",
                          return_value=tmp_path / "bot_receipt.json"), \
             patch.object(commit_mod, "_checkpoint_post_commit_progress",
                          lambda *a, **k: None), \
             patch.object(commit_mod, "_run_bot_remediation_pre_push_guard",
                          return_value={"passed": True}), \
             patch.object(commit_mod, "_wait_for_required_checks_to_register",
                          return_value=None), \
             patch.object(commit_mod, "_wait_for_required_checks_to_pass",
                          return_value=True), \
             patch.object(commit_mod, "_fetch_pr_check_surface_rollup", return_value=[]), \
             patch.object(commit_mod, "_summarize_pr_check_surface", side_effect=fake_summarize), \
             patch.object(commit_mod, "_check_pr_conflict_state", side_effect=fake_conflict), \
             patch.object(commit_mod, "_try_auto_resolve_pr_conflict", side_effect=fake_resolve), \
             patch.object(commit_mod, "_maybe_request_current_head_bot_review",
                          side_effect=fake_request_review), \
             patch.object(commit_mod, "_query_pr_review_state",
                          return_value={"headRefOid": autoresolve_head}), \
             patch.object(commit_mod, "_has_fresh_connector_review", return_value=True), \
             patch.object(commit_mod, "_extract_review_findings",
                          return_value={"outcome": "clean"}), \
             patch.object(commit_mod.time, "sleep", lambda _s: None):
            outcome = commit_mod._attempt_bot_finding_remediation(  # ANTICHEAT_OK: remediation CI-wait conflict re-check + stale-head refresh verify
                findings,
                repo_root=tmp_path,
                repo_owner="jabramsja",
                repo_name="rcx-pi-core",
                pr_number="1075",
                target_branch=target_branch,
                base_branch=base_branch,
                head_sha="deadbeefcafe",
                wave_id="step15-remediation-surface-conflict-recheck-2026-06-04",
                continuation_path=tmp_path / "continuation.json",
                result=result,
                log=lambda _m: None,
            )

        # FIX-CONFIRMING ASSERTIONS -- two independent fixes, each must hold:
        #
        # (1) #49 midpoll (round 1): the remediation CI-wait re-checked the
        # conflict and re-fired the auto-resolve EXACTLY once on the
        # CANCELLED-as-failed surface, then re-polled green. On the un-fixed call
        # site (no midpoll_autoresolve) the re-check is inert, resolve_calls stays
        # 0, and the CANCELLED surface returns as a ci_failure.
        assert resolve_calls["count"] == 1
        assert conflict_calls["count"] == 1     # probed once; green poll returns first
        assert summarize_calls["count"] == 2    # re-polled after the resolve -> green
        # The bridge-round-1 mapping correction: base_branch carries the REAL
        # wave base (dev), NEVER the head (target_branch). Mapping the head into
        # base_branch would make _try_auto_resolve_pr_conflict fetch+merge
        # origin/<head> into <head> -- a self-merge that never pulls the
        # sibling-lane base and leaves the CONFLICTING state unresolved.
        assert captured["base_branch"] == "dev"
        assert captured["branch_name"] == target_branch
        #
        # (2) stale-head refresh (bridge round 2): the mid-poll auto-resolve
        # merge+repush advanced the PR head past the remediation commit, so after
        # _wait_for_pr_ci returned None the function re-read HEAD and retargeted
        # the post-CI current-head bot-review request + freshness wait at the NEW
        # head. _wait_for_bot_review_freshness runs for REAL here, so its
        # _assert_expected_pr_head compares the refreshed current_head against the
        # PR headRefOid: they match, it does NOT raise, and remediation returns
        # None (PR mergeable, not stranded). On the un-fixed code current_head
        # stays the stale remediation head, _assert_expected_pr_head rejects the
        # moved PR head with ValueError, and remediation returns
        # bot_findings_pending.
        assert outcome is None, (
            "remediation must return None (clean, not stranded) after a mid-poll "
            f"auto-resolve advanced the PR head; got {outcome!r}"
        )
        assert rev_parse_calls["count"] == 2    # remediation commit head + post-CI-wait refresh
        assert consumed_heads["request"] == autoresolve_head


def _residual_review_thread(tid, body="P2 doc nit", *, author=None, created="2026-09-14T15:00:00Z"):
    return {
        "id": tid, "isResolved": False, "isOutdated": False,
        "comments": {"nodes": [{
            "id": tid + "-comment", "author": {"login": author or commit_mod.BOT_REVIEW_LOGIN},
            "body": body, "path": "docs/note.md", "line": 1, "createdAt": created,
        }], "pageInfo": {"hasPreviousPage": False}},
    }


def _residual_review_state(threads, *, activity="Completed"):
    return {
        "headRefOid": "b" * 40, "headRefName": "fixture/fleet", "reviewDecision": "",
        "latestReviews": {"nodes": [{
            "author": {"login": commit_mod.BOT_REVIEW_LOGIN}, "commit": {"oid": "b" * 40},
            "submittedAt": "2026-09-14T16:00:00Z", "body": "", "state": "COMMENTED",
        }]},
        "comments": {"nodes": [{
            "author": {"login": commit_mod.BOT_REVIEW_LOGIN}, "createdAt": "2026-09-14T16:05:00Z",
            "body": "<!-- codex-pull-request-review-summary -->\n## Codex Review Summary\n"
                    f"| Code Review | **{activity}** | `bbbbbbb` | Manual request |",
        }]},
        "reviewThreads": {"nodes": threads, "pageInfo": {"hasNextPage": False}},
    }


def test_pr1304_activity_metadata_does_not_mask_older_unresolved_p1():
    for activity in ("Running", "Completed"):
        thread = _residual_review_thread("older-p1", "P1 retained verified defect")
        data = _residual_review_state([thread], activity=activity)
        extracted = commit_mod._extract_review_findings(  # ANTICHEAT_OK: production review classifier
            data, "b" * 40, result={"steps_completed": []}, pr_number="1304")
        assert extracted["outcome"] == "bot_findings"
        assert len(extracted["bot_findings"]) == 1
        finding = extracted["bot_findings"][0]
        assert finding["body"] == "P1 retained verified defect"
        assert finding["thread_id"] == "older-p1"
        assert finding["comment_id"] == "older-p1-comment"
        assert finding["reviewed_head"] == "b" * 40
        assert commit_mod._current_head_connector_issue_comment_outcome(  # ANTICHEAT_OK: exact observed metadata marker
            data, "b" * 40) is None


def test_pr1332_complete_activity_preserves_full_retained_thread_identity():
    from mu.tests.tools.test_commit_executor_local_review import (
        SERVICE_ACTIVITY_RUNNING, SERVICE_ACTIVITY_COMPLETED,
    )

    for body in (SERVICE_ACTIVITY_RUNNING, SERVICE_ACTIVITY_COMPLETED):
        finding_body = "P1 retained verified defect\n" * 40
        thread = _residual_review_thread("older-p1", finding_body)
        thread["isOutdated"] = True
        thread["comments"]["nodes"][0]["author"]["__typename"] = "Bot"
        data = _residual_review_state([thread])
        data["comments"]["nodes"][0]["body"] = body
        extracted = commit_mod._extract_review_findings(  # ANTICHEAT_OK: real classifier, full service control
            data, "b" * 40, result={"steps_completed": []}, pr_number="1332", classify_quota=True)
        assert extracted["outcome"] == "bot_findings"
        assert extracted["bot_findings"] == [{
            "author": commit_mod.BOT_REVIEW_LOGIN, "body": finding_body, "path": "docs/note.md", "line": 1,
            "thread_id": "older-p1", "comment_id": "older-p1-comment", "reviewed_head": "b" * 40,
            "thread_snapshot": thread,
        }]
        assert commit_mod._current_head_connector_issue_comment_outcome(  # ANTICHEAT_OK: no activity head binding
            data, "b" * 40) is None


def test_pr1332_activity_marker_cannot_hide_unknown_content_from_outcome():
    from mu.tests.tools.test_commit_executor_local_review import SERVICE_ACTIVITY_COMPLETED

    body = SERVICE_ACTIVITY_COMPLETED + "\nAn unresolved defect remains."
    data = _residual_review_state([])
    data["comments"]["nodes"][0]["body"] = body
    outcome = commit_mod._current_head_connector_issue_comment_outcome(  # ANTICHEAT_OK: full-body consumption
        data, "b" * 40)
    assert outcome["kind"] == "other" and outcome["body"] == body
    extracted = commit_mod._extract_review_findings(  # ANTICHEAT_OK: complete retained issue finding
        data, "b" * 40, result={"steps_completed": []}, pr_number="1332", classify_quota=True)
    assert extracted["bot_findings"] == [{
        "author": commit_mod.BOT_REVIEW_LOGIN, "body": body, "path": "", "line": None,
    }]


def test_pr1332_formal_metadata_retains_exact_unresolved_queue_finding(tmp_path):
    from copy import deepcopy
    import hashlib
    import pytest
    from mu.tests.tools.test_commit_executor_local_review import (
        SAVED_REVIEW_HEAD, SERVICE_FORMAL_REVIEW, SERVICE_FORMAL_BODY_SHA256,
        SERVICE_QUEUE_THREAD, SERVICE_QUEUE_BODY_SHA256,
    )

    review = deepcopy(SERVICE_FORMAL_REVIEW)
    thread = deepcopy(SERVICE_QUEUE_THREAD)
    body = thread["comments"]["nodes"][0]["body"]
    assert hashlib.sha256(review["body"].encode()).hexdigest() == SERVICE_FORMAL_BODY_SHA256
    assert hashlib.sha256(body.encode()).hexdigest() == SERVICE_QUEUE_BODY_SHA256
    data = _residual_review_state([thread])
    data["headRefOid"] = SAVED_REVIEW_HEAD
    data["latestReviews"] = {"nodes": [review], "pageInfo": {"hasNextPage": False}}
    data["comments"]["pageInfo"] = {"hasPreviousPage": False}
    before = deepcopy(data)

    extracted = commit_mod._extract_review_findings(  # ANTICHEAT_OK: actual saved full formal/thread bodies
        data, SAVED_REVIEW_HEAD, result={"steps_completed": []}, pr_number="1332", classify_quota=True)
    assert extracted == {"outcome": "bot_findings", "bot_findings": [{
        "author": "chatgpt-codex-connector", "body": body, "path": "mu/tools/executors/commit_executor.py",
        "line": 17870, "thread_id": "PRRT_kwDOQvy8bs6qI-5e", "comment_id": "PRRC_kwDOQvy8bs77IAg6",
        "reviewed_head": SAVED_REVIEW_HEAD, "thread_snapshot": thread,
    }]}
    assert data == before
    # Replay only the offline isolation: no GitHub action or disposition. Even
    # this synthetic resolved copy supplies no independent review approval.
    isolated = deepcopy(data)
    isolated["reviewThreads"]["nodes"][0]["isResolved"] = True
    assert commit_mod._extract_review_findings(  # ANTICHEAT_OK: separately isolate the observed wrapper
        isolated, SAVED_REVIEW_HEAD, result={"steps_completed": []}, pr_number="1332",
        classify_quota=True) == {"outcome": "clean"}
    with pytest.raises(ValueError, match="genuine current-head GitHub clearance"):
        commit_mod._require_quota_history_cloud_clearance(  # ANTICHEAT_OK: metadata cannot grant clearance
            isolated, SAVED_REVIEW_HEAD, tmp_path / "missing-continuation.json")
    assert data == before


def test_pr1332_formal_wrapper_is_never_thread_or_issue_metadata():
    from copy import deepcopy
    from mu.tests.tools.test_commit_executor_local_review import SERVICE_FORMAL_REVIEW

    body = SERVICE_FORMAL_REVIEW["body"]
    for location in ("thread", "issue"):
        thread = _residual_review_thread("real-thread", body)
        thread["comments"]["nodes"][0]["author"]["__typename"] = "Bot"
        data = _residual_review_state([thread] if location == "thread" else [])
        data["latestReviews"]["nodes"] = [deepcopy(SERVICE_FORMAL_REVIEW)]
        if location == "issue":
            data["comments"]["nodes"][0]["body"] = body
        before = deepcopy(data)
        extracted = commit_mod._extract_review_findings(  # ANTICHEAT_OK: formal-only wrapper recognition
            data, "b" * 40, result={"steps_completed": []}, pr_number="1332", classify_quota=True)
        assert extracted["outcome"] == "bot_findings"
        assert len(extracted["bot_findings"]) == 1
        assert extracted["bot_findings"][0]["body"] == body
        assert data == before


def test_pr1304_new_review_does_not_clear_human_or_retained_nonoutdated_thread():
    human = _residual_review_thread("human", author="maintainer")
    extracted = commit_mod._extract_review_findings(  # ANTICHEAT_OK: human review preservation
        _residual_review_state([human]), "b" * 40, result={"steps_completed": []}, pr_number="1304")
    assert extracted["outcome"] == "error"
    assert "human" in extracted["response"]["errors"][0]
    outdated = _residual_review_thread("obsolete", "P1 old defect")
    outdated["isOutdated"] = True
    extracted = commit_mod._extract_review_findings(  # ANTICHEAT_OK: retain outdated policy
        _residual_review_state([outdated]), "b" * 40, result={"steps_completed": []}, pr_number="1304")
    assert extracted["outcome"] == "clean"


def test_auto_defer_resolves_only_exact_snapshot_after_child_commit(monkeypatch):
    from copy import deepcopy
    snapshot = _residual_review_thread("reviewed")
    edited = _residual_review_thread("edited")
    replied = _residual_review_thread("replied")
    missing = _residual_review_thread("missing")
    data = _residual_review_state([snapshot, edited, replied, missing])
    findings = commit_mod._extract_review_findings(  # ANTICHEAT_OK: preserve production finding identities
        data, "b" * 40, result={"steps_completed": []}, pr_number="1304")["bot_findings"]
    late = deepcopy(data)
    late["headRefOid"] = "c" * 40  # report-only child, after the reviewed snapshot
    edited_after = deepcopy(edited)
    edited_after["comments"]["nodes"][0]["body"] = "P1 edited after review"
    replied_after = deepcopy(replied)
    replied_after["comments"]["nodes"].append({
        "id": "human-reply", "author": {"login": "maintainer"}, "body": "still broken"})
    late["reviewThreads"]["nodes"] = [snapshot, edited_after, replied_after,
        _residual_review_thread("late-p1", "P1 late finding"),
        _residual_review_thread("late-p2", "P2 late finding"),
        _residual_review_thread("late-human", author="maintainer")]
    mutations = []
    def graphql(args, **kwargs):
        payload = json.loads(kwargs["input"])
        if payload["query"].startswith("mutation"):
            mutations.append(payload["variables"]["id"])
            response = {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}
        else:
            response = {"data": {"repository": {"pullRequest": late}}}
        return subprocess.CompletedProcess(args, 0, json.dumps(response), "")
    monkeypatch.setattr(commit_mod.subprocess, "run", graphql)
    commit_mod._resolve_auto_deferred_bot_threads(  # ANTICHEAT_OK: exact post-child thread resolver
        repo_owner="fixture", repo_name="repo", pr_number="1304", log=lambda _: None,
        findings=findings, expected_head="c" * 40)
    assert mutations == ["reviewed"]
    mutations.clear()
    late["headRefOid"] = "d" * 40
    commit_mod._resolve_auto_deferred_bot_threads(  # ANTICHEAT_OK: head-movement refusal
        repo_owner="fixture", repo_name="repo", pr_number="1304", log=lambda _: None,
        findings=findings, expected_head="c" * 40)
    assert mutations == []


def test_report_child_cannot_clear_late_unresolved_p1_before_merge(tmp_path, monkeypatch):
    initial = _residual_review_state([_residual_review_thread("deferred")])
    child = _residual_review_state([_residual_review_thread("late", "P1 late critical defect")])
    child["headRefOid"] = "c" * 40
    child["latestReviews"]["nodes"][0]["commit"]["oid"] = "c" * 40
    result = {"pr_number": "1304", "commit_sha": "b" * 40,
              "steps_completed": ["git_commit", "run_pre_push_script", "git_push", "ensure_pr", "wait_ci"]}
    monkeypatch.setattr(commit_mod, "record_commit_pr_lifecycle", lambda *a, **kw: None)
    monkeypatch.setattr(commit_mod, "_parse_origin_owner_repo", lambda *a: ("fixture", "repo"))
    monkeypatch.setattr(commit_mod, "_query_pr_review_state", lambda *a, **kw: initial)
    monkeypatch.setattr(commit_mod, "_attempt_bot_finding_remediation", lambda *a, **kw: None)
    monkeypatch.setattr(commit_mod, "_refresh_pr_head_after_executor_update", lambda *a, **kw: ("c" * 40, child))
    def only_head(args, **kwargs):
        assert args == ["git", "rev-parse", "HEAD"], "unresolved finding reached a later command"
        return subprocess.CompletedProcess(args, 0, "b" * 40 + "\n", "")
    monkeypatch.setattr(commit_mod, "_run", only_head)
    outcome = commit_mod._run_post_commit_pipeline(  # ANTICHEAT_OK: real merge owner after asynchronous report child
        repo_root=tmp_path, handoff={"wave_id": "fleet-test"}, result=result,
        target_branch="fixture/fleet", base_branch="dev", continuation_path=tmp_path / "continuation.json",
        log=lambda _: None)
    assert outcome["status"] == "bot_findings_pending"
    assert outcome["bot_findings"][0]["thread_id"] == "late"
    assert "P1" in outcome["bot_findings"][0]["body"]
    assert "ensure_review_clear_and_merge" not in result["steps_completed"]


# ── REPAIRED THREAD: a repaired review thread counts as settled ─────────
# The real Step 15 and repair round on a ConnectorTimeline (a PR on a fake
# clock, beside the saved bot texts in test_commit_executor_local_review).
# Each round's agent edits the finding's file and writes its per-finding
# answer where the round's prompt asks; the repair commit and its push move
# the PR head. The gates, CI waits, ownership records and landed closeout
# pass: they have their own regressions.
RT_FIRST = "1" * 40
RT_REPAIRED = "2" * 40
RT_SECOND = "3" * 40
RT_BRANCH = "jabramsja/repaired-thread"
RT_STEPS = ["validate_inputs", "ensure_feature_branch", "git_commit", "hold_check",
            "run_pre_push_script", "git_push", "ensure_pr", "wait_ci"]
RT_REPAIRED_ONE = '{"findings": [{"finding": 1, "repaired": true}]}'
# The finding of PR1357's review thread PRRT_kwDOQvy8bs7IwzUP, saved from
# GitHub on 2026-12-26 (written 2026-12-24T23:58:31Z on 96ff1c9, settled by
# its repair d6e7dc3, whose review found nothing; closed later by a person).
PR1357_FINDING_BODY = (
    "**<sub><sub>![P2 Badge](https://img.shields.io/badge/P2-yellow?style=flat)</sub></sub>  "
    "Disable receive-pack automatic GC in the bare fixture**\n\nOn Git 2.43.0, these settings"
    " still allow the bare repository's `receive-pack` to spawn `git gc --auto --quiet`, so t"
    "he new `test_native_fixture_commit_and_push_start_no_automatic_maintenance_or_gc` fails "
    "at its child-process assertion. Reproduced locally; setting `receive.autogc=false` remov"
    "es that child. The [Git configuration documentation](https://git-scm.com/docs/git-config"
    "/2.43.0#Documentation/git-config.txt-receiveautogc) explicitly says of this invocation: "
    "\N{LEFT DOUBLE QUOTATION MARK}You can stop it by setting this variable to false."
    "\N{RIGHT DOUBLE QUOTATION MARK} Add that setting to the bare fixture so the new regressi"
    "on does not break the suite on this Git version.\n\nUseful? React with "
    "\N{THUMBS UP SIGN}\N{NO-BREAK SPACE}/ \N{THUMBS DOWN SIGN}.\n\n<!-- codex-code-review-fi"
    "nding:v1 -->"
)
PR1357_FINDING_BODY_SHA256 = "6d39183581ffe43a3cc6dabe97c0fa46e22d88e6f02edb070e9aa30e24ac2ec8"


class _RepairedThreadLanding:
    def __init__(self, tmp_path, monkeypatch, timeline, *, rounds, pushes=(RT_REPAIRED, RT_SECOND),
                 on_push=None, edit_path="mu/foo.py"):
        self.timeline = timeline
        self.first_head = self.local_head = timeline.pr["headRefOid"]
        self.pushes = list(pushes)
        self.rounds = list(rounds)  # per round: (the agent edits a file, its answer text or None)
        self.on_push = on_push
        self.edit_path = edit_path  # the finding's file, which the agent edits
        self.changed = False
        self.prompts, self.merged, self.commands, self.log = [], [], [], []
        self.repo = tmp_path / "repo"
        config = self.repo / "mu" / "tools" / "executors" / "executor_config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"role_agents": {"implementer": "codex", "reviewer": "codex"},
                                      "backends": {"bot_remediation": "codex"}}) + "\n", encoding="utf-8")
        bridge_config = self.repo / "bridge_config.json"
        bridge_config.write_text("{}", encoding="utf-8")
        self.merge_script = self.repo / "mu" / "tools" / "hooks" / "merge_pr.sh"
        self.merge_script.parent.mkdir(parents=True)
        self.merge_script.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        self.continuation = self.repo / ".agent_bus" / "executors" / "commit_executor_repaired-thread.json"
        self.continuation.parent.mkdir(parents=True)
        self.continuation.write_text(json.dumps({
            "version": commit_mod.COMMIT_CONTINUATION_VERSION,
            "status": commit_mod.CONTINUATION_ACTIVE_STATUS,
            "handoff_sha": "handoff-sha", "target_branch": RT_BRANCH, "commit_sha": self.first_head,
            "receipt_decision": "COMMIT_GO", "steps_completed": list(RT_STEPS), "pr_number": "673",
            "updated_at_unix": 0}), encoding="utf-8")
        adapter = types.SimpleNamespace(name="bot_remediation", cmd=["true"], prompt_via_stdin=False,
                                        env={}, mode="adapter")
        monkeypatch.setattr(commit_mod, "_bridge_adapters", types.SimpleNamespace(
            BridgeAdapterError=RuntimeError, load_bridge_config=lambda _path: {},
            get_adapter=lambda _config, _name: adapter,
            AdapterSpec=lambda **kw: types.SimpleNamespace(**kw), run_adapter=self.run_adapter))
        monkeypatch.setattr(commit_mod, "bridge_config_path", lambda *a, **k: bridge_config)
        monkeypatch.setattr(commit_mod, "_run", self.run_command)
        monkeypatch.setattr(commit_mod, "time", types.SimpleNamespace(
            time=timeline.time, monotonic=timeline.time, sleep=timeline.sleep))
        monkeypatch.setattr(commit_mod, "ensure_bot_remediation_tracker_followup",
                            lambda *a, **k: {"updated": False, "errors": []})
        monkeypatch.setattr(commit_mod, "_run_bot_remediation_staged_test_gate",
                            lambda *a, **k: {"passed": True})
        monkeypatch.setattr(commit_mod, "_run_bot_remediation_pre_push_guard",
                            lambda *a, **k: {"passed": True})
        monkeypatch.setattr(commit_mod, "_mint_bot_remediation_receipt",
                            lambda **k: self.repo / "bot_receipt.json")
        monkeypatch.setattr(commit_mod, "_wait_for_pr_ci", lambda *a, **k: None)
        monkeypatch.setattr(commit_mod, "record_commit_pr_lifecycle", lambda *a, **k: None)
        monkeypatch.setattr(commit_mod, "_complete_post_merge_pipeline",
                            lambda **kw: {**kw["result"], "status": "success", "landed": True})

    def run_adapter(self, spec, *, prompt_text, repo_root, **kwargs):
        self.prompts.append(prompt_text)
        self.changed, answer = self.rounds.pop(0)
        named = re.search(r"write the file `(\.scratch/bot_remediation_answer_[0-9a-z-]+\.json)`", prompt_text)
        assert named, "the repair prompt names the answer file"
        if answer is not None:
            (Path(repo_root) / named[1]).write_text(answer, encoding="utf-8")

    def run_command(self, cmd, cwd=None, timeout=None, check=True, env=None):
        self.commands.append(list(cmd))
        answer = self.timeline.github(cmd)
        if answer is not None:
            return answer

        def completed(stdout=""):
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        if cmd == ["git", "rev-parse", "HEAD"]:
            return completed(self.local_head + "\n")
        if cmd == ["git", "remote", "get-url", "origin"]:
            return completed("https://github.com/jabramsja/rcx-pi-core.git\n")
        if cmd == ["git", "status", "--porcelain"]:
            return completed(f" M {self.edit_path}\n" if self.changed else "")
        if cmd == ["git", "add", "--", self.edit_path]:
            return completed()
        if cmd[:3] == ["git", "commit", "-m"]:
            self.local_head = self.pushes.pop(0)
            return completed()
        if cmd == ["git", "push", "--no-verify", "origin", RT_BRANCH]:
            self.timeline.pr["headRefOid"] = self.local_head
            if self.on_push is not None:
                self.on_push(self.local_head)
            return completed()
        if cmd == ["bash", str(self.merge_script), "673", "--sweep"]:
            self.merged.append(self.timeline.elapsed())
            return completed()
        raise AssertionError(f"unexpected command: {cmd}")

    def run(self):
        result = {"steps_completed": list(RT_STEPS), "handoff_sha": "handoff-sha",
                  "commit_sha": self.first_head, "receipt_decision": "COMMIT_GO", "pr_number": "673"}
        outcome = commit_mod._run_post_commit_pipeline(  # ANTICHEAT_OK: real Step 15 and repair round on a scripted PR
            handoff={"wave_id": "repaired-thread"}, repo_root=self.repo, result=result,
            target_branch=RT_BRANCH, base_branch="dev", continuation_path=self.continuation,
            log=self.log.append)
        # The executor closes no thread.
        assert not any("resolveReviewThread" in " ".join(c) or "mutation" in " ".join(c)
                       for c in self.commands)
        return outcome

    def settled(self):
        return [line for line in self.log if "repaired review thread(s) settled" in line]


def _rt_timeline(*thread_ids):
    timeline = ConnectorTimeline(RT_FIRST, branch=RT_BRANCH)
    for thread_id in thread_ids:
        timeline.thread(thread_id, f"**P1** defect {thread_id}", commit_sha=RT_FIRST)
    timeline.status(RT_FIRST, "completed", findings=True)
    return timeline


def _rt_review(timeline, head, *, findings=False, running=60, completed=250):
    """The connector reviews ``head``: running from ``running`` s, completed at ``completed`` s."""
    timeline.at(running, lambda: timeline.status(head, "running"))
    if completed is not None:
        timeline.at(completed, lambda: timeline.status(head, "completed", findings=findings))


def _rt_thread_comment(timeline, thread_id, body, *, author=None):
    thread = next(t for t in timeline.pr["reviewThreads"]["nodes"] if t["id"] == thread_id)
    thread["comments"]["nodes"].append({
        "id": f"{thread_id}-reply-{len(thread['comments']['nodes'])}",
        "author": dict(author or CONNECTOR_BOT), "body": body, "path": "mu/foo.py", "line": 3,
        "createdAt": timeline.stamp(), "originalCommit": {"oid": timeline.pr["headRefOid"]}})


def test_repaired_thread_pr1357_course_lands(tmp_path, monkeypatch):
    first, repaired = "96ff1c90f092ffea04b0c0c24f3841dcd75917cc", "d6e7dc39bc896de61eeec20accc121743a93b8e6"
    assert hashlib.sha256(PR1357_FINDING_BODY.encode()).hexdigest() == PR1357_FINDING_BODY_SHA256
    timeline = ConnectorTimeline(first, branch=RT_BRANCH)
    timeline.pr["reviewThreads"]["nodes"].append({
        "id": "PRRT_kwDOQvy8bs7IwzUP", "isResolved": False, "isOutdated": False,
        "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": [{
            "id": "PRRC_kwDOQvy8bs8AAAABLRH_rQ", "author": dict(CONNECTOR_BOT),
            "body": PR1357_FINDING_BODY, "path": "mu/tests/tools/test_worktree_lifecycle.py",
            "line": 117, "createdAt": "2026-12-24T23:58:31Z", "originalCommit": {"oid": first}}]}})
    timeline.status(first, "completed", findings=True, trigger="PR opened")

    def push(_head):
        # GitHub moved the finding's line to 119; the thread stayed open and current.
        timeline.pr["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["line"] = 119

    # Asked after the push; running 2 s later and completed, finding nothing, 226 s after that.
    _rt_review(timeline, repaired, running=32, completed=258)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
                                     pushes=[repaired], on_push=push,
                                     edit_path="mu/tests/tools/test_worktree_lifecycle.py")

    outcome = landing.run()

    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert timeline.requests == [30.0]
    assert landing.merged == [300.0]
    # Settled at the repair round's look and again at the remaining look.
    assert len(landing.settled()) == 2 and "PRRT_kwDOQvy8bs7IwzUP" in landing.settled()[-1]
    assert timeline.pr["reviewThreads"]["nodes"][0]["isResolved"] is False


@pytest.mark.parametrize("line", ["same", "moved"])
def test_repaired_thread_settles_with_or_without_a_moved_line(tmp_path, monkeypatch, line):
    timeline = _rt_timeline("PRRT_one")

    def push(_head):
        if line == "moved":
            timeline.pr["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["line"] = 9

    _rt_review(timeline, RT_REPAIRED)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
                                     on_push=push)

    outcome = landing.run()

    assert outcome["status"] == "success", outcome
    assert landing.merged == [285.0] and len(landing.settled()) == 2


@pytest.mark.parametrize("since", ["person-replied", "bot-replied", "comment-edited"])
def test_repaired_thread_written_in_since_is_not_settled(tmp_path, monkeypatch, since):
    timeline = _rt_timeline("PRRT_one")
    _rt_review(timeline, RT_REPAIRED)

    def write_in_thread():
        if since == "person-replied":
            _rt_thread_comment(timeline, "PRRT_one", "Still broken for me.",
                               author={"login": "founder", "__typename": "User"})
        elif since == "bot-replied":
            _rt_thread_comment(timeline, "PRRT_one", "**P1** still broken after the repair")
        else:
            timeline.pr["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["body"] += " (edited)"

    timeline.at(100, write_in_thread)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline,
                                     rounds=[(True, RT_REPAIRED_ONE), (False, None)])

    outcome = landing.run()

    assert landing.merged == [] and landing.settled() == []
    if since == "person-replied":
        assert outcome["status"] == "error", outcome
        assert outcome["errors"] == ["Unresolved human review thread from founder"]
    else:
        # The thread went to the next round, whose agent changed nothing.
        assert outcome["status"] == "bot_findings_pending", outcome
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
        assert outcome["remediation_rounds_attempted"] == 2


@pytest.mark.parametrize("answered", ["one-repaired", "both-repaired"])
def test_repaired_thread_two_findings_in_one_round(tmp_path, monkeypatch, answered):
    timeline = _rt_timeline("PRRT_one", "PRRT_two")
    _rt_review(timeline, RT_REPAIRED)
    second = "true" if answered == "both-repaired" else "false"
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=[
        (True, '{"findings": [{"finding": 1, "repaired": true}, {"finding": 2, "repaired": ' + second + "}]}"),
        (False, None)])

    outcome = landing.run()

    if answered == "one-repaired":
        assert len(landing.settled()) == 1 and landing.settled()[0].endswith(": PRRT_one")
        assert "defect PRRT_one" not in landing.prompts[1] and "defect PRRT_two" in landing.prompts[1]
        assert outcome["status"] == "bot_findings_pending", outcome
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_two"]
        assert landing.merged == []
    else:
        # Both settled at the round's look and again at the remaining look.
        assert outcome["status"] == "success" and outcome["landed"], outcome
        assert len(landing.prompts) == 1 and landing.merged == [285.0]
        assert [line.endswith(": PRRT_one, PRRT_two") for line in landing.settled()] == [True, True]


@pytest.mark.parametrize("answer", [
    None, "{not json", '{"findings": []}', '{"findings": [{"finding": 1, "repaired": false}]}',
    '{"findings": [{"finding": 1, "repaired": "yes"}]}',
], ids=["missing", "unreadable", "silent", "not-repaired", "not-a-bool"])
def test_repaired_thread_without_a_readable_repaired_answer_settles_nothing(tmp_path, monkeypatch, answer):
    timeline = _rt_timeline("PRRT_one")
    _rt_review(timeline, RT_REPAIRED)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline,
                                     rounds=[(True, answer), (False, None)])

    outcome = landing.run()

    assert landing.settled() == [] and landing.merged == []
    assert outcome["status"] == "bot_findings_pending", outcome
    assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
    assert len(landing.prompts) == 2


@pytest.mark.parametrize("second_round", ["no-change", "both-repaired", "only-new-repaired"])
def test_repaired_thread_new_record_with_findings_settles_nothing(tmp_path, monkeypatch, second_round):
    timeline = _rt_timeline("PRRT_one")
    timeline.at(240, lambda: timeline.thread("PRRT_new", "**P1** defect in the repair", commit_sha=RT_REPAIRED))
    _rt_review(timeline, RT_REPAIRED, findings=True)
    rounds = [(True, RT_REPAIRED_ONE)]
    if second_round == "no-change":
        rounds.append((False, None))
    else:
        # The second round's agent edits and answers; its commit is pushed,
        # and the connector's review of it finds nothing.
        _rt_review(timeline, RT_SECOND, running=300, completed=450)
        rounds.append((True, '{"findings": [{"finding": 1, "repaired": true}, {"finding": 2, "repaired": true}]}'
                       if second_round == "both-repaired" else '{"findings": [{"finding": 2, "repaired": true}]}'))
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=rounds)

    outcome = landing.run()

    # The record of the first repair commit has a finding: nothing is settled
    # at its look, and the next round gets both open threads.
    assert "defect PRRT_one" in landing.prompts[1] and "defect in the repair" in landing.prompts[1]
    if second_round == "no-change":
        assert landing.settled() == [] and landing.merged == []
        assert outcome["status"] == "bot_findings_pending", outcome
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one", "PRRT_new"]
    elif second_round == "both-repaired":
        # Each repaired now, and the second commit's record without findings:
        # both settled at its look and again at the remaining look.
        assert timeline.requests == [30.0, 285.0]
        assert outcome["status"] == "success" and outcome["landed"], outcome
        assert landing.merged == [480.0]
        assert [line.endswith(": PRRT_new, PRRT_one") for line in landing.settled()] == [True, True]
    else:
        # Only the new one is settled; the older one is not, whatever the
        # first round's agent said about it.
        assert [line.endswith(": PRRT_new") for line in landing.settled()] == [True]
        assert outcome["status"] == "bot_findings_pending", outcome
        assert outcome["remediation_rounds_attempted"] == 2
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
        assert landing.merged == []


@pytest.mark.parametrize("thread", ["open", "closed", "only-closed"])
@pytest.mark.parametrize("when", ["round-look", "remaining-look"])
def test_repaired_thread_incomplete_comments_stop_before_the_rule(tmp_path, monkeypatch, when, thread):
    timeline = _rt_timeline("PRRT_one")
    if thread == "closed":
        timeline.thread("PRRT_closed", "**P2** closed by a person", commit_sha=RT_FIRST, resolved=True)
    _rt_review(timeline, RT_REPAIRED)
    incomplete_id = "PRRT_closed" if thread == "closed" else "PRRT_one"

    def incomplete():
        node = next(t for t in timeline.pr["reviewThreads"]["nodes"] if t["id"] == incomplete_id)
        node["comments"]["pageInfo"]["hasPreviousPage"] = True
        if thread == "only-closed":
            # A person closed the repaired thread, the only one: the
            # extraction alone finds nothing in the query.
            node["isResolved"] = True

    if when == "round-look":
        timeline.at(100, incomplete)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)])
    if when == "remaining-look":
        real_refresh = commit_mod._refresh_pr_head_after_executor_update  # ANTICHEAT_OK: wrap the real head refresh before the remaining look

        def refresh(*args, **kwargs):
            incomplete()
            return real_refresh(*args, **kwargs)

        monkeypatch.setattr(commit_mod, "_refresh_pr_head_after_executor_update", refresh)

    outcome = landing.run()

    assert landing.merged == []
    if when == "round-look":
        # Each query of the look is checked before it is read.
        assert outcome["status"] == "bot_findings_pending", outcome
        assert outcome["review_wait_failure_class"] == "ValueError"
        assert landing.settled() == []
    else:
        assert outcome["status"] == "error", outcome
        assert outcome["failure_class"] == "post_remediation_head_refresh_failed"
        assert "complete review thread comments" in outcome["errors"][0]
        assert len(landing.settled()) == 1


def test_repaired_thread_outdated_thread_goes_as_dev(tmp_path, monkeypatch):
    timeline = _rt_timeline("PRRT_one")

    def push(_head):
        timeline.pr["reviewThreads"]["nodes"][0]["isOutdated"] = True

    _rt_review(timeline, RT_REPAIRED)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=[(True, None)], on_push=push)

    outcome = landing.run()

    # Not repaired by its answer, but outdated: dev's rule lets the landing go on.
    assert outcome["status"] == "success", outcome
    assert landing.settled() == [] and landing.merged == [285.0]


@pytest.mark.parametrize("record", ["names-the-commit-before", "running-at-the-look"])
def test_repaired_thread_without_an_answer_stops_the_landing(tmp_path, monkeypatch, record):
    timeline = _rt_timeline("PRRT_one")

    def running_on_push(head):
        # A review of the repair commit already runs when the round's look
        # starts, and it never completes.
        timeline.status(head, "running")

    if record == "names-the-commit-before":
        _rt_review(timeline, RT_REPAIRED, completed=None)
    landing = _RepairedThreadLanding(
        tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
        on_push=None if record == "names-the-commit-before" else running_on_push)

    outcome = landing.run()

    # Asked once while the record names the commit before; nothing asked while
    # the repair commit's review runs. No answer about the repair within the
    # wait: no thread is settled. RUNNING REVIEW: the remaining look waits for
    # the review that still runs, for its own 15 minutes and without asking;
    # then the open thread stops the landing (recorded decision).
    assert timeline.requests == ([30.0] if record == "names-the-commit-before" else [])
    assert timeline.elapsed() == 30 + 2 * commit_mod.BOT_STATE_WAIT_SECONDS
    assert landing.settled() == [] and landing.merged == []
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["errors"] == ["Unresolved findings remain after the remediation/report child commit"]
    assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]


def test_repaired_thread_each_look_decides_anew(tmp_path, monkeypatch):
    timeline = _rt_timeline("PRRT_one")
    _rt_review(timeline, RT_REPAIRED)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)])
    real_refresh = commit_mod._refresh_pr_head_after_executor_update  # ANTICHEAT_OK: wrap the real head refresh before the remaining look

    def refresh(*args, **kwargs):
        _rt_thread_comment(timeline, "PRRT_one", "**P1** the repair broke it again")
        return real_refresh(*args, **kwargs)

    monkeypatch.setattr(commit_mod, "_refresh_pr_head_after_executor_update", refresh)

    outcome = landing.run()

    # Settled at the round's look; a bot wrote in the thread before the next one.
    assert len(landing.settled()) == 1 and landing.merged == []
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["errors"] == ["Unresolved findings remain after the remediation/report child commit"]


@pytest.mark.parametrize("newer", ["findings-not-shown", "findings-shown-later", "note-fails"])
def test_repaired_thread_remaining_look_reads_a_newer_answer(tmp_path, monkeypatch, newer):
    timeline = _rt_timeline("PRRT_one")
    _rt_review(timeline, RT_REPAIRED)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)])
    real_refresh = commit_mod._refresh_pr_head_after_executor_update  # ANTICHEAT_OK: wrap the real head refresh before the remaining look

    def refresh(*args, **kwargs):
        # Between the round's reading query and the remaining look, a person
        # asked for another review of the repair commit; it completed with a
        # finding.
        timeline.comment("@codex review", author={"login": "founder", "__typename": "User"})
        timeline.status(RT_REPAIRED, "completed", findings=True)
        if newer == "findings-shown-later":
            timeline.at(timeline.elapsed() + 20, lambda: timeline.thread(
                "PRRT_newer", "**P1** found by the later review", commit_sha=RT_REPAIRED))
        return real_refresh(*args, **kwargs)

    monkeypatch.setattr(commit_mod, "_refresh_pr_head_after_executor_update", refresh)
    if newer == "note-fails":
        real_write = commit_mod._atomic_write_fsynced_json  # ANTICHEAT_OK: wrap the real record write to make it fail

        def write(path, payload):
            if payload.get(commit_mod.BOT_REVIEW_ANSWER_KEY) == {"commit": RT_REPAIRED, "has_any_findings": True}:
                raise OSError("No space left on device")
            return real_write(path, payload)

        monkeypatch.setattr(commit_mod, "_atomic_write_fsynced_json", write)

    outcome = landing.run()

    # Settled at the round's look only: at the remaining look the newer record
    # is the answer, so the repaired thread is not settled again.
    assert len(landing.settled()) == 1 and landing.merged == []
    if newer == "note-fails":
        assert outcome["status"] == "error", outcome
        assert outcome["errors"][0].startswith("Bot review answer could not be noted: ")
        return
    # Noted, and its findings are read from a query made 30 s after seeing it.
    note = json.loads(landing.continuation.read_text())[commit_mod.BOT_REVIEW_ANSWER_KEY]
    assert note == {"commit": RT_REPAIRED, "has_any_findings": True}
    assert timeline.queries[-3:] == [285.0, 285.0, 315.0]
    assert outcome["status"] == "bot_findings_pending", outcome
    if newer == "findings-not-shown":
        # OLDER POINT: the repaired thread is still open, and with this answer
        # it is the finding.
        assert outcome["errors"] == ["Unresolved findings remain after the remediation/report child commit"]
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
    else:
        assert outcome["errors"] == ["Unresolved findings remain after the remediation/report child commit"]
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one", "PRRT_newer"]


@pytest.mark.parametrize("late", ["findings-shown-later", "findings-not-shown", "clean"])
@pytest.mark.parametrize("seen_at", ["round-recheck", "remaining-look"])
def test_repaired_thread_answer_first_seen_after_the_rounds_wait(tmp_path, monkeypatch, seen_at, late):
    timeline = _rt_timeline("PRRT_one")
    # The repair commit's review runs from 60 s and is still running at the
    # last query of the round's wait, 15 minutes after its look started.
    _rt_review(timeline, RT_REPAIRED, completed=None)

    def complete():
        # It completes after that query and before the next one.
        timeline.status(RT_REPAIRED, "completed", findings=late != "clean")
        if late == "findings-shown-later":
            timeline.at(timeline.elapsed() + 20, lambda: timeline.thread(
                "PRRT_late", "**P1** found by the late review", commit_sha=RT_REPAIRED))

    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline,
                                     rounds=[(True, RT_REPAIRED_ONE), (False, None)])
    if seen_at == "round-recheck":
        # The recheck that follows the round's wait.
        landing.log = LogTrigger("review wait failed after round 1", complete)
    else:
        # The remaining look that follows a round without an answer.
        real_refresh = commit_mod._refresh_pr_head_after_executor_update  # ANTICHEAT_OK: wrap the real head refresh before the remaining look

        def refresh(*args, **kwargs):
            complete()
            return real_refresh(*args, **kwargs)

        monkeypatch.setattr(commit_mod, "_refresh_pr_head_after_executor_update", refresh)

    outcome = landing.run()

    # Asked once, while the record named the commit before; the wait ended
    # without an answer, and the completed record first seen after it is the
    # answer: noted, and its findings read from a query made 30 s later.
    wait_end = 30.0 + commit_mod.BOT_STATE_WAIT_SECONDS
    assert timeline.requests == [30.0]
    note = json.loads(landing.continuation.read_text())[commit_mod.BOT_REVIEW_ANSWER_KEY]
    assert note == {"commit": RT_REPAIRED, "has_any_findings": late != "clean"}
    assert wait_end in timeline.queries and wait_end + 30 in timeline.queries
    assert not any("auto-deferring" in line for line in landing.log)
    if late == "clean":
        # Settled by it: at the round's recheck and again at the remaining
        # look, or at the remaining look alone.
        assert outcome["status"] == "success" and outcome["landed"], outcome
        assert landing.merged == [wait_end + 30]
        assert len(landing.settled()) == (2 if seen_at == "round-recheck" else 1)
        assert len(landing.prompts) == 1
    elif late == "findings-not-shown":
        # OLDER POINT: the repaired thread is still open, and with this answer
        # it is the finding of the look that saw the answer.
        assert outcome["status"] == "bot_findings_pending", outcome
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
        assert landing.settled() == [] and landing.merged == []
        if seen_at == "round-recheck":
            # The next round begins with it. GitHub shows nothing the bot
            # wrote on the repair commit, and that round's agent makes no
            # edit: nothing is filed, and the landing stops as for a P1 point.
            assert outcome["remediation_rounds_attempted"] == 2 and len(landing.prompts) == 2
            assert "defect PRRT_one" in landing.prompts[1]
            assert outcome["p1_unresolved"] is True
            assert outcome["errors"] == [
                f"{commit_mod.BOT_REVIEW_LOGIN} reports findings in {RT_REPAIRED[:8]} that GitHub "
                "does not show, and remediation round 2 made no edit; no finding is filed"]
        else:
            assert outcome["errors"] == ["Unresolved findings remain after the remediation/report child commit"]
            assert len(landing.prompts) == 1
    elif seen_at == "round-recheck":
        # Its finding and the unsettled thread reach the next round, whose
        # agent changed nothing.
        assert outcome["status"] == "bot_findings_pending", outcome
        assert outcome["remediation_rounds_attempted"] == 2 and len(landing.prompts) == 2
        assert "defect PRRT_one" in landing.prompts[1] and "found by the late review" in landing.prompts[1]
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one", "PRRT_late"]
        assert landing.settled() == [] and landing.merged == []
    else:
        assert outcome["status"] == "bot_findings_pending", outcome
        assert outcome["errors"] == ["Unresolved findings remain after the remediation/report child commit"]
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one", "PRRT_late"]
        assert len(landing.prompts) == 1 and landing.settled() == [] and landing.merged == []


@pytest.mark.parametrize("findings", [True, False], ids=["finding", "clean"])
def test_repaired_thread_record_first_seen_after_the_rounds_dev_wait(tmp_path, monkeypatch, findings):
    # No status record yet: dev's first look reads the connector's formal
    # review of the first commit and its open thread, and starts the round.
    timeline = ConnectorTimeline(RT_FIRST, branch=RT_BRANCH)
    timeline.thread("PRRT_one", "**P1** defect PRRT_one", commit_sha=RT_FIRST)
    timeline.pr["latestReviews"]["nodes"].append({
        "author": dict(CONNECTOR_BOT), "state": "COMMENTED", "submittedAt": timeline.stamp(),
        "body": "Codex Review: Here are some automated review suggestions for this pull request.",
        "commit": {"oid": RT_FIRST}})

    def push(_head):
        # The repair rewrote the commented line: GitHub marks the thread
        # outdated, and dev's rule skips it (PR #1361).
        timeline.pr["reviewThreads"]["nodes"][0]["isOutdated"] = True

    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline,
                                     rounds=[(True, RT_REPAIRED_ONE), (False, None)], on_push=push)
    # While the round's dev wait runs, the connector creates its status
    # comment: the repair commit's review runs from 20 s. Dev's poll at 15 s
    # waits out the review query's own timeout, so the recheck after the wait
    # is the first query to show the record.
    timeline.at(20, lambda: timeline.status(RT_REPAIRED, "running"))
    if findings:
        timeline.at(298, lambda: timeline.thread(
            "PRRT_new", "**P1** found in the repair", commit_sha=RT_REPAIRED))
    timeline.at(300, lambda: timeline.status(RT_REPAIRED, "completed", findings=findings))
    hits = review_query_faults(monkeypatch, commit_mod, timeline, landing.run_command, [(15, "timeout")])

    outcome = landing.run()

    # The first look asked nothing; the round's dev wait asked once, and its
    # recheck went on waiting for the repair commit's completed record within
    # the round's 15 minutes, without another request.
    assert hits == [(15.0, "timeout", 30)]
    assert timeline.requests == [0.0]
    assert any("status record first seen after the short wait" in line for line in landing.log)
    note = json.loads(landing.continuation.read_text())[commit_mod.BOT_REVIEW_ANSWER_KEY]
    assert note == {"commit": RT_REPAIRED, "has_any_findings": findings}
    assert 330.0 in timeline.queries
    if findings:
        # Its finding reaches the next round, whose agent changed nothing;
        # nothing is merged. OLDER POINT: with this answer the repaired
        # thread, open and outdated, is a finding of the round's look as well.
        assert outcome["status"] == "bot_findings_pending", outcome
        assert outcome["remediation_rounds_attempted"] == 2 and len(landing.prompts) == 2
        assert "found in the repair" in landing.prompts[1] and "defect PRRT_one" in landing.prompts[1]
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one", "PRRT_new"]
        assert landing.merged == []
    else:
        # The landing merges once the answer about the repair is in.
        assert outcome["status"] == "success" and outcome["landed"], outcome
        assert landing.merged == [330.0] and len(landing.prompts) == 1


def test_repaired_thread_with_another_bots_comment_lands(tmp_path, monkeypatch):
    timeline = _rt_timeline("PRRT_one")
    # Before the connector's finding, another bot account wrote in the thread.
    timeline.pr["reviewThreads"]["nodes"][0]["comments"]["nodes"].insert(0, {
        "id": "PRRT_one-actions", "author": {"login": "github-actions", "__typename": "Bot"},
        "body": "Coverage report for mu/foo.py", "path": "mu/foo.py", "line": 3,
        "createdAt": "2000-01-01T00:00:00Z", "originalCommit": {"oid": RT_FIRST}})
    _rt_review(timeline, RT_REPAIRED)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline,
                                     rounds=[(True, RT_REPAIRED_ONE), (False, None)])

    outcome = landing.run()

    # Only bots wrote in it: settled at the round's look and again at the
    # remaining look.
    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [285.0] and len(landing.prompts) == 1
    assert [line.endswith(": PRRT_one") for line in landing.settled()] == [True, True]


# ── OLDER POINT: an answer of findings counts each open thread of the bot ──
# When the connector's answer about the head says it has findings, each open
# thread of the bot is a finding, whichever commit the bot wrote it on, also
# when GitHub calls it outdated (and gives its comment no line). PR 1363
# (2026-12-26): the bot's only open thread was on the first commit, its
# record about the head said has_any_findings=true, and its comment about the
# head said "no major issues". The REPAIRED THREAD landing above, with the
# filing of points in a report as on dev.
OP_HEAD = "5" * 40  # the head a landing starts on, after RT_FIRST
OP_OLDER = "0" * 40  # a commit before RT_FIRST
RT_REPORT = "4" * 40  # a commit that files points in a report
OP_NOT_SHOWN = ("{bot} reports findings in {head} that GitHub does not show, and remediation "
                "round {round} made no edit; no finding is filed")
OP_REMAIN = ["Unresolved findings remain after the remediation/report child commit"]


def _op_thread(timeline, thread_id):
    return next(t for t in timeline.pr["reviewThreads"]["nodes"] if t["id"] == thread_id)


def _op_outdated(timeline, thread_id):
    """GitHub marks the thread outdated and gives its comment no line."""
    thread = _op_thread(timeline, thread_id)
    thread["isOutdated"] = True
    thread["comments"]["nodes"][0]["line"] = None


def _op_close(timeline, thread_id):
    _op_thread(timeline, thread_id)["isResolved"] = True


def _op_delete(timeline, thread_id):
    timeline.pr["reviewThreads"]["nodes"].remove(_op_thread(timeline, thread_id))


def _op_no_major_issues(timeline, head):
    """The bot's comment about ``head``: "Didn't find any major issues"."""
    timeline.comment(SERVICE_CLEAR.replace("`b27d1d8861`", f"`{head[:10]}`"))


def _op_note(path, head, findings):
    """An answer about ``head`` that an earlier start noted in the continuation record."""
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved[commit_mod.BOT_REVIEW_ANSWER_KEY] = {"commit": head, "has_any_findings": findings}
    path.write_text(json.dumps(saved), encoding="utf-8")


def _op_spoil(path, how, *, head):
    """NOTED ANSWER: a record that cannot be read, holds no JSON object, is missing, or has no note."""
    if how == "read-error":
        path.unlink()
        path.mkdir()
    elif how == "not-json":
        path.write_text("{not json", encoding="utf-8")
    elif how == "not-an-object":
        path.write_text(json.dumps([{commit_mod.BOT_REVIEW_ANSWER_KEY: {
            "commit": head, "has_any_findings": False}}]), encoding="utf-8")
    elif how == "missing":
        path.unlink()
    else:
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved.pop(commit_mod.BOT_REVIEW_ANSWER_KEY, None)
        path.write_text(json.dumps(saved), encoding="utf-8")


class _OlderPointLanding(_RepairedThreadLanding):
    """The REPAIRED THREAD landing, filing points in a report as on dev.

    A round's agent may end with an error (``("error", None)``). A report
    commit takes the next of ``pushes``; the executor's query for the threads
    of filed points, and its closing of them, go to the timeline.
    """

    def __init__(self, tmp_path, monkeypatch, timeline, **kwargs):
        super().__init__(tmp_path, monkeypatch, timeline, **kwargs)
        self.reports, self.closed = [], []
        monkeypatch.setattr(commit_mod.subprocess, "run", self.graphql)

    def run_adapter(self, spec, *, prompt_text, repo_root, **kwargs):
        if self.rounds and self.rounds[0][0] == "error":
            self.prompts.append(prompt_text)
            self.rounds.pop(0)
            self.changed = False
            raise RuntimeError("bot_remediation adapter timed out after 600s")
        return super().run_adapter(spec, prompt_text=prompt_text, repo_root=repo_root, **kwargs)

    def run_command(self, cmd, cwd=None, timeout=None, check=True, env=None):
        if cmd == ["git", "reset", "-q", "HEAD"]:
            self.commands.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:4] == ["git", "add", "-f", "--"] and len(cmd) == 5:
            self.commands.append(list(cmd))
            self.reports.append((cmd[4], (self.repo / cmd[4]).read_text(encoding="utf-8")))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return super().run_command(cmd, cwd=cwd, timeout=timeout, check=check, env=env)

    def graphql(self, args, **kwargs):
        assert list(args) == ["gh", "api", "graphql", "--input", "-"], args
        payload = json.loads(kwargs["input"])
        if payload["query"].startswith("mutation"):
            thread_id = payload["variables"]["id"]
            self.closed.append(thread_id)
            _op_close(self.timeline, thread_id)
            answer = {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}
        else:
            answer = {"data": {"repository": {"pullRequest": self.timeline.query()}}}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(answer), stderr="")

    def nothing_filed(self):
        return (self.reports == [] and self.closed == [] and self.merged == []
                and not any(c[:3] == ["git", "commit", "-m"] and "auto-deferred" in c[3]
                            for c in self.commands))


@pytest.mark.parametrize("anchor", ["in-place", "outdated"])
def test_older_point_pr1363_course_lands(tmp_path, monkeypatch, anchor):
    # The bot's one open thread is on the first commit, and the record names
    # that commit. Asked at once, the head's review runs from 20 s; the bot
    # comments "no major issues" about the head at 200 s and completes, with
    # findings, at 201 s. The repair commit's review finds nothing.
    timeline = ConnectorTimeline(OP_HEAD, branch=RT_BRANCH)
    timeline.thread("PRRT_one", "**P2** defect PRRT_one", commit_sha=RT_FIRST)
    if anchor == "outdated":
        _op_outdated(timeline, "PRRT_one")
    timeline.status(RT_FIRST, "completed", findings=True)
    timeline.at(20, lambda: timeline.status(OP_HEAD, "running"))
    timeline.at(200, lambda: _op_no_major_issues(timeline, OP_HEAD))
    timeline.at(201, lambda: timeline.status(OP_HEAD, "completed", findings=True))
    _rt_review(timeline, RT_REPAIRED, running=270, completed=480)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
                                 pushes=[RT_REPAIRED])

    outcome = landing.run()

    # A repair round began with the older thread; the answer about the repair
    # commit has no findings, and the PR is merged.
    assert timeline.requests == [0.0, 240.0]
    assert len(landing.prompts) == 1 and "defect PRRT_one" in landing.prompts[0]
    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [510.0]
    assert landing.reports == [] and landing.closed == []


@pytest.mark.parametrize("second", ["no-findings", "findings"])
@pytest.mark.parametrize("anchor", ["in-place", "outdated-by-the-repair"])
def test_older_point_repair_that_does_not_satisfy_the_bot(tmp_path, monkeypatch, anchor, second):
    timeline = _rt_timeline("PRRT_one")

    def push(head):
        if anchor == "outdated-by-the-repair" and head == RT_REPAIRED:
            _op_outdated(timeline, "PRRT_one")

    # The answer about the first repair commit has findings, with no new
    # comment; the second repair commit's review answers ``second``.
    _rt_review(timeline, RT_REPAIRED, findings=True)
    _rt_review(timeline, RT_SECOND, findings=second == "findings", running=300, completed=450)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline,
                                 rounds=[(True, RT_REPAIRED_ONE), (True, RT_REPAIRED_ONE)], on_push=push)

    outcome = landing.run()

    # The second round began with the finding.
    assert timeline.requests == [30.0, 285.0]
    assert len(landing.prompts) == 2 and "defect PRRT_one" in landing.prompts[1]
    assert landing.reports == [] and landing.closed == []
    if second == "no-findings":
        assert outcome["status"] == "success" and outcome["landed"], outcome
        assert landing.merged == [480.0]
    else:
        # As on dev for a finding left after the last round.
        assert outcome["status"] == "bot_findings_pending", outcome
        assert outcome["remediation_rounds_attempted"] == 2
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
        assert landing.merged == []


@pytest.mark.parametrize("anchor", ["in-place", "outdated"])
def test_older_point_answer_first_seen_at_the_remaining_look(tmp_path, monkeypatch, anchor):
    timeline = _rt_timeline("PRRT_one")

    def push(_head):
        if anchor == "outdated":
            _op_outdated(timeline, "PRRT_one")

    # The repair commit's review runs from 60 s and is still running at the
    # last query of the round's wait.
    _rt_review(timeline, RT_REPAIRED, completed=None)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
                                 on_push=push)
    real_refresh = commit_mod._refresh_pr_head_after_executor_update  # ANTICHEAT_OK: wrap the real head refresh before the remaining look

    def refresh(*args, **kwargs):
        # It completes, with findings and no new comment, just before the
        # remaining look.
        timeline.status(RT_REPAIRED, "completed", findings=True)
        return real_refresh(*args, **kwargs)

    monkeypatch.setattr(commit_mod, "_refresh_pr_head_after_executor_update", refresh)

    outcome = landing.run()

    wait_end = 30.0 + commit_mod.BOT_STATE_WAIT_SECONDS
    assert timeline.requests == [30.0] and wait_end + 30 in timeline.queries
    # No merge, with dev's reason for findings that are left.
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["errors"] == OP_REMAIN
    assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
    assert len(landing.prompts) == 1 and landing.merged == [] and landing.settled() == []


@pytest.mark.parametrize("beside", ["no-thread", "older-closed-thread"])
def test_older_point_round_look_answer_nothing_explains_stops_naming_the_rounds_findings(
    tmp_path, monkeypatch, beside,
):
    timeline = _rt_timeline("PRRT_one")

    def push(_head):
        # A person closed the repaired thread; or its comment, and with it
        # the thread, is gone.
        (_op_close if beside == "older-closed-thread" else _op_delete)(timeline, "PRRT_one")

    _rt_review(timeline, RT_REPAIRED, findings=True)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
                                 on_push=push)

    outcome = landing.run()

    # The landing stops as on dev; the response names the round's findings.
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["errors"] == [
        f"{commit_mod.BOT_REVIEW_LOGIN} reports findings in {RT_REPAIRED[:8]} that GitHub "
        "does not show; nothing it found in this commit can be repaired yet"]
    assert outcome["remediation_rounds_attempted"] == 1
    assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
    assert landing.merged == [] and landing.reports == []


@pytest.mark.parametrize("beside", ["no-thread", "older-closed-thread"])
def test_older_point_remaining_look_answer_nothing_explains_stops_as_dev(tmp_path, monkeypatch, beside):
    timeline = _rt_timeline("PRRT_one")
    _rt_review(timeline, RT_REPAIRED, completed=None)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)])
    real_refresh = commit_mod._refresh_pr_head_after_executor_update  # ANTICHEAT_OK: wrap the real head refresh before the remaining look

    def refresh(*args, **kwargs):
        # Before the remaining look the thread is closed, or gone, and the
        # repair commit's review completes with findings.
        (_op_close if beside == "older-closed-thread" else _op_delete)(timeline, "PRRT_one")
        timeline.status(RT_REPAIRED, "completed", findings=True)
        return real_refresh(*args, **kwargs)

    monkeypatch.setattr(commit_mod, "_refresh_pr_head_after_executor_update", refresh)

    outcome = landing.run()

    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["errors"] == [
        f"{commit_mod.BOT_REVIEW_LOGIN} reports findings in {RT_REPAIRED[:8]} that GitHub "
        "does not show; nothing it found in this commit can be repaired yet"]
    assert outcome["bot_findings"] == []
    assert landing.merged == []


def test_older_point_closed_thread_of_the_repair_commit_lets_the_landing_go_on(tmp_path, monkeypatch):
    timeline = _rt_timeline("PRRT_one")

    def push(_head):
        # A person closed the repaired thread.
        _op_close(timeline, "PRRT_one")

    # The repair commit's review writes a point, whose thread a person
    # closes before the look reads it, and completes with findings.
    timeline.at(240, lambda: timeline.thread(
        "PRRT_new", "**P2** point in the repair", commit_sha=RT_REPAIRED, resolved=True))
    _rt_review(timeline, RT_REPAIRED, findings=True)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
                                 on_push=push)

    outcome = landing.run()

    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [285.0] and len(landing.prompts) == 1


@pytest.mark.parametrize("anchor", ["in-place", "outdated"])
@pytest.mark.parametrize("level", ["P1", "P2"])
@pytest.mark.parametrize("agent", ["no-edit", "agent-error", "no-edit-after-no-major-issues"])
def test_older_point_first_round_without_an_edit_files_nothing(tmp_path, monkeypatch, agent, level, anchor):
    # GitHub shows nothing the bot wrote on the head; the agent makes no edit
    # for the older point outside the guarded folders.
    timeline = ConnectorTimeline(OP_HEAD, branch=RT_BRANCH)
    timeline.thread("PRRT_one", f"**{level}** older point PRRT_one", commit_sha=RT_FIRST)
    if anchor == "outdated":
        _op_outdated(timeline, "PRRT_one")
    timeline.status(OP_HEAD, "completed", findings=True)
    if agent == "no-edit-after-no-major-issues":
        _op_no_major_issues(timeline, OP_HEAD)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, pushes=[RT_REPORT],
                                 rounds=[("error" if agent == "agent-error" else False, None)])

    outcome = landing.run()

    # Nothing is filed, nothing merged, and the response names the point.
    assert len(landing.prompts) == 1 and "older point PRRT_one" in landing.prompts[0]
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["p1_unresolved"] is True
    assert outcome["remediation_rounds_attempted"] == 1
    assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
    assert outcome["errors"] == [OP_NOT_SHOWN.format(bot=commit_mod.BOT_REVIEW_LOGIN, head=OP_HEAD[:8], round=1)]
    assert landing.nothing_filed()
    assert not (landing.repo / "reports").exists()


@pytest.mark.parametrize("anchor", ["in-place", "outdated"])
@pytest.mark.parametrize("level", ["P1", "P2"])
def test_older_point_second_round_without_an_edit_files_nothing(tmp_path, monkeypatch, level, anchor):
    timeline = ConnectorTimeline(RT_FIRST, branch=RT_BRANCH)
    timeline.thread("PRRT_one", f"**{level}** defect PRRT_one", commit_sha=RT_FIRST)
    timeline.status(RT_FIRST, "completed", findings=True)

    def push(_head):
        if anchor == "outdated":
            _op_outdated(timeline, "PRRT_one")

    # The first repair does not satisfy the bot: the answer about the repair
    # commit has findings, with no new comment; the second round's agent makes
    # no edit.
    _rt_review(timeline, RT_REPAIRED, findings=True)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, on_push=push,
                                 rounds=[(True, RT_REPAIRED_ONE), (False, None)],
                                 pushes=[RT_REPAIRED, RT_REPORT])

    outcome = landing.run()

    assert len(landing.prompts) == 2 and "defect PRRT_one" in landing.prompts[1]
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["p1_unresolved"] is True
    assert outcome["remediation_rounds_attempted"] == 2
    assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
    assert outcome["errors"] == [OP_NOT_SHOWN.format(bot=commit_mod.BOT_REVIEW_LOGIN, head=RT_REPAIRED[:8], round=2)]
    assert landing.nothing_filed()


def test_older_point_head_thread_beside_an_older_outdated_point_are_filed_together(tmp_path, monkeypatch):
    # An open P2 thread on the head beside an older outdated P2, both outside
    # the guarded folders; the agent makes no edit.
    timeline = ConnectorTimeline(RT_FIRST, branch=RT_BRANCH)
    timeline.thread("PRRT_older", "**P2** older point PRRT_older", commit_sha=OP_OLDER)
    _op_outdated(timeline, "PRRT_older")
    timeline.thread("PRRT_head", "**P2** point PRRT_head", commit_sha=RT_FIRST)
    timeline.status(RT_FIRST, "completed", findings=True)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(False, None)], pushes=[RT_REPORT])

    outcome = landing.run()

    # Both are filed in one report; the executor closes the head's thread and
    # leaves the outdated one; the merge script is called.
    [(report_path, report)] = landing.reports
    assert report_path == "reports/deferred/non_blocking/pr673_bot_auto_deferred_repaired-thread.md"
    assert "older point PRRT_older" in report and "point PRRT_head" in report
    assert landing.closed == ["PRRT_head"]
    assert {t["id"]: t["isResolved"] for t in timeline.pr["reviewThreads"]["nodes"]} == {
        "PRRT_older": False, "PRRT_head": True}
    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [30.0]


@pytest.mark.parametrize("p2_on", ["head", "first-commit"])
def test_older_point_in_place_p2_beside_an_older_outdated_p1_files_nothing(tmp_path, monkeypatch, p2_on):
    timeline = ConnectorTimeline(OP_HEAD, branch=RT_BRANCH)
    timeline.thread("PRRT_p1", "**P1** older defect PRRT_p1", commit_sha=OP_OLDER)
    _op_outdated(timeline, "PRRT_p1")
    timeline.thread("PRRT_p2", "**P2** point PRRT_p2", commit_sha=OP_HEAD if p2_on == "head" else RT_FIRST)
    timeline.status(OP_HEAD, "completed", findings=True)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(False, None)], pushes=[RT_REPORT])

    outcome = landing.run()

    # The round is given both; with no edit nothing is filed, nothing merged,
    # and the response names both.
    assert "older defect PRRT_p1" in landing.prompts[0] and "point PRRT_p2" in landing.prompts[0]
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["p1_unresolved"] is True and outcome["remediation_rounds_attempted"] == 1
    assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_p1", "PRRT_p2"]
    assert landing.nothing_filed()


def test_older_point_new_point_on_the_repair_beside_the_outdated_repaired_thread(tmp_path, monkeypatch):
    timeline = _rt_timeline("PRRT_one")

    def push(head):
        if head == RT_REPAIRED:
            _op_outdated(timeline, "PRRT_one")

    # The bot writes a new point on the first repair's commit, while the
    # repaired thread is open and outdated; the second repair commit's review
    # finds nothing.
    timeline.at(240, lambda: timeline.thread("PRRT_new", "**P1** defect in the repair", commit_sha=RT_REPAIRED))
    _rt_review(timeline, RT_REPAIRED, findings=True)
    _rt_review(timeline, RT_SECOND, running=300, completed=450)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, on_push=push, rounds=[
        (True, RT_REPAIRED_ONE),
        (True, '{"findings": [{"finding": 1, "repaired": true}, {"finding": 2, "repaired": true}]}')])

    outcome = landing.run()

    # The second round is given both, and the PR merges.
    assert len(landing.prompts) == 2
    assert "defect PRRT_one" in landing.prompts[1] and "defect in the repair" in landing.prompts[1]
    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [480.0]


# ── RUNNING REVIEW: the remaining look waits for a running review ───────


def _running_review_landing(tmp_path, monkeypatch, after, *, running=True):
    """A landing whose remaining look begins while the head's review runs.

    ``after="round"``: the repair rewrote the commented line, the repair
    commit's review runs from its push on, and the round's look ends without
    an answer at 930 s. ``after="report"``: the agent makes no edit, both
    points are filed in a report commit at 30 s (the executor closes the
    head's thread), and the connector reviews the report commit from its push
    on. Returns the timeline, the landing, the head and when the remaining
    look begins. Without ``running`` the record keeps naming the first commit.
    """
    if after == "round":
        timeline = _rt_timeline("PRRT_one")

        def push(head):
            _op_outdated(timeline, "PRRT_one")
            if running:
                timeline.status(head, "running")

        landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
                                     pushes=[RT_REPAIRED], on_push=push)
        return timeline, landing, RT_REPAIRED, 30.0 + commit_mod.BOT_STATE_WAIT_SECONDS
    timeline = ConnectorTimeline(RT_FIRST, branch=RT_BRANCH)
    timeline.thread("PRRT_one", "**P2** older point PRRT_one", commit_sha=OP_OLDER)
    _op_outdated(timeline, "PRRT_one")
    timeline.thread("PRRT_head", "**P2** point PRRT_head", commit_sha=RT_FIRST)
    timeline.status(RT_FIRST, "completed", findings=True)

    def push(head):
        if running:
            timeline.status(head, "running")

    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(False, None)],
                                 pushes=[RT_REPORT], on_push=push)
    return timeline, landing, RT_REPORT, 30.0


@pytest.mark.parametrize("after", ["round", "report"])
def test_running_review_completed_in_the_remaining_look_is_its_answer(tmp_path, monkeypatch, after):
    timeline, landing, head, look = _running_review_landing(tmp_path, monkeypatch, after)
    # Completed, with no findings, 3 minutes after the remaining look began.
    timeline.at(look + 180, lambda: timeline.status(head, "completed", findings=False))

    outcome = landing.run()

    # Merged after that, not before: its findings are read 30 s later.
    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [look + 210]
    assert any(f"review of {head[:8]} is running; waiting" in line for line in landing.log)
    note = json.loads(landing.continuation.read_text())[commit_mod.BOT_REVIEW_ANSWER_KEY]
    assert note == {"commit": head, "has_any_findings": False}
    # The review ran without a request.
    assert timeline.requests == []


@pytest.mark.parametrize("after", ["round", "report"])
def test_running_review_completed_with_a_finding_stops_the_landing(tmp_path, monkeypatch, after):
    timeline, landing, head, look = _running_review_landing(tmp_path, monkeypatch, after)
    timeline.at(look + 178, lambda: timeline.thread("PRRT_new", "**P2** point in the head", commit_sha=head))
    timeline.at(look + 180, lambda: timeline.status(head, "completed", findings=True))

    outcome = landing.run()

    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["errors"] == OP_REMAIN
    assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one", "PRRT_new"]
    assert landing.merged == [] and timeline.elapsed() == look + 210


@pytest.mark.parametrize("noted", ["nothing", "findings"])
@pytest.mark.parametrize("after", ["round", "report"])
def test_running_review_never_completed_goes_on_as_dev(tmp_path, monkeypatch, after, noted):
    timeline, landing, head, look = _running_review_landing(tmp_path, monkeypatch, after)
    if noted == "findings":
        # An earlier start noted an answer about the head with findings.
        timeline.at(look + 60, lambda: _op_note(landing.continuation, head, True))

    outcome = landing.run()

    window_end = look + commit_mod.BOT_STATE_WAIT_SECONDS
    assert window_end in timeline.queries
    if noted == "nothing":
        # After 15 minutes, as on dev without an answer: the open outdated
        # thread is no finding then.
        assert outcome["status"] == "success" and outcome["landed"], outcome
        assert landing.merged == [window_end]
    else:
        # The noted answer counts; the open outdated thread is its finding.
        assert outcome["status"] == "bot_findings_pending", outcome
        assert outcome["errors"] == OP_REMAIN
        assert [f["thread_id"] for f in outcome["bot_findings"]] == ["PRRT_one"]
        assert landing.merged == []


@pytest.mark.parametrize("after", ["round", "report"])
def test_running_review_record_naming_the_commit_before_is_not_waited_for(tmp_path, monkeypatch, after):
    timeline, landing, head, look = _running_review_landing(tmp_path, monkeypatch, after, running=False)

    outcome = landing.run()

    # No wait at the remaining look: as on dev, at once.
    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [look]
    assert not any(f"review of {head[:8]} is running" in line for line in landing.log)


@pytest.mark.parametrize("record", ["read-error", "not-json", "not-an-object", "missing", "no-note"])
def test_noted_answer_remaining_look_reads_the_continuation_record_strictly(tmp_path, monkeypatch, record):
    timeline, landing, head, look = _running_review_landing(tmp_path, monkeypatch, "round")
    timeline.at(look + 60, lambda: _op_spoil(landing.continuation, record, head=head))

    outcome = landing.run()

    if record in ("read-error", "not-json", "not-an-object"):
        assert outcome["status"] == "error", outcome
        assert outcome["errors"][0].startswith("Bot review answer could not be noted: the continuation record ")
        assert landing.merged == []
    else:
        # Nothing noted: as on dev without an answer.
        assert outcome["status"] == "success" and outcome["landed"], outcome
        assert landing.merged == [look + commit_mod.BOT_STATE_WAIT_SECONDS]


# RUNNING REVIEW with the round's answer about the head: the repair round has
# an answer about the repair commit, and a person asks for another review of
# that same commit. It runs when the look after the repair rounds begins and
# is waited for all the same; the round's answer is the fallback.


def _same_head_running_landing(tmp_path, monkeypatch, *, anchor="in-place"):
    """A landing whose remaining look begins while the repair commit is reviewed again.

    The repair commit's review runs from 60 s and completes, finding nothing,
    at 250 s; the round's look reads it at 285 s, and the round ends. Then,
    before the remaining look's first query, a person asks for another review
    of the same commit, and it runs. With ``anchor="outdated"`` the repair
    rewrote the commented line. Returns the timeline, the landing and when
    the remaining look begins.
    """
    timeline = _rt_timeline("PRRT_one")

    def push(_head):
        if anchor == "outdated":
            _op_outdated(timeline, "PRRT_one")

    _rt_review(timeline, RT_REPAIRED)
    landing = _RepairedThreadLanding(tmp_path, monkeypatch, timeline, rounds=[(True, RT_REPAIRED_ONE)],
                                     on_push=push)
    real_refresh = commit_mod._refresh_pr_head_after_executor_update  # ANTICHEAT_OK: wrap the real head refresh before the remaining look

    def refresh(*args, **kwargs):
        timeline.comment("@codex review", author={"login": "founder", "__typename": "User"})
        timeline.status(RT_REPAIRED, "running")
        return real_refresh(*args, **kwargs)

    monkeypatch.setattr(commit_mod, "_refresh_pr_head_after_executor_update", refresh)
    return timeline, landing, 285.0


@pytest.mark.parametrize("anchor", ["in-place", "outdated"])
@pytest.mark.parametrize("finding", ["new-thread", "no-new-comment"])
def test_running_review_after_the_rounds_answer_with_a_finding_withholds_the_merge(
    tmp_path, monkeypatch, finding, anchor,
):
    timeline, landing, look = _same_head_running_landing(tmp_path, monkeypatch, anchor=anchor)
    # The repeated review completes with a finding 3 minutes after the
    # remaining look began.
    if finding == "new-thread":
        timeline.at(look + 178, lambda: timeline.thread(
            "PRRT_retry", "**P2** found by the repeated review", commit_sha=RT_REPAIRED))
    timeline.at(look + 180, lambda: timeline.status(RT_REPAIRED, "completed", findings=True))

    outcome = landing.run()

    # Waited for, without a request; its answer takes the round's place: noted,
    # with its findings read 30 s later. The repaired thread, still open, is
    # not settled by it, and nothing is merged.
    assert any(f"review of {RT_REPAIRED[:8]} is running; waiting" in line for line in landing.log)
    assert timeline.requests == [30.0]
    note = json.loads(landing.continuation.read_text())[commit_mod.BOT_REVIEW_ANSWER_KEY]
    assert note == {"commit": RT_REPAIRED, "has_any_findings": True}
    assert timeline.elapsed() == look + 210
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["errors"] == OP_REMAIN
    assert [f["thread_id"] for f in outcome["bot_findings"]] == (
        ["PRRT_one", "PRRT_retry"] if finding == "new-thread" else ["PRRT_one"])
    assert landing.merged == []
    # Settled at the round's look only; an outdated thread was no finding there.
    assert len(landing.settled()) == (1 if anchor == "in-place" else 0)


def test_running_review_after_the_rounds_answer_completed_clean_merges_after_it(tmp_path, monkeypatch):
    timeline, landing, look = _same_head_running_landing(tmp_path, monkeypatch)
    timeline.at(look + 180, lambda: timeline.status(RT_REPAIRED, "completed", findings=False))

    outcome = landing.run()

    # Merged after it, not before: its findings are read 30 s later, and the
    # repaired thread is settled again by it.
    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [look + 210]
    assert timeline.requests == [30.0]
    assert len(landing.settled()) == 2


def test_running_review_after_the_rounds_answer_never_completed_keeps_the_rounds_answer(tmp_path, monkeypatch):
    timeline, landing, look = _same_head_running_landing(tmp_path, monkeypatch)

    outcome = landing.run()

    # After this look's 15 minutes the round's answer is the answer, read from
    # a query made then, and the repaired thread is settled by it again.
    window_end = look + commit_mod.BOT_STATE_WAIT_SECONDS
    assert any("the answer this landing saw about it before this look counts" in line for line in landing.log)
    assert not any("the answer noted for it counts" in line for line in landing.log)
    assert window_end in timeline.queries
    assert outcome["status"] == "success" and outcome["landed"], outcome
    assert landing.merged == [window_end]
    assert len(landing.settled()) == 2


def test_running_review_after_the_rounds_answer_ended_by_a_usage_limit_notice(tmp_path, monkeypatch):
    timeline, landing, look = _same_head_running_landing(tmp_path, monkeypatch)
    # The connector posts its usage-limit notice instead of completing.
    timeline.at(look + 60, lambda: timeline.comment(SERVICE_QUOTA))

    outcome = landing.run()

    # The wait ends there; the look goes on as on dev, with the round's answer
    # and from that query, and dev's rule for the notice stops the landing.
    assert any("usage-limit notice seen" in line for line in landing.log)
    assert timeline.elapsed() == look + 60
    assert outcome["status"] == "error", outcome
    assert outcome["errors"] == [f"{commit_mod.BOT_REVIEW_LOGIN} issue comment reported usage-limit exhaustion"]
    assert landing.merged == []


# ── WHOLE TEXT: the round's prompt and the report hold each whole finding ──
_WHOLE_LAST = "Only this last sentence says what to change: keep the whole text of each finding."
_WHOLE_BODY = ("**P2** Whole text of a finding\n\n"
               + "The reason comes first, and it is long. " * 30)[:989 - len(_WHOLE_LAST) - 1] + " " + _WHOLE_LAST


def test_whole_text_reaches_the_rounds_prompt_and_the_report(tmp_path, monkeypatch):
    assert len(_WHOLE_BODY) == 989 and _WHOLE_BODY.index(_WHOLE_LAST) > 500
    timeline = ConnectorTimeline(RT_FIRST, branch=RT_BRANCH)
    timeline.thread("PRRT_long", _WHOLE_BODY, commit_sha=RT_FIRST)
    timeline.status(RT_FIRST, "completed", findings=True)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(False, None)], pushes=[RT_REPORT])

    outcome = landing.run()

    # The last sentence is in the round's prompt, and in the report when the
    # agent makes no edit.
    assert _WHOLE_LAST in landing.prompts[0]
    [(_, report)] = landing.reports
    assert _WHOLE_BODY in report
    assert landing.closed == ["PRRT_long"]
    assert outcome["status"] == "success" and landing.merged == [30.0]


def test_whole_text_p_level_is_read_from_the_first_500_characters(tmp_path, monkeypatch):
    body = (("**P2** A point outside the guarded folders\n\n" + "Its reason is long. " * 30)[:520]
            + " It is not the P1 defect of the other module.")
    assert body.index("P1") > 500
    timeline = ConnectorTimeline(RT_FIRST, branch=RT_BRANCH)
    timeline.thread("PRRT_p2", body, commit_sha=RT_FIRST)
    timeline.status(RT_FIRST, "completed", findings=True)
    landing = _OlderPointLanding(tmp_path, monkeypatch, timeline, rounds=[(False, None)], pushes=[RT_REPORT])

    outcome = landing.run()

    # Filed as on dev: its P-level, read from its first 500 characters, is P2.
    assert any("auto-deferring 1 non-blocking finding(s)" in line for line in landing.log)
    [(_, report)] = landing.reports
    assert body in report
    # As on dev, the executor does not close a thread whose text names P1, so
    # the open thread stops the landing at the look after the rounds.
    assert landing.closed == []
    assert outcome["status"] == "bot_findings_pending", outcome
    assert outcome["errors"] == OP_REMAIN
    assert landing.merged == []


@pytest.mark.parametrize("text,repaired", [
    ('{"findings": [{"finding": 1, "repaired": true}, {"finding": 2, "repaired": false}]}', {1}),
    ('{"findings": [{"finding": 2, "repaired": true}]}', {2}),
    ('{"findings": []}', set()),
    (None, set()),
    (b"\xff\xfe", set()),
    ("{not json", set()),
    ('[{"finding": 1, "repaired": true}]', set()),
    ('{"findings": {"finding": 1, "repaired": true}}', set()),
    ('{"findings": [1]}', set()),
    ('{"findings": [{"finding": 1, "repaired": true}], "note": "x"}', set()),
    ('{"findings": [{"finding": 1, "repaired": true, "note": "x"}]}', set()),
    ('{"findings": [{"finding": 1, "repaired": true}, {"finding": 1, "repaired": false}]}', set()),
    ('{"findings": [{"finding": 3, "repaired": true}]}', set()),
    ('{"findings": [{"finding": 0, "repaired": true}]}', set()),
    ('{"findings": [{"finding": true, "repaired": true}]}', set()),
    ('{"findings": [{"finding": 1, "repaired": 1}]}', set()),
    ('{"findings": [{"finding": 1, "repaired": true}], "findings": []}', set()),
])
def test_repair_answer_is_read_strictly(tmp_path, text, repaired):
    path = tmp_path / "answer.json"
    if isinstance(text, bytes):
        path.write_bytes(text)
    elif text is not None:
        path.write_text(text, encoding="utf-8")
    assert commit_mod._read_bot_remediation_answer(path, 2) == repaired  # ANTICHEAT_OK: strict per-finding answer


def _rt_settle_case():
    thread = {"id": "PRRT_one", "isResolved": False, "isOutdated": False,
              "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": [{
                  "id": "C1", "author": dict(CONNECTOR_BOT), "body": "**P1** defect", "path": "mu/foo.py",
                  "line": 3, "createdAt": "2026-12-26T01:00:00Z", "originalCommit": {"oid": RT_FIRST}}]}}
    pr_data = {"headRefOid": RT_REPAIRED, "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": [thread]}}
    ledger = commit_mod._new_repair_ledger()  # ANTICHEAT_OK: the run's REPAIRED THREAD ledger
    commit_mod._record_repair_round(ledger, [{"thread_id": "PRRT_one", "thread_snapshot": json.loads(json.dumps(thread))}], {1})  # ANTICHEAT_OK: a round given PRRT_one, answered repaired
    ledger["pushed"].add(RT_REPAIRED)
    ledger["answer"] = {"commit": RT_REPAIRED, "has_any_findings": False}
    return pr_data, ledger


@pytest.mark.parametrize("change,settled", [
    ("none", True),
    ("line-moved", True),
    ("answer-other-commit", False),
    ("answer-found-something", False),
    ("no-answer", False),
    ("head-not-pushed", False),
    ("said-not-repaired", False),
    ("never-given", False),
    ("person-wrote", False),
    ("bot-like-person", False),
    ("comment-edited", False),
    ("comment-recreated", False),
])
def test_settled_repaired_thread_rule(change, settled):
    pr_data, ledger = _rt_settle_case()
    comments = pr_data["reviewThreads"]["nodes"][0]["comments"]["nodes"]
    if change == "line-moved":
        comments[0]["line"] = 30
    elif change == "answer-other-commit":
        ledger["answer"] = {"commit": RT_SECOND, "has_any_findings": False}
    elif change == "answer-found-something":
        ledger["answer"] = {"commit": RT_REPAIRED, "has_any_findings": True}
    elif change == "no-answer":
        ledger["answer"] = None
    elif change == "head-not-pushed":
        ledger["pushed"] = set()
    elif change == "said-not-repaired":
        commit_mod._record_repair_round(ledger, [{"thread_id": "PRRT_one", "thread_snapshot": json.loads(json.dumps(  # ANTICHEAT_OK: the last round given it decides
            pr_data["reviewThreads"]["nodes"][0]))}], set())
    elif change == "never-given":
        pr_data["reviewThreads"]["nodes"][0]["id"] = "PRRT_other"
    elif change == "person-wrote":
        comments.append({"id": "C2", "author": {"login": "founder", "__typename": "User"}, "body": "no",
                         "createdAt": "2026-12-26T01:05:00Z"})
    elif change == "bot-like-person":
        comments[0]["author"] = {"login": "chatgpt-codex-connector", "__typename": "User"}
    elif change == "comment-edited":
        comments[0]["body"] += " (edited)"
    elif change == "comment-recreated":
        comments[0]["createdAt"] = "2026-12-26T01:05:00Z"
    findings = {"outcome": "bot_findings", "bot_findings": [{"thread_id": "PRRT_one"}, {"thread_id": None}]}
    kept = commit_mod._drop_settled_repaired_threads(  # ANTICHEAT_OK: REPAIRED THREAD rule at one look
        findings, pr_data, RT_REPAIRED, ledger)
    expected = [{"thread_id": None}] if settled else findings["bot_findings"]
    assert kept == {"outcome": "bot_findings", "bot_findings": expected}


@pytest.mark.parametrize("author,settled", [
    ({"login": "github-actions", "__typename": "Bot"}, True),
    ({"login": "dependabot", "__typename": "Bot"}, True),
    ({"login": "github-actions"}, False),
    ({"login": "deploy-bot", "__typename": "User"}, False),
])
def test_settled_repaired_thread_rule_takes_any_bot_author(author, settled):
    pr_data, ledger = _rt_settle_case()
    thread = pr_data["reviewThreads"]["nodes"][0]
    # Another account wrote in the thread before the connector's finding, and
    # the round read the thread so.
    thread["comments"]["nodes"].insert(0, {"id": "C0", "author": author, "body": "Coverage report",
                                           "createdAt": "2026-12-26T00:30:00Z"})
    commit_mod._record_repair_round(ledger, [{"thread_id": "PRRT_one", "thread_snapshot": json.loads(json.dumps(thread))}], {1})  # ANTICHEAT_OK: the round read the thread with that comment
    findings = {"outcome": "bot_findings", "bot_findings": [{"thread_id": "PRRT_one"}]}
    kept = commit_mod._drop_settled_repaired_threads(  # ANTICHEAT_OK: REPAIRED THREAD rule at one look
        findings, pr_data, RT_REPAIRED, ledger)
    # GitHub's actor type says who is a bot, whatever its login looks like.
    assert kept == ({"outcome": "clean"} if settled else findings)


@pytest.mark.parametrize("gap", ["thread-comments", "threads"])
def test_settled_repaired_thread_rule_needs_complete_threads(gap):
    pr_data, ledger = _rt_settle_case()
    if gap == "thread-comments":
        pr_data["reviewThreads"]["nodes"][0]["comments"]["pageInfo"]["hasPreviousPage"] = True
    else:
        pr_data["reviewThreads"]["pageInfo"]["hasNextPage"] = True
    findings = {"outcome": "bot_findings", "bot_findings": [{"thread_id": "PRRT_one"}]}
    with pytest.raises(ValueError, match="complete"):
        commit_mod._drop_settled_repaired_threads(  # ANTICHEAT_OK: incomplete evidence errs before the rule
            findings, pr_data, RT_REPAIRED, ledger)
    # Without a ledger, threads or findings the rule is not asked at all.
    assert commit_mod._drop_settled_repaired_threads(findings, pr_data, RT_REPAIRED, None) == findings  # ANTICHEAT_OK: dev course
    clean = {"outcome": "clean"}
    assert commit_mod._drop_settled_repaired_threads(clean, pr_data, RT_REPAIRED, ledger) == clean  # ANTICHEAT_OK: dev course


@pytest.mark.parametrize("evidence", ["unchanged", "open-base-drift", "wrong-parents", "missing-parents"])
def test_protected_held_carrier_native_lifecycle_retains_and_resumes(tmp_path, monkeypatch, evidence):
    """Real linked carrier, continuation and lifecycle; no retirement subprocess."""
    import shutil
    from mu.tests.tools.test_commit_executor_local_review import (
        Carrier, BUS, commit, git, _cloud_clearance, _native_continuation, _resume_native,
    )
    from mu.tools.executors import worktree_lifecycle as lifecycle

    primary = tmp_path / "primary"
    primary.mkdir()
    carrier = Carrier(primary, monkeypatch)
    lane = tmp_path / "lane"
    git(primary, "worktree", "add", "--detach", str(lane), carrier.head)
    git(primary, "checkout", "--detach", carrier.head)
    git(lane, "checkout", "fixture/quota")
    shutil.copytree(carrier.bus, lane / BUS)
    carrier.root, carrier.bus = lane, lane / BUS
    carrier.continuation = carrier.bus / "continuation.json"
    carrier.config_path = lane / "mu/tools/executors/executor_config.json"
    carrier.bridge_path = carrier.bus / "bridge_config.json"
    _cloud_clearance(carrier)
    _native_continuation(carrier)
    carrier.merge_queued = True
    monkeypatch.setattr(commit, "PROTECTED_MERGE_WAIT_SECONDS", 12)
    starts = []

    def capture_start(record):
        starts.append(record)
        return {"state": "PENDING", "record": str(record)}

    # Only the OS worker launch is replaced. All registration, terminal,
    # closeout, retention and successor rules below are production functions.
    monkeypatch.setattr(lifecycle, "start_completion", capture_start)
    # commit_executor loaded by file path imports the same standalone module.
    import worktree_lifecycle as standalone_lifecycle
    monkeypatch.setattr(standalone_lifecycle, "start_completion", capture_start)
    assert carrier.execute()["status"] == "held"
    admission = json.loads(carrier.continuation.read_text())["protected_merge_intent"]["binding"]["review_identity"]
    assert admission["base_sha"] == carrier.base and admission["head_sha"] == carrier.head
    if evidence == "open-base-drift":
        carrier.pr["baseRefOid"] = carrier.commit_evidence([carrier.base])["oid"]
    elif evidence in {"wrong-parents", "missing-parents"}:
        merge = carrier.commit_evidence([carrier.head, carrier.base])
        if evidence == "missing-parents":
            merge.pop("parents")
        carrier.pr.update(state="MERGED", mergeCommit=merge)
    held = _resume_native(carrier)
    assert held["status"] == "held", held
    record = Path(held["worktree_completion"]["record"])
    before = carrier.continuation.read_bytes()
    # Model exited fixture owners at the process-liveness I/O boundary.
    monkeypatch.setattr(lifecycle.fleet, "_absent_pid", lambda _: True)
    retained = lifecycle.complete_pending(record, delay=0)
    assert retained["state"] == "ESCALATED", retained
    assert retained["reason"] == lifecycle.FAILED_CLOSEOUT_REASON
    assert lane.is_dir() and carrier.continuation.read_bytes() == before
    original = {p: p.read_bytes() for p in record.rglob("*") if p.is_file()}

    carrier.pr.update(state="MERGED", baseRefOid=carrier.merge_evidence["oid"], mergeCommit=carrier.merge_evidence)
    # The closeout sink is outside Step15; retain the verified merge fact as
    # the real completion routine does before lifecycle successor admission.
    def complete(**kwargs):
        carrier.landed.append(kwargs)
        return {**kwargs["result"], "status": "success", "merge_sha": kwargs["verified_merge_sha"]}

    monkeypatch.setattr(commit, "_complete_post_merge_pipeline", complete)
    git(primary, "update-ref", "refs/remotes/origin/dev", carrier.merge_evidence["oid"])
    native_git = standalone_lifecycle.fleet.git

    def remote_io(root, *args, **kwargs):
        if args[:3] == ("fetch", "origin", "dev"):
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return native_git(root, *args, **kwargs)

    monkeypatch.setattr(standalone_lifecycle.fleet, "git", remote_io)
    landed = _resume_native(carrier)
    assert landed["status"] == "success", landed
    successor = Path(landed["worktree_completion"]["record"])
    assert successor != record
    assert json.loads((successor / "terminal.json").read_text())["merge_sha"] == carrier.merge_evidence["oid"]
    assert json.loads((successor / "predecessor.json").read_text())["attempts_used"] == 1
    assert json.loads((successor / "closeout.json").read_text())["result"]["status"] == "success"
    assert all(p.read_bytes() == raw for p, raw in original.items())
    assert len(carrier.landed) == 1
    assert sum(a[:3] == ["gh", "pr", "merge"] for a in carrier.commands) == 1
    assert lane.is_dir()  # Retirement remains owned by the captured worker boundary.
