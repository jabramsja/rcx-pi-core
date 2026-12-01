"""Bounded operation proofs in disposable repositories, never in the fleet."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import errno
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from tests.repo_root import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "mu/tools/executors"))
import workingrcx_fleet_apply as apply
import commit_executor as boundary


SOURCE = REPO_ROOT / apply.CLASSIFICATION_PATH
REAL_SCRIPT = REPO_ROOT / apply.TOOL_PATH
REAL_CANDIDATES = deepcopy(apply.CANDIDATES)
ORPHAN_CAPTURE = REPO_ROOT / (
    "reports/control_plane/workingrcx-fleet-orphan-owner-retirement-r1-2026-09-23_orphan_owner_evidence.json")
ORPHAN_RECORDS = json.loads(ORPHAN_CAPTURE.read_bytes())["rows"]
BINDING_REPORT = json.loads((REPO_ROOT / (
    "reports/control_plane/workingrcx-fleet-validation-convergence-r1-2026-09-27_retirement_evidence.json"
)).read_bytes())
BINDING_CAPTURE = BINDING_REPORT["root_cause_evidence"]["captured"]
SYSTEM_LSOF = shutil.which("lsof")


def fixture_lsof(bindir, root):
    """Supply explicit OS evidence to parent and child interpreters alike.

    Lifecycle/preservation tests must not depend on unrelated host mounts.
    Keep the production parser and ps/PID checks; descriptor integration tests
    explicitly restore the system probe below.
    """
    response, calls = bindir / "lsof-response.json", bindir / "lsof-calls.jsonl"
    response.write_text(json.dumps(dict(returncode=1, stdout="", stderr="")))
    program = """
import json, os, sys
from pathlib import Path
root, response, calls = map(Path, sys.argv[1:4])
args = sys.argv[4:]
assert len(args) == 4 and args[:2] == ['-nP', '+D'] and args[3] == '-FpcfatDin', args
target = Path(args[2])
assert target.is_dir() and target.resolve().is_relative_to(root.resolve()), args
with calls.open('a') as stream:
    stream.write(json.dumps(args) + '\\n')
value = json.loads(response.read_text())
if 'executable' in value:
    os.execv(value['executable'], [value['executable'], *args])
sys.stdout.write(value['stdout'])
sys.stderr.write(value['stderr'])
raise SystemExit(value['returncode'])
"""
    wrapper = bindir / "lsof"
    wrapper.write_text("#!/bin/sh\nexec " + shlex.join([
        sys.executable, "-B", "-c", program, str(root), str(response), str(calls)]) + ' "$@"\n')
    wrapper.chmod(0o700)
    return SimpleNamespace(response=response, calls=calls)


def require_system_lsof(target, response=None):
    """Real descriptor proofs require an OS probe without availability warnings."""
    if not SYSTEM_LSOF:
        pytest.skip("lsof unavailable; production holds when OS evidence is unavailable")
    try:
        observed = subprocess.run([SYSTEM_LSOF, "-nP", "+D", str(target), "-FpcfatDin"],
                                  capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"System lsof unavailable; production holds: {exc}")
    if observed.stderr or observed.returncode not in (0, 1):
        pytest.skip(f"System lsof evidence unavailable; production holds: "
                    f"exit={observed.returncode}, stderr={os.fsdecode(observed.stderr)!r}")
    if response is not None:
        response.write_text(json.dumps(dict(executable=SYSTEM_LSOF)))


def git(f, root, *args):
    return subprocess.run(
        [f.git, "-c", "init.defaultBranch=dev", "-c", "gc.auto=0",
         "-c", "maintenance.auto=false", "-c", "core.hooksPath=/dev/null",
         "-c", "commit.gpgsign=false", "-c", "user.name=Fleet Apply Fixture",
         "-c", "user.email=fleet-apply@example.invalid", "-C", str(root), *args],
        env=f.env, capture_output=True, check=True,
    ).stdout.decode().strip()


def commit(f, message):
    git(f, f.repo, "add", ".")
    git(f, f.repo, "commit", "-qm", message)
    return git(f, f.repo, "rev-parse", "HEAD")


@pytest.fixture
def fleet(monkeypatch):
    # The declared dependency modules also load commit_executor at collection.
    # Keep callback/fetch spies attached to the module dynamically imported by
    # this CLI, preserving the real-boundary assertions in the combined gate.
    monkeypatch.setitem(sys.modules, "commit_executor", boundary)
    # Explicit /tmp avoids inherited pytest basetemp/.scratch routing. All
    # commits, pushes, hooks, and worktree operations below are disposable.
    with tempfile.TemporaryDirectory(prefix="rcx-fleet-apply-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        home = root / "home"
        home.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, PYTHONDONTWRITEBYTECODE="1", LC_ALL="C")
        real_git = shutil.which("git", path=env["PATH"])
        assert real_git
        bindir = root / "bin"
        bindir.mkdir()
        wrapper = bindir / "git"
        # Census drops GIT_* overrides before probing effective config. Keep
        # runner system filters out of disposable repos at the exec boundary.
        # Use fast compression for repeated disposable history bundles. Keep
        # real Git objects, delta packing and all recovery/fsck checks intact.
        wrapper.write_text(
            f'#!/bin/sh\nGIT_CONFIG_NOSYSTEM=1 exec {shlex.quote(real_git)} '
            '-c core.compression=1 "$@"\n')
        wrapper.chmod(0o700)
        lsof = fixture_lsof(bindir, root)
        env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
        for key in tuple(os.environ):
            if key.startswith("GIT_"):
                monkeypatch.delenv(key)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        f = SimpleNamespace(root=root, repo=root / "WorkingRCX", remote=root / "remote.git",
                            git=shutil.which("git"), env=env, original_idle=apply.process_idle,
                            lsof=lsof)
        assert f.git
        f.repo.mkdir()
        f.remote.mkdir()
        git(f, f.repo, "init", "-q")
        git(f, f.remote, "init", "--bare", "-q")
        # The serial gate repeatedly commits, bundles and archives this file.
        # Bound the fixture to its authorization and exact candidate rows so
        # unrelated growth in the live tracker cannot consume the test budget.
        # Protection tests still add real target identities to this document;
        # unprotected() reads both its worktree and committed origin/dev bytes.
        tasks = (
            "# Fleet apply fixture tasks\n\n"
            "- [FLEET-CLEANUP-APPLY] Retain the bounded four-candidate authority.\n"
            "- [FLEET-CLEANUP-APPLY-ACTION-RECONCILIATION] Retain residual ownership.\n\n"
            "| Worktree | Decision |\n| --- | --- |\n"
        )
        tasks += "".join(
            f"| `{Path(candidate['path']).name}` | CONDITIONAL_RETIRE_CANDIDATE |\n"
            for candidate in REAL_CANDIDATES
        )
        (f.repo / "TASKS.md").write_text(tasks)
        (f.repo / "tracked").write_bytes(b"original tracked evidence\n")
        (f.repo / ".gitignore").write_text("ignored*\n.agent_bus*\n")
        f.original = commit(f, "recorded source heads")
        f.targets, identities = [], []
        for real in REAL_CANDIDATES:
            target = root / Path(real["path"]).name
            # The real process probe matches branch tokens. Parallel fixtures
            # must not mistake each other's Git commands for a target owner.
            branch = real["branch"] + "-" + root.name
            git(f, f.repo, "worktree", "add", "-qb", branch.removeprefix("refs/heads/"),
                str(target), f.original)
            evidence = target / "ignored-evidence"
            evidence.mkdir()
            (evidence / "private.bin").write_bytes(b"\x00private evidence\xff\n")
            (evidence / "link").symlink_to("../tracked")
            (evidence / "dangling").symlink_to("missing-symlink-destination")
            (f.repo / ".git/worktrees" / target.name / "FETCH_HEAD").write_text(
                f.original + "\t\toriginal fetch evidence\n")
            f.targets.append(target)
            identities.append(dict(path=str(target), HEAD=f.original, branch=branch,
                                   common_dir=str(f.repo / ".git"),
                                   git_dir=str(f.repo / ".git/worktrees" / target.name)))
        f.common = f.repo / ".git"
        f.operation = root / ("fleet-apply-preserved-" + apply.WAVE_ID)
        f.reconcile_operation = root / ("fleet-apply-preserved-" + apply.RECONCILE_WAVE_ID)
        old_root = str(apply.FLEET_ROOT)
        fixture_data = SOURCE.read_text().replace(old_root, str(root))
        for real, identity in zip(REAL_CANDIDATES, identities):
            fixture_data = fixture_data.replace(json.dumps(real["branch"]), json.dumps(identity["branch"]))
        data = json.loads(fixture_data)
        for row in data["entries"]:
            if row["decision"] == "CONDITIONAL_RETIRE_CANDIDATE":
                row["source"]["git"]["HEAD"] = f.original
                row["source"]["registered_worktrees"][0]["HEAD"] = f.original
        f.data = data
        classification = f.repo / apply.CLASSIFICATION_PATH
        classification.parent.mkdir(parents=True)
        classification.write_bytes(apply.encoded(data))
        f.classification_commit = commit(f, "disposable landed classification")
        for key, value in dict(CLASSIFICATION_COMMIT=f.classification_commit,
                               CLASSIFICATION_SHA256=apply.digest(classification.read_bytes()),
                               FLEET_ROOT=root, COMMON_DIR=f.common, OPERATION_ROOT=f.operation,
                               RECONCILE_OPERATION_ROOT=f.reconcile_operation,
                               CANDIDATES=tuple(identities), SCRIPT_PATH=f.repo / apply.TOOL_PATH).items():
            monkeypatch.setattr(apply, key, value)
        f.plan = apply.build_plan(f.repo, classification, apply.CLASSIFICATION_SHA256,
                                  apply.CLASSIFICATION_COMMIT)
        f.candidates = [r for r in f.plan["entries"] if r["action"] != "UNTOUCHED_HOLD"]
        for rel in (apply.TOOL_PATH, apply.TEST_PATH, Path("mu/tools/executors/commit_executor.py"),
                    Path("mu/tools/executors/executor_common.py")):
            path = f.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((REPO_ROOT / rel).read_bytes())
        (f.repo / apply.PLAN_PATH).write_bytes(apply.encoded(f.plan))
        (f.repo / "tracked").write_text("landed tracked revision\n")
        f.landed = commit(f, "disposable reviewed tool and plan")
        git(f, f.repo, "remote", "add", "origin", str(f.remote))
        git(f, f.repo, "push", "-q", "origin", "dev")
        # Tests concerned with Git and preservation isolate OS process timing.
        # The four-candidate success test restores the production probe/parser
        # with explicit lsof evidence; real descriptors have dedicated tests.
        monkeypatch.setattr(apply, "process_idle", lambda _ident, **_options: None)
        yield f


def finished_recovery(state, owner_pid=0):
    return dict(state=state, active=False, owner_pid=owner_pid, child_pid=0,
                child_role="", current_command="", finished_at="2026-08-22T11:07:15.738351+00:00",
                recovered=False, exhausted=True,
                outcome="exhausted" if state == "tier3_exhausted" else "short_circuited_non_actionable",
                last_action="exhausted" if state == "tier3_exhausted" else "escalate")


def orphan_record(target, captured, owner, child=0):
    """Replay producer bytes in a disposable lane with real, isolated PIDs."""
    record = captured["records"][0]
    assert apply.digest(record["raw"].encode()) == record["sha256"]
    value = json.loads(record["raw"])
    value["owner_pid"] = owner
    if value["child_pid"]:
        value["child_pid"] = child
    status = target / record["path"]
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_bytes(apply.encoded(value))
    return status, value


@pytest.mark.parametrize("captured", ORPHAN_RECORDS,
                         ids=lambda row: "source-" + str(row["old_source_index"]))
def test_captured_orphan_admission_binds_immutable_original_owner(fleet, monkeypatch, captured):
    f = fleet
    owner = subprocess.Popen([sys.executable, "-c", "pass"])
    owner.wait(timeout=10)
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    target = f.targets[0]
    status, value = orphan_record(target, captured, owner.pid, child.pid)
    lock = status.parent.parent / "bridge.lock"
    lock.write_bytes(apply.encoded(dict(pid=owner.pid, holder="bridge_supervisor",
        acquired_at_utc=value["started_at"], lock_path=str(lock))))
    log = status.parent / "recovery_log.json"
    log.write_bytes(b'{"attempts":[{"budget_consumed":true}]}\n')
    before = apply.tree_manifest(target)
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    checks = []
    _, admitted = apply.inspect_target(f.repo, f.candidates[0]["source_identity"],
                                      residual=True, process_checks=checks)
    evidence = checks[0]["native_ownership"]
    orphan = evidence["orphaned_recovery"][0]
    assert orphan["path"] == str(status.relative_to(target))
    assert orphan["sha256"] == apply.file_hash(status)
    assert orphan["original_status"] == value
    assert orphan["owner_pid_absent"] is True
    assert orphan["child_pid_absent"] is (value["child_pid"] != 0)
    assert evidence["native_locks"][0]["sha256"] == apply.file_hash(lock)
    assert evidence["process_check"]["probe"] == "lsof"
    assert admitted == before == apply.tree_manifest(target)
    with pytest.raises(apply.Hold, match="active or uncertain|metadata"):
        apply.native_idle(target, before)


@pytest.mark.parametrize("change", [
    dict(owner_pid=0), dict(owner_pid=True), dict(owner_pid=os.getpid()),
    dict(child_pid=os.getpid()), dict(child_pid=-1), dict(child_role="unknown"),
    dict(state="tier3_unknown"), dict(tier=2), dict(active="true"),
    dict(finished_at="2026-09-23T00:00:00+00:00"), dict(outcome="success"),
    dict(recovered=True), dict(exhausted=True), dict(last_action="skip"),
    dict(current_command=""), dict(invocation_id=""), dict(task_id=""),
    dict(started_at="bad"), dict(updated_at="2026-01-01T00:00:00+00:00"),
    dict(max_iterations=-1), dict(current_iteration=99), dict(tuple_attempt_index=0),
    dict(schema_version=999), dict(status="complete"),
])
def test_orphan_admission_rejects_live_ambiguous_or_unknown_schema(fleet, monkeypatch, change):
    f = fleet
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    owner = subprocess.Popen([sys.executable, "-c", "pass"])
    owner.wait(timeout=10)
    status, value = orphan_record(f.targets[0], ORPHAN_RECORDS[0], owner.pid)
    value.update(change)
    status.write_bytes(apply.encoded(value))
    before = apply.tree_manifest(f.targets[0])
    with pytest.raises(apply.Hold):
        apply.native_idle(f.targets[0], before, reconcile_r1=True)
    assert apply.tree_manifest(f.targets[0]) == before


@pytest.mark.parametrize("fence", ["lock", "process", "reader", "writer", "status_drift", "duplicate_fields"])
def test_orphan_admission_keeps_real_locks_and_whole_tree_process_fences(fleet, monkeypatch, fence):
    f = fleet
    owner = subprocess.Popen([sys.executable, "-c", "pass"])
    owner.wait(timeout=10)
    target = f.targets[0]
    status, value = orphan_record(target, ORPHAN_RECORDS[0], owner.pid)
    before = apply.tree_manifest(target)
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    if fence == "duplicate_fields":
        status.write_bytes(status.read_bytes().rstrip()[:-1] + b', "active": true}\n')
        with pytest.raises(apply.Hold, match="duplicate fields"):
            apply.native_idle(target, apply.tree_manifest(target), reconcile_r1=True)
        return
    if fence == "status_drift":
        value["detail"] += " changed after inventory"
        status.write_bytes(apply.encoded(value))
        with pytest.raises(apply.Hold, match="changed"):
            apply.native_idle(target, before, reconcile_r1=True)
        return
    if fence == "lock":
        with (status.parent.parent / "bridge.lock").open("wb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(apply.Hold, match="lock is active"):
                apply.native_idle(target, apply.tree_manifest(target), reconcile_r1=True)
        return
    require_system_lsof(target, f.lsof.response)
    code = ("import os,sys; "
            "f=open('tracked',sys.argv[1]) if sys.argv[1] else None; "
            "os.chdir('/') if f else None; print('ready',flush=True); sys.stdin.read()")
    args = [sys.executable, "-c", code, {"process": "", "reader": "r", "writer": "r+"}[fence]]
    proc = subprocess.Popen(args, cwd=target, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        with pytest.raises(apply.Hold, match="process|files|lsof"):
            apply.native_idle(target, before, reconcile_r1=True)
        assert apply.tree_manifest(target) == before
    finally:
        proc.communicate(timeout=10)


def land_reconciliation(f, monkeypatch):
    # Pins belong only to this disposable, actually executed R1 operation.
    monkeypatch.setattr(apply, "R1_MERGE", f.landed)
    monkeypatch.setattr(apply, "R1_RECEIPT_HASHES", {
        name: apply.digest((f.operation / name).read_bytes()) for name in apply.R1_RECEIPT_HASHES})
    f.reconcile_plan = apply.build_plan(f.repo, f.repo / apply.CLASSIFICATION_PATH,
                                       apply.CLASSIFICATION_SHA256, apply.CLASSIFICATION_COMMIT,
                                       reconcile_r1=True)
    (f.repo / apply.RECONCILE_PLAN_PATH).write_bytes(apply.encoded(f.reconcile_plan))
    f.reconcile_landed = commit(f, "disposable landed reconciliation")
    git(f, f.repo, "push", "-q", "origin", "dev")


@pytest.fixture
def reconciliation(fleet, monkeypatch):
    f = fleet
    # A reaped owner is evidence of a finished invocation, not a live process
    # whose PID is blanket-ignored by a mock.
    owner = int(subprocess.check_output([sys.executable, "-c", "import os; print(os.getpid())"]))
    for number, state in ((0, "tier3_exhausted"), (1, "tier3_exhausted"), (3, "tier3_short_circuited")):
        bus = f.targets[number] / ".agent_bus/recovery"
        bus.mkdir(parents=True)
        (bus / "recovery_status.json").write_bytes(apply.encoded(finished_recovery(state, owner)))

    def r1_idle(ident):
        if ident["path"] == str(f.targets[2]) and git(f, f.targets[2], "rev-parse", "HEAD") == f.landed:
            raise apply.Hold("Open target files/processes or uncertain lsof evidence")

    monkeypatch.setattr(apply, "process_idle", r1_idle)
    result = run(f)
    assert result["outcome_counts"] == {"HOLD": 3, "INCOMPLETE": 1}
    assert all(o["boundary"] is None and o["prepared_head"] is None for o in result["outcomes"])
    assert [git(f, t, "rev-parse", "HEAD") for t in f.targets] == [f.original, f.original, f.landed, f.original]
    assert all(not (f.operation / str(i) / "terminal-identity.json").exists() for i in (159, 163, 292, 305))
    monkeypatch.setattr(apply, "process_idle", lambda _ident: None)
    (f.repo / "tracked").write_text("reconciliation tracked revision\n")
    land_reconciliation(f, monkeypatch)
    return f


def run_reconciliation(f):
    return apply.apply_plan(f.repo, f.reconcile_plan, reconcile_r1=True)


def reconciliation_args(f):
    args = cli_args(f)
    args[-1] = str(f.repo / apply.RECONCILE_PLAN_PATH)
    return args + ["--reconcile-r1"]


def run(f):
    return apply.apply_plan(f.repo, f.plan)


def cli_args(f):
    return ["--classification", str(f.repo / apply.CLASSIFICATION_PATH),
            "--classification-sha256", apply.CLASSIFICATION_SHA256,
            "--classification-commit", apply.CLASSIFICATION_COMMIT,
            "--plan-output", str(f.repo / apply.PLAN_PATH)]


def test_complete_four_candidate_flow_preserves_evidence_and_uses_real_boundary(fleet, monkeypatch):
    f = fleet
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    before = [apply.tree_manifest(t) for t in f.targets]
    calls, real_execute = [], boundary.execute_terminal_mutation_once

    def observed_execute(repo, ident, *, terminal_action, log):
        assert ident["worktree_identity"]["path"] in {str(t) for t in f.targets}
        assert ident["expected_head"] == f.landed

        def under_lock():
            with (f.common / "rcx_primary_worktree_sync.lock").open("rb") as stream:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return terminal_action()

        result = real_execute(repo, ident, terminal_action=under_lock, log=log)
        calls.append(result)
        return result

    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", observed_execute)
    result = run(f)
    assert result["outcome_counts"] == {"MOVED": 4}, json.dumps(result, sort_keys=True, indent=2)
    assert result["untouched_holds"] == 407 and result["fleet_clean"] is False
    assert len(calls) == 4
    for result, entry, old in zip(calls, f.candidates, before):
        assert result["fresh_fetch"] is True and result["behind_count"] == 0
        assert result["authority_consumed"] is True and result["action_succeeded"] is True
        assert Path(result["authority_record_path"]).is_file()
        dest = Path(entry["destination"])
        receipt = dest.parent
        assert not Path(entry["path"]).exists()
        assert json.loads((receipt / "before.json").read_text()) == old
        assert json.loads((receipt / "prepared.json").read_text()) == apply.tree_manifest(dest)
        assert json.loads((receipt / "after.json").read_text()) == apply.tree_manifest(dest)
        assert (dest / "ignored-evidence/private.bin").read_bytes() == b"\x00private evidence\xff\n"
        assert os.readlink(dest / "ignored-evidence/dangling") == "missing-symlink-destination"
        assert (dest / "tracked").read_text() == "landed tracked revision\n"
        with tarfile.open(receipt / "before.tar") as archive:
            assert archive.extractfile("./tracked").read() == b"original tracked evidence\n"
        with tarfile.open(receipt / "gitdir-before.tar") as archive:
            assert archive.extractfile("./FETCH_HEAD").read() == (
                f.original + "\t\toriginal fetch evidence\n").encode()
        git(f, dest, "merge-base", "--is-ancestor", f.original, "HEAD")
        assert git(f, dest, "bundle", "list-heads", str(receipt / "history.bundle")) == (
            f.original + " " + entry["source_identity"]["branch"])
    with pytest.raises(apply.Hold, match="consumed|ambiguous"):
        run(f)


@pytest.mark.parametrize("field", ["path", "HEAD", "branch", "common_dir", "git_dir"])
def test_source_identity_mismatch_is_rejected(fleet, field):
    data = deepcopy(fleet.data)
    row = next(r for r in data["entries"] if r["decision"] == "CONDITIONAL_RETIRE_CANDIDATE")
    if field == "path":
        row["path"] += "-different"
    else:
        row["source"]["git"][field] += "-different"
    with pytest.raises(apply.Hold):
        apply.validate_classification(data)


@pytest.mark.parametrize("change", ["missing_row", "promote_hold", "counts", "coverage", "registration"])
def test_malformed_incomplete_or_broadened_source_stops(fleet, change):
    data = deepcopy(fleet.data)
    if change == "missing_row":
        data["entries"].pop()
    elif change == "promote_hold":
        data["entries"][0]["decision"] = "CONDITIONAL_RETIRE_CANDIDATE"
    elif change == "counts":
        data["decision_counts"]["HOLD"] = 406
    elif change == "coverage":
        data["coverage_complete"] = False
    else:
        next(r for r in data["entries"] if r["decision"] == "CONDITIONAL_RETIRE_CANDIDATE")[
            "source"]["registered_worktrees"] = []
    with pytest.raises(apply.Hold):
        apply.validate_classification(data)


def test_plan_is_read_only_repeatable_and_refuses_unrelated_output(fleet, monkeypatch):
    f = fleet
    before = [apply.tree_manifest(p) for p in f.targets]
    common_before = apply.tree_manifest(f.common)
    monkeypatch.chdir(f.repo)
    assert apply.main(cli_args(f)) == 0
    assert apply.main(cli_args(f)) == 0
    assert [apply.tree_manifest(p) for p in f.targets] == before
    assert apply.tree_manifest(f.common) == common_before
    assert not f.operation.exists()
    assert len(f.plan["entries"]) == 411
    assert sum(r["action"] == "UNTOUCHED_HOLD" for r in f.plan["entries"]) == 407
    output = f.repo / apply.PLAN_PATH
    output.write_text("unrelated output\n")
    assert apply.main(cli_args(f)) == 2
    assert output.read_text() == "unrelated output\n"


@pytest.mark.parametrize("kind", ["hash", "commit", "path", "raw_bytes"])
def test_wrong_binding_stops_before_output(fleet, kind):
    f = fleet
    source, sha, predecessor = f.repo / apply.CLASSIFICATION_PATH, apply.CLASSIFICATION_SHA256, apply.CLASSIFICATION_COMMIT
    if kind == "hash":
        sha = "0" * 64
    elif kind == "commit":
        predecessor = f.original
    elif kind == "path":
        source = f.root / "other.json"
        source.write_bytes((f.repo / apply.CLASSIFICATION_PATH).read_bytes())
    else:
        source.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(apply.Hold):
        apply.build_plan(f.repo, source, sha, predecessor)
    assert not f.operation.exists()


def test_premerge_and_modified_authority_refuse_all_actions(fleet):
    f = fleet
    (f.repo / apply.TOOL_PATH).write_text("unlanded tool\n")
    with pytest.raises(apply.Hold, match="Unlanded|modified"):
        run(f)
    assert not f.operation.exists()
    assert not (f.common / f"rcx_fleet_apply_{apply.WAVE_ID}.json").exists()
    commit(f, "unmerged tool")
    with pytest.raises(apply.Hold):
        run(f)
    assert all(t.exists() for t in f.targets)


def test_dirty_active_and_newly_protected_hold_while_valid_target_moves(fleet, monkeypatch):
    f = fleet
    (f.targets[0] / "untracked-wip").write_bytes(b"valuable untracked work")
    bus = f.targets[1] / ".agent_bus/meta"
    bus.mkdir(parents=True)
    (bus / "recovery_status.json").write_text(json.dumps(dict(active=True, owner_pid=os.getpid())))
    with (f.repo / "TASKS.md").open("a") as stream:
        stream.write("\nPreserve " + str(f.targets[2]) + "\n")
    before = [apply.tree_manifest(t) for t in f.targets[:3]]
    result = run(f)
    assert [o["status"] for o in result["outcomes"]] == ["HOLD", "HOLD", "HOLD", "MOVED"]
    assert [apply.tree_manifest(t) for t in f.targets[:3]] == before
    assert result["untouched_holds"] == 407


@pytest.mark.parametrize("drift", ["head", "branch", "registration", "index_flag", "tracked_dirty", "locked"])
def test_live_drift_holds_only_that_target(fleet, drift):
    f, target = fleet, fleet.targets[0]
    if drift == "head":
        git(f, target, "merge", "--ff-only", f.classification_commit)
    elif drift == "branch":
        git(f, target, "checkout", "-qb", "fixture/different")
    elif drift == "registration":
        (Path(f.candidates[0]["source_identity"]["git_dir"]) / "gitdir").write_text(str(f.root / "wrong/.git"))
    elif drift == "index_flag":
        git(f, target, "update-index", "--assume-unchanged", "tracked")
    elif drift == "tracked_dirty":
        (target / "tracked").write_text("uncommitted tracked work")
    else:
        git(f, f.repo, "worktree", "lock", str(target))
    result = run(f)
    assert [o["status"] for o in result["outcomes"]] == ["HOLD", "MOVED", "MOVED", "MOVED"]


def test_configured_filters_never_execute_and_preservation_is_retained(fleet):
    f = fleet
    sentinel = f.root / "FILTER_EXECUTED"
    git(f, f.repo, "config", "filter.evil.clean", "touch " + shlex.quote(str(sentinel)))
    git(f, f.repo, "config", "filter.evil.smudge", "touch " + shlex.quote(str(sentinel)))
    (f.common / "info/attributes").write_text("tracked filter=evil\n")
    for target in f.targets:
        os.utime(target / "tracked", ns=(1_000_000_000, 1_000_000_000))
    # Effective attributes and changed stat data would activate the filter
    # during status; the guard must refuse that probe before reading content.
    before = [apply.tree_manifest(t) for t in f.targets]
    result = run(f)
    assert result["outcome_counts"] == {"HOLD": 4}
    assert not sentinel.exists()
    assert [apply.tree_manifest(t) for t in f.targets] == before


def test_target_hooks_are_disabled_for_preparation_and_boundary_fetch(fleet):
    f = fleet
    hooks = f.root / "hooks"
    hooks.mkdir()
    sentinel = f.root / "HOOK_EXECUTED"
    for name in ("post-merge", "reference-transaction"):
        hook = hooks / name
        hook.write_text("#!/bin/sh\ntouch " + shlex.quote(str(sentinel)) + "\n")
        hook.chmod(0o755)
    git(f, f.repo, "config", "core.hooksPath", str(hooks))
    assert run(f)["outcome_counts"] == {"MOVED": 4}
    assert not sentinel.exists()


def test_fresh_boundary_fetch_detects_remote_advance(fleet, monkeypatch):
    f = fleet
    real_execute = boundary.execute_terminal_mutation_once
    count = 0

    def advance(repo, ident, **kwargs):
        nonlocal count
        count += 1
        if count == 1:
            (f.repo / "new-upstream").write_text("advanced after preparation\n")
            commit(f, "remote advanced before terminal invocation")
            git(f, f.repo, "push", "-q", "origin", "dev")
        return real_execute(repo, ident, **kwargs)

    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", advance)
    result = run(f)
    first = result["outcomes"][0]
    assert first["status"] == "HOLD"
    assert first["boundary"]["fresh_fetch"] is True
    assert first["boundary"]["behind_count"] == 1
    assert first["boundary"]["action_invoked"] is False
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}


@pytest.mark.parametrize("after_move", [False, True])
def test_move_failure_is_incomplete_and_cannot_replay(fleet, monkeypatch, after_move):
    f = fleet
    real_git = apply.git

    def fail_move(root, *args, **kwargs):
        if args[:2] == ("worktree", "move") and args[2] == str(f.targets[0]):
            if after_move:
                real_git(root, *args, **kwargs)
            raise apply.Hold("disposable supported move failure")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(apply, "git", fail_move)
    result = run(f)
    assert result["outcome_counts"] == {"INCOMPLETE": 1, "MOVED": 3}
    first = result["outcomes"][0]
    assert first["boundary"]["authority_consumed"] is True
    assert first["boundary"]["action_invoked"] is True
    receipt = Path(first["destination"]).parent
    assert (receipt / "move-started.json").exists() and (receipt / "before.tar").exists()
    assert Path(first["destination"]).exists() is after_move
    # Reusing this exact API identity cannot invoke a second callback, even
    # when the first failed before Git moved the source directory.
    identity = json.loads((receipt / "terminal-identity.json").read_text())
    with apply.safe_git_environment(network=True):
        replay = boundary.execute_terminal_mutation_once(
            f.repo, identity, terminal_action=lambda: pytest.fail("terminal replay"), log=lambda _: None)
    assert replay["action_invoked"] is False
    # Even relocating the durable local receipt tree cannot mint a second
    # operation; the fixed common-directory intent remains consumed.
    f.operation.rename(f.root / "receipts-preserved-elsewhere")
    with pytest.raises(apply.Hold, match="Existing|ambiguous"):
        run(f)


def test_ambiguous_interruption_blocks_second_preparation(fleet, monkeypatch):
    f = fleet
    real_git = apply.git

    def interrupt(root, *args, **kwargs):
        if args[:2] == ("merge", "--ff-only"):
            raise KeyboardInterrupt("disposable interruption")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(apply, "git", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(f)
    receipt = Path(f.candidates[0]["destination"]).parent
    assert (receipt / "preparation.json").exists()
    assert not (receipt / "outcome.json").exists()
    with pytest.raises(apply.Hold, match="consumed|ambiguous"):
        run(f)


def test_process_probe_detects_target_cwd(fleet):
    f = fleet
    require_system_lsof(f.targets[0], f.lsof.response)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=f.targets[0])
    try:
        with pytest.raises(apply.Hold, match="Open target"):
            f.original_idle(f.candidates[0]["source_identity"])
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_explicit_apply_destination_and_incomplete_exit(fleet, monkeypatch):
    f = fleet
    monkeypatch.chdir(f.repo)
    assert apply.main(cli_args(f) + ["--apply"]) == 2
    assert not f.operation.exists()
    (f.targets[0] / "tracked").write_text("keep dirty work")
    assert apply.main(cli_args(f) + ["--apply", "--operation-root", str(f.operation)]) == 3


def test_plan_output_symlinks_and_hardlinks_are_refused(fleet, monkeypatch):
    f = fleet
    monkeypatch.chdir(f.repo)
    output = f.repo / apply.PLAN_PATH
    saved = f.root / "unrelated.json"
    output.rename(saved)
    output.symlink_to(saved)
    assert apply.main(cli_args(f)) == 2
    output.unlink()
    os.link(saved, output)
    assert apply.main(cli_args(f)) == 2


@pytest.mark.parametrize("status", [dict(active=True, state="completed"),
                                    dict(active=False, state="running"),
                                    dict(state="unknown")])
def test_contradictory_or_uncertain_native_status_holds(fleet, status):
    target = fleet.targets[0]
    bus = target / ".agent_bus/meta"
    bus.mkdir(parents=True)
    (bus / "recovery_status.json").write_text(json.dumps(status))
    with pytest.raises(apply.Hold, match="active or uncertain"):
        apply.native_idle(target, apply.tree_manifest(target))


def test_ignored_collision_is_archived_and_never_overwritten(fleet):
    f = fleet
    (f.repo / "collision").write_text("new tracked upstream file")
    commit(f, "new upstream path collides with ignored evidence")
    git(f, f.repo, "push", "-q", "origin", "dev")
    with (f.common / "info/exclude").open("a") as stream:
        stream.write("\ncollision\n")
    (f.targets[0] / "collision").write_text("private ignored evidence")
    result = run(f)
    assert result["outcome_counts"] == {"INCOMPLETE": 1, "MOVED": 3}
    assert (f.targets[0] / "collision").read_text() == "private ignored evidence"
    receipt = Path(result["outcomes"][0]["destination"]).parent
    with tarfile.open(receipt / "before.tar") as archive:
        assert archive.extractfile("./collision").read() == b"private ignored evidence"


def test_special_unreadable_content_holds_without_blocking_other_targets(fleet):
    f = fleet
    fifo = f.targets[0] / "ignored-fifo"
    os.mkfifo(fifo)
    result = run(f)
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}
    assert "special content" in result["outcomes"][0]["reason"]
    assert fifo.exists()


def test_dirty_state_created_after_binding_is_caught_inside_callback(fleet, monkeypatch):
    f = fleet
    real_execute = boundary.execute_terminal_mutation_once

    def dirty_after_binding(repo, identity, **kwargs):
        if identity["worktree_identity"]["path"] == str(f.targets[0]):
            (f.targets[0] / "tracked").write_text("concurrent WIP must survive")
        return real_execute(repo, identity, **kwargs)

    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", dirty_after_binding)
    result = run(f)
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}
    assert result["outcomes"][0]["boundary"]["action_invoked"] is True
    assert (f.targets[0] / "tracked").read_text() == "concurrent WIP must survive"


def test_existing_api_binding_refusal_is_a_target_hold(fleet, monkeypatch):
    f = fleet
    real_bind = boundary.bind_terminal_target_identity

    def cannot_bind(target, **kwargs):
        if target == f.targets[0]:
            return dict(bound=False, reason="disposable identity capture refusal")
        return real_bind(target, **kwargs)

    monkeypatch.setattr(boundary, "bind_terminal_target_identity", cannot_bind)
    result = run(f)
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}
    assert result["outcomes"][0]["prepared_head"] == f.landed
    assert result["outcomes"][0]["boundary"] is None
    assert f.targets[0].exists()


def test_reconciliation_moves_exact_four_with_original_provenance_and_new_preservation(reconciliation, monkeypatch):
    f = reconciliation
    original_receipts = apply.tree_manifest(f.operation)
    original_stats = {str(p): apply.stable_stat(p.stat()) for p in f.operation.rglob("*")}
    old_claim = f.common / f"rcx_fleet_apply_{apply.WAVE_ID}.json"
    claim_stat, claim_bytes = apply.stable_stat(old_claim.stat()), old_claim.read_bytes()
    (f.targets[2] / "ignored-evidence/new-before-reconciliation").write_bytes(b"new valuable evidence")
    before = [apply.tree_manifest(t) for t in f.targets]
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    invocations, real_execute = [], boundary.execute_terminal_mutation_once

    def observe(repo, identity, *, terminal_action, log):
        assert identity["worktree_identity"]["path"] in {str(t) for t in f.targets}
        assert identity["worktree_identity"]["path"] != str(f.repo)
        assert identity["expected_head"] == f.reconcile_landed

        def locked_move():
            with (f.common / "rcx_primary_worktree_sync.lock").open("rb") as stream:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return terminal_action()

        result = real_execute(repo, identity, terminal_action=locked_move, log=log)
        invocations.append(result)
        return result

    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", observe)
    result = run_reconciliation(f)
    assert result["outcome_counts"] == {"MOVED": 4}, result
    assert result["wave_id"] == apply.RECONCILE_WAVE_ID
    assert result["untouched_holds"] == 407 and result["fleet_clean"] is False
    assert len(invocations) == 4
    for index, (outcome, prior, invocation) in enumerate(zip(result["outcomes"], before, invocations)):
        assert invocation["fresh_fetch"] is True and invocation["behind_count"] == 0
        assert invocation["authority_consumed"] is True and invocation["action_succeeded"] is True
        assert outcome["source_identity"] == f.candidates[index]["source_identity"]
        assert outcome["source_identity"]["HEAD"] == f.original
        starting = f.landed if index == 2 else f.original
        assert outcome["action_time_head"] == starting
        assert outcome["prepared_head"] == f.reconcile_landed
        dest = Path(outcome["destination"])
        receipt = dest.parent
        assert json.loads((receipt / "before.json").read_bytes()) == prior
        assert (dest / "ignored-evidence/private.bin").read_bytes() == b"\x00private evidence\xff\n"
        assert (dest / "tracked").read_text() == "reconciliation tracked revision\n"
        assert os.readlink(dest / "ignored-evidence/dangling") == "missing-symlink-destination"
        assert git(f, dest, "bundle", "list-heads", str(receipt / "history.bundle")) == (
            starting + " " + outcome["source_identity"]["branch"])
        preparation = json.loads((receipt / "preparation.json").read_bytes())
        assert preparation["original"]["HEAD"] == f.original and preparation["action_time_head"] == starting
        assert len(outcome["process_checks"]) == 4
        assert all(d["returncode"] == 1 and d["stdout"] == d["stderr"] == ""
                   for d in outcome["process_checks"])
        assert not f.targets[index].exists()
    assert (Path(result["outcomes"][2]["destination"]) /
            "ignored-evidence/new-before-reconciliation").read_bytes() == b"new valuable evidence"
    assert apply.tree_manifest(f.operation) == original_receipts
    assert {str(p): apply.stable_stat(p.stat()) for p in f.operation.rglob("*")} == original_stats
    assert old_claim.read_bytes() == claim_bytes and apply.stable_stat(old_claim.stat()) == claim_stat
    with pytest.raises(apply.Hold, match="consumed|ambiguous"):
        run(f)
    with pytest.raises(apply.Hold, match="consumed|ambiguous"):
        run_reconciliation(f)
    f.reconcile_operation.rename(f.root / "new-receipts-preserved-elsewhere")
    with pytest.raises(apply.Hold, match="Existing|ambiguous"):
        run_reconciliation(f)


def test_reconciliation_planning_needs_no_local_receipts_or_live_target_reads(fleet, monkeypatch):
    f = fleet
    monkeypatch.setattr(apply, "R1_MERGE", f.landed)
    monkeypatch.setitem(apply.R1_RECEIPT_HASHES, "plan.json", apply.digest(apply.encoded(f.plan)))
    monkeypatch.setattr(apply, "read_r1_receipts", lambda *_: pytest.fail("planning read local R1 receipts"))
    monkeypatch.setattr(apply, "inspect_target", lambda *a, **k: pytest.fail("planning inspected a target"))
    before = [apply.tree_manifest(t) for t in f.targets] + [apply.tree_manifest(f.common)]
    monkeypatch.chdir(f.repo)
    assert apply.main(reconciliation_args(f)) == 0
    output = f.repo / apply.RECONCILE_PLAN_PATH
    raw = output.read_bytes()
    assert apply.main(reconciliation_args(f)) == 0 and output.read_bytes() == raw
    plan = json.loads(raw)
    assert plan["mutation_authorized"] is False and plan["conditional_candidates"] == 4
    assert plan["r1_authority"]["metadata_sha256"] == apply.R1_RECEIPT_HASHES
    candidates = [e for e in plan["entries"] if e["action"] != "UNTOUCHED_HOLD"]
    assert [e["source_index"] for e in candidates] == [159, 163, 292, 305]
    assert all(e == f.plan["entries"][e["source_index"]]
               for e in plan["entries"] if e["action"] == "UNTOUCHED_HOLD")
    assert " --reconcile-r1 " in plan["postmerge_command"]
    assert plan["operation_root"] == str(f.reconcile_operation)
    assert [apply.tree_manifest(t) for t in f.targets] + [apply.tree_manifest(f.common)] == before
    assert not f.operation.exists() and not f.reconcile_operation.exists()
    assert (f.repo / apply.PLAN_PATH).read_bytes() == apply.encoded(f.plan)
    output.write_bytes(b"unrelated output\n")
    assert apply.main(reconciliation_args(f)) == 2
    assert output.read_bytes() == b"unrelated output\n"


@pytest.mark.parametrize("name", tuple(apply.R1_RECEIPT_HASHES))
def test_changed_pinned_r1_receipt_stops_before_followup_claim(reconciliation, name):
    f = reconciliation
    path = f.operation / name
    path.write_bytes(path.read_bytes() + b"\n")
    before = [apply.tree_manifest(t) for t in f.targets]
    with pytest.raises(apply.Hold, match="R1 receipt SHA-256 changed"):
        run_reconciliation(f)
    assert not f.reconcile_operation.exists()
    assert not (f.common / f"rcx_fleet_apply_{apply.RECONCILE_WAVE_ID}.json").exists()
    assert [apply.tree_manifest(t) for t in f.targets] == before


@pytest.mark.parametrize("index", (159, 163, 292, 305))
def test_nonnull_old_boundary_is_never_reconciled(reconciliation, monkeypatch, index):
    f = reconciliation
    path = f.operation / str(index) / "outcome.json"
    value = json.loads(path.read_bytes())
    value["boundary"] = {"action_invoked": True}
    path.write_bytes(apply.encoded(value))
    # Even a re-pinned contradictory packet cannot make an old callback safe.
    land_reconciliation(f, monkeypatch)
    with pytest.raises(apply.Hold, match="no-terminal-action"):
        run_reconciliation(f)
    assert not f.reconcile_operation.exists()


@pytest.mark.parametrize("relative", ("159/preparation.json", "163/terminal-identity.json",
                                      "292/move-started.json", "305/worktree"))
def test_prior_stage_or_destination_refuses_followup(reconciliation, relative):
    f = reconciliation
    path = f.operation / relative
    if path.name == "worktree":
        path.mkdir()
    else:
        path.write_bytes(b"{}\n")
    with pytest.raises(apply.Hold, match="stages changed|terminal action"):
        run_reconciliation(f)
    assert not f.reconcile_operation.exists()


@pytest.mark.parametrize("name,field", (("292/preparation.json", "prepared_head"),
                                       ("292/outcome.json", "prepared_head"),
                                       ("summary.json", "untouched_holds")))
def test_contradictory_receipt_semantics_hold_even_when_repinned(reconciliation, monkeypatch, name, field):
    f = reconciliation
    path = f.operation / name
    value = json.loads(path.read_bytes())
    value[field] = f.original if field == "prepared_head" else 406
    path.write_bytes(apply.encoded(value))
    land_reconciliation(f, monkeypatch)
    with pytest.raises(apply.Hold, match="contradicts"):
        run_reconciliation(f)
    assert not f.reconcile_operation.exists()


@pytest.mark.parametrize("name", ("before.tar", "gitdir-before.tar", "history.bundle"))
def test_corrupt_r1_preservation_stops_before_adopting_prepared_target(reconciliation, name):
    f = reconciliation
    path = f.operation / "292" / name
    raw = path.read_bytes()
    if name == "before.tar":
        raw = raw.replace(b"original tracked evidence", b"CORRUPT! tracked evidence", 1)
    elif name == "gitdir-before.tar":
        raw = raw.replace(b"original fetch evidence", b"CORRUPT! fetch evidence", 1)
    else:
        raw += b"changed history"
    assert raw != path.read_bytes()
    path.write_bytes(raw)
    with pytest.raises(apply.Hold, match="archive|bundle"):
        run_reconciliation(f)
    assert not f.reconcile_operation.exists()


def test_missing_r1_evidence_and_changed_common_claim_refuse_apply(reconciliation):
    f = reconciliation
    path = f.common / f"rcx_fleet_apply_{apply.WAVE_ID}.json"
    raw = path.read_bytes()
    path.write_bytes(raw + b"\n")
    with pytest.raises(apply.Hold, match="claim changed"):
        run_reconciliation(f)
    path.write_bytes(raw)
    (f.operation / "292/before.tar").unlink()
    with pytest.raises(apply.Hold, match="stages changed"):
        run_reconciliation(f)
    assert not f.reconcile_operation.exists()


@pytest.mark.parametrize("drift", ("prepared_head", "original_head", "transition", "ignored_evidence"))
def test_r1_action_time_drift_holds_only_the_affected_identity(reconciliation, drift):
    f = reconciliation
    affected = 0 if drift == "original_head" else 2
    target = f.targets[affected]
    if drift in ("prepared_head", "original_head"):
        git(f, target, "merge", "--ff-only", f.reconcile_landed)
    elif drift == "transition":
        (Path(f.candidates[2]["source_identity"]["git_dir"]) / "ORIG_HEAD").write_text(f.classification_commit)
    else:
        (target / "ignored-evidence/private.bin").write_bytes(b"changed original evidence")
    before = apply.tree_manifest(target)
    result = run_reconciliation(f)
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}, result
    assert result["outcomes"][affected]["status"] == "HOLD"
    assert apply.tree_manifest(target) == before
    assert not (Path(result["outcomes"][affected]["destination"]).parent / "preparation.json").exists()


@pytest.fixture
def native_evidence():
    with tempfile.TemporaryDirectory(prefix="rcx-native-idle-", dir="/tmp") as directory:
        target = Path(directory).resolve()
        bus = target / ".agent_bus/recovery"
        bus.mkdir(parents=True)
        yield target, bus / "recovery_status.json"


@pytest.mark.parametrize("state", ("tier3_exhausted", "tier3_short_circuited"))
def test_observed_finished_recovery_is_accepted_only_in_reconciliation(native_evidence, state):
    target, status = native_evidence
    status.write_bytes(apply.encoded(finished_recovery(state)))
    before = apply.tree_manifest(target)
    apply.native_idle(target, before, reconcile_r1=True)
    with pytest.raises(apply.Hold, match="active or uncertain"):
        apply.native_idle(target, before)
    assert apply.tree_manifest(target) == before


@pytest.mark.parametrize("change", (
    dict(active=True), dict(active=None), dict(finished_at=None), dict(finished_at=""),
    dict(finished_at="2026-08-22T11:07:15"), dict(status="running"), dict(state="tier3_error"),
    dict(recovered=True), dict(exhausted=False), dict(current_command="still working"),
    dict(child_pid=os.getpid()), dict(owner_pid=os.getpid()),
))
def test_incoherent_finish_or_live_ownership_stays_hold(native_evidence, change):
    target, status = native_evidence
    value = finished_recovery("tier3_exhausted")
    value.update(change)
    status.write_bytes(apply.encoded(value))
    with pytest.raises(apply.Hold):
        apply.native_idle(target, apply.tree_manifest(target), reconcile_r1=True)


def test_finished_record_does_not_override_a_held_native_lock(native_evidence):
    target, status = native_evidence
    status.write_bytes(apply.encoded(finished_recovery("tier3_short_circuited")))
    with (status.parent / "bridge.lock").open("wb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(apply.Hold, match="lock is active"):
            apply.native_idle(target, apply.tree_manifest(target), reconcile_r1=True)


@pytest.mark.parametrize("value", (dict(active=False), dict(active=False, state="completed", status="running")))
def test_reconciliation_holds_missing_or_conflicting_native_state(native_evidence, value):
    target, status = native_evidence
    status.write_bytes(apply.encoded(value))
    with pytest.raises(apply.Hold, match="active or uncertain"):
        apply.native_idle(target, apply.tree_manifest(target), reconcile_r1=True)


def test_saved_pytest_bus_is_preserved_without_becoming_native_owner(native_evidence):
    target, status = native_evidence
    status.write_bytes(apply.encoded(finished_recovery("tier3_exhausted")))
    saved = target / ".scratch/phase-b/tmp/pytest-4/repo/.agent_bus-test/recovery/recovery_status.json"
    saved.parent.mkdir(parents=True)
    saved.write_text('{"active":true,"wave_id":"saved-fixture"}')
    before = apply.tree_manifest(target)
    apply.native_idle(target, before, reconcile_r1=True)
    assert apply.tree_manifest(target) == before


@pytest.mark.parametrize("lock_name, holder", (
    ("bridge.lock", "bridge_supervisor"), ("meta_bridge.lock", "meta_bridge_supervisor"),
))
def test_available_lock_reconciles_exact_dead_native_metadata(native_evidence, lock_name, holder):
    target, status = native_evidence
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    lock = status.parent.parent / lock_name
    lock.write_bytes(apply.encoded(dict(pid=child.pid, holder=holder,
        acquired_at_utc="2026-07-22T03:30:03.376325+00:00", lock_path=str(lock))))
    before = apply.tree_manifest(target)
    apply.native_idle(target, before, reconcile_r1=True)
    with pytest.raises(apply.Hold, match="metadata remains ambiguous or live"):
        apply.native_idle(target, before)
    assert apply.tree_manifest(target) == before


@pytest.mark.parametrize("change, reason", (
    (dict(acquired_at_utc=None), "timestamp"),
    (dict(acquired_at_utc=123), "timestamp"),
    (dict(acquired_at_utc=False), "timestamp"),
    (dict(acquired_at_utc=[]), "timestamp"),
    (dict(acquired_at_utc={}), "timestamp"),
    (dict(acquired_at_utc=""), "timestamp"),
    (dict(acquired_at_utc="not-a-timestamp"), "timestamp"),
    (dict(acquired_at_utc="2026-07-22T03:30:03"), "timestamp"),
    (dict(holder=[]), "metadata"),
    (dict(holder={}), "metadata"),
    (dict(lock_path=None), "metadata"),
    (dict(pid=True), "metadata"),
    (dict(pid=os.getpid()), "metadata"),
))
def test_malformed_stale_lock_metadata_holds_without_changing_evidence(native_evidence, change, reason):
    target, status = native_evidence
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    lock = status.parent.parent / "bridge.lock"
    value = dict(pid=child.pid, holder="bridge_supervisor",
                 acquired_at_utc="2026-07-22T03:30:03.376325+00:00", lock_path=str(lock))
    value.update(change)
    lock.write_bytes(apply.encoded(value))
    before = apply.tree_manifest(target)
    with pytest.raises(apply.Hold, match="Native owner lock " + reason):
        apply.native_idle(target, before, reconcile_r1=True)
    assert apply.tree_manifest(target) == before


@pytest.mark.parametrize("raw", (b'{"pid":', b"\xff", b"[]", b"null"))
def test_malformed_stale_lock_document_is_a_hold(native_evidence, raw):
    target, status = native_evidence
    lock = status.parent.parent / "bridge.lock"
    lock.write_bytes(raw)
    before = apply.tree_manifest(target)
    with pytest.raises(apply.Hold, match="Native owner lock metadata"):
        apply.native_idle(target, before, reconcile_r1=True)
    assert apply.tree_manifest(target) == before


@pytest.mark.parametrize("mode, trusted, allowed", [("r", True, True), ("w", True, False),
                                                    ("cwd", True, False), ("r", False, False)])
def test_real_open_descriptors_distinguish_readers_writers_and_cwd(native_evidence, monkeypatch, mode, trusted, allowed):
    target, _ = native_evidence
    require_system_lsof(target)
    source = target / "content.bin"
    source.write_bytes(b"stable captured bytes")
    code = ("import os,sys; p=sys.stdin.readline().strip(); m=sys.argv[1]; "
            "fd=os.chdir(p) if m=='cwd' else os.open(p,os.O_RDONLY if m=='r' else os.O_WRONLY); "
            "print('ready',flush=True); sys.stdin.read()")
    child = subprocess.Popen([sys.executable, "-c", code, mode], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        child.stdin.write(str(target if mode == "cwd" else source) + "\n")
        child.stdin.flush()
        assert child.stdout.readline().strip() == "ready"
        # Simulate only OS executable identity; descriptor/access/inode/device
        # discovery and byte verification use the real kernel and filesystem.
        monkeypatch.setattr(apply, "_indexer_executable", lambda pid: trusted and pid == child.pid)
        ident = dict(path=str(target), git_dir=None, branch="")
        if allowed:
            try:
                result = apply.process_idle(ident)
            except apply.Hold as exc:
                pytest.fail(json.dumps(exc.diagnostic))
            readers = result["verified_read_only_indexers"]
            assert readers[0]["inode"] == source.stat().st_ino
            assert readers[0]["sha256"] == apply.file_hash(source)
        else:
            with pytest.raises(apply.Hold):
                apply.process_idle(ident)
        assert source.read_bytes() == b"stable captured bytes"
    finally:
        child.terminate()
        child.wait(timeout=10)
        child.stdin.close()
        child.stdout.close()


# process_idle decides from this one observation of every process's pid,
# parent, start time and command. ps lists itself in it, and every other
# process_idle probe running then. Each probe runs ps under a name giving the
# pid of the process that started it.
def probe_argv(starter: int) -> list[str]:
    """The argv of the probe a process_idle call in process `starter` runs ps with."""
    return [f"rcx-process-idle-probe-{starter}", "-A", "-ww", "-o", "pid=,ppid=,lstart=,command="]


# This process's probe. The decision reads a row showing exactly the probe argv
# that names its own parent as the probe every call always ran, and every other
# row as ps rendered it.
PROCESS_PROBE = probe_argv(os.getpid())
DECISION_PROBE_TEXT = "ps -A -ww -o pid=,command="
EMULATED_PROBE_PID = 31337


def read_before(row: dict) -> str:
    """What the decision probe showed for an observed row: a probe showed DECISION_PROBE_TEXT."""
    return DECISION_PROBE_TEXT if row["command"] == " ".join(probe_argv(row["ppid"])) else row["command"]


def rendered_observation(entries) -> bytes:
    """An observation of entries, rendered as macOS ps renders the probe's columns.

    Entries are (pid, ppid, lstart, command), or a str row emitted verbatim.
    """
    lines = []
    for entry in entries:
        if isinstance(entry, str):
            lines.append(os.fsencode(entry))
        else:
            pid, ppid, started, command = entry
            lines.append(os.fsencode(f"{pid:>5} {ppid:>5} {started:<28} {command}"))
    return b"".join(line + b"\n" for line in lines)


def observed_rows(stdout: bytes) -> dict:
    """A real probe observation, read independently: each process's row by pid.

    Every line is one process's pid, parent, start time and command columns.
    """
    lines = stdout.split(b"\n")
    assert lines and lines.pop() == b""
    rows = {}
    for line in lines:
        fields = os.fsdecode(line).strip().split(None, 7)
        assert len(fields) == 8, fields
        rows[int(fields[0])] = dict(pid=int(fields[0]), ppid=int(fields[1]), started=" ".join(fields[2:7]),
                                    command=fields[7])
    return rows


def caller_only_observation() -> bytes:
    """process_idle's observation of a host on which only its caller runs."""
    return rendered_observation([(os.getpid(), 1, "Sat Nov 28 02:00:00 2026", "test")])


class AnsweredProbe:
    """process_idle's ps probe, answered by a script instead of the host."""

    def __init__(self, answer, record, pid):
        self.args, self.pid, self.returncode = list(PROCESS_PROBE), pid, None
        self.answer, self.record = answer, record

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def communicate(self, timeout=None):
        self.record(timeout)
        self.returncode, stdout, stderr = self.answer()
        return stdout, stderr

    def kill(self):
        pass  # Nothing was started.


def answer_probe(monkeypatch, answer, calls=None, *, pid=EMULATED_PROBE_PID):
    """Answer process_idle's ps probe with answer(); start every other process for real.

    answer() returns (returncode, stdout, stderr). The answered probe has PID
    pid. Each probe's Popen arguments and communicate timeout go to calls.
    """
    real_popen = subprocess.Popen

    def popen(args, *positional, **kwargs):
        if args != PROCESS_PROBE:
            return real_popen(args, *positional, **kwargs)
        assert not positional, positional

        def record(timeout):
            if calls is not None:
                calls.append(dict(kwargs, command=list(args), timeout=timeout))
        return AnsweredProbe(answer, record, pid)

    monkeypatch.setattr(apply.subprocess, "Popen", popen)


def emulate_ps(monkeypatch, table, calls):
    """Answer process_idle's probe over `table`, rendering its columns as macOS does.

    Entries are as rendered_observation takes them. The probe also lists its
    own invocation, a child of the caller under the probe's own PID, as the
    real one does. Only that probe and lsof are answered; lsof finds nothing
    open, and the probe never runs through subprocess.run.
    """
    def observe():
        return 0, rendered_observation([*table, (EMULATED_PROBE_PID, os.getpid(), "Sat Nov 28 02:00:00 2026",
                                                 " ".join(PROCESS_PROBE))]), b""

    def run(command, **kwargs):
        calls.append(dict(kwargs, command=command))
        assert command[0] == "lsof", command
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")

    answer_probe(monkeypatch, observe, calls)
    monkeypatch.setattr(apply.subprocess, "run", run)


def record_real_probe(monkeypatch, observations, *, after=None, started=None):
    """Run process_idle's probe for real, keeping its PID and whole observation.

    started(pid), if given, runs as soon as the probe has started; after(), as
    soon as its observation is complete.
    """
    real_popen = subprocess.Popen

    class RecordedProbe(real_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if started is not None:
                started(self.pid)

        def communicate(self, *args, **kwargs):
            stdout, stderr = super().communicate(*args, **kwargs)
            observations.append(dict(command=list(self.args), pid=self.pid, stdout=stdout))
            if after is not None:
                after()
            return stdout, stderr

    def popen(args, *positional, **kwargs):
        return (RecordedProbe if args == PROCESS_PROBE else real_popen)(args, *positional, **kwargs)

    monkeypatch.setattr(apply.subprocess, "Popen", popen)


def _observed_process(pid):
    """Independent OS identity in the C time format the hold diagnostic records."""
    fields = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "pid=,ppid=,lstart=,command="],
        capture_output=True, text=True, check=True, timeout=10,
        env=os.environ | {"LC_ALL": "C"}).stdout.strip().split(None, 7)
    assert len(fields) == 8 and int(fields[0]) == pid, fields
    return dict(pid=pid, ppid=int(fields[1]), started=" ".join(fields[2:7]), command=fields[7])


def holder_end_report(process):
    """How a real holder that failed its readiness check ended: its returncode and stderr.

    A holder still running is killed first. Either way it is reaped here, so the
    failed assertion carries what the holder itself reported, on every platform.
    """
    running = process.poll() is None
    if running:
        process.kill()
    _, stderr = process.communicate(timeout=10)
    return (f"holder {'was still running, so it was killed' if running else 'had exited'}: "
            f"returncode {process.returncode}, stderr {stderr!r}")


@pytest.mark.parametrize("returncode", (0, 1))
@pytest.mark.parametrize("shape,allowed", (
    ("complete_reader", True), ("complete_readers", True),
    ("trailing_pid", False), ("unterminated_pid", False),
    ("trailing_process", False), ("unterminated_command", False),
    ("leading_process_without_descriptor", False),
    ("intermediate_process_without_descriptor", False),
    ("trailing_descriptor", False), ("unterminated_descriptor", False),
    ("missing_access", False), ("missing_type", False),
    ("missing_device", False), ("missing_inode", False), ("missing_path", False),
    ("orphan_command", False), ("missing_command", False),
    ("duplicate_command", False), ("unknown_field", False),
    ("writer", False), ("cwd", False), ("unknown_reader", False),
))
def test_indexing_exception_requires_complete_lsof_records(native_evidence, monkeypatch,
                                                          returncode, shape, allowed):
    target, _ = native_evidence
    source = target / "content.bin"
    source.write_bytes(b"stable captured bytes\x00\xff")
    before = apply.tree_manifest(target)
    info = source.stat()

    def record(pid, *, command="mdworker_shared", fd="4", access="r", kind="REG", path=source):
        return (f"p{pid}\nc{command}\nf{fd}\na{access}\nt{kind}\n"
                f"D{info.st_dev:x}\ni{info.st_ino}\nn{path}\n").encode()

    first, second = record(12345), record(23456)
    incomplete_process = b"p43434\ncunknown\n"
    output = {
        "complete_reader": first,
        "complete_readers": first + second,
        "trailing_pid": first + b"p43434\n",
        "unterminated_pid": first + b"p43434",
        "trailing_process": first + incomplete_process,
        "unterminated_command": first + incomplete_process.rstrip(b"\n"),
        "leading_process_without_descriptor": incomplete_process + first,
        "intermediate_process_without_descriptor": first + incomplete_process + second,
        "trailing_descriptor": first + incomplete_process + b"f5\n",
        "unterminated_descriptor": first + second.rstrip(b"\n"),
        "orphan_command": b"cunknown\n" + first,
        "missing_command": first + second.replace(b"cmdworker_shared\n", b""),
        "duplicate_command": first + second.replace(b"cmdworker_shared\n", b"cmdworker_shared\ncunknown\n"),
        "unknown_field": first + b"?unresolved\n",
        "writer": first + record(23456, access="w"),
        "cwd": first + record(23456, fd="cwd", access=" ", kind="DIR", path=target),
        "unknown_reader": first + record(43434, command="unknown"),
    }
    for name, key in (("access", b"a"), ("type", b"t"), ("device", b"D"),
                      ("inode", b"i"), ("path", b"n")):
        output["missing_" + name] = first + b"".join(
            field for field in second.splitlines(keepends=True) if not field.startswith(key))
    stdout = output[shape]

    def probe(command, **kwargs):
        assert command == ["lsof", "-nP", "+D", str(target), "-FpcfatDin"]
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=b"")

    answer_probe(monkeypatch, lambda: (0, caller_only_observation(), b""))
    monkeypatch.setattr(apply.subprocess, "run", probe)
    monkeypatch.setattr(apply, "_indexer_executable", lambda pid: pid in {12345, 23456})
    ident = dict(path=str(target), git_dir=None, branch="")
    if allowed:
        diagnostic = apply.process_idle(ident)
        readers = diagnostic["verified_read_only_indexers"]
        assert [reader["pid"] for reader in readers] == (
            [12345, 23456] if shape == "complete_readers" else [12345])
        assert all(reader["inode"] == info.st_ino and reader["device"] == info.st_dev
                   and reader["sha256"] == apply.file_hash(source) for reader in readers)
    else:
        with pytest.raises(apply.Hold, match="uncertain lsof") as raised:
            apply.process_idle(ident)
        diagnostic = raised.value.diagnostic
        assert "verified_read_only_indexers" not in diagnostic
    assert diagnostic["returncode"] == returncode
    assert diagnostic["stdout"] == stdout.decode() and diagnostic["stderr"] == ""
    assert apply.tree_manifest(target) == before


def test_actual_later_success_recovery_schema_is_historical(native_evidence):
    target, status = native_evidence
    value = finished_recovery("tier3_exhausted")
    value.update(state="resolved_by_later_success", outcome="cleared", recovered=True,
                 exhausted=False, last_action="later_success")
    status.write_bytes(apply.encoded(value))
    before = apply.tree_manifest(target)
    apply.native_idle(target, before, reconcile_r1=True)
    assert apply.tree_manifest(target) == before


@pytest.mark.parametrize("returncode,stdout,stderr", (
    (0, b"p123\nnopen-file\n", b""), (1, b"", b"lsof: warning: cannot stat"),
    (1, b"unresolved handle", b""), (2, b"", b""), (1, b"", b""),
))
def test_lsof_requires_clear_fresh_evidence_and_retains_diagnostics(native_evidence, monkeypatch,
                                                                 returncode, stdout, stderr):
    target, _ = native_evidence
    ident = dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/fixture")
    calls = []

    def probe(command, **kwargs):
        calls.append(command)
        assert command == ["lsof", "-nP", "+D", str(target), "-FpcfatDin"]
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    answer_probe(monkeypatch, lambda: (0, caller_only_observation(), b""))
    monkeypatch.setattr(apply.subprocess, "run", probe)
    if (returncode, stdout, stderr) == (1, b"", b""):
        diagnostic = apply.process_idle(ident)
    else:
        with pytest.raises(apply.Hold, match="uncertain lsof") as raised:
            apply.process_idle(ident)
        diagnostic = raised.value.diagnostic
    assert diagnostic["returncode"] == returncode
    assert diagnostic["stdout"] == stdout.decode() and diagnostic["stderr"] == stderr.decode()
    assert diagnostic["command"] == calls[-1] and diagnostic["observed_at"]


def test_lsof_timeout_retains_partial_evidence(native_evidence, monkeypatch):
    target, _ = native_evidence

    def probe(command, **kwargs):
        assert command[0] == "lsof", command
        raise subprocess.TimeoutExpired(command, 30, output=b"p123", stderr=b"unresolved")

    answer_probe(monkeypatch, lambda: (0, caller_only_observation(), b""))
    monkeypatch.setattr(apply.subprocess, "run", probe)
    with pytest.raises(apply.Hold, match="uncertain lsof") as raised:
        apply.process_idle(dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/fixture"))
    assert raised.value.diagnostic["returncode"] is None
    assert raised.value.diagnostic["stdout"] == "p123" and raised.value.diagnostic["stderr"] == "unresolved"


def test_command_line_hold_lists_each_real_matching_process_but_not_its_caller(native_evidence, tmp_path):
    target, _ = native_evidence
    git_dir = tmp_path / "admin"
    branch = "fixture-hold-" + apply.digest(os.fsencode(tmp_path))[:12]
    arguments = dict(path=str(target / "live.log"), git_dir=str(git_dir), branch=branch,
                     unrelated=str(tmp_path / "elsewhere.log"))
    sleep = shutil.which("sleep")
    assert sleep
    # Each child is itself the long-lived process and names one identity value
    # in its own argv, so killing and waiting for it reaps all this test starts.
    children = {name: subprocess.Popen([value, "60"], executable=sleep, stderr=subprocess.PIPE)
                for name, value in arguments.items()}
    caller_program = (
        "import json,os,subprocess,sys; sys.path.insert(0,sys.argv[4]); import workingrcx_fleet_apply as a\n"
        "own=subprocess.run(['ps','-ww','-p',str(os.getpid()),'-o','command='],capture_output=True,text=True).stdout\n"
        "try:\n"
        "    a.process_idle(dict(path=sys.argv[1],git_dir=sys.argv[2],branch='refs/heads/'+sys.argv[3])); held=None\n"
        "except a.Hold as exc:\n"
        "    held=dict(reason=str(exc),diagnostic=exc.diagnostic)\n"
        "print(json.dumps(dict(pid=os.getpid(),own_command=own,held=held)))\n")
    try:
        for name, child in children.items():
            # Wait for the exec'd argv, never the pre-exec forked image.
            expected = arguments[name] + " 60"
            deadline = time.monotonic() + 10
            while _observed_process(child.pid)["command"] != expected:
                assert time.monotonic() < deadline and child.poll() is None, f"{name}: {holder_end_report(child)}"
                time.sleep(0.05)
        parents = subprocess.run(["ps", "-A", "-o", "ppid="], capture_output=True, text=True,
                                 check=True, timeout=10).stdout.split()
        assert not {int(ppid) for ppid in parents} & {child.pid for child in children.values()}
        caller = subprocess.run([sys.executable, "-B", "-c", caller_program, str(target), str(git_dir),
                                 branch, str(REPO_ROOT / "mu/tools/executors")],
                                capture_output=True, text=True, timeout=60,
                                env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1"})
        assert caller.returncode == 0, caller.stderr
        result = json.loads(caller.stdout)
        # The caller's own command line names all three values, yet stays excluded.
        assert all(value in result["own_command"] for value in (str(target), str(git_dir), branch))
        assert result["held"]["reason"] == "Active process references target identity"
        diagnostic = result["held"]["diagnostic"]
        matched = dict(path=dict(path=str(target)), git_dir=dict(git_dir=str(git_dir)),
                       branch=dict(branch=branch))
        assert {p["pid"]: p for p in diagnostic["processes"]} == {
            children[name].pid: dict(_observed_process(children[name].pid), matched=matched[name])
            for name in matched}
        assert all(p["ppid"] == os.getpid() for p in diagnostic["processes"])
        assert diagnostic["excluded_pid"] == result["pid"]
        assert result["pid"] not in {p["pid"] for p in diagnostic["processes"]}
        assert diagnostic["probe"] == "ps" and diagnostic["unparsed_rows"] == []
        # The caller's probe ran ps under the name of the caller that started it.
        assert diagnostic["command"] == probe_argv(result["pid"])
        assert datetime.fromisoformat(diagnostic["observed_at"]).tzinfo is not None
        # Each identity is its row in the observation that decided the hold;
        # no later observation is consulted.
        assert "detail_probe" not in diagnostic
    finally:
        for child in children.values():
            child.kill()
            child.communicate(timeout=10)
    # Nothing this test started outlives it.
    survivors = subprocess.run(["ps", "-A", "-ww", "-o", "command="], capture_output=True, text=True,
                               check=True, timeout=10).stdout.splitlines()
    assert not [row for row in survivors if any(value in row for value in arguments.values())]


def test_command_line_hold_keeps_the_identity_of_a_holder_that_exits_right_after(native_evidence, monkeypatch):
    target, _ = native_evidence
    value = str(target / "racing.log")
    sleep = shutil.which("sleep")
    assert sleep
    # A leaf whose own argv names the target, so killing it reaps all this starts.
    child = subprocess.Popen([value, "60"], executable=sleep, stderr=subprocess.PIPE)
    real_run, observations, later = subprocess.run, [], []

    def holder_exits():
        # The holder exits as soon as it has been observed, before the hold
        # is described, so no later observation could still list it.
        child.kill()
        child.wait(timeout=10)

    def run(command, **kwargs):
        if command[:1] == ["ps"]:
            later.append(command)
        return real_run(command, **kwargs)

    try:
        deadline = time.monotonic() + 10
        while _observed_process(child.pid)["command"] != value + " 60":
            # Wait for the exec'd argv, never the pre-exec forked image.
            assert time.monotonic() < deadline and child.poll() is None, holder_end_report(child)
            time.sleep(0.05)
        expected = _observed_process(child.pid)
        record_real_probe(monkeypatch, observations, after=holder_exits)
        monkeypatch.setattr(apply.subprocess, "run", run)
        with pytest.raises(apply.Hold, match="^Active process references target identity$") as raised:
            apply.process_idle(dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/dev"))
        diagnostic = raised.value.diagnostic
        # The exited holder is listed with its whole identity, as it was observed.
        listed = {p["pid"]: p for p in diagnostic["processes"]}
        assert listed[child.pid] == dict(expected, matched=dict(path=str(target)))
        assert all(p["ppid"] is not None and p["started"] is not None for p in listed.values())
        assert child.returncode is not None and [o["command"] for o in observations] == [PROCESS_PROBE]
        assert later == [] and "detail_probe" not in diagnostic  # ps was never asked again.
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)


@pytest.mark.parametrize("case", ("listed", "malformed-after-match", "malformed-first",
                                  "unparsable-start-after-match", "unparsable-start-first", "lc-all", "clear"))
def test_command_line_hold_identifies_each_match_from_its_one_observation(native_evidence, monkeypatch, case):
    target, _ = native_evidence
    own = os.getpid()
    tail = (101, 7, "Fri Nov 27 22:34:45 2026", f"tail -n 0 -f {target}/live.log")
    admin = (103, 8, "Fri Nov  6 09:04:05 2026", f"git -C {target}-admin status")
    table = [(own, 5, "Fri Nov 27 22:30:00 2026", f"python3 caller names {target}"), tail,
             (102, 1, "Fri Nov 27 22:34:45 2026", "unrelated process"), admin]
    # The unparsable-start row is eight fields once split and names the target,
    # but its start time is no C-locale lstart, so it is never realigned into a command.
    raw = ("continuation without a pid" if case.startswith("malformed")
           else f"  104     9 - tail -n 0 -f {target}/live.log")
    if case == "clear":
        table = [table[0], table[2]]
    elif case.endswith(("-first", "-after-match")):
        table.insert(0 if case.endswith("-first") else 2, raw)
    monkeypatch.delenv("LC_ALL", raising=False)
    if case == "lc-all":
        monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    calls = []
    emulate_ps(monkeypatch, table, calls)
    ident = dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/dev")
    # Only the start-time format is fixed; the rendering locale (LC_CTYPE) stays inherited.
    inherited = {k: v for k, v in os.environ.items() if k != "LC_ALL"}
    if case == "lc-all":
        inherited |= dict.fromkeys(("LC_COLLATE", "LC_CTYPE", "LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC"),
                                   "en_US.UTF-8")
    # The probe is ps, found on PATH as before, and captures both outputs within
    # the same 30 s as before.
    observation = dict(command=PROCESS_PROBE, executable="ps", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=30, env=inherited | {"LC_TIME": "C"})
    if case == "clear":
        assert apply.process_idle(ident)["probe"] == "lsof"
        assert calls[0] == observation and [call["command"][0] for call in calls] == [PROCESS_PROBE[0], "lsof"]
        return
    with pytest.raises(apply.Hold) as raised:
        apply.process_idle(ident)
    # One observation decides and describes the hold: ps is never asked again.
    assert calls == [observation]
    if case.endswith("-first"):
        # A row the decision cannot read, before any match, is malformed evidence.
        assert str(raised.value) == "Process evidence malformed" and raised.value.diagnostic is None
        return
    assert str(raised.value) == "Active process references target identity"
    diagnostic = raised.value.diagnostic
    # The caller's own row names the target and stays excluded. Each listed
    # process has its whole identity from that one observation.
    assert diagnostic == dict(
        probe="ps", command=PROCESS_PROBE, observed_at=diagnostic["observed_at"], excluded_pid=own,
        processes=[dict(pid=101, ppid=7, started="Fri Nov 27 22:34:45 2026", command=tail[3],
                        matched=dict(path=str(target))),
                   dict(pid=103, ppid=8, started="Fri Nov 6 09:04:05 2026", command=admin[3],
                        matched=dict(path=str(target)))],
        unparsed_rows=[raw] if case.endswith("-after-match") else [])
    assert datetime.fromisoformat(diagnostic["observed_at"]).tzinfo is not None
    assert json.loads(json.dumps(diagnostic)) == diagnostic


@pytest.mark.parametrize("case", ("rows-without-the-added-columns", "blank-rows", "no-rows"))
def test_observation_out_of_the_probes_shape_holds_before_lsof(native_evidence, monkeypatch, case):
    target, _ = native_evidence
    holder = (101, 7, "Fri Nov 27 22:34:45 2026", f"tail -n 0 -f {target}/live.log")
    stdout = {
        # The holder's row as the decision probe printed it, without the added
        # columns: it names the target, yet no row of that shape is read.
        "rows-without-the-added-columns": f"{holder[0]:>5} {holder[3]}\n".encode(),
        # No row, or only blank ones, is no process evidence, as an empty
        # observation always was.
        "blank-rows": b"     \n   \n",
        "no-rows": b"",
    }[case]
    calls, started = [], []
    answer_probe(monkeypatch, lambda: (0, stdout, b""), calls)
    monkeypatch.setattr(apply.subprocess, "run", lambda command, **kwargs: started.append(command))
    with pytest.raises(apply.Hold) as raised:
        apply.process_idle(dict(path=str(target), git_dir=None, branch=""))
    assert str(raised.value) == ("Process evidence malformed" if case == "rows-without-the-added-columns"
                                 else "Process evidence unavailable")
    assert raised.value.diagnostic is None
    # The probe holds by itself: lsof is never asked.
    assert [call["command"] for call in calls] == [PROCESS_PROBE] and started == []


def test_command_line_hold_lists_each_holder_by_its_whole_command_and_derives_no_program_name(native_evidence,
                                                                                              monkeypatch):
    target, _ = native_evidence
    started, log = "Fri Nov 27 22:34:45 2026", f"{target}/live.log"
    longer, at_a_space = "/" + "x" * 4096 + "/tail", "x" * 4095 + " /tail"
    # ps joins argv with spaces, so no word of a command reliably names its
    # program: a path holding a space, a label, another program's name,
    # trailing spaces, non-ASCII text, or a first word longer than any column.
    commands = {
        201: f"/usr/bin/tail -f {log}",
        202: f"Macintosh HD/bin/cat - {log}",
        203: f"holder label -f {log}",
        204: f"python3 -c pass {log}",
        205: f"cat   - {log}",
        206: f"é日本/cat - {log}",
        207: "y" * 4096 + f" - {log}",
        208: f"{longer} -f {log}",
        209: f"{at_a_space} -f {log}",
    }
    # Text after a line boundary in a holder's command is read as a row, as it
    # always was, yet it is that holder's own text: the holder is listed once,
    # never under the pid that text starts with.
    commands[210] = f"cat - {log}\u2028  211     9 {started} tail -f {log}"
    calls = []
    emulate_ps(monkeypatch, [(pid, 7, started, command) for pid, command in commands.items()], calls)
    with pytest.raises(apply.Hold, match="^Active process references target identity$") as raised:
        apply.process_idle(dict(path=str(target), git_dir=None, branch=""))
    # Each holder is listed by its whole command as ps showed it, and nothing derived from it.
    assert raised.value.diagnostic["processes"] == [
        dict(pid=pid, ppid=7, started=started, command=command, matched=dict(path=str(target)))
        for pid, command in commands.items()]
    assert [call["command"] for call in calls] == [PROCESS_PROBE]


@pytest.mark.parametrize("shape", ("relative-path-with-a-space", "path-with-a-space", "dot-relative-path", "label",
                                   "empty-argv0", "long-argv0", "long-argv0-with-a-space"))
def test_command_line_hold_lists_each_real_holder_as_ps_shows_it(native_evidence, tmp_path, shape):
    target, _ = native_evidence
    cat = shutil.which("cat")
    assert cat and os.path.isabs(cat)
    programs = tmp_path / "odd dir"
    programs.mkdir()
    (programs / "cat").symlink_to(cat)
    log = target / "live.log"
    log.write_text("holder\n")
    # Each holder starts from an explicit directory: its own, or the one it would
    # otherwise inherit. Given no cwd, Popen may start it through posix_spawn, as
    # it does on Linux, which refuses an empty argv[0]; given one, every shape
    # starts through the same fork and exec on every platform.
    inherited = os.getcwd()
    argv0, executable, cwd = {
        # A relative path from the holder's own directory whose names hold a space.
        "relative-path-with-a-space": ("odd dir/cat", None, tmp_path),
        "path-with-a-space": (str(programs / "cat"), None, inherited),
        "dot-relative-path": ("./cat", None, programs),
        "label": ("holder label", cat, inherited),
        "empty-argv0": ("", cat, inherited),
        "long-argv0": ("/" + "x" * 4096 + "/cat", cat, inherited),
        "long-argv0-with-a-space": ("x" * 4095 + " /cat", cat, inherited),
    }[shape]
    # A leaf that reads its input until it closes; its argv names the target.
    holder = subprocess.Popen([argv0, "-", str(log)], executable=executable, cwd=cwd, env={"RCX_HOLDER": "1"},
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while str(log) not in _observed_process(holder.pid)["command"]:
            # Wait for the exec'd argv, never the pre-exec forked image.
            assert time.monotonic() < deadline and holder.poll() is None, holder_end_report(holder)
            time.sleep(0.05)
        observed = _observed_process(holder.pid)
        with pytest.raises(apply.Hold, match="^Active process references target identity$") as raised:
            apply.process_idle(dict(path=str(target), git_dir=None, branch=""))
        assert holder.poll() is None
    finally:
        holder.communicate(timeout=10)
    # ps's own row for the holder, read alone, is the oracle: the hold lists the
    # holder with exactly that identity and the value it names, and nothing
    # derived from its command.
    listed = {p["pid"]: p for p in raised.value.diagnostic["processes"]}
    assert listed[holder.pid] == dict(observed, matched=dict(path=str(target)))
    if sys.platform == "darwin" and shape == "empty-argv0":
        # macOS shows the argument after an empty argv[0] in its place, so the
        # command's first word is then an argument, never a program name.
        assert observed["command"].startswith(f"- {log}")


def decision_before_the_added_columns(rows, ident):
    """process_idle's command-line decision as it was before its probe gained the added columns.

    That probe printed `pid=,command=`, its own row as DECISION_PROBE_TEXT,
    and the decision read the whole observation exactly as below. Rows are
    (pid, command), in observation order, each as that probe printed it, or a
    str row printed verbatim. Returns the hold's reason, "lsof" when the
    decision went on to lsof, or "ValueError" when it raised one.
    """
    observation = "".join((row if isinstance(row, str) else f"{row[0]:>5} {row[1]}") + "\n" for row in rows)
    target = Path(ident["path"])
    branch_token = str(ident.get("branch") or "").removeprefix("refs/heads/")
    if branch_token in {"dev", "main", "master"}:
        branch_token = ""
    values = tuple(v for v in (str(target), ident.get("git_dir"), branch_token) if v)
    try:
        for raw in os.fsdecode(os.fsencode(observation)).splitlines():
            parts = raw.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                return "Process evidence malformed"
            if int(parts[0]) != os.getpid() and any(value in parts[1] for value in values):
                return "Active process references target identity"
    except ValueError:
        return "ValueError"
    return "lsof"


LINE_BOUNDARY_CASES = {
    # case: what the decision did, and does: lsof, a hold's reason, or ValueError.
    "unrelated-digits-after-a-line-separator": "lsof",
    "unrelated-digits-after-a-paragraph-separator": "lsof",
    "unrelated-decimal-digits-after-a-line-separator": "lsof",
    "unrelated-word-after-a-line-separator": "Process evidence malformed",
    "unrelated-trailing-line-separator": "Process evidence malformed",
    "unrelated-unconvertible-digits": "ValueError",
    "unrelated-too-many-digits": "ValueError",
    "holder-text-after-a-line-separator": "Active process references target identity",
    "holder-text-impersonating-an-observed-process": "Active process references target identity",
    "holder-text-under-the-callers-pid": "lsof",
    "callers-own-text-under-another-pid": "Active process references target identity",
    "holder-then-unreadable-text": "Active process references target identity",
    "unconvertible-text-after-the-deciding-row": "Active process references target identity",
    "unconvertible-pid-row-after-the-deciding-row": "Active process references target identity",
}


@pytest.mark.parametrize("case", LINE_BOUNDARY_CASES)
def test_text_after_a_line_boundary_decides_as_before_and_names_only_its_own_process(native_evidence, monkeypatch,
                                                                                     case):
    target, _ = native_evidence
    own, started, log = os.getpid(), "Fri Nov 27 22:34:45 2026", f"{target}/live.log"
    launchd = (1, 0, "Sun Nov 15 00:01:46 2026", "/sbin/launchd")
    holder = (101, 7, started, f"tail -f {log}")
    caller = (own, 1, "Sat Nov 28 01:59:00 2026", "python3 -m pytest")
    # ps shows U+2028 and U+2029 in an argument as they are. The decision has
    # always split a row there and read the text after one as `pid command`.
    later = {
        "unrelated-digits-after-a-line-separator": "notes\u20282026 review",
        "unrelated-digits-after-a-paragraph-separator": "notes\u20292026 review",
        "unrelated-decimal-digits-after-a-line-separator": "notes\u2028\u0663 review",
        "unrelated-word-after-a-line-separator": "notes\u2028review",
        "unrelated-trailing-line-separator": "notes\u2028",
        # Digits int cannot convert: a superscript, and more than its 4300-digit limit.
        "unrelated-unconvertible-digits": "notes\u2028\u00b2 review",
        "unrelated-too-many-digits": "notes\u2028" + "1" * 4301 + " review",
        "holder-text-after-a-line-separator": f"notes\u2028  4242 tail -f {log}",
        # The holder's own text reads as launchd's row, and names the target.
        "holder-text-impersonating-an-observed-process": f"notes\u2028    1     0 {launchd[2]} tail -f {log}",
        "holder-text-under-the-callers-pid": f"notes\u2028  {own} tail -f {log}",
    }.get(case)
    table = [launchd, caller]
    if later is not None:
        table.append((210, 7, started, f"cat - {later}"))
    elif case == "callers-own-text-under-another-pid":
        table[1] = (*caller[:3], f"{caller[3]}\u2028  4242 tail -f {log}")
    elif case == "holder-then-unreadable-text":
        table.append((210, 7, started, f"tail -f {log}\u2028review"))
    elif case == "unconvertible-text-after-the-deciding-row":
        table += [holder, (103, 1, started, "cat - notes\u2028\u00b2 review")]
    else:
        table += [holder, f"{'1' * 4301}     9 {started} tail -f {log}"]
    calls = []
    emulate_ps(monkeypatch, table, calls)
    ident = dict(path=str(target), git_dir=None, branch="")
    held = None
    try:
        apply.process_idle(ident)
        outcome = "lsof"
    except apply.Hold as exc:
        outcome, held = str(exc), exc
    except ValueError:
        outcome = "ValueError"
    # The decision is the one it was before the added columns, on the same observation.
    before = [row if isinstance(row, str) else (row[0], row[3]) for row in table]
    assert outcome == decision_before_the_added_columns([*before, (EMULATED_PROBE_PID, DECISION_PROBE_TEXT)],
                                                        ident) == LINE_BOUNDARY_CASES[case]
    assert [call["command"] for call in calls][:1] == [PROCESS_PROBE]
    assert [call["command"][0] for call in calls[1:]] == (["lsof"] if outcome == "lsof" else [])
    if outcome != "Active process references target identity":
        assert held is None or held.diagnostic is None
        return
    # Each listed holder is a row ps observed, with its whole command; no
    # process is listed under a pid that text after a line boundary starts with,
    # and the caller never is, even where its own text decided the hold.
    listed = {
        "holder-text-after-a-line-separator": [(210, table[-1][3])],
        "holder-text-impersonating-an-observed-process": [(210, table[-1][3])],
        "callers-own-text-under-another-pid": [],
        "holder-then-unreadable-text": [(210, table[-1][3])],
        "unconvertible-text-after-the-deciding-row": [(101, holder[3])],
        "unconvertible-pid-row-after-the-deciding-row": [(101, holder[3])],
    }[case]
    # Text the decision never reached, or could not read, is kept verbatim.
    unparsed = {"holder-then-unreadable-text": ["review"],
                "unconvertible-text-after-the-deciding-row": ["\u00b2 review"],
                "unconvertible-pid-row-after-the-deciding-row": [table[-1]]}.get(case, [])
    assert held.diagnostic == dict(
        probe="ps", command=PROCESS_PROBE, observed_at=held.diagnostic["observed_at"], excluded_pid=own,
        processes=[dict(pid=pid, ppid=7, started=started, command=command,
                        matched=dict(path=str(target))) for pid, command in listed],
        unparsed_rows=unparsed)
    assert json.loads(json.dumps(held.diagnostic)) == held.diagnostic


@pytest.mark.parametrize("case", ("unrelated", "holder"))
def test_real_process_with_a_line_separator_in_its_argv_decides_as_before(native_evidence, monkeypatch, case):
    target, _ = native_evidence
    cat = shutil.which("cat")
    assert cat and os.path.isabs(cat)
    # After the separator: two numbers and a word; or, for the holder, launchd's
    # row naming the target, which only this process's own argument shows.
    # This process is real, so every reader of the whole process table that runs
    # while it lives, in any test, observes this argument too. Each text after the
    # separator therefore reads as a whole `pid ppid command` row, and a reader
    # that refuses any other row, as completion's log reader adoption does, is
    # never handed one by this test.
    argument = ("notes\u20282026 2025 review" if case == "unrelated"
                else f"notes\u2028    1     0 Sun Nov 15 00:01:46 2026 tail -f {target}/live.log")
    real_run, observations = subprocess.run, []

    def observed(command, **kwargs):
        if command[0] == "lsof":
            # Open files are not this test's evidence; the command-line decision is.
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
        return real_run(command, **kwargs)

    # It reads its input until that closes; its argument names no file it can open.
    process = subprocess.Popen(["cat", "-", argument], executable=cat, stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while not _observed_process(process.pid)["command"].startswith("cat - notes"):
            # Wait for the exec'd argv, never the pre-exec forked image.
            assert time.monotonic() < deadline and process.poll() is None, holder_end_report(process)
            time.sleep(0.05)
        record_real_probe(monkeypatch, observations)
        monkeypatch.setattr(apply.subprocess, "run", observed)
        ident = dict(path=str(target), git_dir=None, branch="")
        try:
            result, held = apply.process_idle(ident), None
        except apply.Hold as exc:
            result, held = None, exc
        assert process.poll() is None
    finally:
        process.communicate(timeout=10)
    (observation,) = observations
    rows = observed_rows(observation["stdout"])
    if sys.platform == "darwin":
        # macOS ps shows the separator as it is, so the decision splits this row there.
        assert "\u2028" in rows[process.pid]["command"]
    assert read_before(rows[observation["pid"]]) == DECISION_PROBE_TEXT
    # Judge the decision against this same observation, as the decision probe printed it.
    before = decision_before_the_added_columns([(pid, read_before(row)) for pid, row in rows.items()], ident)
    if case == "unrelated":
        assert before == "lsof" and held is None and result["probe"] == "lsof"
        return
    assert before == str(held) == "Active process references target identity"
    # The one process whose argument names the target is listed, as ps observed
    # it; launchd, whose row that argument imitates, is not.
    assert held.diagnostic["processes"] == [dict(rows[process.pid], matched=dict(path=str(target)))]
    assert 1 not in {p["pid"] for p in held.diagnostic["processes"]}


@pytest.mark.parametrize("separate", (False, True), ids=("idle", "separate-process"))
@pytest.mark.parametrize("token", ("lstart", "ppid", "ppid=,lstart=", "rcx-process-idle-probe", "caller-pid"))
def test_branch_named_only_by_this_probe_argv_still_reaches_lsof(native_evidence, monkeypatch, token, separate):
    target, _ = native_evidence
    # The name the probe runs under holds the caller's own pid.
    token = str(os.getpid()) if token == "caller-pid" else token
    # ps lists its own row: this probe's argv names the branch, while the probe
    # the decision reads that row as does not.
    assert token in " ".join(PROCESS_PROBE) and token not in DECISION_PROBE_TEXT
    table = [(1, 0, "Sun Nov 15 00:01:46 2026", "/sbin/launchd"),
             (os.getpid(), 1, "Sat Nov 28 01:59:00 2026", f"python3 -m pytest -k {token}")]
    if separate:
        table.append((4242, 1, "Sat Nov 28 02:00:01 2026", f"git fetch origin {token}"))
    calls = []
    emulate_ps(monkeypatch, table, calls)
    ident = dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + token)
    if not separate:
        assert apply.process_idle(ident)["probe"] == "lsof"
        assert [call["command"][0] for call in calls] == [PROCESS_PROBE[0], "lsof"]
        return
    with pytest.raises(apply.Hold, match="^Active process references target identity$") as raised:
        apply.process_idle(ident)
    diagnostic = raised.value.diagnostic
    assert diagnostic["excluded_pid"] == os.getpid()
    assert diagnostic["processes"] == [dict(pid=4242, ppid=1, started="Sat Nov 28 02:00:01 2026",
                                            command=f"git fetch origin {token}", matched=dict(branch=token))]
    assert [call["command"] for call in calls] == [PROCESS_PROBE]


@pytest.mark.parametrize("token", ("command", "ww", "pid", "pid=,command="))
def test_branch_named_by_the_decision_probe_argv_still_holds_on_the_probe_itself(native_evidence, monkeypatch, token):
    target, _ = native_evidence
    # The decision has always read its own probe as DECISION_PROBE_TEXT, which
    # names this branch: the branch held before and still holds, on the probe's
    # own row, which is now listed with its whole identity.
    assert token in DECISION_PROBE_TEXT
    table = [(1, 0, "Sun Nov 15 00:01:46 2026", "/sbin/launchd"),
             (os.getpid(), 1, "Sat Nov 28 01:59:00 2026", f"python3 -m pytest -k {token}")]
    calls = []
    emulate_ps(monkeypatch, table, calls)
    with pytest.raises(apply.Hold, match="^Active process references target identity$") as raised:
        apply.process_idle(dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + token))
    assert raised.value.diagnostic["processes"] == [dict(
        pid=EMULATED_PROBE_PID, ppid=os.getpid(), started="Sat Nov 28 02:00:00 2026",
        command=" ".join(PROCESS_PROBE), read_as=DECISION_PROBE_TEXT, matched=dict(branch=token))]
    assert [call["command"] for call in calls] == [PROCESS_PROBE]


# Other processes running, apart from process_idle, a probe argv that names a
# process other than their parent: this caller's probe argv, under a shell or
# under launchd, and another process's, under this caller. Each ran that same
# argv before the added columns too, so each reads as ps rendered it.
SHELL = (4000, 1, "Sat Nov 28 01:59:30 2026", "-zsh")
IDENTICAL_PROBE_PARENTS = ("shell", "launchd", "this-caller")


def identical_probe_rows(parent):
    if parent == "shell":
        return [SHELL, (4243, SHELL[0], "Sat Nov 28 02:00:00 2026", " ".join(PROCESS_PROBE))]
    if parent == "launchd":
        return [(4244, 1, "Sat Nov 28 02:00:00 2026", " ".join(PROCESS_PROBE))]
    return [SHELL, (4244, os.getpid(), "Sat Nov 28 02:00:00 2026", " ".join(probe_argv(SHELL[0])))]


# The probes of other process_idle calls running at the same time: one started
# by another caller's process, and one by this caller's own, as another thread's
# call starts it. Each names its own parent. Before the added columns each ran
# as DECISION_PROBE_TEXT, as this call's own probe did.
PEER_CALLER = (4100, 1, "Sat Nov 28 01:59:40 2026", "python3 -m worktree_lifecycle")
PEER_PROBE_CALLERS = ("another-caller", "this-caller")


def peer_probe_rows(caller):
    """Another call's probe row, after its caller's row when that caller is another process; and its pid."""
    if caller == "another-caller":
        return [PEER_CALLER, (4101, PEER_CALLER[0], "Sat Nov 28 02:00:00 2026",
                              " ".join(probe_argv(PEER_CALLER[0])))], 4101
    return [(4102, os.getpid(), "Sat Nov 28 02:00:00 2026", " ".join(PROCESS_PROBE))], 4102


@pytest.mark.parametrize("others", ("alone", *IDENTICAL_PROBE_PARENTS, *(f"probe-of-{caller}" for caller in
                                                                          PEER_PROBE_CALLERS)))
def test_idle_decision_is_the_decision_probes_for_every_value_either_probe_names(native_evidence, monkeypatch,
                                                                                  others):
    target, _ = native_evidence
    probes = set()
    if others.startswith("probe-of-"):
        others_rows, probe = peer_probe_rows(others.removeprefix("probe-of-"))
        probes.add(probe)
    else:
        others_rows = identical_probe_rows(others) if others != "alone" else []
    texts = (" ".join(PROCESS_PROBE), DECISION_PROBE_TEXT, *(row[3] for row in others_rows))
    values = {text[start:end] for text in texts
              for start in range(len(text)) for end in range(start + 1, len(text) + 1)}
    # Values only this probe's argv names, only the decision probe's, and both,
    # among them the caller's pid in the name the probe runs under.
    assert {"lstart", "pid=,command=", "command", str(os.getpid())} <= values
    rows = [(1, 0, "Sun Nov 15 00:01:46 2026", "/sbin/launchd"), *others_rows]
    calls = []
    emulate_ps(monkeypatch, [*rows, (os.getpid(), 1, "Sat Nov 28 01:59:00 2026", "python3 -m pytest")], calls)
    for value in sorted(values):
        # The decision probe's own observation: its own row, and any other
        # call's probe, showing exactly DECISION_PROBE_TEXT, and every other
        # process as ps rendered it, one running a probe argv apart from
        # process_idle included. The caller stays excluded.
        before = any(value in command for command in [
            *(DECISION_PROBE_TEXT if row[0] in probes else row[3] for row in rows), DECISION_PROBE_TEXT])
        try:
            apply.process_idle(dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + value))
            held = False
        except apply.Hold as exc:
            assert str(exc) == "Active process references target identity", value
            held = True
        assert held == before, value


@pytest.mark.parametrize("token", ("lstart", "ppid", "ppid=,lstart=", "command", "ww", "pid", "pid=,command="))
@pytest.mark.parametrize("parent", IDENTICAL_PROBE_PARENTS)
def test_another_process_running_the_probe_argv_holds_as_ps_rendered_it(native_evidence, monkeypatch,
                                                                        parent, token):
    target, _ = native_evidence
    # ps lists another process running, apart from process_idle, a probe argv
    # that names a process other than its parent, beside this call's own probe.
    # Only a probe, a row whose argv names its own parent, is read as the
    # decision probe. The other process is matched as ps rendered it, as it
    # always was, so a branch only the added columns name holds on it. Every
    # token here is named by one of the two texts or both.
    identical = identical_probe_rows(parent)
    table = [(1, 0, "Sun Nov 15 00:01:46 2026", "/sbin/launchd"),
             (os.getpid(), 1, "Sat Nov 28 01:59:00 2026", "python3 -m pytest"), *identical]
    calls = []
    emulate_ps(monkeypatch, table, calls)
    probe = " ".join(PROCESS_PROBE)
    expected = [dict(pid=row[0], ppid=row[1], started=row[2], command=row[3], matched=dict(branch=token))
                for row in identical if token in row[3]]
    assert bool(expected) == (token in probe)
    if token in DECISION_PROBE_TEXT:
        expected.append(dict(pid=EMULATED_PROBE_PID, ppid=os.getpid(), started="Sat Nov 28 02:00:00 2026",
                             command=probe, read_as=DECISION_PROBE_TEXT, matched=dict(branch=token)))
    with pytest.raises(apply.Hold, match="^Active process references target identity$") as raised:
        apply.process_idle(dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + token))
    assert raised.value.diagnostic["excluded_pid"] == os.getpid()
    assert raised.value.diagnostic["processes"] == expected
    assert [call["command"] for call in calls] == [PROCESS_PROBE]


@pytest.mark.parametrize("token", ("lstart", "ppid", "ppid=,lstart=", "rcx-process-idle-probe", "command", "ww",
                                   "pid", "pid=,command="))
@pytest.mark.parametrize("caller", PEER_PROBE_CALLERS)
def test_another_calls_probe_reads_as_the_decision_probe_it_ran(native_evidence, monkeypatch, caller, token):
    target, _ = native_evidence
    # Another process_idle call's probe runs beside this call's own, its argv
    # naming its own parent. Before the added columns it ran as
    # DECISION_PROBE_TEXT, so a branch only the added columns or the name give
    # still never holds on it, and one the decision probe names still holds on
    # both probes.
    rows, peer = peer_probe_rows(caller)
    table = [(1, 0, "Sun Nov 15 00:01:46 2026", "/sbin/launchd"),
             (os.getpid(), 1, "Sat Nov 28 01:59:00 2026", "python3 -m pytest"), *rows]
    calls = []
    emulate_ps(monkeypatch, table, calls)
    ident = dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + token)
    # Every token here is named by the probe argv, by the decision probe, or by both.
    assert token in " ".join(PROCESS_PROBE) or token in DECISION_PROBE_TEXT
    if token not in DECISION_PROBE_TEXT:
        assert apply.process_idle(ident)["probe"] == "lsof"
        assert [call["command"][0] for call in calls] == [PROCESS_PROBE[0], "lsof"]
        return
    with pytest.raises(apply.Hold, match="^Active process references target identity$") as raised:
        apply.process_idle(ident)
    # Each probe is listed with its whole identity and the text it was read as.
    assert raised.value.diagnostic["processes"] == [
        dict(pid=peer, ppid=next(row[1] for row in rows if row[0] == peer), started="Sat Nov 28 02:00:00 2026",
             command=next(row[3] for row in rows if row[0] == peer), read_as=DECISION_PROBE_TEXT,
             matched=dict(branch=token)),
        dict(pid=EMULATED_PROBE_PID, ppid=os.getpid(), started="Sat Nov 28 02:00:00 2026",
             command=" ".join(PROCESS_PROBE), read_as=DECISION_PROBE_TEXT, matched=dict(branch=token))]
    assert [call["command"] for call in calls] == [PROCESS_PROBE]


# A process that starts, apart from process_idle, ps with this caller's probe
# argv, which names this caller and not that process, and stops it at once, so
# that ps stays listed until this process is told to finish. Its own command
# line names neither branch the real test uses.
_IDENTICAL_ARGV_RUNNER = (
    "import json, os, signal, subprocess, sys\n"
    "peer = subprocess.Popen(json.loads(os.environ['RCX_TEST_PEER_PROBE']), executable='ps',\n"
    "                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "os.kill(peer.pid, signal.SIGSTOP)\n"
    "print(peer.pid, flush=True)\n"
    "sys.stdin.readline()\n"
    "os.kill(peer.pid, signal.SIGKILL)\n"
    "peer.wait()\n")


def probe_environment(target):
    """The environment process_idle runs its probe in, read from its own call on an idle host."""
    calls = []
    with pytest.MonkeyPatch.context() as patch:
        emulate_ps(patch, [], calls)
        assert apply.process_idle(dict(path=str(target), git_dir=None, branch=""))["probe"] == "lsof"
    assert [call["command"][0] for call in calls] == [PROCESS_PROBE[0], "lsof"]
    return calls[0]["env"]


@pytest.mark.parametrize("token", ("lstart", "command"))
@pytest.mark.parametrize("parent", ("another-process", "this-caller"))
def test_real_process_running_the_probe_argv_is_read_as_ps_rendered_it(native_evidence, monkeypatch,
                                                                       parent, token):
    target, _ = native_evidence
    # Another process runs this caller's probe argv; this caller runs one that
    # names launchd. Neither argv names the parent of the ps running it.
    identical = PROCESS_PROBE if parent == "another-process" else probe_argv(1)
    probe_text, identical_text = " ".join(PROCESS_PROBE), " ".join(identical)
    # Each token is in the probe's argv; only "command" is also in the decision probe's.
    assert token in identical_text and token not in _IDENTICAL_ARGV_RUNNER
    real_run, observations = subprocess.run, []

    def observed(command, **kwargs):
        if command[0] == "lsof":
            # Open files are not this test's evidence; the command-line decision is.
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
        return real_run(command, **kwargs)

    # The identical process runs in the environment process_idle gives its own probe.
    environment = probe_environment(target)
    runner = peer = None

    def release():
        if runner is not None and runner.poll() is None:
            runner.communicate("\n", timeout=10)
        if peer is not None:
            if peer.poll() is None:
                peer.kill()
            peer.wait(timeout=10)

    try:
        for _attempt in range(5):
            if parent == "another-process":
                runner = subprocess.Popen([sys.executable, "-B", "-c", _IDENTICAL_ARGV_RUNNER],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                    env=environment | {"RCX_TEST_PEER_PROBE": json.dumps(identical)})
                pid = int(runner.stdout.readline())
            else:
                # This caller itself runs ps, apart from process_idle, under the name of another process.
                peer = subprocess.Popen(identical, executable="ps", stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, env=environment)
                os.kill(peer.pid, signal.SIGSTOP)
                pid = peer.pid
            expected = _observed_process(pid)
            # Retry only if it finished before it could be stopped.
            if expected["command"] == identical_text:
                break
            release()
        assert expected["command"] == identical_text
        assert expected["ppid"] == (runner.pid if parent == "another-process" else os.getpid())
        record_real_probe(monkeypatch, observations)
        monkeypatch.setattr(apply.subprocess, "run", observed)
        ident = dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + token)
        try:
            result, held = apply.process_idle(ident), None
        except apply.Hold as exc:
            result, held = None, exc
        (observation,) = observations
        rows = observed_rows(observation["stdout"])
        # One observation lists both: this call's own probe, a child of this
        # caller showing exactly its argv, and the other process.
        own = observation["pid"]
        assert rows[pid] == expected and own != pid
        assert (rows[own]["ppid"], rows[own]["command"]) == (os.getpid(), probe_text)
        # This call's probe, and any other call's probe then running, reads as
        # the decision probe; the other process, whose argv does not name its
        # parent, as ps rendered it.
        assert read_before(rows[own]) == DECISION_PROBE_TEXT and read_before(rows[pid]) == identical_text

        # Judge the decision against this same observation.
        values = dict(path=str(target), git_dir=str(target / "admin"), branch=token)
        named = {p: {name: value for name, value in values.items() if value in read_before(row)}
                 for p, row in rows.items() if p != os.getpid()}
        namers = {p: matched for p, matched in named.items() if matched}
        # The other process names the branch as ps rendered it, so it holds,
        # exactly as it did before the probe gained its added columns.
        assert namers[pid] == dict(branch=token)
        assert result is None and str(held) == "Active process references target identity"
        assert {p["pid"]: p for p in held.diagnostic["processes"]} == {
            p: dict(rows[p], matched=matched,
                    **(dict(read_as=DECISION_PROBE_TEXT) if read_before(rows[p]) != rows[p]["command"] else {}))
            for p, matched in namers.items()}
        assert "read_as" not in {p["pid"]: p for p in held.diagnostic["processes"]}[pid]
    finally:
        release()
    if runner is not None:
        assert runner.returncode == 0


@pytest.mark.parametrize("separate", (False, True), ids=("idle", "separate-process"))
@pytest.mark.parametrize("token", ("lstart", "command"))
def test_real_probe_reads_its_own_row_as_the_decision_probe(native_evidence, monkeypatch, token, separate):
    target, _ = native_evidence
    require_system_lsof(target)
    observations = []
    sleep = shutil.which("sleep")
    assert sleep
    child = subprocess.Popen([token, "60"], executable=sleep, stderr=subprocess.PIPE) if separate else None
    try:
        deadline = time.monotonic() + 10
        while child and _observed_process(child.pid)["command"] != token + " 60":
            # Wait for the exec'd argv, never the pre-exec forked image.
            assert time.monotonic() < deadline and child.poll() is None, holder_end_report(child)
            time.sleep(0.05)
        # The real probe, in the environment process_idle gives it, keeping its
        # PID so its own row can be found.
        record_real_probe(monkeypatch, observations)
        ident = dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + token)
        try:
            result, held = apply.process_idle(ident), None
        except apply.Hold as exc:
            result, held = None, exc
        (observation,) = observations
        # Under the fixed start-time format every real row has all four columns.
        rows = observed_rows(observation["stdout"])
        # Real ps lists itself, a child of this caller, showing exactly its argv,
        # and the decision reads that row as the probe it always ran.
        assert (rows[observation["pid"]]["ppid"], rows[observation["pid"]]["command"]) == (
            os.getpid(), " ".join(PROCESS_PROBE))
        assert read_before(rows[observation["pid"]]) == DECISION_PROBE_TEXT

        # Judge the decision against this same observation: any other process on
        # this host may name the branch at that instant, and another call's
        # probe running then reads as the decision probe, as this call's does.
        values = dict(path=str(target), git_dir=str(target / "admin"), branch=token)
        named = {pid: {name: value for name, value in values.items() if value in read_before(row)}
                 for pid, row in rows.items() if pid != os.getpid()}
        namers = {pid: matched for pid, matched in named.items() if matched}
        # The probe names the branch exactly when the probe it is read as does.
        assert (observation["pid"] in namers) == (token in DECISION_PROBE_TEXT)
        assert child is None or child.pid in namers
        if not namers:
            assert held is None and result["probe"] == "lsof"
        else:
            assert str(held) == "Active process references target identity"
            assert held.diagnostic["excluded_pid"] == os.getpid()
            # Each holder's whole identity is its row in the deciding observation.
            assert {p["pid"]: p for p in held.diagnostic["processes"]} == {
                pid: dict(rows[pid], matched=matched,
                          **(dict(read_as=DECISION_PROBE_TEXT) if read_before(rows[pid]) != rows[pid]["command"]
                             else {}))
                for pid, matched in namers.items()}
        if child:
            listed = {p["pid"]: p for p in held.diagnostic["processes"]}
            assert listed[child.pid] == dict(_observed_process(child.pid), matched=dict(branch=token))
    finally:
        if child:
            child.kill()
            child.communicate(timeout=10)


# Each token is named by this probe's argv, by the decision probe's, or by both.
PROBE_TOKENS = ("lstart", "ppid", "ppid=,lstart=", "rcx-process-idle-probe", "command", "ww", "pid",
                "pid=,command=")


@pytest.mark.parametrize("token", PROBE_TOKENS)
def test_overlapping_callers_each_decide_as_their_probes_did_before_the_added_columns(native_evidence, monkeypatch,
                                                                                       token):
    target, _ = native_evidence
    # Two callers of process_idle at once, here two threads of this caller.
    # Each emulated probe, when it observes, lists every probe then running,
    # each showing its own argv, as ps lists itself. Neither observes until
    # both probes run, and neither is reaped until both have observed, so
    # each observation lists both; were either kept waiting for the other,
    # its probe would never start and both would fail.
    fixed = [(1, 0, "Sun Nov 15 00:01:46 2026", "/sbin/launchd"),
             (os.getpid(), 1, "Sat Nov 28 01:59:00 2026", "python3 -m pytest")]
    first, second = EMULATED_PROBE_PID, EMULATED_PROBE_PID + 1
    state, in_flight, listed, pids = threading.Lock(), {}, {}, iter((first, second))
    both_running, both_observed = threading.Barrier(2, timeout=10), threading.Barrier(2, timeout=10)

    class InFlightProbe:
        def __init__(self, args):
            with state:
                self.args, self.pid, self.returncode = list(args), next(pids), None
                in_flight[self.pid] = self

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            with state:
                del in_flight[self.pid]  # Reaped.
            return False

        def communicate(self, timeout=None):
            both_running.wait()
            with state:
                listed[self.pid] = sorted(in_flight)
                rows = [*fixed, *((pid, os.getpid(), "Sat Nov 28 02:00:00 2026", " ".join(probe.args))
                                  for pid, probe in sorted(in_flight.items()))]
            both_observed.wait()
            self.returncode = 0
            return rendered_observation(rows), b""

        def kill(self):
            pass  # Nothing was started.

    def popen(args, *positional, **kwargs):
        assert list(args) == PROCESS_PROBE and kwargs["executable"] == "ps" and not positional, args
        return InFlightProbe(args)

    def lsof(command, **kwargs):
        assert command[0] == "lsof", command
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")

    monkeypatch.setattr(apply.subprocess, "Popen", popen)
    monkeypatch.setattr(apply.subprocess, "run", lsof)
    ident = dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + token)
    outcomes = {}

    def call(name):
        try:
            outcomes[name] = apply.process_idle(ident)["probe"]
        except apply.Hold as exc:
            outcomes[name] = str(exc)
        except BaseException as exc:  # Reported by the comparison below.
            outcomes[name] = repr(exc)

    callers = {name: threading.Thread(target=call, args=(name,)) for name in ("first", "second")}
    for caller in callers.values():
        caller.start()
    for caller in callers.values():
        caller.join(60)
        assert not caller.is_alive()
    # Each observation lists both probes: neither caller waited for the other.
    assert listed == {first: [first, second], second: [first, second]}
    # Before the added columns both probes ran as DECISION_PROBE_TEXT, and
    # either observation could list both. Each caller decides as it did then.
    before = decision_before_the_added_columns(
        [*((row[0], row[3]) for row in fixed), (first, DECISION_PROBE_TEXT), (second, DECISION_PROBE_TEXT)], ident)
    assert before == ("Active process references target identity" if token in DECISION_PROBE_TEXT else "lsof")
    assert outcomes == dict(first=before, second=before)


# Another caller's process. It calls process_idle and stops that call's real
# probe as soon as it starts, so the probe keeps running until the test
# continues it. Its program is read from stdin, so its own command line names
# nothing, and its target is an empty directory.
_STOPPED_PROBE_CALLER = (
    "import json, os, signal, subprocess, sys\n"
    "sys.path.insert(0, os.environ['RCX_TEST_EXECUTORS'])\n"
    "import workingrcx_fleet_apply as fleet\n"
    "probe = [f'rcx-process-idle-probe-{os.getpid()}', *json.loads(os.environ['RCX_TEST_PROBE_OPTIONS'])]\n"
    "real = subprocess.Popen\n"
    "class Stopped(real):\n"
    "    def __init__(self, args, *rest, **kwargs):\n"
    "        super().__init__(args, *rest, **kwargs)\n"
    "        if list(args) == probe:\n"
    "            os.kill(self.pid, signal.SIGSTOP)\n"
    "            print(self.pid, flush=True)\n"
    "subprocess.Popen = Stopped\n"
    "try:\n"
    "    result = fleet.process_idle(dict(path=os.environ['RCX_TEST_TARGET'], git_dir=None, branch=''))['probe']\n"
    "except fleet.Hold as exc:\n"
    "    result = str(exc)\n"
    "print(json.dumps(result), flush=True)\n")


@pytest.mark.parametrize("token", ("lstart", "command"))
def test_real_overlapping_callers_decide_as_before_and_neither_waits(native_evidence, monkeypatch, tmp_path, token):
    target, _ = native_evidence
    probe_text = " ".join(PROCESS_PROBE)
    # Each token is in the probe's argv; only "command" is also in the decision probe's.
    assert token in probe_text and token not in _STOPPED_PROBE_CALLER
    idle = tmp_path / "idle"
    idle.mkdir()
    real_run, observations = subprocess.run, []

    def observed(command, **kwargs):
        if command[0] == "lsof":
            # Open files are not this test's evidence; the command-line decision is.
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
        return real_run(command, **kwargs)

    def state(pid):
        return subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True,
                              timeout=10).stdout

    def resume(pid):
        try:
            os.kill(pid, signal.SIGCONT)
        except ProcessLookupError:
            pass

    other = stopped = caller = None
    outcome = {}
    try:
        for _attempt in range(5):
            other = subprocess.Popen([sys.executable, "-B", "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, cwd=tmp_path,
                                     env=os.environ | dict(RCX_TEST_EXECUTORS=str(REPO_ROOT / "mu/tools/executors"),
                                                           RCX_TEST_PROBE_OPTIONS=json.dumps(PROCESS_PROBE[1:]),
                                                           RCX_TEST_TARGET=str(idle), PYTHONDONTWRITEBYTECODE="1"))
            other.stdin.write(_STOPPED_PROBE_CALLER)
            other.stdin.close()
            line = other.stdout.readline()
            assert line.strip().isdecimal(), line
            stopped = int(line)
            # Retry only if its probe finished before it could be stopped.
            if "T" in state(stopped):
                break
            resume(stopped)
            other.stdout.read()
            assert other.wait(timeout=60) == 0
            other = stopped = None
        assert stopped is not None
        record_real_probe(monkeypatch, observations)
        monkeypatch.setattr(apply.subprocess, "run", observed)
        ident = dict(path=str(target), git_dir=str(target / "admin"), branch="refs/heads/" + token)

        def call():
            try:
                outcome["result"] = apply.process_idle(ident)
            except apply.Hold as exc:
                outcome["held"] = exc

        # This caller checks its own target while the other caller's probe is
        # still running, and finishes without waiting for it.
        caller = threading.Thread(target=call)
        caller.start()
        caller.join(30)
        assert not caller.is_alive() and outcome
        assert "T" in state(stopped)
        resume(stopped)
        assert json.loads(other.stdout.readline())
        assert other.wait(timeout=60) == 0
    finally:
        if other is not None and other.poll() is None:
            if stopped is not None:
                resume(stopped)
            try:
                other.wait(timeout=60)
            except subprocess.TimeoutExpired:
                other.kill()
                other.wait(timeout=10)
        if caller is not None:
            caller.join(60)
    (observation,) = observations
    rows = observed_rows(observation["stdout"])
    own = observation["pid"]
    # This caller's observation lists the other caller's probe, still running,
    # a child of that caller showing the argv that names it, beside its own.
    assert (rows[stopped]["ppid"], rows[stopped]["command"]) == (other.pid, " ".join(probe_argv(other.pid)))
    assert (rows[own]["ppid"], rows[own]["command"]) == (os.getpid(), probe_text)
    # Both read as the decision probe each ran before the added columns.
    assert read_before(rows[stopped]) == read_before(rows[own]) == DECISION_PROBE_TEXT

    # Judge the decision against this same observation.
    values = dict(path=str(target), git_dir=str(target / "admin"), branch=token)
    named = {pid: {name: value for name, value in values.items() if value in read_before(row)}
             for pid, row in rows.items() if pid != os.getpid()}
    namers = {pid: matched for pid, matched in named.items() if matched}
    # The other caller's probe names the branch exactly when this call's does:
    # when the decision probe both ran as names it.
    assert (own in namers) == (stopped in namers) == (token in DECISION_PROBE_TEXT)
    if not namers:
        assert "held" not in outcome and outcome["result"]["probe"] == "lsof"
        return
    held = outcome["held"]
    assert str(held) == "Active process references target identity"
    assert {p["pid"]: p for p in held.diagnostic["processes"]} == {
        pid: dict(rows[pid], matched=matched,
                  **(dict(read_as=DECISION_PROBE_TEXT) if read_before(rows[pid]) != rows[pid]["command"] else {}))
        for pid, matched in namers.items()}


def test_probe_that_does_not_finish_is_killed_and_its_timeout_raised(native_evidence, monkeypatch):
    target, _ = native_evidence
    killed = []

    def timed_out():
        raise subprocess.TimeoutExpired(PROCESS_PROBE, 30)

    answer_probe(monkeypatch, timed_out)
    monkeypatch.setattr(AnsweredProbe, "kill", lambda probe: killed.append(probe.pid))
    with pytest.raises(subprocess.TimeoutExpired):
        apply.process_idle(dict(path=str(target), git_dir=None, branch=""))
    # As subprocess.run did: the probe is killed before it is reaped, and the timeout is raised.
    assert killed == [EMULATED_PROBE_PID]


def test_reconciliation_protection_and_active_ownership_remain_individual_holds(reconciliation):
    f = reconciliation
    status = f.targets[0] / ".agent_bus/recovery/recovery_status.json"
    value = json.loads(status.read_bytes())
    value["owner_pid"] = os.getpid()
    status.write_bytes(apply.encoded(value))
    with (f.repo / "TASKS.md").open("a") as stream:
        stream.write("\nPreserve " + str(f.targets[1]) + "\n")
    before = [apply.tree_manifest(t) for t in f.targets[:2]]
    result = run_reconciliation(f)
    assert [o["status"] for o in result["outcomes"]] == ["HOLD", "HOLD", "MOVED", "MOVED"]
    assert [apply.tree_manifest(t) for t in f.targets[:2]] == before


def test_reconciliation_callback_refetch_holds_on_remote_advance(reconciliation, monkeypatch):
    f = reconciliation
    real_execute = boundary.execute_terminal_mutation_once

    def advance(repo, ident, **kwargs):
        if ident["worktree_identity"]["path"] == str(f.targets[0]):
            (f.repo / "new-upstream").write_text("remote advanced after exact target binding\n")
            commit(f, "remote advancement before reconciliation callback")
            git(f, f.repo, "push", "-q", "origin", "dev")
        return real_execute(repo, ident, **kwargs)

    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", advance)
    result = run_reconciliation(f)
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}
    first = result["outcomes"][0]
    assert first["boundary"]["fresh_fetch"] is True
    assert first["boundary"]["behind_count"] == 1 and first["boundary"]["action_invoked"] is False
    assert not (Path(first["destination"]).parent / "move-started.json").exists()


def test_reconciliation_callback_never_reuses_an_earlier_clear_lsof(reconciliation, monkeypatch):
    f = reconciliation
    real_run, real_execute = apply.subprocess.run, boundary.execute_terminal_mutation_once
    binding_finished = False

    def probe(command, **kwargs):
        if command[0] == "ps":
            # process_idle's own probe is answered below; any other ps, as before.
            return SimpleNamespace(returncode=0, stdout=caller_only_observation(), stderr=b"")
        if command[0] == "lsof":
            stderr = b"lsof: uncertain callback observation" if binding_finished and str(f.targets[0]) in command else b""
            return SimpleNamespace(returncode=1, stdout=b"", stderr=stderr)
        return real_run(command, **kwargs)

    def execute(repo, ident, **kwargs):
        nonlocal binding_finished
        binding_finished = True
        return real_execute(repo, ident, **kwargs)

    answer_probe(monkeypatch, lambda: (0, caller_only_observation(), b""))
    monkeypatch.setattr(apply.subprocess, "run", probe)
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", execute)
    result = run_reconciliation(f)
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}
    first = result["outcomes"][0]
    assert first["boundary"]["action_invoked"] is True and first["boundary"]["fresh_fetch"] is True
    assert first["process_checks"][0]["stderr"] == ""
    assert first["process_checks"][-1]["stderr"] == "lsof: uncertain callback observation"
    assert not (Path(first["destination"]).parent / "move-started.json").exists()


def test_changed_r1_receipt_after_binding_prevents_all_remaining_moves(reconciliation, monkeypatch):
    f = reconciliation
    real_execute = boundary.execute_terminal_mutation_once

    def change_receipt(repo, identity, **kwargs):
        with (f.operation / "summary.json").open("ab") as stream:
            stream.write(b"\n")
        return real_execute(repo, identity, **kwargs)

    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", change_receipt)
    result = run_reconciliation(f)
    assert result["outcome_counts"] == {"HOLD": 4}, result
    assert all(t.exists() for t in f.targets)
    assert all(not (Path(o["destination"]).parent / "move-started.json").exists() for o in result["outcomes"])


def test_reconciliation_callback_rechecks_new_preservation(reconciliation, monkeypatch):
    f = reconciliation
    real_execute = boundary.execute_terminal_mutation_once

    def change_archive(repo, identity, **kwargs):
        if identity["worktree_identity"]["path"] == str(f.targets[0]):
            with (f.reconcile_operation / "159/before.tar").open("ab") as stream:
                stream.write(b"changed after binding")
        return real_execute(repo, identity, **kwargs)

    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", change_archive)
    result = run_reconciliation(f)
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}
    first = result["outcomes"][0]
    assert first["boundary"]["fresh_fetch"] is True and first["boundary"]["action_invoked"] is True
    assert first["boundary"]["action_error"] == "Hold: Current preservation changed before mutation"
    assert f.targets[0].exists() and not (f.reconcile_operation / "159/move-started.json").exists()


def test_prepared_target_new_ignored_collision_is_preserved_before_further_fast_forward(reconciliation):
    f = reconciliation
    (f.repo / "collision").write_text("upstream tracked file\n")
    commit(f, "new reconciliation collision")
    git(f, f.repo, "push", "-q", "origin", "dev")
    with (f.common / "info/exclude").open("a") as stream:
        stream.write("\ncollision\n")
    (f.targets[2] / "collision").write_bytes(b"current private evidence")
    result = run_reconciliation(f)
    assert result["outcome_counts"] == {"MOVED": 3, "INCOMPLETE": 1}, result
    assert (f.targets[2] / "collision").read_bytes() == b"current private evidence"
    outcome = result["outcomes"][2]
    assert outcome["boundary"] is None
    with tarfile.open(Path(outcome["destination"]).parent / "before.tar") as archive:
        assert archive.extractfile("./collision").read() == b"current private evidence"


def test_reconciliation_requires_merged_authority_exact_mode_and_destination(reconciliation, monkeypatch):
    f = reconciliation
    monkeypatch.chdir(f.repo)
    assert apply.main(reconciliation_args(f) + ["--apply", "--operation-root", str(f.operation)]) == 2
    with pytest.raises(apply.Hold, match="plan does not match"):
        apply.apply_plan(f.repo, f.reconcile_plan)
    (f.repo / apply.TOOL_PATH).write_bytes(b"unlanded reconciliation tool\n")
    with pytest.raises(apply.Hold, match="Unlanded|modified"):
        run_reconciliation(f)
    assert not f.reconcile_operation.exists()


def residual_fixture(f, monkeypatch, *, shell_count=1, dev=False, wave_id=None, orphan_rows=None):
    import workingrcx_fleet_census as census_tool
    import workingrcx_fleet_classification as classifier
    git(f, f.repo, "checkout", "-qb", "founder/primary")
    shells = []
    for index in range(shell_count):
        shell = f.root / f"WorkingRCX-retired-shell-{index:02d}"
        bus = shell / ".agent_bus-retired/observability"
        bus.mkdir(parents=True)
        (bus / "events.jsonl").write_bytes(b'{"terminal":true}\n')
        shells.append(shell)
    if dev:
        target = f.root / "workingrcx_clarolesfull_20260627"
        git(f, f.repo, "worktree", "add", str(target), "dev")
        (target / "tracked").write_bytes(b"held dev work\n")
        git(f, target, "stash", "push", "-m", "held TASKS history")
        f.held_stash = git(f, target, "rev-parse", "refs/stash")
        (target / "tracked").write_bytes(b"current dev WIP\n")
        (target / "new-evidence").write_bytes(b"\xffuntracked dev\n")
        f.local_dev = target
    classification_rel, census_rel, plan_rel = apply.residual_paths(wave_id or apply.RESIDUAL_WAVE_ID)
    census = census_tool.census(str(f.root), str(f.repo), comparison_commit=f.landed if wave_id else None)
    census_path = f.repo / census_rel
    census_path.write_bytes(apply.encoded(census))
    classification = classifier.classify(census, source_sha256=apply.digest(census_path.read_bytes()),
        base_commit=f.landed, carrier=str(f.repo), landed=False, residual=True, wave_id=wave_id)
    expected_actions = {str(f.repo): "UNTOUCHED_HOLD",
                        **{str(t): "PRESERVE_WORKTREE" for t in f.targets},
                        **{str(s): "PRESERVE_BUS_SHELL" for s in shells}}
    if dev:
        expected_actions[str(f.local_dev)] = "SYNC_LOCAL_DEV"
    assert {r["path"]: r["proposed_action"] for r in classification["entries"]} == expected_actions, json.dumps([
        dict(path=r["path"], action=r["proposed_action"], reasons=r["reasons"], errors=r["source"]["errors"])
        for r in classification["entries"]
    ], indent=2)
    classification_path = f.repo / classification_rel
    classification_path.write_bytes(apply.encoded(classification))
    sha = apply.digest(classification_path.read_bytes())
    if wave_id:
        (f.repo / f"reports/control_plane/{wave_id}_useful_work.json").write_bytes(
            apply.encoded(classifier.useful_work_report(classification, sha)))
    if orphan_rows is not None:
        (f.repo / f"reports/control_plane/{wave_id}_orphan_owner_evidence.json").write_bytes(
            apply.encoded(dict(schema_version=1, wave_id=wave_id, comparison_commit=f.landed,
                               mutation_authorized=False, rows=orphan_rows)))
    plan = apply.build_residual_plan(f.repo, classification_path, sha, wave_id=wave_id or apply.RESIDUAL_WAVE_ID)
    (f.repo / plan_rel).write_bytes(apply.encoded(plan))
    for rel in ("mu/tools/executors/workingrcx_fleet_census.py",
                "mu/tools/executors/workingrcx_fleet_classification.py",
                "mu/tools/observability/pipeline_agent_pager.py"):
        path = f.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((REPO_ROOT / rel).read_bytes())
    (f.repo / "tracked").write_bytes(b"new authority dev revision\n")
    f.residual_authority = commit(f, "reviewed residual classification/tool/plan")
    git(f, f.repo, "push", "-q", "origin", "HEAD:dev")
    f.residual_plan, f.shells = plan, shells
    return plan


def retirement_fixture(f, *, wave="fixture-real-retirement", renew=False, stale_device=False,
                       missing_paths=(), historical_paths=()):
    """Fresh native authority in the existing /tmp-only real Git fixture."""
    import workingrcx_fleet_census as census_tool
    import workingrcx_fleet_classification as classifier
    classification_rel, census_rel, plan_rel = apply.residual_paths(wave)
    observed = census_tool.census(str(f.root), str(f.repo), comparison_commit=f.landed, retirement=True)
    if stale_device:
        # Model the captured pre-reboot authority, retaining inode and mode.
        for row in observed["entries"]:
            row["filesystem_identity"]["device"] += 1
    (f.repo / census_rel).write_bytes(apply.encoded(observed))
    classified = classifier.classify(observed, source_sha256=apply.digest(apply.encoded(observed)),
        base_commit=f.landed, carrier=str(f.repo), landed=False, residual=True, wave_id=wave, retirement=True,
        retirement_predecessor=f.landed if renew else None,
        missing_paths=missing_paths, historical_paths=historical_paths)
    raw = apply.encoded(classified)
    (f.repo / classification_rel).write_bytes(raw)
    sha = apply.digest(raw)
    (f.repo / f"reports/control_plane/{wave}_useful_work.json").write_bytes(
        apply.encoded(classifier.useful_work_report(classified, sha)))
    if renew:
        (f.repo / f"reports/control_plane/{wave}_useful_work_coverage.json").write_bytes(
            apply.encoded(classifier.retirement_coverage_report(classified, sha)))
    if missing_paths:
        evidence = dict(wave_id=wave, census_sha256=apply.digest(apply.encoded(observed)),
            comparison_commit=f.landed, mutation_authorized=False, entry_count=len(missing_paths),
            entries=[dict(path=r['path'], current=r['missing_registration'],
                          owner=dict(task='FLEET-CLEANUP-APPLY-ACTION-RECONCILIATION'))
                     for r in observed['entries'] if r['path'] in missing_paths])
        (f.repo / f"reports/control_plane/{wave}_missing_registration_evidence.json").write_bytes(apply.encoded(evidence))
    plan = apply.build_residual_plan(f.repo, f.repo / classification_rel, sha, wave_id=wave)
    (f.repo / plan_rel).write_bytes(apply.encoded(plan))
    for rel in ("mu/tools/executors/workingrcx_fleet_census.py",
                "mu/tools/executors/workingrcx_fleet_classification.py",
                "mu/tools/executors/worktree_lifecycle.py", "mu/tools/observability/pipeline_agent_pager.py"):
        path = f.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((REPO_ROOT / rel).read_bytes())
    authority = commit(f, "fresh finite retirement authority")
    git(f, f.repo, "push", "-q", "origin", "HEAD:dev")
    operation = plan["operations"][0]
    kwargs = dict(authority_commit=authority, batch=operation["batch"], operation_root=Path(operation["operation_root"]))
    return plan, kwargs


def test_real_retirement_renewal_after_device_hold_preserves_spent_authority(fleet, monkeypatch):
    import workingrcx_fleet_classification as classifier
    f = fleet
    monkeypatch.setattr(classifier, "LANDED_FLEET", str(f.root))
    (f.targets[0] / "tracked").write_bytes(b"staged original intent\n")
    git(f, f.targets[0], "add", "tracked")
    (f.targets[0] / "tracked").write_bytes(b"unstaged original intent\n")
    original_index = (f.common / "worktrees" / f.targets[0].name / "index").read_bytes()
    before = [apply.tree_manifest(target) for target in f.targets]
    registrations = apply.registration_paths(f.repo)
    old, old_args = retirement_fixture(f, wave="fixture-preboot-retirement", renew=True, stale_device=True)
    result = apply.apply_residual_plan(f.repo, old, **old_args)
    assert result["outcome_counts"] == {"HOLD": 4}
    assert result["registration_delta"] == 0
    assert result["before_prefix_directories"] == result["after_prefix_directories"]
    assert all(row["reason"] == "Target filesystem identity drift" and row["boundary"] is None
               for row in result["outcomes"])
    assert apply.verify_residual_plan(f.repo, old, **old_args)["verified_outcomes"] == {"HOLD": 4}
    assert [apply.tree_manifest(target) for target in f.targets] == before
    assert (f.common / "worktrees" / f.targets[0].name / "index").read_bytes() == original_index
    assert apply.registration_paths(f.repo) == registrations
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, old, **old_args)
    preserved = [*old_args["operation_root"].rglob("*.json"),
        *f.repo.glob(f"reports/control_plane/{old['wave_id']}_*.json"),
        f.common / ("rcx_fleet_apply_" + old["operations"][0]["operation_id"] + ".json")]
    old_bytes = {path: path.read_bytes() for path in preserved}

    f.landed = old_args["authority_commit"]
    fresh, fresh_args = retirement_fixture(f, wave="fixture-postboot-retirement", renew=True)
    assert fresh["classification_sha256"] != old["classification_sha256"]
    assert fresh["operations"][0]["operation_id"] != old["operations"][0]["operation_id"]
    assert fresh_args["operation_root"] != old_args["operation_root"]
    assert fresh["retirement_authority"]["predecessor_commit"] == old_args["authority_commit"]
    evidence = apply.retirement_evidence_report(f.repo, fresh)
    assert all(check["status"] == "MATCH" for check in evidence["current_identity_checks"])
    assert evidence["prior_operation_summaries"] == [dict(
        path=str(old_args["operation_root"] / "summary.json"),
        sha256=apply.file_hash(old_args["operation_root"] / "summary.json"),
        recorded_outcome_counts={"HOLD": 4}, before_prefix_directories=5,
        after_prefix_directories=5, registration_delta=0, replay_authorized=False)]
    result = apply.apply_residual_plan(f.repo, fresh, **fresh_args)
    assert result["outcome_counts"] == {"RETIRED": 4}, result
    assert result["registration_delta"] == -4
    assert apply.verify_residual_plan(f.repo, fresh, **fresh_args)["batch_complete"]
    for target, manifest in zip(f.targets, before):
        entry = next(row for row in fresh["entries"] if row["path"] == str(target))
        destination = Path(entry["destination"])
        assert not target.exists() and apply.tree_manifest(destination) == manifest
        assert entry["retirement_evidence"]["prior_owners"][0]["status"] == "HOLD"
    first = next(row for row in fresh["entries"] if row["path"] == str(f.targets[0]))
    recovery = Path(first["destination"]).parent / "recovery.git"
    assert (recovery / "index").read_bytes() == original_index
    assert old_bytes == {path: path.read_bytes() for path in preserved}
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, old, **old_args)


@pytest.mark.parametrize("field", ["wave_id", "predecessor_commit", "census_sha256", "missing"])
def test_real_retirement_plan_rejects_mismatched_renewal_authority(fleet, monkeypatch, field):
    import workingrcx_fleet_classification as classifier
    f = fleet
    monkeypatch.setattr(classifier, "LANDED_FLEET", str(f.root))
    plan, kwargs = retirement_fixture(f, renew=True)
    classification = f.repo / plan["classification_path"]
    data = json.loads(classification.read_bytes())
    if field == "missing":
        data.pop("retirement_authority")
    else:
        data["retirement_authority"][field] = "unbound"
    classification.write_bytes(apply.encoded(data))
    with pytest.raises(apply.Hold, match="authority"):
        apply.build_residual_plan(f.repo, classification, apply.file_hash(classification), wave_id=plan["wave_id"])
    assert not kwargs["operation_root"].exists()
    assert all(target.exists() for target in f.targets)


def test_real_retirement_renewal_coverage_requires_committed_bytes_and_index(fleet):
    f = fleet
    plan, kwargs = retirement_fixture(f, renew=True)
    coverage_rel = Path(f"reports/control_plane/{plan['wave_id']}_useful_work_coverage.json")
    coverage = f.repo / coverage_rel
    original = coverage.read_bytes()
    changed = json.loads(original)
    changed["comparison_commit"] = f.original
    coverage.write_bytes(apply.encoded(changed))
    with pytest.raises(apply.Hold, match="coverage authority"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    coverage.write_bytes(original)
    git(f, f.repo, "update-index", "--assume-unchanged", str(coverage_rel))
    with pytest.raises(apply.Hold, match="authority index/mode identity"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert not kwargs["operation_root"].exists()
    assert not (f.common / ("rcx_fleet_apply_" + plan["operations"][0]["operation_id"] + ".json")).exists()


def test_real_retirement_detached_divergent_clone_index_and_history(fleet, monkeypatch):
    f = fleet
    target = f.targets[0]
    git(f, target, "checkout", "--detach")
    (target / "local-code").write_bytes(b"detached local commit\n")
    git(f, target, "add", "local-code")
    git(f, target, "commit", "-qm", "retained detached implementation")
    local = git(f, target, "rev-parse", "HEAD")
    (target / "index-only").write_bytes(b"staged intent absent from worktree\n")
    git(f, target, "add", "index-only")
    staged = git(f, target, "rev-parse", ":index-only")
    (target / "index-only").unlink()
    (target / "tracked").write_bytes(b"staged replacement\n")
    git(f, target, "add", "tracked")
    (target / "tracked").write_bytes(b"unstaged follow-up\n")
    raw_index = (Path(git(f, target, "rev-parse", "--absolute-git-dir")) / "index").read_bytes()
    (f.targets[1] / "unique-code").write_bytes(b"named local history\n")
    git(f, f.targets[1], "add", "unique-code")
    git(f, f.targets[1], "commit", "-qm", "non ancestor source")
    named_head = git(f, f.targets[1], "rev-parse", "HEAD")
    clone = f.root / "WorkingRCX-standalone-clone"
    git(f, f.repo, "clone", "-q", "--no-local", str(f.repo), str(clone))
    git(f, clone, "checkout", "-qb", "clone-history")
    (clone / "private-clone-work").write_bytes(b"private source history\n")
    git(f, clone, "add", "private-clone-work")
    git(f, clone, "commit", "-qm", "clone private branch")
    clone_head = git(f, clone, "rev-parse", "HEAD")
    plan, kwargs = retirement_fixture(f)
    entries = {e["path"]: e for e in plan["entries"]}
    assert entries[str(target)]["action"] == "RETIRE_WORKTREE"
    assert entries[str(f.targets[1])]["action"] == "RETIRE_WORKTREE"
    assert entries[str(clone)]["action"] == "RETIRE_CLONE"
    assert entries[str(f.repo)]["action"] == "UNTOUCHED_HOLD"
    before = apply.registration_paths(f.repo)
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"RETIRED": 5}, result
    assert result["registration_delta"] == -4
    assert apply.registration_paths(f.repo) == before - {str(t) for t in f.targets}
    assert result["before_prefix_directories"] - result["after_prefix_directories"] == 5
    for source, head in ((target, local), (f.targets[1], named_head), (clone, clone_head)):
        entry = entries[str(source)]
        destination = Path(entry["destination"])
        recovery = destination.parent / "recovery.git"
        assert not source.exists()
        assert git(f, recovery, "rev-parse", "HEAD") == head
        assert git(f, recovery, "fsck", "--full", "--strict") is not None
    dest = Path(entries[str(target)]["destination"])
    assert (dest / "tracked").read_bytes() == b"unstaged follow-up\n"
    assert (dest / "ignored-evidence/private.bin").read_bytes() == b"\x00private evidence\xff\n"
    assert (dest.parent / "recovery.git/index").read_bytes() == raw_index
    assert git(f, dest.parent / "recovery.git", "cat-file", "blob", staged) == "staged intent absent from worktree"
    assert git(f, f.repo, "rev-parse", entries[str(f.targets[1])]["source_identity"]["branch"]) == named_head
    verified = apply.verify_residual_plan(f.repo, plan, **kwargs)
    assert verified["batch_complete"] and verified["verified_outcomes"] == {"RETIRED": 5}
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    (dest.parent / "recovery.git/index").write_bytes(b"corrupt independent staged recovery")
    with pytest.raises(apply.Hold, match="recovery/index changed"):
        apply.verify_residual_plan(f.repo, plan, **kwargs)


def test_real_retirement_inherits_spent_archival_receipts_without_replay(fleet):
    f = fleet
    moved = apply.apply_plan(f.repo, f.plan)
    assert moved["outcome_counts"] == {"MOVED": 4}
    originals = {p: p.read_bytes() for p in f.operation.rglob("*.json") if "worktree" not in p.parts}
    owner_path = Path(moved["outcomes"][0]["destination"]).parent / "outcome.json"
    value = json.loads(owner_path.read_bytes())
    # The observed retained-owner schema; fresh action must carry it verbatim.
    value["landing_owner"] = dict(task="FLEET-CLEANUP-APPLY-ACTION-RECONCILIATION",
        wave_id="original-owner", status="PENDING_NATIVE_LANDING_REVIEW", scope=["original-code"])
    owner_path.write_bytes(apply.encoded(value))
    originals[owner_path] = owner_path.read_bytes()
    plan, kwargs = retirement_fixture(f)
    admitted = [e for e in plan["entries"] if e["action"] != "UNTOUCHED_HOLD"]
    assert len(admitted) == 4 and all(e["action"] == "RETIRE_ARCHIVE" for e in admitted)
    assert any(e["landing_owner"] == value["landing_owner"] for e in admitted)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"RETIRED": 4}, result
    assert result["registration_delta"] == -4
    assert {p: p.read_bytes() for p in originals} == originals
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]


@pytest.mark.parametrize("captured", BINDING_CAPTURE["raw_index_object_omission"]["proof"]["cases"],
                         ids=lambda c: str(c["index"]))
def test_raw_index_cache_tree_closure_is_independent_and_byte_exact(fleet, captured):
    f, target = fleet, fleet.targets[0]
    assert captured["fsck_exit"] == 8 and captured["objects"][0]["source_type"] == "tree"
    nested = target / "index-only/subtree/leaf"
    nested.parent.mkdir(parents=True)
    nested.write_text("cache-tree regression for " + captured["objects"][0]["oid"])
    git(f, target, "add", "index-only")
    tree = git(f, target, "write-tree")
    assert tree not in git(f, target, "rev-list", "--objects", "--all", "--reflog")
    # The bytes whose recovery failed in the six captured cases must survive;
    # write-tree/refresh in preservation would mask the actual omission.
    index = Path(git(f, target, "rev-parse", "--absolute-git-dir")) / "index"
    original = index.read_bytes()
    nested.unlink()
    plan, kwargs = retirement_fixture(f, renew=True)
    assert index.read_bytes() == original
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"RETIRED": 4}, result
    entry = next(e for e in plan["entries"] if e["path"] == str(target))
    directory = Path(entry["destination"]).parent
    recovery = directory / "recovery.git"
    assert (recovery / "index").read_bytes() == original
    with tarfile.open(directory / "gitdir-before.tar") as archive:
        assert archive.extractfile("./index").read() == original
    assert git(f, recovery, "cat-file", "-t", tree) == "tree"
    assert git(f, recovery, "cat-file", "blob", tree + ":index-only/subtree/leaf") == (
        "cache-tree regression for " + captured["objects"][0]["oid"])
    assert not (recovery / "objects/info/alternates").exists()
    git(f, recovery, "fsck", "--full", "--strict")
    proof = json.loads((directory / "recovery.json").read_bytes())
    assert tree + " tree" in proof["index_objects"]
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]
    (directory / "index-objects.pack").write_bytes(b"corrupt closure pack")
    with pytest.raises(apply.Hold, match="preservation bytes changed"):
        apply.verify_residual_plan(f.repo, plan, **kwargs)


def historical_owner_archive(f, monkeypatch, records):
    """Create a real consumed native move receipt at the captured historical time."""
    class HistoricalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 9, 15, 12, tzinfo=timezone.utc).astimezone(tz)

    target = f.targets[0]
    for name, value in records.items():
        value = deepcopy(value)
        if "lock_path" in value:
            value["lock_path"] = str(target / name)
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(apply.encoded(value))
    # Model original admission with absent historical PIDs. The fresh admission
    # below uses its own live process-creation evidence and real flock checks.
    with monkeypatch.context() as context:
        context.setattr(boundary, "datetime", HistoricalClock)
        context.setattr(apply, "_absent_pid", lambda pid: type(pid) is int and pid > 0)
        plan = residual_fixture(f, context, shell_count=0, wave_id="fixture-historical-owner-move")
        operation = plan["operations"][0]
        result = apply.apply_residual_plan(f.repo, plan, authority_commit=f.residual_authority,
            batch=1, operation_root=Path(operation["operation_root"]))
    assert result["outcome_counts"] == {"MOVED": 4}, result
    destination = Path(next(e for e in plan["entries"] if e["path"] == str(target))["destination"])
    fresh, kwargs = retirement_fixture(f, renew=True)
    entry = next(e for e in fresh["entries"] if e["path"] == str(destination))
    return destination, entry, fresh, kwargs


def test_all_forty_relocated_locks_require_the_original_consumed_move(fleet, monkeypatch):
    f, records = fleet, {}
    cases = BINDING_CAPTURE["historical_lock_binding"]["proof"]["cases"]
    assert len(cases) == 40
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    for i, captured in enumerate(cases):
        lock = captured["locks"][0]
        assert lock["original_bound_path_matches"] and not lock["current_path_matches"]
        # Isolate captured bus names so repeated .agent_bus/meta names can live
        # in one disposable source; preserve each holder/timestamp/path shape.
        parts = Path(lock["relative_path"]).parts
        name = str(Path(parts[0] + f"-captured-{i}", *parts[1:]))
        records[name] = {**lock["metadata"], "pid": child.pid}
    target, entry, plan, kwargs = historical_owner_archive(f, monkeypatch, records)
    before = apply.tree_manifest(target)
    evidence = entry["retirement_evidence"]
    observed = apply.native_idle(target, before, reconcile_r1=True, retirement_evidence=evidence)
    assert len(observed["historical_records"]) == 40
    with pytest.raises(apply.Hold):
        apply.native_idle(target, before, reconcile_r1=True)
    forged = deepcopy(evidence)
    forged["preserved_operation"]["source_identity"]["path"] += "-unrelated"
    with pytest.raises(apply.Hold, match="source/archive binding"):
        apply.native_idle(target, before, reconcile_r1=True, retirement_evidence=forged)
    lock = target / next(iter(records))
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(apply.Hold, match="lock is active"):
            apply.inspect_retirement(f.repo, entry)
    original_bytes = lock.read_bytes()
    value = json.loads(original_bytes)
    value["lock_path"] += "-arbitrary-old-path"
    lock.write_bytes(apply.encoded(value))
    with pytest.raises(apply.Hold, match="source/archive binding"):
        apply.inspect_retirement(f.repo, entry)
    lock.write_bytes(original_bytes)
    assert apply.tree_manifest(target) == before
    originals = {p: p.read_bytes() for p in target.parent.glob("*.json")}
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"RETIRED": 4}, result
    assert {p: p.read_bytes() for p in originals} == originals
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]


@pytest.mark.parametrize("kind", ["lock", "status"])
@pytest.mark.parametrize("process", ["reused", "original", "uncertain", "racing"])
def test_captured_pid_reuse_requires_creation_identity_and_historical_bytes(fleet, monkeypatch, kind, process):
    f = fleet
    if kind == "lock":
        captured = BINDING_CAPTURE["historical_lock_binding"]["proof"]["cases"]
        lock = next(c["locks"][0] for c in captured if c["index"] == 132)
        name, value = lock["relative_path"], lock["metadata"]
        pid, started = 2657, "Sat Sep 26 20:29:02 2026\n"
    else:
        record = BINDING_REPORT["captured_status_records"][0]
        value = record["value"]
        name = str(Path(*Path(record["path"]).parts[-3:]))
        pid, started = 1595, "Sat Sep 26 20:20:25 2026\n"
    target, entry, plan, kwargs = historical_owner_archive(f, monkeypatch, {name: value})
    before = (target / name).read_bytes()
    monkeypatch.setattr(apply, "_absent_pid", lambda candidate: candidate != pid)
    real_run, probes = subprocess.run, []
    def process_identity(args, **options):
        if args[:4] == ["ps", "-p", str(pid), "-o"]:
            probes.append(args)
            assert args[4] == "lstart=" and options["env"]["TZ"] == "UTC"
            output = started if process == "reused" else "Thu Sep 10 10:23:50 2026\n"
            if process == "uncertain":
                output = "unavailable"
            if process == "racing" and len(probes) % 2:
                output = started
            return subprocess.CompletedProcess(args, 0, output, "")
        return real_run(args, **options)
    monkeypatch.setattr(subprocess, "run", process_identity)
    if process == "reused":
        apply.inspect_retirement(f.repo, entry)
        # A process using the source still holds even if recorded PID identity
        # is obsolete. Exercise the production whole-tree process probe.
        require_system_lsof(target, f.lsof.response)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=target)
        try:
            monkeypatch.setattr(apply, "process_idle", f.original_idle)
            with pytest.raises(apply.Hold):
                apply.inspect_retirement(f.repo, entry)
        finally:
            child.terminate()
            child.wait(timeout=10)
        result = apply.apply_residual_plan(f.repo, plan, **kwargs)
        assert result["outcome_counts"] == {"RETIRED": 4}, result
        assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]
        target = Path(entry["destination"])
    else:
        with pytest.raises(apply.Hold, match="live|uncertain"):
            apply.inspect_retirement(f.repo, entry)
    assert probes and (target / name).read_bytes() == before


@pytest.mark.parametrize("fault", [None, "missing", "device", "inode", "journal", "history", "marker", "stash"])
def test_prepared_journal_device_transition_requires_fresh_exact_binding(fleet, fault):
    f, target = fleet, fleet.targets[0]
    (target / "tracked").write_text("retained PREPARED work\n")
    ident = boundary.bind_terminal_target_identity(target, base_branch="dev")
    def stop(stage, _manifest):
        if stage == "after_prepared":
            raise RuntimeError("retain original PREPARED owner")
    with apply.safe_git_environment(network=True):
        result = boundary.sync_primary_worktree_to_base(f.repo, "dev", target_identity=ident,
            checkpoint=stop, log=lambda _: None)
    journal = Path(result["primary_sync_transaction_path"])
    value = json.loads(journal.read_bytes())
    value["worktree_identity"]["device"] = target.stat().st_dev - 2
    if fault == "history":
        value["state_history"].append(dict(state="SYNC_STARTED"))
    if fault == "marker":
        value["stash_marker"] = ""
    if fault == "stash":
        value["stash_oid"] = f.original
    journal.write_bytes(apply.encoded(value))
    original = journal.read_bytes()
    index = (f.common / "worktrees" / target.name / "index").read_bytes()
    plan, kwargs = retirement_fixture(f, renew=True)
    entry = next(e for e in plan["entries"] if e["path"] == str(target))
    if fault == "missing":
        entry.pop("prepared_owner_bindings")
    if fault in {"device", "inode"}:
        entry["prepared_owner_bindings"][0]["current_identity"]["filesystem_identity"][fault] += 1
    if fault == "journal":
        journal.write_bytes(original + b"\n")
        original = journal.read_bytes()
    if fault:
        with pytest.raises(apply.Hold):
            apply.inspect_retirement(f.repo, entry)
        assert (f.common / "worktrees" / target.name / "index").read_bytes() == index
    else:
        binding = entry["prepared_owner_bindings"][0]
        assert binding["original_identity"]["device"] != binding["current_identity"]["filesystem_identity"]["device"]
        assert binding["journal_sha256"] == apply.digest(original)
        outcome = apply.apply_residual_plan(f.repo, plan, **kwargs)
        assert outcome["outcome_counts"] == {"RETIRED": 4}, outcome
        assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]
        with pytest.raises(apply.Hold, match="consumed"):
            apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert journal.read_bytes() == original


def test_real_retirement_preserves_captured_dangling_config_fifo_and_pending_owner(fleet):
    f = fleet
    link = f.targets[0] / ".agent_bus-fix54r2/bridge_config.json"
    link.parent.mkdir()
    link.symlink_to("/tmp/rcx-fix54-bootstrap-adapter/bridge_config.json")
    fifo = f.targets[1] / ".scratch/phase-b-r2/pytest/test_metadata_rejects_fifo_wit0/mu/tools/executors/executor_common.py"
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)
    with (f.common / "info/exclude").open("a") as stream:
        stream.write("\n.scratch/\n")
    pending = f.targets[2]
    (pending / "tracked").write_bytes(b"preserved original pending intent\n")
    ident = boundary.bind_terminal_target_identity(pending, base_branch="dev")
    def stop(stage, _manifest):
        if stage == "after_prepared":
            raise RuntimeError("stop at the captured PREPARED boundary")
    with apply.safe_git_environment(network=True):
        result = boundary.sync_primary_worktree_to_base(f.repo, "dev", target_identity=ident,
            checkpoint=stop, log=lambda _: None)
    journal = Path(result["primary_sync_transaction_path"])
    original = journal.read_bytes()
    assert json.loads(original)["state"] == "PREPARED"
    plan, kwargs = retirement_fixture(f)
    outcome = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert outcome["outcome_counts"] == {"RETIRED": 4}, outcome
    assert journal.read_bytes() == original
    entries = {e["path"]: e for e in plan["entries"]}
    dest_link = Path(entries[str(f.targets[0])]["destination"]) / link.relative_to(f.targets[0])
    assert os.readlink(dest_link) == "/tmp/rcx-fix54-bootstrap-adapter/bridge_config.json"
    dest_fifo = Path(entries[str(f.targets[1])]["destination"]) / fifo.relative_to(f.targets[1])
    import stat
    assert stat.S_ISFIFO(dest_fifo.lstat().st_mode)
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]


def test_real_retirement_source_drift_holds_individually_and_cannot_replay_callback(fleet, monkeypatch):
    f = fleet
    plan, kwargs = retirement_fixture(f)
    (f.targets[0] / "tracked").write_bytes(b"new valuable source after committed inventory\n")
    execute = boundary.execute_terminal_retirement_once
    captured = []
    def remember(repo, binding, **options):
        captured.append(binding)
        return execute(repo, binding, **options)
    monkeypatch.setattr(boundary, "execute_terminal_retirement_once", remember)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"HOLD": 1, "RETIRED": 3}, result
    assert f.targets[0].exists()
    assert "Useful-work/index evidence changed" in result["outcomes"][0]["reason"]
    with apply.safe_git_environment(network=True):
        replay = execute(f.repo, captured[0], terminal_action=lambda: pytest.fail("replayed retirement"), log=lambda _: None)
    assert not replay["action_invoked"] and "already attempted" in replay["reason"]


def test_real_retirement_interrupted_registration_remove_preserves_recovery_and_peers(fleet, monkeypatch):
    f = fleet
    plan, kwargs = retirement_fixture(f)
    actual_git = apply.git
    failed = False
    def interrupt(root, *args, **options):
        nonlocal failed
        if args[:2] == ("worktree", "remove") and not failed:
            failed = True
            raise apply.Hold("registration remove interrupted after preservation rename")
        return actual_git(root, *args, **options)
    monkeypatch.setattr(apply, "git", interrupt)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"INCOMPLETE": 1, "RETIRED": 3}, result
    assert result["registration_delta"] == -3
    assert result["before_prefix_directories"] - result["after_prefix_directories"] == 4
    incomplete = result["outcomes"][0]
    destination = Path(incomplete["destination"])
    assert destination.exists() and not f.targets[0].exists()
    assert incomplete["boundary"]["authority_consumed"]
    assert incomplete["boundary"]["action_succeeded"] is False
    assert git(f, destination.parent / "recovery.git", "rev-parse", "HEAD") == f.original
    assert str(f.targets[0]) in apply.registration_paths(f.repo)
    assert not apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)


def test_real_retirement_late_index_intent_survives_before_registration_removal(fleet, monkeypatch):
    f = fleet
    plan, kwargs = retirement_fixture(f)
    entry = next(e for e in plan["entries"] if e["path"] == str(f.targets[0]))
    admin = Path(entry["source_identity"]["git_dir"])
    original = (admin / "index").read_bytes()
    rename = os.rename
    def late_index(source, destination):
        rename(source, destination)
        if source == f.targets[0]:
            git(f, destination, "--git-dir", str(admin), "--work-tree", str(destination),
                "rm", "--cached", "tracked")
    monkeypatch.setattr(apply.os, "rename", late_index)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"INCOMPLETE": 1, "RETIRED": 3}, result
    assert admin.exists() and (admin / "index").read_bytes() != original
    destination = Path(entry["destination"])
    assert (destination.parent / "recovery.git/index").read_bytes() == original
    assert str(f.targets[0]) in apply.registration_paths(f.repo)
    assert "index/admin changed" in result["outcomes"][0]["reason"]


def test_real_retirement_native_live_owner_holds_before_preservation(fleet):
    f = fleet
    status = f.targets[0] / ".agent_bus/recovery/status.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps(dict(state="running", active=True, owner_pid=os.getpid())))
    original = status.read_bytes()
    plan, kwargs = retirement_fixture(f)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"HOLD": 1, "RETIRED": 3}, result
    held = result["outcomes"][0]
    assert held["reason"] == "Native process identity remains live"
    assert status.read_bytes() == original and held["boundary"] is None
    assert not (Path(held["destination"]).parent / "before.tar").exists()


def test_real_retirement_retains_original_landing_owner_from_spent_hold(fleet, monkeypatch):
    f = fleet
    target = f.targets[0]
    (target / "tracked").write_bytes(b"original useful work still awaiting landing\n")
    status = target / ".agent_bus/recovery/status.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps(dict(state="running", active=True, owner_pid=os.getpid())))
    old_plan = residual_fixture(f, monkeypatch, shell_count=0, wave_id="prior-retained-owner")
    old_operation = old_plan["operations"][0]
    old_result = apply.apply_residual_plan(f.repo, old_plan, authority_commit=f.residual_authority,
        batch=old_operation["batch"], operation_root=Path(old_operation["operation_root"]))
    assert old_result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}, old_result
    original_owner = old_result["outcomes"][0]["landing_owner"]
    receipts = {p: p.read_bytes() for p in Path(old_operation["operation_root"]).glob("*/outcome.json")}
    status.unlink()  # Disposable original owner exits before fresh observation.
    f.landed = f.residual_authority
    plan, kwargs = retirement_fixture(f)
    entry = next(e for e in plan["entries"] if e["path"] == str(target))
    assert entry["landing_owner"] == original_owner
    assert entry["inherited_landing_owners"] == [original_owner]
    assert entry["current_landing_review"]["wave_id"] == plan["wave_id"]
    assert "tracked" in entry["current_landing_review"]["scope"]
    assert entry["retirement_evidence"]["prior_owners"][0]["status"] == "HOLD"
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"RETIRED": 4}, result
    assert next(o for o in result["outcomes"] if o["source_identity"]["path"] == str(target))["landing_owner"] == original_owner
    assert {p: p.read_bytes() for p in receipts} == receipts
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]


def test_orphan_retirement_preserves_work_and_spent_claims_while_live_peer_holds(fleet, monkeypatch):
    f = fleet
    owner = subprocess.Popen([sys.executable, "-c", "pass"])
    owner.wait(timeout=10)
    saved, orphan_rows = {}, []
    for index, capture_index in enumerate((0, 2, 7, 1)):
        target = f.targets[index]
        status, _ = orphan_record(target, ORPHAN_RECORDS[capture_index],
                                 os.getpid() if index == 3 else owner.pid, owner.pid)
        claim = status.parent / "original-claim.json"
        claim.write_bytes(b'{"consumed":true,"attempts":3,"max_attempts":3}\n')
        saved[index] = {str(p.relative_to(target)): p.read_bytes() for p in (status, claim)}
        orphan_rows.append(dict(source=str(target), records=[
            dict(path=str(status.relative_to(target)), sha256=apply.file_hash(status))]))
    (f.targets[0] / "tracked").write_bytes(b"unlanded staged work\n")
    git(f, f.targets[0], "add", "tracked")
    (f.targets[0] / "tracked").write_bytes(b"unlanded unstaged work\n")
    plan = residual_fixture(f, monkeypatch, shell_count=0,
                            wave_id="orphan-owner-preservation-2026-09-23", orphan_rows=orphan_rows)
    assert plan["orphan_owner_evidence"]["sha256"]
    operation = plan["operations"][0]
    kwargs = dict(authority_commit=f.residual_authority, batch=operation["batch"],
                  operation_root=Path(operation["operation_root"]))
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"MOVED": 3, "HOLD": 1}, result
    for index, outcome in enumerate(result["outcomes"]):
        target = Path(outcome["destination"]) if outcome["status"] == "MOVED" else f.targets[index]
        assert {p: (target / p).read_bytes() for p in saved[index]} == saved[index]
        if index < 3:
            assert not f.targets[index].exists()
            assert len(outcome["process_checks"]) == 4
            assert all(check["native_ownership"]["orphaned_recovery"] for check in outcome["process_checks"])
            with tarfile.open(target.parent / "before.tar") as archive:
                assert all(archive.extractfile("./" + p).read() == raw for p, raw in saved[index].items())
    landed_owner = result["outcomes"][0]["landing_owner"]
    assert landed_owner["status"] == "PENDING_NATIVE_LANDING_REVIEW"
    assert landed_owner["source_path"] == str(f.targets[0])
    assert "tracked" in landed_owner["scope"]
    assert result["outcomes"][3]["reason"] == "Native process identity remains live"
    evidence = apply.tree_manifest(kwargs["operation_root"])
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["verified_outcomes"] == result["outcome_counts"]
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert apply.tree_manifest(kwargs["operation_root"]) == evidence


def test_changed_frozen_orphan_status_holds_before_preparation_and_peers_continue(fleet, monkeypatch):
    f = fleet
    owner = subprocess.Popen([sys.executable, "-c", "pass"])
    owner.wait(timeout=10)
    target = f.targets[0]
    status, value = orphan_record(target, ORPHAN_RECORDS[0], owner.pid)
    rows = [dict(source=str(target), records=[dict(path=str(status.relative_to(target)),
                                                 sha256=apply.file_hash(status))])]
    plan = residual_fixture(f, monkeypatch, shell_count=0,
                            wave_id="frozen-orphan-status-2026-09-23", orphan_rows=rows)
    value["detail"] += " changed after the frozen observation"
    status.write_bytes(apply.encoded(value))
    before = apply.tree_manifest(target)
    monkeypatch.setattr(apply, "process_idle", f.original_idle)
    operation = plan["operations"][0]
    kwargs = dict(authority_commit=f.residual_authority, batch=operation["batch"],
                  operation_root=Path(operation["operation_root"]))
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 3}, result
    held = result["outcomes"][0]
    assert held["reason"] == "Native owner status differs from frozen retirement evidence"
    assert held["prepared_head"] is None and held["boundary"] is None
    assert apply.tree_manifest(target) == before
    assert not (Path(held["destination"]).parent / "before.tar").exists()
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["verified_outcomes"] == result["outcome_counts"]
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)


def test_fresh_wave_authority_is_isolated_and_keeps_prior_operations_immutable(fleet, monkeypatch):
    f = fleet
    prior = {name: (f.repo / name).read_bytes() for name in (
        apply.PLAN_PATH, apply.CLASSIFICATION_PATH)}
    wave = "fresh-native-lifecycle-2026-09-14"
    plan = residual_fixture(f, monkeypatch, wave_id=wave)
    assert not (f.repo / "mu/tools/executors/worktree_lifecycle.py").exists()
    assert plan["wave_id"] == wave
    operation = plan["operations"][0]
    assert operation["operation_id"].startswith(wave + "-")
    kwargs = dict(authority_commit=f.residual_authority, batch=1,
                  operation_root=Path(operation["operation_root"]))
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"MOVED": 5}, result
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"] is True
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert {name: (f.repo / name).read_bytes() for name in prior} == prior


def test_residual_bounded_operations_preserve_bytes_registration_and_no_replay(fleet, monkeypatch):
    f = fleet
    plan = residual_fixture(f, monkeypatch, shell_count=13)
    assert len(plan["operations"]) == 2
    assert all(len(o["source_indices"]) <= 12 for o in plan["operations"])
    original_branches = [git(f, t, "symbolic-ref", "HEAD") for t in f.targets]
    for operation in plan["operations"]:
        kwargs = dict(authority_commit=f.residual_authority, batch=operation["batch"],
                      operation_root=Path(operation["operation_root"]))
        result = apply.apply_residual_plan(f.repo, plan, **kwargs)
        assert result["outcome_counts"] == {"MOVED": len(operation["source_indices"])}, json.dumps(result, indent=2)
        verified = apply.verify_residual_plan(f.repo, plan, **kwargs)
        assert verified["batch_complete"] is True
        assert verified["recorded_before"] - verified["recorded_after"] == len(operation["source_indices"])
        with pytest.raises(apply.Hold, match="consumed"):
            apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert all(not t.exists() for t in [*f.targets, *f.shells])
    for branch in original_branches:
        assert git(f, f.repo, "rev-parse", branch) == f.residual_authority
    registrations = git(f, f.repo, "worktree", "list", "--porcelain")
    for entry in plan["entries"]:
        if entry["action"] == "PRESERVE_WORKTREE":
            assert entry["destination"] in registrations
            assert (Path(entry["destination"]) / "ignored-evidence/private.bin").read_bytes() == b"\x00private evidence\xff\n"
    # Tampered preserved bytes cannot verify even with a recorded success.
    shell_entry = next(e for e in plan["entries"] if e["action"] == "PRESERVE_BUS_SHELL")
    (Path(shell_entry["destination"]) / ".agent_bus-retired/observability/events.jsonl").write_bytes(b"changed")
    operation = next(o for o in plan["operations"] if shell_entry["source_index"] in o["source_indices"])
    with pytest.raises(apply.Hold, match="destination bytes"):
        apply.verify_residual_plan(f.repo, plan, authority_commit=f.residual_authority,
            batch=operation["batch"], operation_root=Path(operation["operation_root"]))


def test_residual_dirty_dev_sync_and_independent_changed_shell_hold(fleet, monkeypatch):
    f = fleet
    plan = residual_fixture(f, monkeypatch, dev=True)
    # A new file invalidates this shell's exact shape. Eligible peers still run.
    (f.shells[0] / "unexpected").write_bytes(b"valuable new WIP")
    operation = plan["operations"][0]
    kwargs = dict(authority_commit=f.residual_authority, batch=1,
                  operation_root=Path(operation["operation_root"]))
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"MOVED": 4, "HOLD": 1, "SYNCED_LOCAL_DEV": 1}, json.dumps(result, indent=2)
    held = next(o for o in result["outcomes"] if o["status"] == "HOLD")
    assert held["source_identity"]["path"] == str(f.shells[0])
    assert held["reason"] == "Residual shell shape changed"
    assert (f.shells[0] / "unexpected").read_bytes() == b"valuable new WIP"
    assert f.local_dev.is_dir() and f.shells[0].is_dir()
    assert git(f, f.local_dev, "rev-parse", "HEAD") == f.residual_authority
    assert git(f, f.local_dev, "symbolic-ref", "HEAD") == "refs/heads/dev"
    assert f.held_stash in git(f, f.repo, "stash", "list", "--format=%H").splitlines()
    assert (f.local_dev / "new-evidence").read_bytes() == b"\xffuntracked dev\n"
    outcome = next(o for o in result["outcomes"] if o["status"] == "SYNCED_LOCAL_DEV")
    stash = outcome["checkout_sync"]["tracked_wip_stash_oid"]
    assert git(f, f.repo, "show", stash + ":tracked") == "current dev WIP"
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"] is False


def test_residual_refuses_unlanded_authority_and_modified_manifest(fleet, monkeypatch):
    f = fleet
    plan = residual_fixture(f, monkeypatch)
    operation = plan["operations"][0]
    root = Path(operation["operation_root"])
    (f.repo / apply.TOOL_PATH).write_bytes(b"unreviewed tool")
    with pytest.raises(apply.Hold, match="uncommitted or modified"):
        apply.apply_residual_plan(f.repo, plan, authority_commit=f.residual_authority,
                                  batch=1, operation_root=root)
    assert not root.exists()
    forged = deepcopy(plan)
    forged["entries"][operation["source_indices"][0]]["destination"] = str(f.repo)
    with pytest.raises(apply.Hold, match="fresh classification"):
        apply.apply_residual_plan(f.repo, forged, authority_commit=f.residual_authority,
                                  batch=1, operation_root=root)
    assert all(t.exists() for t in f.targets)


def transaction_case(f, *, current=True, wip="clean"):
    import workingrcx_fleet_census as census_tool
    target = f.targets[0]
    if current:
        git(f, target, "merge", "--ff-only", f.landed)
    if wip == "mixed":
        (target / "wip.txt").write_bytes(b"staged useful bytes\n")
        git(f, target, "add", "wip.txt")
        (target / "wip.txt").write_bytes(b"unstaged useful bytes\n")
    elif wip == "deletion":
        git(f, target, "rm", "--", ".gitignore")
    elif wip == "overlap":
        (target / "tracked").write_bytes(b"staged overlapping bytes\n")
        git(f, target, "add", "tracked")
        (target / "tracked").write_bytes(b"unstaged overlapping bytes\n")
    directory = f.root / "transaction-evidence"
    directory.mkdir()
    useful = census_tool.useful_work(str(target), f.landed)
    entry = dict(source_identity={**f.candidates[0]["source_identity"], "HEAD": f.landed if current else f.original},
        path=str(target), destination=str(directory / "worktree"), action="PRESERVE_WORKTREE",
        owner="[FLEET-CLEANUP-APPLY-ACTION-RECONCILIATION]", comparison_commit=f.landed,
        useful_work=useful, landing_owner=None if useful["status"] == "COVERED" else dict(
            task="FLEET-CLEANUP-APPLY-ACTION-RECONCILIATION", wave_id="transaction-fixture-missing-work",
            source_path=str(target), source_branch=git(f, target, "symbolic-ref", "HEAD"),
            scope=[c["path"] for c in useful["changes"]], status="PENDING_NATIVE_LANDING_REVIEW"))
    return target, entry, directory


def stage_index_only(f, target):
    blob = subprocess.run([f.git, "-C", str(target), "hash-object", "-w", "--stdin"],
        input=b"late index-only useful work\n", env=f.env, capture_output=True, check=True).stdout.decode().strip()
    git(f, target, "update-index", "--cacheinfo", "100644," + blob + ",tracked")
    return blob


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o700])
def test_native_stash_keeps_git_identity_and_restores_filesystem_permissions(fleet, mode):
    f = fleet
    target, entry, directory = transaction_case(f, current=False, wip="mixed")
    (target / "wip.txt").chmod(mode)
    # Rebind the fresh fixture admission after its deliberate permission edit.
    import workingrcx_fleet_census as census_tool
    entry["useful_work"] = census_tool.useful_work(str(target), f.landed)
    original = apply.transaction_state(target)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    assert outcome["status"] == "MOVED", outcome
    admitted = json.loads((directory / "admitted-state.json").read_text())
    stash = json.loads((directory / "sync-stash.json").read_text())
    assert stash["base"] == admitted["head"]
    assert stash["index"] == admitted["index"]
    assert admitted["content"]["wip.txt"]["mode"] == mode
    assert stash["content"]["wip.txt"] == {
        **original["content"]["wip.txt"], "mode": 0o755 if mode & 0o100 else 0o644,
    }
    destination = Path(entry["destination"])
    assert destination.joinpath("wip.txt").stat().st_mode & 0o777 == mode
    assert apply.transaction_state(destination)["index"]["wip.txt"] == original["index"]["wip.txt"]
    apply.verify_archive(directory / "before.tar", json.loads((directory / "before.json").read_text()))


@pytest.mark.parametrize("drift", [None, "untracked", "index", "permissions", "signal", "stash"])
def test_native_signal_removal_uses_prepared_authority_and_other_drift_stays_owned(fleet, monkeypatch, drift):
    f = fleet
    target, entry, directory = transaction_case(f, current=False)
    bus = target / ".agent_bus"
    bus.mkdir()
    signal = bus / "behind_dev.json"
    signal.write_text(json.dumps({"behind": 1, "primary": str(target)}))
    signal.chmod(0o600)
    (target / "untracked-evidence").write_bytes(b"retained evidence\n")
    import workingrcx_fleet_census as census_tool
    entry["useful_work"] = census_tool.useful_work(str(target), f.landed)
    original_sync = boundary.sync_primary_worktree_to_base

    def sync(*args, **kwargs):
        result = original_sync(*args, **kwargs)
        assert result["synced"] is True, result
        assert result["behind_dev_signal_cleared"] is True
        assert not signal.exists()
        if drift == "untracked":
            (target / "untracked-evidence").write_bytes(b"changed\n")
        elif drift == "index":
            stage_index_only(f, target)
        elif drift == "permissions":
            (target / "tracked").chmod(0o600)
        elif drift == "signal":
            signal.write_text("unrelated later owner\n")
        elif drift == "stash":
            (target / "tracked").write_text("held owner\n")
            git(f, target, "stash", "push", "-m", "new foreign stash")
        return result

    if drift == "stash":
        # The native transaction must also retain every preexisting held stash.
        (target / "tracked").write_text("earlier held owner\n")
        git(f, target, "stash", "push", "-m", "earlier held stash")
        saved_sync = original_sync
        def original_sync(*args, **kwargs):
            result = saved_sync(*args, **kwargs)
            git(f, target, "stash", "drop", "stash@{0}")
            return result
    monkeypatch.setattr(boundary, "sync_primary_worktree_to_base", sync)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    if drift is None:
        assert outcome["status"] == "MOVED", outcome
        assert not target.exists()
        assert not (Path(entry["destination"]) / ".agent_bus/behind_dev.json").exists()
        assert json.loads((directory / "before.json").read_text())[".agent_bus/behind_dev.json"]["mode"] == 0o600
    else:
        assert outcome["status"] == "INCOMPLETE", outcome
        assert target.exists()


def pending_sync_case(f, *, legacy_hold=True, overlap=False):
    """Prepare source23's actual crash shape with committed disposable authority."""
    for rel in apply.SYNC_RECOVERY_DEPENDENCIES:
        path = f.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((REPO_ROOT / rel).read_bytes())
    authority = commit(f, "land original-owner recovery dependencies")
    git(f, f.repo, "push", "-q", "origin", "dev")
    target, peer = f.targets[:2]
    (peer / "tracked").write_text("unrelated held stash bytes\n")
    git(f, peer, "stash", "push", "-m", "retained foreign owner")
    foreign_oid = git(f, peer, "rev-parse", "refs/stash")
    rel = "tracked" if overlap else "original-owner-wip.txt"
    (target / rel).write_text("distinct staged owner bytes\n")
    git(f, target, "add", rel)
    (target / rel).write_text("distinct unstaged owner bytes\n")
    (target / rel).chmod(0o600)

    class PendingOwnerStash(BaseException):
        pass

    def stop(stage, manifest):
        if stage == "after_stash_before_publish":
            raise PendingOwnerStash()

    with pytest.raises(PendingOwnerStash), apply.safe_git_environment(network=True):
        binding = boundary.bind_terminal_target_identity(target, base_branch="dev")
        boundary.sync_primary_worktree_to_base(f.repo, "dev", target_identity=binding,
                                               checkpoint=stop, log=lambda _: None)
    journal = next((f.common / "rcx_primary_worktree_sync_transactions").glob("*/manifest.json"))
    manifest = json.loads(journal.read_bytes())
    assert manifest["state"] == "PREPARED" and manifest["stash_oid"] is None
    assert manifest["tracked_snapshots"][rel]["worktree"]["mode"] == 0o600
    if legacy_hold:
        manifest.update(state="HOLD", hold_reason="transaction worktree identity mismatch")
        journal.write_bytes(apply.encoded(manifest))
    return SimpleNamespace(target=target, rel=rel, journal=journal, authority=authority,
                           foreign_oid=foreign_oid, manifest=manifest,
                           claim=journal.parent / "fleet-recovery-claim.json",
                           result=journal.parent / "fleet-recovery-result.json")


def recovery_cli(f, case, *extra, script=None, manifest=None, authority=None):
    # Exercise the installed public CLI and its real committed imports, not a
    # private recovery helper or an in-process authority-check replacement.
    return subprocess.run([sys.executable, str(script or f.repo / apply.TOOL_PATH),
        "--recover-sync", str(manifest or case.journal), "--authority-commit", authority or case.authority,
        *extra], cwd=f.repo, env=f.env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("legacy_hold", [False, True])
def test_supported_original_owner_cli_restores_0600_wip_and_only_observes_repeated_results(fleet, legacy_hold):
    f = fleet
    case = pending_sync_case(f, legacy_hold=legacy_hold)
    foreign_bytes = git(f, f.repo, "cat-file", "-p", case.foreign_oid)
    first = recovery_cli(f, case)
    assert first.returncode == 0, (first.stdout, first.stderr)
    probes = f.lsof.calls.read_bytes()
    assert ["-nP", "+D", str(case.target), "-FpcfatDin"] in [
        json.loads(line) for line in probes.splitlines()]
    value = json.loads(first.stdout)
    assert value["state"] == "RECOVERED"
    assert case.target.exists() and git(f, case.target, "rev-parse", "HEAD") == case.authority
    assert (case.target / case.rel).read_text() == "distinct unstaged owner bytes\n"
    assert (case.target / case.rel).stat().st_mode & 0o777 == 0o600
    assert git(f, case.target, "show", ":" + case.rel) == "distinct staged owner bytes"
    assert git(f, f.repo, "stash", "list", "--format=%H") == case.foreign_oid
    assert git(f, f.repo, "cat-file", "-p", case.foreign_oid) == foreign_bytes
    native_root = case.journal.parent.parent
    saved = {str(p): p.read_bytes() for p in native_root.glob("*/*.json")}
    index = (f.common / "worktrees" / case.target.name / "index").read_bytes()
    repeated = recovery_cli(f, case)
    assert repeated.returncode == 0, repeated.stderr
    assert json.loads(repeated.stdout) == value
    assert f.lsof.calls.read_bytes() == probes  # Observation never re-enters admission.
    assert {str(p): p.read_bytes() for p in native_root.glob("*/*.json")} == saved
    assert (f.common / "worktrees" / case.target.name / "index").read_bytes() == index
    assert not (f.common / "rcx_fleet_apply_operations").exists()


@pytest.mark.parametrize("stdout,stderr", [
    ("", "lsof: WARNING: can't stat() smbfs file system /unavailable-mount\n"),
    ("p123\ncunknown\n", ""),
])
def test_original_owner_cli_requires_complete_process_evidence_before_claim(fleet, stdout, stderr):
    f = fleet
    case = pending_sync_case(f)
    f.lsof.response.write_text(json.dumps(dict(returncode=1, stdout=stdout, stderr=stderr)))
    before = apply.transaction_state(case.target)
    journal = case.journal.read_bytes()
    stashes = git(f, f.repo, "stash", "list", "--format=%H%x00%gs")
    result = recovery_cli(f, case)
    assert result.returncode == 2 and "uncertain lsof evidence" in result.stderr, (result.stdout, result.stderr)
    assert json.loads(f.lsof.calls.read_text().splitlines()[-1]) == [
        "-nP", "+D", str(case.target), "-FpcfatDin"]
    assert not case.claim.exists() and not case.result.exists()
    assert case.journal.read_bytes() == journal
    assert apply.transaction_state(case.target) == before
    assert git(f, f.repo, "stash", "list", "--format=%H%x00%gs") == stashes


@pytest.mark.parametrize("dependency", apply.SYNC_RECOVERY_DEPENDENCIES)
def test_original_owner_cli_rejects_each_uncommitted_dependency_before_claim(fleet, dependency):
    f = fleet
    case = pending_sync_case(f)
    path = f.repo / dependency
    path.write_bytes(path.read_bytes() + b"\n# uncommitted recovery authority\n")
    git(f, f.repo, "add", str(dependency))
    original = case.journal.read_bytes()
    stashes = git(f, f.repo, "stash", "list", "--format=%H")
    result = recovery_cli(f, case)
    assert result.returncode == 2 and "dependency differs from committed authority" in result.stderr, result.stderr
    assert not case.claim.exists() and not case.result.exists()
    assert case.journal.read_bytes() == original
    assert git(f, f.repo, "stash", "list", "--format=%H") == stashes


@pytest.mark.parametrize("fault", [
    "index", "mode", "flags", "unlanded", "primary-behind", "executing-copy",
    "manifest-copy", "manifest-symlink", "common-identity", "owner-identity",
    "branch", "head", "active", "interrupted", "terminal", "duplicate-owner",
])
def test_original_owner_cli_refuses_ambiguous_admission_and_replay(fleet, fault):
    f = fleet
    case = pending_sync_case(f)
    options = {}
    if fault == "index":
        git(f, f.repo, "update-index", "--chmod=+x", str(apply.SYNC_RECOVERY_DEPENDENCIES[1]))
    elif fault == "mode":
        (f.repo / apply.SYNC_RECOVERY_DEPENDENCIES[1]).chmod(0o755)
    elif fault == "flags":
        git(f, f.repo, "update-index", "--assume-unchanged", str(apply.SYNC_RECOVERY_DEPENDENCIES[1]))
    elif fault == "unlanded":
        git(f, f.repo, "commit", "--allow-empty", "-qm", "not on origin dev")
        options["authority"] = git(f, f.repo, "rev-parse", "HEAD")
    elif fault == "primary-behind":
        git(f, f.repo, "checkout", "--detach", f.landed)
    elif fault == "executing-copy":
        copied = f.root / "unlanded-recovery.py"
        copied.write_bytes((f.repo / apply.TOOL_PATH).read_bytes())
        options["script"] = copied
    elif fault.startswith("manifest-"):
        copied = f.root / "manifest.json"
        if fault == "manifest-copy":
            copied.write_bytes(case.journal.read_bytes())
        else:
            copied.symlink_to(case.journal)
        options["manifest"] = copied
    elif fault in {"common-identity", "owner-identity"}:
        key = "common_dir_identity" if fault == "common-identity" else "worktree_identity"
        case.manifest[key]["inode"] += 1
        case.journal.write_bytes(apply.encoded(case.manifest))
    elif fault == "branch":
        git(f, case.target, "checkout", "-qb", "changed-original-owner")
    elif fault == "head":
        git(f, case.target, "commit", "--allow-empty", "-qm", "unrelated owner head")
    elif fault == "active":
        bus = case.target / ".agent_bus"
        bus.mkdir()
        (bus / "status.json").write_bytes(apply.encoded(dict(active=True, state="running", pid=os.getpid())))
    elif fault == "interrupted":
        case.claim.write_text('{"state":"unknown interrupted outcome"}\n')
    elif fault == "terminal":
        case.manifest["state"] = "RECOVERED"
        case.journal.write_bytes(apply.encoded(case.manifest))
    else:
        duplicate = case.journal.parent.parent / ("f" * 32)
        duplicate.mkdir()
        (duplicate / "manifest.json").write_bytes(case.journal.read_bytes())
    original = case.journal.read_bytes()
    before = apply.transaction_state(case.target)
    stash = git(f, f.repo, "stash", "list", "--format=%H")
    result = recovery_cli(f, case, **options)
    assert result.returncode == 2 and "HOLD:" in result.stderr, (result.stdout, result.stderr)
    assert not case.result.exists()
    assert case.claim.exists() is (fault == "interrupted")
    assert case.journal.read_bytes() == original
    assert apply.transaction_state(case.target) == before
    assert git(f, f.repo, "stash", "list", "--format=%H") == stash


@pytest.mark.parametrize("fault", ["content", "index", "overlap"])
def test_original_owner_cli_records_native_hold_without_losing_wip_or_replaying(fleet, fault):
    f = fleet
    case = pending_sync_case(f, overlap=fault == "overlap")
    original_stashes = git(f, f.repo, "stash", "list", "--format=%H")
    if fault != "overlap":
        (case.target / case.rel).write_text("later owner bytes\n")
        if fault == "index":
            git(f, case.target, "add", case.rel)
    first = recovery_cli(f, case)
    assert first.returncode == 3, (first.stdout, first.stderr)
    assert json.loads(first.stdout)["state"] == "INCOMPLETE"
    assert case.target.exists()
    if fault == "overlap":
        stashes = git(f, f.repo, "stash", "list", "--format=%H").splitlines()
        assert case.foreign_oid in stashes and len(stashes) == 2
        assert git(f, f.repo, "show", stashes[0] + ":tracked") == "distinct unstaged owner bytes"
        assert git(f, f.repo, "show", stashes[0] + "^2:tracked") == "distinct staged owner bytes"
    else:
        assert (case.target / case.rel).read_text() == "later owner bytes\n"
        assert git(f, f.repo, "stash", "list", "--format=%H") == original_stashes
    saved = {str(p): p.read_bytes() for p in case.journal.parent.parent.glob("*/*.json")}
    repeated = recovery_cli(f, case)
    assert repeated.returncode == 3, repeated.stderr
    assert repeated.stdout == first.stdout
    assert {str(p): p.read_bytes() for p in case.journal.parent.parent.glob("*/*.json")} == saved


def test_original_owner_cli_rejects_saved_recovered_state_with_native_held_wip(fleet):
    """Changing only the saved state cannot turn the native overlap HOLD into success."""
    f = fleet
    case = pending_sync_case(f, overlap=True)
    # Observe the real CLI's native calls without editing committed authority.
    probe = f.root / "recovery-observer"
    probe.mkdir()
    calls = probe / "native-sync-calls"
    (probe / "sitecustomize.py").write_text(
        "import sys\n"
        "def observe(frame, event, arg):\n"
        "    native = frame.f_globals.get('sync_primary_worktree_to_base')\n"
        "    if event == 'call' and getattr(native, '__code__', None) is frame.f_code:\n"
        f"        with open({str(calls)!r}, 'a') as stream:\n"
        "            stream.write('native sync\\n')\n"
        "sys.setprofile(observe)\n"
    )
    f.env["PYTHONPATH"] = str(probe)
    first = recovery_cli(f, case)
    assert first.returncode == 3, (first.stdout, first.stderr)
    value = json.loads(first.stdout)
    assert value["state"] == "INCOMPLETE"
    assert value["checkout_sync"]["tracked_wip_held_paths"] == ["tracked"]
    assert calls.read_text() == "native sync\n"

    saved = json.loads(case.result.read_bytes())
    assert saved == value
    saved["state"] = "RECOVERED"
    case.result.write_bytes(apply.encoded(saved))
    # This is the sole state change after recovery, exactly as in the veto.
    native_root = case.journal.parent.parent
    journals = apply.tree_manifest(native_root)
    claim, result = case.claim.read_bytes(), case.result.read_bytes()
    checkout = apply.transaction_state(case.target)
    index_path = f.common / "worktrees" / case.target.name / "index"
    index = index_path.read_bytes()
    stashes = git(f, f.repo, "stash", "list", "--format=%H%x00%gs")
    stash_oids = git(f, f.repo, "stash", "list", "--format=%H").splitlines()
    stash_bytes = {ref: git(f, f.repo, "cat-file", "-p", ref)
                   for oid in stash_oids for ref in (oid, oid + ":tracked", oid + "^2:tracked")}

    repeated = recovery_cli(f, case)
    assert repeated.returncode == 2 and "HOLD:" in repeated.stderr, (repeated.stdout, repeated.stderr)
    assert "saved recovery result contradicts native outcome" in repeated.stderr
    assert calls.read_text() == "native sync\n"
    assert case.claim.read_bytes() == claim and case.result.read_bytes() == result
    assert apply.tree_manifest(native_root) == journals
    assert apply.transaction_state(case.target) == checkout
    assert index_path.read_bytes() == index
    assert git(f, f.repo, "stash", "list", "--format=%H%x00%gs") == stashes
    assert {ref: git(f, f.repo, "cat-file", "-p", ref) for ref in stash_bytes} == stash_bytes


@pytest.mark.parametrize("drift", ["content", "index", "permissions", "journal", "stash", "authority"])
def test_original_owner_cli_rechecks_exact_retained_state_before_repeated_observation(fleet, drift):
    f = fleet
    case = pending_sync_case(f)
    first = recovery_cli(f, case)
    assert first.returncode == 0, (first.stdout, first.stderr)
    claim, result = case.claim.read_bytes(), case.result.read_bytes()
    options = {}
    if drift == "content":
        (case.target / case.rel).write_text("new retained work\n")
    elif drift == "index":
        git(f, case.target, "update-index", "--chmod=+x", case.rel)
    elif drift == "permissions":
        (case.target / case.rel).chmod(0o644)
    elif drift == "journal":
        case.journal.write_bytes(case.journal.read_bytes() + b"\n")
    elif drift == "stash":
        git(f, f.repo, "stash", "drop", "stash@{0}")
    else:
        git(f, f.repo, "commit", "--allow-empty", "-qm", "new landed observation authority")
        git(f, f.repo, "push", "-q", "origin", "dev")
        options["authority"] = git(f, f.repo, "rev-parse", "HEAD")
    before = apply.transaction_state(case.target)
    repeated = recovery_cli(f, case, **options)
    assert repeated.returncode == 2 and "no replay" in repeated.stderr, repeated.stderr
    assert case.claim.read_bytes() == claim and case.result.read_bytes() == result
    assert apply.transaction_state(case.target) == before


@pytest.mark.parametrize("extra", [["--apply"], ["--verify"], ["--residual"], ["--batch", "3"]])
def test_original_owner_cli_does_not_mix_fleet_operation_authority(fleet, extra):
    f = fleet
    case = pending_sync_case(f)
    result = recovery_cli(f, case, *extra)
    assert result.returncode == 2 and "excludes fleet plan/apply/verify" in result.stderr
    assert not case.claim.exists()


def test_late_index_only_drift_after_before_tar_cannot_retire_without_owner(fleet, monkeypatch):
    """Reproduce the stopped R2 race with real objects/index and the real boundary."""
    f = fleet
    target, entry, directory = transaction_case(f)
    assert entry["useful_work"]["status"] == "COVERED"
    assert entry["landing_owner"] is None
    original_archive = apply.preserve_archive
    injected = []

    def archive_then_stage(root, output, manifest):
        original_archive(root, output, manifest)
        if root == target and output.name == "before.tar":
            injected.append(stage_index_only(f, target))

    monkeypatch.setattr(apply, "preserve_archive", archive_then_stage)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    assert injected
    assert outcome["status"] in {"HOLD", "INCOMPLETE"}, outcome
    assert outcome.get("landing_owner", {}).get("status") == "UNRESOLVED_TRANSACTION_DRIFT", outcome
    assert "tracked" in outcome["landing_owner"]["scope"]
    assert target.is_dir()
    assert git(f, target, "show", ":tracked") == "late index-only useful work"
    assert (target / "tracked").read_bytes() == b"landed tracked revision\n"


@pytest.mark.parametrize("kind", ["index", "content"])
@pytest.mark.parametrize("current", [False, True])
@pytest.mark.parametrize("stage", ["gitdir-before.tar", "history.bundle", "before-sync", "after-sync",
                                   "prepared.json", "move-started.json", "after-move", "after-boundary"])
def test_transaction_drift_at_subsequent_boundaries_stays_owned(fleet, monkeypatch, stage, kind, current):
    f = fleet
    target, entry, directory = transaction_case(f, current=current)
    injected = []

    def inject(path):
        if injected:
            return
        if kind == "index":
            injected.append(stage_index_only(f, path))
        else:
            (path / "tracked").write_bytes(b"late useful worktree bytes\n")
            injected.append(True)

    original_archive, original_git = apply.preserve_archive, apply.git
    original_write = apply.write_new
    original_sync, original_boundary = boundary.sync_primary_worktree_to_base, boundary.execute_terminal_mutation_once

    def archive(root, output, manifest):
        original_archive(root, output, manifest)
        if stage == output.name:
            inject(target)

    def git_action(root, *args, **kwargs):
        result = original_git(root, *args, **kwargs)
        if stage == "history.bundle" and args[:2] == ("bundle", "verify"):
            inject(target)
        if stage == "after-move" and args[:2] == ("worktree", "move"):
            inject(Path(entry["destination"]))
        return result

    def write(path, data, **kwargs):
        original_write(path, data, **kwargs)
        if path.name == stage:
            inject(target)

    def sync(*args, **kwargs):
        if stage == "before-sync":
            inject(target)
        result = original_sync(*args, **kwargs)
        if stage == "after-sync":
            inject(target)
        return result

    def terminal(*args, **kwargs):
        result = original_boundary(*args, **kwargs)
        if stage == "after-boundary":
            inject(Path(entry["destination"]))
        return result

    monkeypatch.setattr(apply, "preserve_archive", archive)
    monkeypatch.setattr(apply, "git", git_action)
    monkeypatch.setattr(apply, "write_new", write)
    monkeypatch.setattr(boundary, "sync_primary_worktree_to_base", sync)
    monkeypatch.setattr(boundary, "execute_terminal_mutation_once", terminal)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    assert injected
    assert outcome["status"] in {"HOLD", "INCOMPLETE"}, outcome
    owner = outcome["landing_owner"]
    assert owner["status"] == "UNRESOLVED_TRANSACTION_DRIFT"
    assert "tracked" in owner["scope"], outcome
    retained = Path(owner["retained_path"])
    assert retained.is_dir()
    if kind == "index":
        assert git(f, retained, "show", ":tracked") == "late index-only useful work"
    else:
        assert (retained / "tracked").read_bytes() == b"late useful worktree bytes\n"
    before = json.loads((directory / "before.json").read_text())
    apply.verify_archive(directory / "before.tar", before)
    assert json.loads((directory / "outcome.json").read_text()) == outcome


@pytest.mark.parametrize("current", [False, True])
@pytest.mark.parametrize("wip", ["clean", "mixed", "deletion", "overlap"])
def test_transaction_allows_exact_fast_forward_and_preserved_wip(fleet, current, wip):
    f = fleet
    target, entry, directory = transaction_case(f, current=current, wip=wip)
    original = apply.transaction_state(target)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    assert outcome["status"] == "MOVED", json.dumps({k: outcome.get(k) for k in ("reason", "checkout_sync")}, indent=2)
    destination = Path(entry["destination"])
    assert not target.exists()
    assert git(f, destination, "rev-parse", "HEAD") == f.landed
    assert (destination / "ignored-evidence/private.bin").read_bytes() == b"\x00private evidence\xff\n"
    retired = json.loads((directory / "retired-state.json").read_text())
    assert apply.transaction_state(destination) == retired
    assert {c["phase"] for c in outcome["transaction_checks"]} >= {
        "after-before.tar", "after-gitdir-before.tar", "after-checkout-sync",
        "before-terminal-move", "after-terminal-move", "after-terminal-boundary"}
    if wip != "clean":
        assert outcome["landing_owner"]["wave_id"] == entry["landing_owner"]["wave_id"]
    if wip == "mixed":
        assert git(f, destination, "show", ":wip.txt") == "staged useful bytes"
        assert (destination / "wip.txt").read_bytes() == b"unstaged useful bytes\n"
        with tarfile.open(directory / "index-blobs.tar") as archive:
            assert archive.extractfile(original["index"]["wip.txt"][1]).read() == b"staged useful bytes\n"
    if wip == "deletion":
        assert not (destination / ".gitignore").exists()
        assert ".gitignore" not in retired["index"]
    if wip == "overlap" and not current:
        stash = outcome["checkout_sync"]["tracked_wip_stash_oid"]
        assert git(f, destination, "show", stash + "^2:tracked") == "staged overlapping bytes"
        assert git(f, destination, "show", stash + ":tracked") == "unstaged overlapping bytes"
        assert (destination / "tracked").read_bytes() == b"landed tracked revision\n"


@pytest.mark.parametrize("stage", ["after_prepared", "after_stash_before_publish", "after_fast_forward_before_publish"])
@pytest.mark.parametrize("kind", ["index", "content"])
def test_native_preparation_drift_preserves_new_work_and_retains_owner(fleet, monkeypatch, stage, kind):
    f = fleet
    target, entry, directory = transaction_case(f, current=False, wip="mixed")
    original_sync = boundary.sync_primary_worktree_to_base
    injected = []

    def sync(*args, **kwargs):
        original_checkpoint = kwargs["checkpoint"]

        def checkpoint(observed_stage, manifest):
            original_checkpoint(observed_stage, manifest)
            if observed_stage == stage:
                if kind == "index":
                    injected.append(stage_index_only(f, target))
                else:
                    (target / "tracked").write_bytes(b"late useful worktree bytes\n")
                    injected.append(True)

        return original_sync(*args, **{**kwargs, "checkpoint": checkpoint})

    monkeypatch.setattr(boundary, "sync_primary_worktree_to_base", sync)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    assert injected
    assert outcome["status"] in {"HOLD", "INCOMPLETE"}, outcome
    assert target.exists()
    assert "tracked" in outcome["landing_owner"]["scope"]
    if kind == "index":
        assert git(f, target, "show", ":tracked") == "late index-only useful work"
    else:
        assert (target / "tracked").read_bytes() == b"late useful worktree bytes\n"
    assert outcome["landing_owner"]["admitted_landing_owner"] == entry["landing_owner"]
    assert outcome["preservation_sha256"]["before.tar"] == apply.file_hash(directory / "before.tar")


def test_transaction_ignores_git_index_stat_cache_refresh(fleet, monkeypatch):
    f = fleet
    target, entry, directory = transaction_case(f)
    original_archive = apply.preserve_archive
    index_path = Path(entry["source_identity"]["git_dir"]) / "index"
    refreshed = []

    def archive(root, output, manifest):
        original_archive(root, output, manifest)
        if root == target and output.name == "before.tar":
            before = index_path.read_bytes()
            info = (target / "tracked").stat()
            os.utime(target / "tracked", ns=(info.st_atime_ns, info.st_mtime_ns - 2_000_000_000))
            git(f, target, "update-index", "--refresh")
            refreshed.append(before != index_path.read_bytes())

    monkeypatch.setattr(apply, "preserve_archive", archive)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    assert refreshed == [True]
    assert outcome["status"] == "MOVED", outcome


def test_transaction_never_repins_an_earlier_corrupted_archive(fleet, monkeypatch):
    f = fleet
    target, entry, directory = transaction_case(f)
    original_archive = apply.preserve_archive
    original_hashes = []

    def archive(root, output, manifest):
        original_archive(root, output, manifest)
        if output.name == "gitdir-before.tar":
            original_hashes.append(apply.file_hash(directory / "before.tar"))
            with (directory / "before.tar").open("ab") as stream:
                stream.write(b"late artifact corruption")

    monkeypatch.setattr(apply, "preserve_archive", archive)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    assert outcome["status"] == "HOLD", outcome
    assert target.exists()
    assert outcome["preservation_sha256"]["before.tar"] == original_hashes[0]
    assert outcome["preservation_sha256"]["before.tar"] != apply.file_hash(directory / "before.tar")
    assert "preservation changed" in outcome["reason"]


def test_bulk_late_drift_holds_one_target_and_verification_never_replays(fleet, monkeypatch):
    f = fleet
    plan = residual_fixture(f, monkeypatch, wave_id="transaction-peer-drift-2026-09-15")
    target = f.targets[0]
    original_archive = apply.preserve_archive

    def archive(root, output, manifest):
        original_archive(root, output, manifest)
        if root == target and output.name == "before.tar":
            stage_index_only(f, target)

    monkeypatch.setattr(apply, "preserve_archive", archive)
    operation = plan["operations"][0]
    kwargs = dict(authority_commit=f.residual_authority, batch=1,
                  operation_root=Path(operation["operation_root"]))
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"MOVED": 4, "HOLD": 1}, result
    held = next(o for o in result["outcomes"] if o["status"] == "HOLD")
    assert held["landing_owner"]["retained_path"] == str(target)
    assert "tracked" in held["landing_owner"]["scope"]
    claim = f.common / ("rcx_fleet_apply_" + operation["operation_id"] + ".json")
    evidence = {p: p.read_bytes() for p in (claim, Path(operation["operation_root"]) / "summary.json")}
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"] is False
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert {p: p.read_bytes() for p in evidence} == evidence


class OwnershipObservationFault(Exception):
    """An ordinary observation failure outside the existing exception lists."""


@pytest.mark.parametrize("change, fault, reason", (
    (dict(acquired_at_utc=None), None, "Native owner lock timestamp"),
    (dict(acquired_at_utc=[]), None, "Native owner lock timestamp"),
    (dict(acquired_at_utc="not-a-timestamp"), None, "Native owner lock timestamp"),
    (dict(holder=[]), None, "Native owner lock metadata"),
    (dict(pid=2**128), None, "Native ownership evidence is uncertain (OverflowError)"),
    ({}, OwnershipObservationFault, "Native ownership evidence is uncertain (OwnershipObservationFault)"),
    ({}, PermissionError, "Native owner lock metadata remains ambiguous or live"),
))
def test_bulk_malformed_stale_lock_records_hold_continues_peers_and_never_replays(
        fleet, monkeypatch, change, fault, reason):
    f = fleet
    target = f.targets[0]
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    lock = target / ".agent_bus/meta/bridge.lock"
    lock.parent.mkdir(parents=True)
    value = dict(pid=child.pid, holder="bridge_supervisor",
                 acquired_at_utc="2026-07-22T03:30:03.376325+00:00", lock_path=str(lock))
    value.update(change)
    lock.write_bytes(apply.encoded(value))
    plan = residual_fixture(f, monkeypatch, wave_id="transaction-malformed-lock-2026-09-15")
    entry = next(e for e in plan["entries"] if e["path"] == str(target))
    operation = plan["operations"][0]
    assert operation["source_indices"][0] == entry["source_index"]
    operation_root = Path(operation["operation_root"])
    kwargs = dict(authority_commit=f.residual_authority, batch=operation["batch"],
                  operation_root=operation_root)
    before = apply.tree_manifest(target)
    index = Path(entry["source_identity"]["git_dir"]) / "index"
    before_index = index.read_bytes()
    observed = []
    if fault is not None:
        original_kill = os.kill

        def observe_pid(pid, signal):
            if pid == child.pid and signal == 0:
                observed.append(pid)
                raise fault("disposable read-only PID observation failure")
            return original_kill(pid, signal)

        monkeypatch.setattr(os, "kill", observe_pid)

    result = apply.apply_residual_plan(f.repo, plan, **kwargs)

    if fault is not None:
        assert observed == [child.pid]
    assert result["outcome_counts"] == {"HOLD": 1, "MOVED": 4}, result
    held, *peers = result["outcomes"]
    assert held["status"] == "HOLD"
    assert held["reason"].startswith(reason)
    assert held["source_identity"] == entry["source_identity"]
    assert held["owner"] == entry["owner"]
    assert str(target) in held["next_action"] and "cannot be replayed" in held["next_action"]
    assert held["prepared_head"] is None and held["boundary"] is None
    assert apply.tree_manifest(target) == before
    assert index.read_bytes() == before_index
    assert git(f, target, "rev-parse", "HEAD") == entry["source_identity"]["HEAD"]
    assert not Path(entry["destination"]).exists()
    assert all(o["status"] == "MOVED" and Path(o["destination"]).is_dir()
               and not Path(o["source_identity"]["path"]).exists() for o in peers)
    receipt = operation_root / str(entry["source_index"]) / "outcome.json"
    assert json.loads(receipt.read_bytes()) == held
    assert json.loads((operation_root / "summary.json").read_bytes()) == result
    evidence = apply.tree_manifest(operation_root)
    claim = f.common / ("rcx_fleet_apply_" + operation["operation_id"] + ".json")
    claim_bytes = claim.read_bytes()
    verified = apply.verify_residual_plan(f.repo, plan, **kwargs)
    assert verified["verified_outcomes"] == result["outcome_counts"]
    assert verified["batch_complete"] is False
    assert verified["recorded_before"] - verified["recorded_after"] == 4
    with pytest.raises(apply.Hold, match="consumed"):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert claim.read_bytes() == claim_bytes
    assert apply.tree_manifest(operation_root) == evidence
    assert apply.tree_manifest(target) == before and index.read_bytes() == before_index


@pytest.mark.parametrize("filename", ["bridge.lock", "status.json"])
@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_native_ownership_observation_preserves_operator_interruptions(
        native_evidence, monkeypatch, filename, interruption):
    target, status = native_evidence
    path = status.parent / filename
    path.write_bytes(apply.encoded(dict(pid=os.getpid(), holder="bridge_supervisor",
        acquired_at_utc="2026-07-22T03:30:03.376325+00:00", lock_path=str(path),
        active=False, state="completed")))
    before = apply.tree_manifest(target)
    stop = interruption("operator stopped ownership observation")

    def observe_pid(pid, signal):
        assert pid == os.getpid() and signal == 0
        raise stop

    monkeypatch.setattr(os, "kill", observe_pid)
    with pytest.raises(interruption) as caught:
        apply.native_idle(target, before, reconcile_r1=True)
    assert caught.value is stop
    assert apply.tree_manifest(target) == before


def test_fresh_verification_detects_index_only_drift_at_retired_destination(fleet, monkeypatch):
    f = fleet
    plan = residual_fixture(f, monkeypatch, wave_id="transaction-verify-index-2026-09-15")
    operation = plan["operations"][0]
    kwargs = dict(authority_commit=f.residual_authority, batch=1,
                  operation_root=Path(operation["operation_root"]))
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"MOVED": 5}, result
    entry = next(e for e in plan["entries"] if e["action"] == "PRESERVE_WORKTREE")
    destination = Path(entry["destination"])
    before = apply.tree_manifest(destination)
    stage_index_only(f, destination)
    assert apply.tree_manifest(destination) == before
    with pytest.raises(apply.Hold, match="transaction drift at verification"):
        apply.verify_residual_plan(f.repo, plan, **kwargs)


def test_fresh_restored_wip_keeps_recoverable_stash_history_and_verifies(fleet, monkeypatch):
    f = fleet
    target = f.targets[0]
    (target / "wip.txt").write_bytes(b"staged useful bytes\n")
    git(f, target, "add", "wip.txt")
    (target / "wip.txt").write_bytes(b"unstaged useful bytes\n")
    plan = residual_fixture(f, monkeypatch, wave_id="transaction-restored-wip-2026-09-15")
    operation = plan["operations"][0]
    kwargs = dict(authority_commit=f.residual_authority, batch=1,
                  operation_root=Path(operation["operation_root"]))
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"MOVED": 5}, json.dumps(result, indent=2)
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"] is True
    entry = next(e for e in plan["entries"] if e["path"] == str(target))
    directory = Path(operation["operation_root"]) / str(entry["source_index"])
    proof = json.loads((directory / "sync-stash.json").read_text())
    recovered = f.root / "restored-stash-history"
    recovered.mkdir()
    git(f, recovered, "init", "-q")
    git(f, recovered, "fetch", str(directory / "sync-stash.bundle"), "refs/stash:refs/heads/recovered")
    assert git(f, recovered, "rev-parse", "recovered") == proof["oid"]
    assert git(f, recovered, "show", "recovered^2:wip.txt") == "staged useful bytes"
    assert git(f, recovered, "show", "recovered:wip.txt") == "unstaged useful bytes"
    assert entry["landing_owner"]["status"] == "PENDING_NATIVE_LANDING_REVIEW"
    with (directory / "sync-stash.bundle").open("ab") as stream:
        stream.write(b"tampered")
    with pytest.raises(apply.Hold, match="preservation artifact changed"):
        apply.verify_residual_plan(f.repo, plan, **kwargs)


@pytest.mark.parametrize("dependency", ["mu/tools/executors/workingrcx_fleet_census.py",
    "mu/tools/executors/workingrcx_fleet_classification.py", "mu/tools/executors/commit_executor.py",
    "mu/tools/executors/executor_common.py", "mu/tools/observability/pipeline_agent_pager.py",
    "reports/control_plane/transaction-dependency-2026-09-15_useful_work.json"])
def test_fresh_bulk_dependency_index_drift_refuses_before_claim(fleet, monkeypatch, dependency):
    f = fleet
    plan = residual_fixture(f, monkeypatch, wave_id="transaction-dependency-2026-09-15")
    operation = plan["operations"][0]
    original = (f.repo / dependency).read_bytes()
    blob = subprocess.run([f.git, "-C", str(f.repo), "hash-object", "-w", "--stdin"],
        input=b"unreviewed index-only dependency\n", env=f.env, capture_output=True, check=True).stdout.decode().strip()
    git(f, f.repo, "update-index", "--cacheinfo", "100644," + blob + "," + dependency)
    assert (f.repo / dependency).read_bytes() == original
    with pytest.raises(apply.Hold, match="authority index/mode identity"):
        apply.apply_residual_plan(f.repo, plan, authority_commit=f.residual_authority,
            batch=1, operation_root=Path(operation["operation_root"]))
    assert not Path(operation["operation_root"]).exists()
    assert not (f.common / ("rcx_fleet_apply_" + operation["operation_id"] + ".json")).exists()


@pytest.mark.parametrize("staged", [False, True])
def test_source196_tracked_report_deletion_is_bound_in_native_journal_and_stash(fleet, staged):
    f = fleet
    deleted = "reports/deferred/non_blocking/source196_bridge_nonblockers.md"
    report = f.repo / deleted
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_bytes(b"historically tracked generated report\n")
    # Recorded source196 has 141 other entries under this directory, including
    # README.md. Preserve that topology; this is the missing deletion-intent
    # contract, not an empty-directory retirement fixture.
    neighbor = report.parent / "README.md"
    neighbor.write_bytes(b"retained neighboring report index\n")
    f.original = commit(f, "tracked report at source196 base")
    git(f, f.targets[0], "merge", "--ff-only", f.original)
    (f.repo / "next-base.txt").write_text("unrelated landed change\n")
    f.landed = commit(f, "fresh merge for source196 sync")
    git(f, f.repo, "push", "origin", "dev")
    if staged:
        git(f, f.targets[0], "rm", "--", deleted)
    else:
        (f.targets[0] / deleted).unlink()
    target, entry, directory = transaction_case(f, current=False, wip="mixed")
    before = apply.transaction_state(target)
    with apply.safe_git_environment(network=True):
        outcome = apply.apply_target(f.repo, entry, directory, boundary, residual=True)
    assert outcome["status"] == "MOVED", json.dumps(outcome, indent=2)
    admitted = json.loads((directory / "admitted-state.json").read_text())
    stash = json.loads((directory / "sync-stash.json").read_text())
    journal = json.loads(Path(outcome["checkout_sync"]["primary_sync_transaction_path"]).read_text())
    assert deleted in admitted["tracked_wip"] and deleted not in admitted["content"]
    assert deleted in journal["tracked_paths"]
    assert journal["tracked_snapshots"][deleted]["worktree"]["kind"] == "absent"
    assert deleted in stash["content"] and stash["content"][deleted] is None
    assert stash["index"] == before["index"] and stash["base"] == before["head"]
    destination = Path(entry["destination"])
    assert not (destination / deleted).exists()
    assert (destination / neighbor.relative_to(f.repo)).read_bytes() == neighbor.read_bytes()
    assert apply.transaction_state(destination)["index"] == before["index"] | {
        "next-base.txt": apply.git_entries(f.repo)["next-base.txt"]}
    omitted = deepcopy(stash)
    del omitted["content"][deleted]
    with pytest.raises(apply.Hold, match="native stash content differs"):
        apply.require_stash_binding(admitted, omitted)
    omitted = deepcopy(stash)
    del omitted["content"]["wip.txt"]
    with pytest.raises(apply.Hold, match="native stash content differs"):
        apply.require_stash_binding(admitted, omitted)


@pytest.mark.parametrize('detached', [False, True])
@pytest.mark.parametrize('staged', [False, True])
def test_missing_registration_independent_raw_recovery_and_consumed_action(fleet, monkeypatch, detached, staged):
    f = fleet
    target = f.targets[0]
    if detached:
        git(f, target, 'checkout', '--detach')
    admin = Path(git(f, target, 'rev-parse', '--absolute-git-dir'))
    if staged:
        (target / 'index-only').write_bytes(b'\x00index only\xff\n')
        (target / 'tracked').unlink()
        (target / 'staged-link').symlink_to('index-only')
        git(f, target, 'add', 'index-only', 'tracked', 'staged-link')
        # A cached tree need not be reachable from any commit or reflog.
        tree = git(f, target, 'write-tree')
        blob = git(f, target, 'rev-parse', ':index-only')
    original = apply.tree_manifest(admin)
    raw_index = (admin / 'index').read_bytes()
    raw_head = (admin / 'HEAD').read_bytes()
    head_log = (admin / 'logs/HEAD').read_bytes()
    reference_bytes = {}
    if not detached:
        branch = raw_head.decode().strip().removeprefix('ref: ')
        git(f, f.repo, 'pack-refs', '--all')
        reference_bytes = {name: (f.common / name).read_bytes()
                           for name in ('packed-refs', 'logs/' + branch)}
    shutil.rmtree(target)  # Disposable fixture models the already absent source.
    plan, kwargs = retirement_fixture(f, renew=True, missing_paths=(str(target),))
    entry = next(e for e in plan['entries'] if e['path'] == str(target))
    assert entry['action'] == 'RETIRE_MISSING_REGISTRATION'
    assert entry['landing_owner']['unstaged_untracked_intent'] == 'UNKNOWN_ABSENT_CHECKOUT'
    assert entry['useful_work']['retained_index_changed'] is staged
    import workingrcx_fleet_census as census_tool
    current = census_tool.missing_registration(str(target), str(f.common))
    assert current == entry['source_identity']['missing_registration'], [
        k for k in current if current[k] != entry['source_identity']['missing_registration'].get(k)]
    monkeypatch.setattr(apply, 'process_idle', f.original_idle)
    before = apply.registration_paths(f.repo)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result['outcome_counts'] == {'RETIRED': 4}, [(o['status'], o['reason'],
        bool(o.get('preservation_sha256')), o.get('boundary', {}).get('action_error') if o.get('boundary') else None)
        for o in result['outcomes']]
    assert result['registration_delta'] == -4
    assert apply.registration_paths(f.repo) == before - {str(p) for p in f.targets}
    directory = Path(entry['destination']).parent
    recovery = directory / 'recovery.git'
    assert not target.exists() and not admin.exists() and not Path(entry['destination']).exists()
    assert not (directory / 'before.tar').exists()
    assert json.loads((directory / 'before.json').read_bytes()) is None
    assert (recovery / 'index').read_bytes() == raw_index
    assert (recovery / 'HEAD').read_bytes() == raw_head
    assert (recovery / 'logs/HEAD').read_bytes() == head_log
    with tarfile.open(directory / 'reference-files.tar') as archive:
        assert {member.name: archive.extractfile(member).read() for member in archive} == reference_bytes
    for name, raw in reference_bytes.items():
        if name.startswith('logs/'):
            assert (recovery / name).read_bytes() == raw
    assert json.loads((directory / 'gitdir-before.json').read_bytes()) == original
    apply.verify_archive(directory / 'gitdir-before.tar', original)
    assert not (recovery / 'objects/info/alternates').exists()
    git(f, recovery, 'fsck', '--full', '--strict')
    if staged:
        assert git(f, recovery, 'cat-file', '-t', tree) == 'tree'
        assert subprocess.run([f.git, '-C', str(recovery), 'cat-file', 'blob', blob],
                              env=f.env, check=True, capture_output=True).stdout == b'\x00index only\xff\n'
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)['batch_complete']
    with pytest.raises(apply.Hold, match='consumed'):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    (recovery / 'index').write_bytes(b'corrupted retained raw index')
    with pytest.raises(apply.Hold, match='recovery/index changed'):
        apply.verify_residual_plan(f.repo, plan, **kwargs)


@pytest.mark.parametrize('drift', ['source', 'pointer', 'index', 'reference', 'live_owner', 'failed_recovery'])
def test_missing_registration_drift_or_live_owner_holds_only_target(fleet, monkeypatch, drift):
    f = fleet
    target = f.targets[0]
    admin = Path(git(f, target, 'rev-parse', '--absolute-git-dir'))
    shutil.rmtree(target)
    plan, kwargs = retirement_fixture(f, renew=True, missing_paths=(str(target),))
    child = None
    if drift == 'source':
        target.mkdir()
        (target / 'new-owner').write_text('must survive')
    elif drift == 'pointer':
        (admin / 'gitdir').write_text(str(f.root / 'different/.git') + '\n')
    elif drift == 'index':
        before_index = (admin / 'index').read_bytes()
        git(f, f.repo, '--git-dir', str(admin), '--work-tree', str(f.repo), 'read-tree', '--empty')
        assert (admin / 'index').read_bytes() != before_index
    elif drift == 'reference':
        branch = (admin / 'HEAD').read_text().strip().removeprefix('ref: ')
        reflog = f.common / 'logs' / branch
        original_log = reflog.read_bytes()
        reflog.write_bytes(original_log + original_log.splitlines(keepends=True)[-1])
    elif drift == 'live_owner':
        monkeypatch.setattr(apply, 'process_idle', f.original_idle)
        child = subprocess.Popen([sys.executable, '-c',
            'import sys,time; f=open(sys.argv[1],"rb"); print("ready",flush=True); time.sleep(30)',
            str(admin / 'index')], stdout=subprocess.PIPE, text=True)
        assert child.stdout.readline().strip() == 'ready'
    else:
        preserve = apply.preserve_retirement
        def corrupt(repo, entry, directory, state):
            hashes = preserve(repo, entry, directory, state)
            if entry['action'] == 'RETIRE_MISSING_REGISTRATION':
                (directory / 'recovery.git/index').write_bytes(b'failed independent recovery')
            return hashes
        monkeypatch.setattr(apply, 'preserve_retirement', corrupt)
    try:
        result = apply.apply_residual_plan(f.repo, plan, **kwargs)
        assert result['outcome_counts'] == {'HOLD': 1, 'RETIRED': 3}, result
        assert admin.exists()
        assert result['outcomes'][0]['boundary'] is None
        assert result['registration_delta'] == -3
    finally:
        if child:
            child.terminate()
            child.wait()
            child.stdout.close()


def test_reviewed_historical_children_and_empty_container_keep_parent(fleet):
    import workingrcx_fleet_classification as classifier
    f = fleet
    parent = f.root / 'WorkingRCX-preservation'
    parent.mkdir()
    relative = next(p for p in classifier.HISTORICAL_SOURCES if p.startswith('WorkingRCX-preservation/'))
    target = f.root / relative
    git(f, f.repo, 'worktree', 'add', '--detach', str(target), f.original)
    (target / 'retained-evidence').write_bytes(b'original historical intent\n')
    empty = f.root / 'WorkingRCX-worktrees'
    empty.mkdir()
    plan, kwargs = retirement_fixture(f, wave=classifier.MISSING_WAVE_ID, renew=True,
                                      historical_paths=(str(target), str(empty)))
    entries = {e['path']: e for e in plan['entries']}
    assert entries[str(parent)]['action'] == 'UNTOUCHED_HOLD'
    assert entries[str(target)]['action'] == 'RETIRE_WORKTREE'
    assert entries[str(empty)]['action'] == 'RETIRE_EMPTY_CONTAINER'
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result['outcome_counts'] == {'RETIRED': 6}, result
    assert result['registration_delta'] == -5
    assert parent.exists() and list(parent.iterdir()) == []
    assert not empty.exists() and not target.exists()
    assert (Path(entries[str(target)]['destination']) / 'retained-evidence').read_bytes() == b'original historical intent\n'
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)['batch_complete']


def test_missing_registration_original_cohort_cannot_be_rebound(fleet):
    f = fleet
    target = f.targets[0]
    admin = Path(git(f, target, 'rev-parse', '--absolute-git-dir'))
    shutil.rmtree(target)
    plan, kwargs = retirement_fixture(f, renew=True, missing_paths=(str(target),))
    evidence_path = f.repo / plan['missing_registration_evidence']['path']
    evidence = json.loads(evidence_path.read_bytes())
    evidence['entries'][0]['current']['index_sha256'] = '0' * 64
    evidence_path.write_bytes(apply.encoded(evidence))
    with pytest.raises(apply.Hold, match='cohort/owner authority'):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert admin.exists() and str(target) in apply.registration_paths(f.repo)
    assert not kwargs['operation_root'].exists()


def test_readonly_root_native_retirement_restores_modes_index_and_history(fleet, monkeypatch):
    f = fleet
    target = f.targets[0]
    (target / 'tracked').write_bytes(b'staged-only retained intent\x00\xff')
    git(f, target, 'add', 'tracked')
    (target / 'tracked').write_bytes(b'different unstaged retained intent\n')
    (target / 'tracked').chmod(0o440)
    (target / 'ignored-evidence').chmod(0o551)
    target.chmod(0o555)
    original = apply.tree_manifest(target)
    admin = f.common / 'worktrees' / target.name
    raw_index = (admin / 'index').read_bytes()
    raw_admin = apply.tree_manifest(admin)
    root_info = target.stat()
    parent_mode = target.parent.stat().st_mode
    rename = os.rename
    if sys.platform == 'darwin':
        # The macOS restriction is a change of parent (updating '..'), not
        # merely a different name within the original writable parent.
        probe_parent = f.root / 'rename-probe-parent'
        probe_parent.mkdir(mode=0o700)
        with pytest.raises(PermissionError) as failed:
            rename(target, probe_parent / 'worktree')
        assert failed.value.errno == errno.EACCES
    calls = []
    def macos_rename(source, destination):
        if source == target:
            mode = stat.S_IMODE(source.stat().st_mode)
            calls.append(mode)
            if mode == 0o555:
                raise PermissionError(errno.EACCES, 'macOS requires write permission on the source root')
            assert mode == 0o755
            assert apply.tree_manifest(source) == {**original, '.': {'kind': 'directory', 'mode': 0o755}}
        rename(source, destination)
    monkeypatch.setattr(apply.os, 'rename', macos_rename)
    plan, kwargs = retirement_fixture(f)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result['outcome_counts'] == {'RETIRED': 4}, result
    entry = next(e for e in plan['entries'] if e['path'] == str(target))
    destination = Path(entry['destination'])
    assert calls == [0o755]
    assert apply.tree_manifest(destination) == original
    moved_info = destination.stat()
    assert (moved_info.st_dev, moved_info.st_ino, moved_info.st_uid, moved_info.st_gid, moved_info.st_mode) == (
        root_info.st_dev, root_info.st_ino, root_info.st_uid, root_info.st_gid, root_info.st_mode)
    assert target.parent.stat().st_mode == parent_mode
    recovery = destination.parent / 'recovery.git'
    assert (recovery / 'index').read_bytes() == raw_index
    assert git(f, recovery, 'rev-parse', 'HEAD') == f.original
    assert json.loads((destination.parent / 'gitdir-before.json').read_bytes()) == raw_admin
    apply.verify_archive(destination.parent / 'before.tar', original)
    assert apply.verify_residual_plan(f.repo, plan, **kwargs)['batch_complete']
    destination.chmod(0o755)
    with pytest.raises(apply.Hold, match='proof changed'):
        apply.verify_residual_plan(f.repo, plan, **kwargs)
    destination.chmod(0o555)


@pytest.mark.parametrize('after_move', [False, True])
def test_readonly_failed_rename_restores_root_and_preserves_consumed_recovery(fleet, monkeypatch, after_move):
    f = fleet
    target = f.targets[0]
    target.chmod(0o555)
    before = apply.tree_manifest(target)
    admin = f.common / 'worktrees' / target.name
    admin_before = apply.tree_manifest(admin)
    plan, kwargs = retirement_fixture(f)
    rename = os.rename
    def failed(source, destination):
        if source == target:
            assert stat.S_IMODE(source.stat().st_mode) == 0o755
            if after_move:
                rename(source, destination)
            raise PermissionError(errno.EACCES, 'observed rename failure')
        rename(source, destination)
    monkeypatch.setattr(apply.os, 'rename', failed)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result['outcome_counts'] == {'INCOMPLETE': 1, 'RETIRED': 3}, result
    outcome = result['outcomes'][0]
    destination = Path(outcome['destination'])
    assert apply.tree_manifest(destination if after_move else target) == before
    assert apply.tree_manifest(admin) == admin_before
    assert str(target) in apply.registration_paths(f.repo)
    assert outcome['boundary']['authority_consumed'] and not outcome['boundary']['action_succeeded']
    assert not apply.retirement_record_path(f.common, target).exists()
    assert not apply.verify_residual_plan(f.repo, plan, **kwargs)['batch_complete']
    with pytest.raises(apply.Hold, match='consumed'):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
    if not after_move:
        old_hashes = {p: apply.file_hash(p) for p in kwargs['operation_root'].rglob('*') if p.is_file() and not p.is_symlink()}
        claims = {p: p.read_bytes() for p in (f.common / 'rcx_terminal_mutation_attempts').glob('*.json')}
        monkeypatch.setattr(apply.os, 'rename', rename)
        f.landed = kwargs['authority_commit']
        fresh, fresh_kwargs = retirement_fixture(f, wave='fixture-readonly-renewal', renew=True)
        assert fresh['operations'][0]['operation_id'] != plan['operations'][0]['operation_id']
        renewed = apply.apply_residual_plan(f.repo, fresh, **fresh_kwargs)
        assert renewed['outcome_counts'] == {'RETIRED': 1}, renewed
        assert apply.verify_residual_plan(f.repo, fresh, **fresh_kwargs)['batch_complete']
        assert all(apply.file_hash(p) == sha for p, sha in old_hashes.items())
        assert all(p.read_bytes() == raw for p, raw in claims.items())


def test_readonly_permission_transition_refuses_replaced_root(fleet):
    target = fleet.targets[0]
    target.chmod(0o555)
    info = target.stat()
    directory = fleet.root / 'readonly-transition'
    directory.mkdir()
    entry = dict(path=str(target), destination=str(directory / 'worktree'),
        source_identity=dict(filesystem_identity=dict(device=info.st_dev, inode=info.st_ino + 1, mode=info.st_mode)))
    with pytest.raises(apply.Hold, match='identity changed'):
        apply.rename_retirement_root(entry, directory)
    assert target.stat().st_mode == info.st_mode and not list(directory.iterdir())


def test_readonly_failed_restoration_keeps_honest_incomplete_owner(fleet, monkeypatch):
    f = fleet
    target = f.targets[0]
    target.chmod(0o555)
    original = apply.tree_manifest(target)
    root_inode = target.stat().st_ino
    plan, kwargs = retirement_fixture(f)
    chmod = os.fchmod
    def fail_restore(fd, mode):
        if os.fstat(fd).st_ino == root_inode and mode == 0o555:
            raise OSError(errno.EIO, 'injected original-mode restoration failure')
        chmod(fd, mode)
    monkeypatch.setattr(apply.os, 'fchmod', fail_restore)
    result = apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result['outcome_counts'] == {'INCOMPLETE': 1, 'RETIRED': 3}, result
    outcome = result['outcomes'][0]
    destination = Path(outcome['destination'])
    assert 'restoration failure' in outcome['reason']
    assert destination.stat().st_mode & 0o777 == 0o755
    assert (destination.parent / 'root-permission-transition.json').exists()
    assert not (destination.parent / 'root-permission-restored.json').exists()
    apply.verify_archive(destination.parent / 'before.tar', original)
    assert str(target) in apply.registration_paths(f.repo)
    assert not apply.retirement_record_path(f.common, target).exists()
    assert not apply.verify_residual_plan(f.repo, plan, **kwargs)['batch_complete']
    with pytest.raises(apply.Hold, match='consumed'):
        apply.apply_residual_plan(f.repo, plan, **kwargs)
