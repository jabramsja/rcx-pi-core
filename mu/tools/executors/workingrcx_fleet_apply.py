#!/usr/bin/env python3
"""Recoverable fleet operations; planning reads only declared manifests.

--residual plans fresh bounded worktree/shell retirement and explicit local-dev
sync. Apply is foreground, postmerge only; verify is read-only and never resumes
an interrupted operation. Immutable intent and receipts retain exact owners.
--recover-sync MANIFEST --authority-commit SHA recovers the recorded native
sync owner once, from synchronized PRIMARY using landed code. Repeating it only
verifies the retained result; an interrupted claim cannot authorize another sync.
The legacy four-target and --reconcile-r1 authorities remain unchanged.
Exit 3 means an owned HOLD/INCOMPLETE outcome, never fleet-wide completion.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tarfile


WAVE_ID = "workingrcx-fleet-apply-r1-2026-09-11"
CLASSIFICATION_PATH = Path("reports/control_plane/workingrcx-fleet-classification-r1-2026-09-11_classification.json")
CLASSIFICATION_SHA256 = "19d684abaa8c3062ed7429447382b7ccf1d8df65dc4913a27ad6efe0ed3335cf"
CLASSIFICATION_COMMIT = "23197ef9079ec47a022611dcc90fa848cbf4ee9f"
TOOL_PATH = Path("mu/tools/executors/workingrcx_fleet_apply.py")
TEST_PATH = Path("mu/tests/tools/test_workingrcx_fleet_apply.py")
PLAN_PATH = Path(f"reports/control_plane/{WAVE_ID}_apply_plan.json")
SCRIPT_PATH = Path(__file__).resolve()
FLEET_ROOT = Path("/Users/jeffabrams/Desktop/RCX_X/RCXStack/RCXStackminimal")
COMMON_DIR = FLEET_ROOT / "WorkingRCX/.git"
OPERATION_ROOT = FLEET_ROOT / f"fleet-apply-preserved-{WAVE_ID}"
R1_MERGE = "a9e8d85a3d2f08b1a599c8f8ddecdc23f6ea38ec"
RECONCILE_WAVE_ID = "workingrcx-fleet-apply-action-reconciliation-r2-2026-09-11"
RECONCILE_PLAN_PATH = Path(f"reports/control_plane/{RECONCILE_WAVE_ID}_plan.json")
RECONCILE_OPERATION_ROOT = FLEET_ROOT / f"fleet-apply-preserved-{RECONCILE_WAVE_ID}"
R1_RECEIPT_HASHES = {
    "intent.json": "a5d34bc15ba7a3fb72d000e8fa80a94196fbe0610a7131a9fe11c9f7a7cc2ed8",
    "plan.json": "8387fd46b515a0f939ca2c9a7b1438833584369dc2092babd172a8d67f6e1433",
    "summary.json": "b1f786822c76da35b0f0de916dc71a6adf521489468c5c2ed38ea82f34de21f8",
    "159/outcome.json": "b6b58ddc4a53471df915360657484cb1d64b5c9650c3304b0a84bc2ebaa23cbb",
    "163/outcome.json": "afae12ffde80fffe4dd5d6397fd57d79feb63f91f2a573806a4f13f6d417c615",
    "292/intent.json": "d2cb2d14de9ff97136ab8eaeb016a04b3be9ee872401b2557fe9ec81f43e6fde",
    "292/outcome.json": "1826bbe3c8a512395330e0a1649f800891c3c74deb49ff288e0422c48f388873",
    "292/preparation.json": "552b5d007a9f7c1df177464887a79cc3793cdd6ecbfa009c84d06ccd64fe374f",
    "292/before.json": "444886f28e2b0a343f8ad77a8d9aaef9da6a278b2e7798591334c981c65a8fa5",
    "292/gitdir-before.json": "be8ce4908ad9d009dff3abb6bd7110841a3590d25fba14523a08e6ab8a5b3671",
    "305/outcome.json": "e47921523c305a56b27d16aa5d8410177608572814abd0e2b70a4465f5238271",
}
CANDIDATES = tuple(
    dict(path=str(FLEET_ROOT / name), HEAD=head, branch="refs/heads/" + branch,
         common_dir=str(COMMON_DIR), git_dir=str(COMMON_DIR / "worktrees" / name))
    for name, head, branch in (
        ("WorkingRCX-pr1219-p0imrp-receipt-model-provenance-activation-20260822",
         "a6ee535a702875a62bb9170365d0b969320a9e32",
         "jabramsja/pr1219-p0imrp-receipt-model-provenance-activation-2026-08-22"),
        ("WorkingRCX-pr1219-p0imrpas-north-star-numbering-repair-20260822",
         "ff2e0304432b1405cf1584f44e26535e1291fc29",
         "jabramsja/pr1219-p0imrpas-north-star-numbering-repair-2026-08-22"),
        ("workingrcx_pager_route_codex_20260701",
         "ba51ce3e32043fcc529a258ad967c0630a644425",
         "jabramsja/pager-route-codex-default-2026-07-01"),
        ("workingrcx_setrolesdefault_20260628",
         "13849e8aeea5d501078811f8b2b504cd72ff4f8e",
         "jabramsja/set-roles-syncs-default-no-drift-2026-06-28"),
    )
)
GIT_SETTINGS = (
    "core.hooksPath=/dev/null", "core.fsmonitor=false", "core.untrackedCache=false",
    "gc.auto=0", "maintenance.auto=false", "fetch.prune=false", "fetch.pruneTags=false",
    "fetch.writeCommitGraph=false", "fetch.recurseSubmodules=false", "submodule.recurse=false",
    "core.commitGraph=false", "advice.graftFileDeprecated=false",
)


class Hold(RuntimeError):
    """An unmet prerequisite, never permission to adapt the operation."""

    def __init__(self, message: str, *, diagnostic: dict | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic


def encoded(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stable_stat(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def file_hash(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Hold("Evidence is not a regular file")
        h = hashlib.sha256()
        while chunk := stream.read(1024 * 1024):
            h.update(chunk)
        if stable_stat(os.fstat(stream.fileno())) != stable_stat(info):
            raise Hold("Evidence changed during hashing")
        return h.hexdigest()


def plain_directory(path: Path) -> None:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise Hold(f"Noncanonical or symlink directory: {path}")
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise Hold(f"Not a directory: {path}")


def read_plain(path: Path) -> bytes:
    plain_directory(path.absolute().parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Hold(f"Not a single-link regular file: {path}")
        data = stream.read()
        if stable_stat(os.fstat(stream.fileno())) != stable_stat(info):
            raise Hold(f"File changed during read: {path}")
        return data


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new(path: Path, data: bytes, *, verify_existing: bool = False) -> None:
    plain_directory(path.absolute().parent)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if verify_existing and read_plain(path) == data:
            return
        raise Hold(f"Existing or ambiguous output, refusing overwrite: {path}") from None
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


def new_directory(path: Path) -> None:
    plain_directory(path.parent)
    path.mkdir(mode=0o700)
    sync_directory(path.parent)


@contextmanager
def safe_git_environment(*, network: bool = False):
    # GIT_CONFIG_PARAMETERS works with the installed Git, including the older
    # Apple Git. It also applies to the existing terminal API's Git children.
    previous = {k: v for k, v in os.environ.items() if k.startswith("GIT_")}
    for key in previous:
        del os.environ[key]
    values = dict(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                  GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
                  GIT_NO_LAZY_FETCH="1", GIT_GRAFT_FILE=os.devnull,
                  GIT_TERMINAL_PROMPT="0", GIT_PROTOCOL_FROM_USER="0",
                  GIT_CONFIG_PARAMETERS=" ".join("'" + s + "'" for s in GIT_SETTINGS),
                  GIT_ALLOW_PROTOCOL="file:ssh:https" if network else "")
    os.environ.update(values)
    try:
        yield
    finally:
        for key in tuple(os.environ):
            if key.startswith("GIT_"):
                del os.environ[key]
        os.environ.update(previous)


def git(root: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> bytes:
    proc = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=60)
    if proc.returncode not in allowed:
        # Do not copy target content or arbitrary executable diagnostics into
        # tracked output. Detailed preservation evidence stays local.
        raise Hold(f"Git {args[0]} failed (exit {proc.returncode})")
    return proc.stdout


def line(data: bytes) -> str:
    return os.fsdecode(data).removesuffix("\n")


def identity_of(row: dict) -> dict:
    return dict(path=row["path"], **{k: row["source"]["git"][k]
                                   for k in ("HEAD", "branch", "common_dir", "git_dir")})


def validate_classification(data: dict) -> None:
    try:
        if (data["schema_version"] != 1 or data["coverage_complete"] is not True
                or data["mutation_authorized"] is not False
                or data["observation_kind"] != "read_only_fleet_classification"
                or data["wave_id"] != "workingrcx-fleet-classification-r1-2026-09-11"
                or data["entry_count"] != 411 or len(data["entries"]) != 411
                or data["decision_counts"] != {"HOLD": 407, "CONDITIONAL_RETIRE_CANDIDATE": 4}):
            raise Hold("Malformed or incomplete classification envelope")
        paths, selected, counts = set(), [], Counter()
        for index, row in enumerate(data["entries"]):
            if (row["source_index"] != index or row["path"] in paths
                    or row["source"]["path"] != row["path"]
                    or not Path(row["path"]).is_absolute()
                    or row["mutation_authorized"] is not False
                    or row["decision"] not in ("HOLD", "CONDITIONAL_RETIRE_CANDIDATE")
                    or not row["reasons"]):
                raise Hold("Incomplete or duplicated classification row")
            paths.add(row["path"])
            counts[row["decision"]] += 1
            if row["decision"] == "CONDITIONAL_RETIRE_CANDIDATE":
                source = row["source"]
                ident = identity_of(row)
                if (source["git"]["dirty_status"] != "clean"
                        or any(source["git"]["dirty_counts"].values())
                        or source["git"]["branch_status"] != "symbolic"
                        or source["git"]["root"] != row["path"]
                        or source["repository_kind"] != "linked_worktree"
                        or source["inspection_status"] != "ok" or source["errors"]
                        or source["registration_status"] != "registered"
                        or source["registered_worktrees"] != [
                            {k: ident[k] for k in ("path", "HEAD", "branch")}]
                        or row["ancestry"]["status"] != "ANCESTOR"
                        or len(row["apply_prerequisites"]) != 7):
                    raise Hold("Incomplete conditional identity/evidence")
                selected.append(ident)
        if counts != data["decision_counts"] or selected != list(CANDIDATES):
            raise Hold("Broadened or mismatched four-candidate set")
    except (KeyError, TypeError, ValueError) as exc:
        raise Hold("Malformed or incomplete classification") from exc


def build_plan(repo: Path, classification: Path, sha256: str, commit: str,
               *, reconcile_r1: bool = False) -> dict:
    if sha256 != CLASSIFICATION_SHA256 or commit != CLASSIFICATION_COMMIT:
        raise Hold("Wrong pinned source hash or predecessor")
    if classification.absolute() != repo / CLASSIFICATION_PATH:
        raise Hold("Wrong classification source path")
    raw = read_plain(classification)
    if digest(raw) != CLASSIFICATION_SHA256:
        raise Hold("Classification raw SHA-256 mismatch")
    with safe_git_environment():
        if git(repo, "show", f"{commit}:{CLASSIFICATION_PATH}") != raw:
            raise Hold("Classification is not the exact landed blob")
        git(repo, "merge-base", "--is-ancestor", commit, "HEAD")
    data = json.loads(raw)
    validate_classification(data)
    entries = []
    for row in data["entries"]:
        entry = dict(source_index=row["source_index"], path=row["path"],
                     classification_decision=row["decision"],
                     source_identity=identity_of(row),
                     reason_codes=[r["code"] for r in row["reasons"]])
        if row["decision"] == "HOLD":
            entry["action"] = "UNTOUCHED_HOLD"
        else:
            entry.update(action="CONDITIONAL_GIT_WORKTREE_MOVE",
                         outcome="PENDING_POSTMERGE_ACTION_TIME_CHECKS",
                         destination=str(OPERATION_ROOT / str(row["source_index"]) / "worktree"))
        entries.append(entry)
    plan = dict(schema_version=1, wave_id=WAVE_ID, mutation_authorized=False,
                classification_path=str(CLASSIFICATION_PATH), classification_sha256=sha256,
                classification_commit=commit, entry_count=411, untouched_holds=407,
                conditional_candidates=4, operation_root=str(OPERATION_ROOT),
                entries=entries, postmerge_command=postmerge_command())
    if not reconcile_r1:
        return plan
    # Only carrier-local landed blobs are read here, including in CI. The
    # pinned local receipts are prerequisites for APPLY, never planning input.
    raw_plan = read_plain(repo / PLAN_PATH)
    with safe_git_environment():
        git(repo, "merge-base", "--is-ancestor", R1_MERGE, "HEAD")
        if (digest(raw_plan) != R1_RECEIPT_HASHES["plan.json"]
                or raw_plan != encoded(plan)
                or raw_plan != git(repo, "show", f"{R1_MERGE}:{PLAN_PATH}")):
            raise Hold("R1 plan differs from exact landed authority")
    for entry in entries:
        if entry["action"] == "UNTOUCHED_HOLD":
            continue
        index = entry["source_index"]
        if index not in (159, 163, 292, 305):
            raise Hold("Reconciliation is outside the four observed outcomes")
        entry.update(
            destination=str(RECONCILE_OPERATION_ROOT / str(index) / "worktree"),
            action_time_head=R1_MERGE if index == 292 else entry["source_identity"]["HEAD"],
            r1_outcome=dict(status="INCOMPLETE" if index == 292 else "HOLD",
                            prepared_head=None, boundary=None,
                            preparation_started=index == 292,
                            terminal_action_started=False))
    plan.update(wave_id=RECONCILE_WAVE_ID, operation_root=str(RECONCILE_OPERATION_ROOT),
                r1_authority=dict(wave_id=WAVE_ID, merge_commit=R1_MERGE,
                                  plan_path=str(PLAN_PATH), operation_root=str(OPERATION_ROOT),
                                  metadata_sha256=dict(R1_RECEIPT_HASHES)),
                postmerge_command=postmerge_command(reconcile_r1=True))
    return plan


def postmerge_command(*, reconcile_r1: bool = False) -> str:
    return ("PYTHONDONTWRITEBYTECODE=1 python3 " + str(TOOL_PATH)
            + " --classification " + str(CLASSIFICATION_PATH)
            + " --classification-sha256 " + CLASSIFICATION_SHA256
            + " --classification-commit " + CLASSIFICATION_COMMIT
            + (" --reconcile-r1" if reconcile_r1 else "")
            + " --plan-output " + str(RECONCILE_PLAN_PATH if reconcile_r1 else PLAN_PATH)
            + " --apply --operation-root "
            + shlex.quote(str(RECONCILE_OPERATION_ROOT if reconcile_r1 else OPERATION_ROOT)))


def require_landed(repo: Path, plan: dict) -> str:
    plan_path = RECONCILE_PLAN_PATH if plan["wave_id"] == RECONCILE_WAVE_ID else PLAN_PATH
    if SCRIPT_PATH != repo / TOOL_PATH:
        raise Hold("Apply must execute the landed carrier tool")
    if (repo / line(git(repo, "rev-parse", "--git-common-dir"))).resolve() != COMMON_DIR:
        raise Hold("Carrier common repository differs from the fixed targets")
    git(repo, "fetch", "origin", "dev")
    landed = line(git(repo, "rev-parse", "origin/dev"))
    git(repo, "merge-base", "--is-ancestor", CLASSIFICATION_COMMIT, landed)
    git(repo, "merge-base", "--is-ancestor", "HEAD", landed)
    for path in (TOOL_PATH, TEST_PATH, PLAN_PATH, plan_path,
                 Path("mu/tools/executors/commit_executor.py"),
                 Path("mu/tools/executors/executor_common.py")):
        if read_plain(repo / path) != git(repo, "show", f"{landed}:{path}"):
            raise Hold(f"Unlanded or modified apply authority: {path}")
    if read_plain(repo / plan_path) != encoded(plan):
        raise Hold("Landed plan differs from the fixed operation")
    return landed


def inspect_identity(ident: dict, *, path: Path | None = None, head: str | None = None,
                     retirement: bool = False) -> None:
    if retirement and ident.get("missing_registration"):
        try:
            from .workingrcx_fleet_census import missing_registration
        except ImportError:
            from workingrcx_fleet_census import missing_registration
        observed = missing_registration(ident["path"], ident["common_dir"])
        if (path is not None or head is not None or observed.get("status") != "OBSERVED" or observed.get("ownership_holds")
                or observed != ident["missing_registration"]
                or observed["identity"] != {k: ident[k] for k in ("path", "HEAD", "branch", "common_dir", "git_dir")}):
            changed = sorted(k for k in set(observed) | set(ident["missing_registration"])
                             if observed.get(k) != ident["missing_registration"].get(k))
            raise Hold("Missing source/admin/index/history identity drift: " + ", ".join(changed)
                       + ("; " + str(observed.get("errors")) if observed.get("errors") else ""))
        return
    if retirement and ident.get("empty_container"):
        target = Path(ident["path"])
        plain_directory(target)
        info = target.lstat()
        if (path is not None or head is not None
                or target != Path(ident["common_dir"]).parent.parent / "WorkingRCX-worktrees"
                or ident["filesystem_identity"] != dict(device=info.st_dev, inode=info.st_ino, mode=info.st_mode)
                or list(target.iterdir()) or str(target) in registration_paths(Path(ident["common_dir"]).parent)):
            raise Hold("Empty container identity/content/registration drift")
        return
    target = path if path is not None else Path(ident["path"])
    common, admin = Path(ident["common_dir"]), Path(ident["git_dir"])
    for directory in (target, common, admin):
        plain_directory(directory)
    clone = retirement and common == admin == target / ".git"
    branch = line(git(target, "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1)))
    expected_branch = ident["branch"] or ""
    if not retirement and not expected_branch:
        raise Hold("Symbolic branch required outside explicit retirement")
    if "filesystem_identity" in ident:
        info = target.lstat()
        if ident["filesystem_identity"] != dict(device=info.st_dev, inode=info.st_ino, mode=info.st_mode):
            raise Hold("Target filesystem identity drift")
    if (line(git(target, "rev-parse", "--show-toplevel")) != str(target)
            or line(git(target, "rev-parse", "--absolute-git-dir")) != str(admin)
            or (target / line(git(target, "rev-parse", "--git-common-dir"))).resolve() != common
            or branch != expected_branch
            or line(git(target, "rev-parse", "HEAD")) != (head or ident["HEAD"])
            or (not clone and (read_plain(target / ".git").strip() != b"gitdir: " + os.fsencode(admin)
                or read_plain(admin / "gitdir").strip() != os.fsencode(target / ".git")
                or (admin / line(read_plain(admin / "commondir"))).resolve() != common))):
        raise Hold("Source HEAD/branch/path/Git/common-dir identity drift")
    registrations = []
    for block in os.fsdecode(git(target, "worktree", "list", "--porcelain")).split("\n\n"):
        record = dict(item.split(" ", 1) if " " in item else (item, "")
                      for item in block.splitlines())
        if record.get("worktree") == str(target):
            registrations.append(record)
    expected = dict(worktree=str(target), HEAD=head or ident["HEAD"])
    expected.update({"branch": expected_branch} if expected_branch else {"detached": ""})
    if registrations != [expected]:
        raise Hold("Missing, locked, prunable or drifted registration")
    if clone and git(target, "worktree", "list", "--porcelain").count(b"worktree ") != 1:
        raise Hold("Standalone clone has other registered owners")
    for root, names in ((admin, ("index.lock", "HEAD.lock", "locked", "MERGE_HEAD",
                                "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD")),
                        (common, ("config.lock", "packed-refs.lock", "shallow", "info/grafts"))):
        if any(os.path.lexists(root / name) for name in names):
            raise Hold("Git operation, lock or incomplete history present")


def clean_state(target: Path, *, allow_wip: bool = False) -> set[str]:
    filters = git(target, "config", "--name-only", "--get-regexp",
                  r"^filter\..*\.(clean|smudge|process)$", allowed=(0, 1))
    if filters:
        raise Hold("Configured filters make content inspection/preparation unsafe")
    stages = git(target, "ls-files", "--stage", "-z").split(b"\0")
    if any(r and (r.startswith(b"160000 ") or r.split(b"\t", 1)[0].split()[-1] != b"0")
           for r in stages):
        raise Hold("Submodule or unmerged index is ineligible")
    flags = git(target, "ls-files", "-v", "-z").split(b"\0")
    if any(r and r[:1] != b"H" for r in flags):
        raise Hold("Index flags hide action-time tracked state")
    status = git(target, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                 "--ignored", "--ignore-submodules=all")
    if not allow_wip and any(r and not r.startswith(b"!! ") for r in status.split(b"\0")):
        raise Hold("Dirty tracked/untracked or unmerged worktree")
    return {os.fsdecode(r.split(b"\t", 1)[1]) for r in stages if r}


def tree_manifest(root: Path, *, allowed_fifos: tuple[str, ...] = ()) -> dict:
    """Byte/mode accounting without following symlinks or executing filters."""
    plain_directory(root)
    result = {}

    def visit(path: Path, rel: str) -> None:
        info = path.lstat()
        record = {"mode": stat.S_IMODE(info.st_mode)}
        if stat.S_ISDIR(info.st_mode):
            if info.st_dev != root.stat().st_dev:
                raise Hold("Nested mount cannot be safely relocated")
            record["kind"] = "directory"
            result[rel] = record
            with os.scandir(path) as children:
                names = sorted(child.name for child in children)
            for name in names:
                visit(path / name, name if rel == "." else rel + "/" + name)
        elif stat.S_ISLNK(info.st_mode):
            record.update(kind="symlink", target=os.readlink(path))
        elif stat.S_ISREG(info.st_mode):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                if stable_stat(os.fstat(stream.fileno())) != stable_stat(info):
                    raise Hold("Content identity changed during accounting")
                h = hashlib.sha256()
                while chunk := stream.read(1024 * 1024):
                    h.update(chunk)
                if stable_stat(os.fstat(stream.fileno())) != stable_stat(info):
                    raise Hold("Content changed during accounting")
            record.update(kind="file", size=info.st_size, sha256=h.hexdigest())
        elif stat.S_ISFIFO(info.st_mode) and rel in allowed_fifos:
            # An idle saved pytest FIFO has metadata, never readable payload.
            # Liveness is checked independently before every retirement.
            record["kind"] = "fifo"
        else:
            raise Hold(f"Unreadable or special content: {root / rel}; owner must resolve this exact entry before a fresh preservation operation")
        result[rel] = record

    visit(root, ".")
    return result


def preserve_archive(root: Path, output: Path, manifest: dict, *, allowed_fifos: tuple[str, ...] = ()) -> None:
    # O_EXCL also prevents tarfile from replacing an unrelated artifact.
    with output.open("xb") as stream:
        with tarfile.open(fileobj=stream, mode="w", dereference=False) as archive:
            archive.add(root, arcname=".", recursive=True)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(output.parent)
    verify_archive(output, manifest)
    if tree_manifest(root, allowed_fifos=allowed_fifos) != manifest:
        raise Hold("Preservation archive/source verification failed")


def verify_archive(path: Path, manifest: dict) -> None:
    """Verify archived bytes/modes without extracting or following links."""
    plain_directory(path.parent)
    observed = {}
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Hold("Preservation archive is not a single-link regular file")
        with tarfile.open(fileobj=source, mode="r") as archive:
            for member in archive:
                name = member.name.removeprefix("./")
                entry = {"mode": member.mode}
                if member.isdir():
                    entry["kind"] = "directory"
                elif member.issym():
                    entry.update(kind="symlink", target=member.linkname)
                elif member.isfifo():
                    entry["kind"] = "fifo"
                elif member.isfile() or member.islnk():
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise Hold("Archive member is unreadable")
                    h, size = hashlib.sha256(), 0
                    with stream:
                        while chunk := stream.read(1024 * 1024):
                            h.update(chunk)
                            size += len(chunk)
                    entry.update(kind="file", size=size, sha256=h.hexdigest())
                else:
                    raise Hold("Unsupported preservation archive entry")
                if name in observed:
                    raise Hold("Duplicate preservation archive entry")
                observed[name] = entry
        if stable_stat(os.fstat(source.fileno())) != stable_stat(info):
            raise Hold("Preservation archive changed during verification")
    if observed != manifest:
        raise Hold("Preservation archive/manifest verification failed")


def read_r1_receipts(repo: Path) -> dict:
    """Exact consumed receipt shape; any added stage also refuses follow-up."""
    plain_directory(OPERATION_ROOT)
    expected_root = {"intent.json", "plan.json", "summary.json", "159", "163", "292", "305"}
    if {p.name for p in OPERATION_ROOT.iterdir()} != expected_root:
        raise Hold("R1 operation contents changed or a prior terminal action started")
    receipts = {}
    for name, expected_hash in R1_RECEIPT_HASHES.items():
        raw = read_plain(OPERATION_ROOT / name)
        if digest(raw) != expected_hash:
            raise Hold(f"R1 receipt SHA-256 changed: {name}")
        receipts[name] = json.loads(raw)
    old_plan = build_plan(repo, repo / CLASSIFICATION_PATH, CLASSIFICATION_SHA256, CLASSIFICATION_COMMIT)
    if (receipts["plan.json"] != old_plan
            or read_plain(repo / PLAN_PATH) != encoded(old_plan)
            or git(repo, "show", f"{R1_MERGE}:{PLAN_PATH}") != encoded(old_plan)):
        raise Hold("R1 receipt plan contradicts landed classification/plan authority")
    intent = dict(wave_id=WAVE_ID, state="OPERATION_STARTED_OUTCOME_UNKNOWN", landed=R1_MERGE,
                  plan_sha256=R1_RECEIPT_HASHES["plan.json"], operation_root=str(OPERATION_ROOT))
    if (receipts["intent.json"] != intent
            or read_plain(COMMON_DIR / f"rcx_fleet_apply_{WAVE_ID}.json") != encoded(intent)):
        raise Hold("R1 consumed common-directory claim changed")
    outcomes = []
    for entry in old_plan["entries"]:
        if entry["action"] == "UNTOUCHED_HOLD":
            continue
        index = entry["source_index"]
        directory = OPERATION_ROOT / str(index)
        plain_directory(directory)
        names = {"intent.json", "outcome.json"}
        if index == 292:
            names |= {"preparation.json", "before.json", "before.tar", "gitdir-before.json",
                      "gitdir-before.tar", "history.bundle"}
        if {p.name for p in directory.iterdir()} != names:
            raise Hold("R1 receipt stages changed or a prior terminal action started")
        if read_plain(directory / "intent.json") != encoded(entry):
            raise Hold("R1 target intent contradicts the original plan")
        outcome = dict(source_identity=entry["source_identity"], destination=entry["destination"],
                       status="INCOMPLETE" if index == 292 else "HOLD", prepared_head=None,
                       boundary=None, reason=("Open target files/processes or uncertain lsof evidence"
                                             if index == 292 else
                                             "Native ownership status is active or uncertain"))
        if receipts[f"{index}/outcome.json"] != outcome:
            raise Hold("R1 outcome contradicts the exact no-terminal-action observation")
        outcomes.append(outcome)
    summary = dict(wave_id=WAVE_ID, outcomes=outcomes, untouched_holds=407,
                   outcome_counts={"HOLD": 3, "INCOMPLETE": 1},
                   operation_outcomes_recorded=True, fleet_clean=False)
    if receipts["summary.json"] != summary:
        raise Hold("R1 summary contradicts its four recorded outcomes")
    preparation = receipts["292/preparation.json"]
    if (not isinstance(preparation, dict) or set(preparation) != {
            "state", "original", "prepared_head", "history_bundle_sha256"}
            or preparation["state"] != "PREPARATION_STARTED_OUTCOME_UNKNOWN"
            or preparation["original"] != old_plan["entries"][292]["source_identity"]
            or preparation["prepared_head"] != R1_MERGE):
        raise Hold("R1 preparation contradicts original/prepared identity")
    return receipts


def verify_r1_preservation(repo: Path) -> dict:
    receipts = read_r1_receipts(repo)
    directory = OPERATION_ROOT / "292"
    hashes = {name: file_hash(directory / name)
              for name in ("before.tar", "gitdir-before.tar", "history.bundle")}
    verify_archive(directory / "before.tar", receipts["292/before.json"])
    verify_archive(directory / "gitdir-before.tar", receipts["292/gitdir-before.json"])
    preparation = receipts["292/preparation.json"]
    bundle = directory / "history.bundle"
    if hashes["history.bundle"] != preparation["history_bundle_sha256"]:
        raise Hold("R1 preserved history bundle SHA-256 changed")
    git(repo, "bundle", "verify", str(bundle))
    ident = preparation["original"]
    if line(git(repo, "bundle", "list-heads", str(bundle))) != ident["HEAD"] + " " + ident["branch"]:
        raise Hold("R1 bundle does not preserve exactly the original branch history")
    git(repo, "merge-base", "--is-ancestor", ident["HEAD"], R1_MERGE)
    verify_r1_unchanged(repo, hashes)
    return hashes


def verify_r1_unchanged(repo: Path, preservation_hashes: dict) -> None:
    read_r1_receipts(repo)
    for name, expected in preservation_hashes.items():
        if file_hash(OPERATION_ROOT / "292" / name) != expected:
            raise Hold(f"R1 preservation changed: {name}")


def verify_r1_prepared_target(ident: dict, current: dict) -> None:
    target, admin = Path(ident["path"]), Path(ident["git_dir"])
    git(target, "merge-base", "--is-ancestor", ident["HEAD"], R1_MERGE)
    last_log = read_plain(admin / "logs/HEAD").splitlines()
    if (read_plain(admin / "ORIG_HEAD").strip() != ident["HEAD"].encode()
            or not last_log or last_log[-1].split()[:2] != [ident["HEAD"].encode(), R1_MERGE.encode()]):
        raise Hold("R1 original-to-prepared fast-forward transition is unverifiable")
    tracked = {os.fsdecode(p) for p in git(target, "ls-tree", "-r", "--name-only", "-z",
                                         ident["HEAD"]).split(b"\0") if p}
    original = json.loads(read_plain(OPERATION_ROOT / "292/before.json"))
    verify_untracked_preserved(tracked, original, current)


def verify_untracked_preserved(tracked: set[str], before: dict, after: dict) -> None:
    tracked_tree = tracked | {str(p) for name in tracked for p in Path(name).parents}
    for name, evidence in before.items():
        if name not in tracked_tree and after.get(name) != evidence:
            raise Hold("Untracked/ignored evidence changed during preparation")


_PROCESS_STARTED = re.compile(r"(?:Sun|Mon|Tue|Wed|Thu|Fri|Sat) (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug"
                              r"|Sep|Oct|Nov|Dec) [0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}")


def _process_row(raw: str) -> dict | None:
    """Exactly `pid ppid <C-locale lstart> command`, else None.

    The start time spans five fields. Validating them all means a row of any
    other shape can never shift fields into, or out of, the command it reports.
    """
    fields = raw.strip().split(None, 7)
    if len(fields) != 8 or not all(re.fullmatch("[0-9]+", value) for value in fields[:2]):
        return None
    started = " ".join(fields[2:7])
    if not _PROCESS_STARTED.fullmatch(started):
        return None
    return dict(pid=int(fields[0]), ppid=int(fields[1]), started=started, command=fields[7])


# One observation gives every process's parent, start time and command. ps lists
# every process it observes, itself included, so the argv of each process_idle
# probe running then, this call's or another's, is evidence the decision reads.
# Before the added columns, every probe ran as _DECISION_PROBE_TEXT. Each probe
# now runs ps under a name giving the pid of the process that started it: its
# whole argv is _process_probe(that pid). ps shows each argv as it was passed,
# and a process's parent is the one that started it, so a row showing exactly
# the probe argv that names its own parent is a process_idle probe, and it is
# read as _DECISION_PROBE_TEXT, as that probe was before. Every other row is
# read as ps rendered it, as every process always was, one running a probe argv
# that names any process but its parent included. So neither the added columns
# nor the name can hold, every process holds exactly as before, and no
# observation waits for another. Only process_idle starts ps under that name: a
# ps another program starts under the name of its own process would read as
# that process's probe, as no observation can tell it from one.
_PROCESS_PROBE_OPTIONS = ("-A", "-ww", "-o", "pid=,ppid=,lstart=,command=")
_DECISION_PROBE_TEXT = "ps -A -ww -o pid=,command="


def _process_probe(starter: int) -> list[str]:
    """The argv of the probe a process_idle call in process `starter` starts: ps, named for that process."""
    return [f"rcx-process-idle-probe-{starter}", *_PROCESS_PROBE_OPTIONS]


def _process_probe_environment() -> dict:
    """The caller's environment, with only the start-time format fixed.

    LC_CTYPE decides how ps renders non-ASCII argv bytes, so it stays the
    inherited one. LC_ALL would override LC_TIME, so it is split out.
    """
    env = dict(os.environ)
    everything = env.pop("LC_ALL", "")
    if everything:
        env.update(dict.fromkeys(("LC_COLLATE", "LC_CTYPE", "LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC"),
                                 everything))
    env["LC_TIME"] = "C"
    return env


def _decision_command(row: dict) -> str:
    """The command line the hold decision reads for one observed row.

    A row showing exactly the probe argv that names its own parent is a
    process_idle probe, this call's or another call's, in this process or
    another, and reads as _DECISION_PROBE_TEXT, the command every probe ran
    before the added columns. Every other row reads as ps rendered it.
    """
    if row["command"] == " ".join(_process_probe(row["ppid"])):
        return _DECISION_PROBE_TEXT
    return row["command"]


def _row_parts(line: bytes) -> list[str]:
    """The row one line of the observation shows, in the parts the decision reads.

    The line is read exactly as before: decoded, then split as str.splitlines
    splits it. Its first part is the process the line shows.
    """
    return os.fsdecode(line + b"\n").splitlines()


def _later_row(raw: str) -> tuple[int, str] | None:
    """A part of a row after its first, read exactly as the decision has always read a row.

    macOS ps escapes the control characters in the argv it shows, but shows
    U+2028 and U+2029 as they are, and str.splitlines splits a row at either.
    The decision has always split a row there and read each later part as a
    row of its own: its first word as a pid and the rest as a command, held
    on as any row is, and malformed when it is not that shape. That part is
    still text of the same process's command; ps observed no other process.
    Returns (pid, command), or None for a part the decision cannot read. As
    in the decision, int raises ValueError for digits it cannot convert.
    """
    parts = raw.strip().split(None, 1)
    return (int(parts[0]), parts[1]) if len(parts) == 2 and parts[0].isdigit() else None


def _command_line_holders(command: list[str], observed_at: str, lines: list[bytes],
                          values: tuple[tuple[str, str], ...]) -> dict:
    """Describe the command-line hold from the one observation that decided it.

    Each line is re-read as the decision read it, and each listed process is
    a row ps observed: the process a line shows. Every process other than the
    caller whose row names an identity value, in its first part or in a later
    part the decision read with a pid other than the caller's, is listed once,
    with its pid, parent, start time and whole command from that observation,
    and the values it names; each process_idle probe's row also records the
    text it was read as. A later part is never listed as a process, whatever
    pid it starts with. Rows after the deciding match were never reached by the
    decision, so each part of a line whose row does not parse, or whose pid
    does not convert, is kept verbatim and never changes the hold.
    """
    own = os.getpid()
    processes, unparsed = [], []
    for line in lines:
        parts = _row_parts(line)
        try:
            row = _process_row(parts[0])
        except ValueError:
            row = None
        if row is None:
            unparsed.extend(parts)
            continue
        read = _decision_command(row)
        texts = [read]
        for raw in parts[1:]:
            try:
                later = _later_row(raw)
            except ValueError:
                later = None
            if later is None:
                unparsed.append(raw)
            elif later[0] != own:
                texts.append(later[1])
        matched = {name: value for name, value in values if any(value in text for text in texts)}
        if matched and row["pid"] != own:
            # Its whole command: all that follows the pid, parent and five start-time fields.
            holder = dict(row, command=os.fsdecode(line).strip().split(None, 7)[7])
            if read != row["command"]:
                holder["read_as"] = read
            processes.append(dict(holder, matched=matched))
    return dict(probe="ps", command=command, observed_at=observed_at, excluded_pid=own,
                processes=processes, unparsed_rows=unparsed)


def process_idle(ident: dict, *, directory: Path | None = None) -> dict:
    target = Path(ident["path"])
    branch_token = str(ident.get("branch") or "").removeprefix("refs/heads/")
    if branch_token in {"dev", "main", "master"}:
        branch_token = ""  # A common branch word does not identify a process owner.
    values = tuple((name, value) for name, value in (
        ("path", str(target)), ("git_dir", ident.get("git_dir")), ("branch", branch_token)) if value)
    ps_command = _process_probe(os.getpid())
    observed_at = datetime.now(timezone.utc).isoformat()
    # As subprocess.run would run it: ps, found on PATH as before, under the
    # name its argv gives.
    with subprocess.Popen(ps_command, executable="ps", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=_process_probe_environment()) as probe:
        try:
            stdout, stderr = probe.communicate(timeout=30)
        except BaseException:
            probe.kill()  # Leaving the block reaps it, as subprocess.run does.
            raise
    if probe.returncode or stderr or not stdout.strip():
        raise Hold("Process evidence unavailable")
    lines = stdout.split(b"\n")
    if lines and not lines[-1]:
        lines.pop()  # The newline that ends the last line.
    own = os.getpid()
    for line in lines:
        # Under LC_TIME=C every row ps prints has this shape; any other row is
        # malformed evidence, as an unparsable row always was.
        parts = _row_parts(line)
        row = _process_row(parts[0])
        if row is None:
            raise Hold("Process evidence malformed")
        # The line's own row, then each later part of it in order, each read
        # and decided exactly as every row was before the added columns.
        for index, raw in enumerate(parts):
            read = (row["pid"], _decision_command(row)) if index == 0 else _later_row(raw)
            if read is None:
                raise Hold("Process evidence malformed")
            if read[0] != own and any(value in read[1] for _name, value in values):
                raise Hold("Active process references target identity",
                           diagnostic=_command_line_holders(ps_command, observed_at, lines, values))
    # +D is limited to this exact target, and includes open descendants/cwds.
    command = ["lsof", "-nP", "+D", str(directory or target), "-FpcfatDin"]
    diagnostic = dict(probe="lsof", command=command,
                      observed_at=datetime.now(timezone.utc).isoformat())
    try:
        proc = subprocess.run(command, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        diagnostic.update(returncode=None, error=str(exc),
                          stdout=os.fsdecode(getattr(exc, "stdout", None) or b""),
                          stderr=os.fsdecode(getattr(exc, "stderr", None) or b""))
        raise Hold("Open target files/processes or uncertain lsof evidence",
                   diagnostic=diagnostic) from exc
    diagnostic.update(returncode=proc.returncode, stdout=os.fsdecode(proc.stdout),
                      stderr=os.fsdecode(proc.stderr))
    # The captured macOS probe returns 1 even with complete descriptor output.
    # Such output still needs every reader identity/content proof below; empty
    # or malformed partial records never release ownership.
    if proc.stderr or proc.returncode not in (0, 1):
        raise Hold("Open target files/processes or uncertain lsof evidence", diagnostic=diagnostic)
    if proc.stdout:
        readers = _verified_indexing_readers(proc.stdout, target)
        if not readers:
            raise Hold("Open target files/processes or uncertain lsof evidence", diagnostic=diagnostic)
        diagnostic["verified_read_only_indexers"] = readers
    elif proc.returncode != 1:
        raise Hold("Open target files/processes or uncertain lsof evidence", diagnostic=diagnostic)
    return diagnostic


def _indexer_executable(pid: int) -> bool:
    """Only the observed system indexer, from its OS executable identity."""
    proc = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, timeout=10)
    executable = os.fsdecode(proc.stdout).strip()
    return (proc.returncode == 0 and not proc.stderr and executable ==
        "/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/Metadata.framework/Versions/A/Support/mdworker_shared")


def _verified_indexing_readers(raw: bytes, target: Path) -> list[dict]:
    """Require numeric read-only regular FDs, exact inode/device and stable bytes.

    cwd/root/mappings/writers/unknown processes remain fences. A command name
    alone grants no exception. Each subsequent mutation probe repeats this.
    """
    # -F without 0 emits newline-terminated fields. Validate the whole stream
    # before accepting any reader: a process without a descriptor is incomplete
    # ownership evidence even when earlier processes have verified read-only FDs.
    if not raw.endswith(b"\n"):
        return []
    records, pid, command, current = [], None, None, None
    try:
        for field in os.fsdecode(raw).split("\n")[:-1]:
            if not field:
                return []
            key, value = field[0], field[1:]
            if key == "p":
                if ((pid is not None and current is None)
                        or not value.isascii() or not value.isdigit() or int(value) <= 0):
                    return []
                pid, command, current = int(value), None, None
            elif key == "c":
                if pid is None or command is not None or current is not None or not value:
                    return []
                command = value
            elif key == "f":
                if command is None:
                    return []
                current = dict(pid=pid, f=value)
                records.append(current)
            elif key in "atDin":
                if current is None or key in current or not value:
                    return []
                current[key] = value
            else:
                return []
        if current is None or any(set(record) != {"pid", "f", "a", "t", "D", "i", "n"}
                                  for record in records):
            return []
        trusted = {}
        verified = []
        for record in records:
            pid = record["pid"]
            if pid not in trusted:
                trusted[pid] = bool(pid and _indexer_executable(pid))
            path = Path(record["n"])
            if (not trusted[pid] or not record["f"].isdigit() or record["a"] != "r"
                    or record["t"] != "REG" or not path.is_relative_to(target)
                    or path.resolve(strict=True) != path):
                return []
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or int(record["i"]) != info.st_ino
                    or int(record["D"], 16) != info.st_dev):
                return []
            sha256 = file_hash(path)
            if stable_stat(path.lstat()) != stable_stat(info):
                return []
            verified.append(dict(pid=pid, path=str(path), device=info.st_dev,
                                 inode=info.st_ino, sha256=sha256, access="read_only"))
        return verified
    except (KeyError, TypeError, ValueError, OSError, Hold, subprocess.SubprocessError):
        return []


def _absent_pid(pid: object) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


def historical_native_record(target: Path, name: str, entry: dict, evidence: dict | None) -> dict:
    """Bind unchanged relocated bytes to the original consumed move, never age."""
    inherited = (evidence or {}).get("preserved_operation")
    if not inherited:
        raise Hold("Native historical owner lacks an original preservation receipt")
    receipt = Path(inherited["receipt_path"])
    raw = read_plain(receipt)
    previous = json.loads(raw)
    binding = json.loads(read_plain(receipt.parent / "terminal-identity.json"))
    try:
        from .commit_executor import verify_terminal_mutation_receipt
    except ImportError:
        from commit_executor import verify_terminal_mutation_receipt
    original = inherited["source_identity"]
    result = previous.get("boundary", {})
    after_raw = read_plain(receipt.parent / "after.json")
    if (digest(raw) != inherited["sha256"] or receipt.parent / "worktree" != target
            or previous.get("status") != "MOVED" or previous.get("destination") != str(target)
            or previous.get("source_identity") != original
            or result.get("action_succeeded") is not True or result.get("authority_consumed") is not True
            or result.get("operation_id") != inherited["original_operation_id"]
            or binding.get("worktree_identity", {}).get("path") != original["path"]
            or binding.get("expected_head") != previous.get("prepared_head")
            or result.get("action_outcome", {}).get("destination") != str(target)
            or result.get("action_outcome", {}).get("manifest_sha256") != digest(after_raw)
            or json.loads(after_raw).get(name) != entry
            or not verify_terminal_mutation_receipt(Path(original["common_dir"]).parent, binding, result)):
        raise Hold("Native historical owner lacks exact original source/archive binding")
    return dict(original_path=str(Path(original["path"]) / name), receipt_path=str(receipt),
                receipt_sha256=digest(raw), recorded_before=result.get("checked_at"))


def historical_pid_reused(pid: int, recorded_at: object, historical: dict) -> bool:
    """A newer OS process cannot own an immutable record from before its birth."""
    try:
        recorded = datetime.fromisoformat(recorded_at)
        preserved = datetime.fromisoformat(historical["recorded_before"])
        if recorded.tzinfo is None or preserved.tzinfo is None or not recorded <= preserved:
            return False
        env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
        observations = [subprocess.run(["ps", "-p", str(pid), "-o", "lstart="],
            env=env, capture_output=True, text=True, timeout=10) for _ in range(2)]
        if any(p.returncode or p.stderr.strip() for p in observations):
            return False
        if observations[0].stdout != observations[1].stdout:
            return False
        started = datetime.strptime(observations[0].stdout.strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        # ps truncates to seconds. Strict separation from the receipt (which
        # postdates the record) also rejects within-second ambiguous identities.
        return preserved < started <= datetime.now(timezone.utc)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return False


def _orphan_recovery_schema(name: str, value: dict) -> bool:
    """Only the three observed, unfinished native producer shapes, never age."""
    text_fields = {
        "invocation_id", "wave_id", "task_id", "plan_path", "step", "failure_class",
        "started_at", "updated_at", "finished_at", "child_role", "state", "reason",
        "retry_target", "last_action", "current_command", "explanation", "detail", "outcome",
    }
    integer_fields = {"tier", "tuple_attempt_index", "wave_invocation_count", "owner_pid",
                      "child_pid", "current_iteration", "max_iterations"}
    required = text_fields | integer_fields | {"active", "recovered", "exhausted"}
    parts = Path(name).parts
    if (len(parts) != 3 or parts[1:] != ("recovery", "recovery_status.json")
            or not required <= value.keys() or value.keys() - required - {"pager_route"}
            or any(not isinstance(value[k], str) for k in text_fields)
            or any(type(value[k]) is not int for k in integer_fields)
            or ("pager_route" in value and not isinstance(value["pager_route"], str))
            or any(not value[k] for k in ("invocation_id", "wave_id", "task_id", "step", "failure_class"))
            or value["active"] is not True or value["recovered"] is not False
            or value["exhausted"] is not False or value["finished_at"] != "" or value["outcome"] != ""
            or value["owner_pid"] <= 0 or value["child_pid"] < 0
            or not 0 < value["tuple_attempt_index"] <= value["wave_invocation_count"]):
        return False
    try:
        started = datetime.fromisoformat(value["started_at"])
        updated = datetime.fromisoformat(value["updated_at"])
        if (started.tzinfo is None or updated.tzinfo is None
                or not started <= updated <= datetime.now(timezone.utc)):
            return False
    except ValueError:
        return False
    if value["state"] == "tier2_fixing":
        return (value["tier"] == 2 and value["current_iteration"] == value["max_iterations"] == 0
                and value["child_pid"] == 0 and value["child_role"] == ""
                and value["last_action"] == value["current_command"] == "")
    if value["tier"] != 3 or not 0 < value["current_iteration"] <= value["max_iterations"]:
        return False
    if value["state"] == "tier3_delegate_scope_validation":
        return (value["child_pid"] == 0 and value["child_role"] == ""
                and value["last_action"] == "delegate_implementer"
                and value["current_command"] == "delegate_implementer scope validation")
    return (value["state"] == "tier3_waiting_on_agent" and value["child_pid"] > 0
            and value["child_role"] == "codex" and value["last_action"] == "diagnose"
            and value["current_command"].startswith("codex exec "))


def native_idle(target: Path, manifest: dict, *, reconcile_r1: bool = False,
                retirement_evidence: dict | None = None) -> dict | None:
    """Contain uncertain read-only ownership evidence before target admission."""
    try:
        ownership = _read_native_ownership(target, manifest, reconcile_r1=reconcile_r1,
                                          retirement_evidence=retirement_evidence)
        if ownership["orphaned_recovery"] or ownership["historical_records"]:
            # Absence of recorded PIDs is only one observation. Derive the
            # real repository identity and repeat the existing whole-tree
            # process/open-file fence even for callers outside fleet apply.
            ident = dict(path=str(target), git_dir=line(git(target, "rev-parse", "--absolute-git-dir")),
                         branch=line(git(target, "symbolic-ref", "-q", "HEAD", allowed=(0, 1))))
            diagnostic = process_idle(ident)
            if _read_native_ownership(target, manifest, reconcile_r1=reconcile_r1,
                                      retirement_evidence=retirement_evidence) != ownership:
                raise Hold("Native orphan ownership evidence changed during admission")
            return dict(**ownership, observed_at=datetime.now(timezone.utc).isoformat(),
                        source_identity=ident, manifest_sha256=digest(encoded(manifest)),
                        process_check=diagnostic)
    except Hold:
        # Preserve specific active/ambiguous ownership reasons and diagnostics.
        raise
    except Exception as exc:
        # Metadata and OS observation are untrusted. A failed read/probe never
        # proves absence; only this read-only boundary converts ordinary faults.
        # BaseException interruptions and errors in mutation code still escape.
        raise Hold(
            f"Native ownership evidence is uncertain ({type(exc).__name__}) at {target}: {exc}"
        ) from exc


def _read_native_ownership(target: Path, manifest: dict, *, reconcile_r1: bool,
                           retirement_evidence: dict | None = None) -> dict:
    ownership = dict(orphaned_recovery=[], native_locks=[], historical_records=[])

    def historical_record(name, entry):
        record = historical_native_record(target, name, entry, retirement_evidence)
        ownership["historical_records"].append(dict(path=name, sha256=entry["sha256"], **record))
        return record

    def status_object(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise Hold("Native status has ambiguous duplicate fields")
            value[key] = item
        return value

    for name, entry in manifest.items():
        # Native buses are direct lane children. A saved pytest repository or
        # archived bus is evidence, even when it contains active:true fixtures.
        # Process/file checks still cover the entire tree, including saved data.
        if not Path(name).parts or not Path(name).parts[0].startswith(".agent_bus"):
            continue
        if entry["kind"] == "symlink":
            links = (retirement_evidence or {}).get("native_links", [])
            if (len(Path(name).parts) == 2 and Path(name).name == "bridge_config.json"
                    and dict(path=name, target=entry["target"], dangling=True) in links
                    and not os.path.exists(target / name)):
                continue  # Preserve the captured dangling adapter link verbatim.
            raise Hold("Native ownership evidence points outside its recorded tree")
        path = target / name
        if path.name in ("bridge.lock", "meta_bridge.lock"):
            with path.open("rb") as stream:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    raw = stream.read()
                    if digest(raw) != entry.get("sha256"):
                        raise Hold("Native owner lock evidence changed since inventory")
                    if raw.strip():
                        try:
                            value = json.loads(raw)
                        except ValueError:
                            raise Hold("Native owner lock metadata is malformed") from None
                        if (not reconcile_r1 or not isinstance(value, dict)
                                or not isinstance(value.get("holder"), str)
                                or value.get("holder") not in {"bridge_supervisor", "meta_bridge_supervisor"}
                                or type(value.get("pid")) is not int or value["pid"] <= 0):
                            raise Hold("Native owner lock metadata remains ambiguous or live")
                        historical = None
                        if value.get("lock_path") != str(path):
                            if not (retirement_evidence or {}).get("preserved_operation"):
                                raise Hold("Native owner lock metadata remains ambiguous or live")
                            historical = historical_record(name, entry)
                            if value.get("lock_path") != historical["original_path"]:
                                raise Hold("Native owner lock metadata remains ambiguous or live")
                        if not _absent_pid(value["pid"]):
                            if historical is None or not historical_pid_reused(
                                    value["pid"], value.get("acquired_at_utc"), historical):
                                raise Hold("Native owner lock metadata remains ambiguous or live")
                        try:
                            acquired = datetime.fromisoformat(value.get("acquired_at_utc", ""))
                        except (TypeError, ValueError):
                            # Malformed persisted evidence must reach this
                            # target's HOLD receipt without aborting its peers.
                            raise Hold("Native owner lock timestamp is uncertain") from None
                        if acquired.tzinfo is None:
                            raise Hold("Native owner lock timestamp is uncertain")
                    ownership["native_locks"].append(dict(path=name, sha256=digest(raw),
                        flock_available=True, metadata=json.loads(raw) if raw.strip() else None))
                except BlockingIOError as exc:
                    raise Hold("Native owner lock is active") from exc
        if path.name == "status.json" or path.name.endswith("_status.json"):
            raw = read_plain(path)
            if digest(raw) != entry.get("sha256"):
                raise Hold("Native ownership status changed since inventory")
            value = json.loads(raw, object_pairs_hook=status_object)
            if not isinstance(value, dict):
                raise Hold("Native status is malformed")
            for key in ("pid", "owner_pid", "child_pid"):
                pid = value.get(key, 0)
                if type(pid) is not int or pid < 0:
                    raise Hold("Native process identity is uncertain")
                if pid and not _absent_pid(pid):
                    if (not reconcile_r1 or value.get("active") is not False
                            or not (retirement_evidence or {}).get("preserved_operation")):
                        raise Hold("Native process identity remains live")
                    historical = historical_record(name, entry)
                    if not historical_pid_reused(pid, value.get("updated_at"), historical):
                        raise Hold("Native process identity remains live or uncertain")
            state = str(value.get("state", value.get("status", ""))).lower()
            if reconcile_r1 and _orphan_recovery_schema(name, value):
                # The PID loop above has already proved every recorded owner
                # and child absent. Preserve all producer fields verbatim;
                # this is observation, never a successful recovery receipt.
                ownership["orphaned_recovery"].append(dict(path=name, sha256=digest(raw),
                    original_status=value, owner_pid_absent=True, child_pid_absent=value["child_pid"] > 0))
                continue
            terminal_states = {"idle", "done", "complete", "completed", "failed", "stopped"}
            finished_schemas = {
                **{f"tier{tier}_fixed": ("success", True, False) for tier in (1, 2)},
                **{f"tier{tier}_failed": ("failed", False, False) for tier in (1, 2)},
                **{f"tier{tier}_unhandled": ("failed", False, False) for tier in (1, 2)},
                **{f"tier{tier}_exhausted": ("exhausted", False, True) for tier in (1, 2, 4)},
                "tier4_escalated": ("escalated", False, False),
                "tier3_escalated": ("escalated", False, True),
                "tier3_skipped": ("skipped", False, False),
                "tier3_no_durable_edits": ("no_durable_edits", False, True),
                "tier3_verify_pass": ("success", True, False),
                "tier3_upstream_connectivity_retryable": ("success", True, False),
                "tier3_retry_requested": ("retry_requested", True, False),
                "resolved_by_later_success": ("cleared", True, False),
            }
            if reconcile_r1 and state in finished_schemas:
                try:
                    finished = datetime.fromisoformat(value.get("finished_at", ""))
                except (TypeError, ValueError):
                    raise Hold("Native recovery finish evidence is uncertain") from None
                expected = finished_schemas[state]
                if (path.name != "recovery_status.json" or value.get("active") is not False
                        or finished.tzinfo is None or value.get("child_pid") != 0
                        or value.get("child_role") != "" or value.get("current_command") != ""
                        or value.get("outcome") != expected[0]
                        or value.get("recovered") is not expected[1]
                        or value.get("exhausted") is not expected[2]
                        or not value.get("last_action")):
                    raise Hold("Native ownership status is active or uncertain")
                terminal_states.add(state)
            if reconcile_r1 and (not state or ("state" in value and "status" in value
                                               and value["state"] != value["status"])):
                raise Hold("Native ownership status is active or uncertain")

            if reconcile_r1 and state in {"tier3_exhausted", "tier3_short_circuited"}:
                # Only the two observed _finish_recovery_status records. No
                # inference from a state name alone, and no status-file edits.
                try:
                    finished = datetime.fromisoformat(value.get("finished_at", ""))
                except (TypeError, ValueError):
                    raise Hold("Native recovery finish evidence is uncertain") from None
                expected_outcome = ("exhausted" if state == "tier3_exhausted"
                                    else "short_circuited_non_actionable")
                if (path.name != "recovery_status.json" or value.get("state") != state
                        or value.get("status", state) != state or value.get("active") is not False
                        or finished.tzinfo is None or value.get("recovered") is not False
                        or type(value.get("exhausted")) is not bool
                        or value.get("child_pid") != 0 or value.get("child_role") != ""
                        or value.get("current_command") != "" or value.get("outcome") != expected_outcome
                        or (state == "tier3_exhausted" and (
                            value["exhausted"] is not True or value.get("last_action") != "exhausted"))
                        or (state == "tier3_short_circuited" and (
                            (value.get("last_action"), value["exhausted"])
                            not in (("escalate", True), ("skip", False))))):
                    raise Hold("Native ownership status is active or uncertain")
                terminal_states.add(state)
            if (value.get("active") is True
                    or ("active" in value and type(value["active"]) is not bool)
                    or (state and state not in terminal_states)
                    or (value.get("active") is not False and state not in terminal_states)):
                raise Hold("Native ownership status is active or uncertain")

    return ownership


def unprotected(repo: Path, ident: dict) -> None:
    sources = [read_plain(repo / "TASKS.md"), git(repo, "show", "origin/dev:TASKS.md")]
    primary_tasks = Path(ident["common_dir"]).parent / "TASKS.md"
    if primary_tasks != repo / "TASKS.md":
        sources.append(read_plain(primary_tasks))
    tokens = (ident["path"], Path(ident["path"]).name, ident["HEAD"],
              ident["branch"].removeprefix("refs/heads/"))
    classification_row = "| `" + Path(ident["path"]).name + "` | CONDITIONAL_RETIRE_CANDIDATE |"
    for raw in sources:
        text = raw.decode("utf-8")
        if "[FLEET-CLEANUP-APPLY]" not in text:
            raise Hold("TASKS does not retain the bounded apply authorization")
        for task_line in text.splitlines():
            # The exact existing classification row records candidacy only.
            # No other mention (including an edited row) releases protection.
            if task_line.strip() != classification_row and any(token in task_line for token in tokens):
                raise Hold("TASKS retains an exact target identity; protection is not disproved")


def _hold_record(diagnostic: dict) -> dict | None:
    """What process_checks records of a hold's diagnostic unless its caller decides.

    Every diagnostic is recorded as before, except the command-line hold's:
    it holds whole command lines, so it stays evidence in memory only, and
    that hold records nothing, as it did before it had a diagnostic.
    """
    return None if type(diagnostic) is dict and diagnostic.get("probe") == "ps" else diagnostic


def inspect_target(repo: Path, ident: dict, *, head: str | None = None,
                   reconcile_r1: bool = False, process_checks: list | None = None,
                   residual: bool = False, hold_record=None) -> tuple[set[str], dict]:
    inspect_identity(ident, head=head)
    target = Path(ident["path"])
    tracked = clean_state(target, allow_wip=residual)
    if residual:
        if target == repo or target == Path(ident["common_dir"]).parent:
            raise Hold("Active carrier and PRIMARY are protected")
    else:
        unprotected(repo, ident)
    manifest = tree_manifest(target)
    try:
        ownership = native_idle(target, manifest, reconcile_r1=reconcile_r1 or residual)
        diagnostic = process_idle(ident)
    except Hold as exc:
        if process_checks is not None and exc.diagnostic is not None:
            # The caller's hold_record decides what a hold's diagnostic leaves
            # in these persisted checks, and None leaves nothing.
            record = (hold_record or _hold_record)(exc.diagnostic)
            if record is not None:
                process_checks.append(record)
        raise
    if ownership is not None:
        diagnostic = dict(diagnostic or {}, native_ownership=ownership)
    if process_checks is not None and diagnostic is not None:
        process_checks.append(diagnostic)
    return tracked, manifest


@contextmanager
def preparation_lock(common: Path):
    path = common / "rcx_primary_worktree_sync.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Hold("Existing terminal lock is not a single-link regular file")
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def git_entries(target: Path, revision: str | None = None) -> dict:
    """Semantic index/tree entries; stat-cache and index extensions are not WIP."""
    raw = (git(target, "ls-files", "--stage", "-z") if revision is None else
           git(target, "ls-tree", "-r", "-z", revision))
    entries = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        metadata, path = record.split(b"\t", 1)
        mode, middle, last = metadata.split()
        if (revision is None and last != b"0") or (revision is not None and middle != b"blob"):
            raise Hold("Transaction index/tree contains an unmerged or non-blob entry")
        entries[os.fsdecode(path)] = [mode.decode(), (middle if revision is None else last).decode()]
    return entries


def transaction_state(target: Path) -> dict:
    """Bind the full semantic index to the bytes read between two index probes."""
    head = line(git(target, "rev-parse", "HEAD"))
    index = git_entries(target)
    flags = os.fsdecode(git(target, "ls-files", "-v", "-z"))
    content = tree_manifest(target)
    wip = set()
    for options in (("--cached",), ()):
        wip.update(os.fsdecode(p) for p in git(target, "diff", *options, "--no-renames",
                                              "--name-only", "-z").split(b"\0") if p)
    if (index != git_entries(target) or flags != os.fsdecode(git(target, "ls-files", "-v", "-z"))
            or head != line(git(target, "rev-parse", "HEAD"))):
        raise Hold("Transaction index/HEAD changed during content accounting")
    return dict(head=head, index=index, index_flags=flags, content=content, tracked_wip=sorted(wip))


def transaction_drift(phase: str, scope, detail: str) -> None:
    raise Hold(f"Preservation transaction drift at {phase}: {detail}",
               diagnostic=dict(kind="transaction_drift", phase=phase, scope=sorted(set(scope))))


def require_transaction_state(target: Path, expected: dict, phase: str) -> dict:
    observed = transaction_state(target)
    if observed != expected:
        scope = {p for field in ("index", "content")
                 for p in set(expected[field]) | set(observed[field])
                 if expected[field].get(p) != observed[field].get(p)}
        transaction_drift(phase, scope, "admitted index/content no longer matches")
    return observed


def blob_record(target: Path, entry: list) -> tuple[dict, bytes]:
    mode, oid = entry
    content = git(target, "cat-file", "blob", oid)
    if mode == "120000":
        return dict(kind="symlink", mode=0o777, target=os.fsdecode(content)), content
    if mode not in {"100644", "100755"}:
        raise Hold("Unsupported transaction blob mode")
    return dict(kind="file", mode=int(mode, 8) & 0o777,
                size=len(content), sha256=digest(content)), content


def preserve_index_blobs(target: Path, directory: Path, admitted: dict) -> None:
    """Index-only objects need bytes of their own; a history bundle omits them."""
    head = git_entries(target, admitted["head"])
    objects = {entry[1] for path, entry in admitted["index"].items() if head.get(path) != entry}
    manifest = {}
    with (directory / "index-blobs.tar").open("xb") as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for oid in sorted(objects):
                content = git(target, "cat-file", "blob", oid)
                member = tarfile.TarInfo(oid)
                member.mode, member.size = 0o600, len(content)
                archive.addfile(member, io.BytesIO(content))
                manifest[oid] = dict(kind="file", mode=0o600, size=len(content), sha256=digest(content))
        stream.flush()
        os.fsync(stream.fileno())
    write_new(directory / "index-blobs.json", encoded(manifest))
    verify_archive(directory / "index-blobs.tar", manifest)


def require_stash_binding(admitted: dict, evidence: dict) -> None:
    scope = set(admitted["tracked_wip"]) | set(evidence["content"])
    if evidence["base"] != admitted["head"] or evidence["index"] != admitted["index"]:
        scope.update(p for p in set(evidence["index"]) | set(admitted["index"])
                     if evidence["index"].get(p) != admitted["index"].get(p))
        transaction_drift("checkout-sync-stashed", scope, "native stash index differs from admission")
    # Git records only regular-file executable mode, not filesystem permissions
    # such as 0600. Keep the original records in admitted-state/before.tar; the
    # native sync restores those permissions before full transaction equality.
    expected = {}
    for path in admitted["tracked_wip"]:
        record = admitted["content"].get(path)
        if record is not None and record.get("kind") == "file":
            record = {**record, "mode": 0o755 if record["mode"] & 0o100 else 0o644}
        expected[path] = record
    if evidence["content"] != expected:
        transaction_drift("checkout-sync-stashed", scope, "native stash content differs from admission")


def prepared_transaction_state(target: Path, admitted: dict, prepared: str, sync: dict,
                               *, source_path: Path | None = None, stash_evidence: dict | None = None) -> dict:
    """Derive the permitted ff/WIP transition from admission, never from its result.

    Changed base paths take their new committed values. Non-overlapping staged
    and unstaged WIP keeps its admitted values; overlapping WIP must match the
    retained native stash, and untracked collisions must match native backups.
    """
    old_tree = git_entries(target, admitted["head"])
    new_tree = git_entries(target, prepared)
    changed = {p for p in set(old_tree) | set(new_tree) if old_tree.get(p) != new_tree.get(p)}
    wip = set(admitted["tracked_wip"])
    if prepared != admitted["head"]:
        sync_wip = set(sync.get("tracked_wip_paths", []))
        if sync_wip != wip or set(sync.get("tracked_wip_held_paths", [])) != wip & changed:
            transaction_drift("checkout-sync", wip | sync_wip, "native WIP partition changed")
        if wip:
            stash = sync.get("tracked_wip_stash_oid")
            if not stash_evidence or stash_evidence["oid"] != stash:
                transaction_drift("checkout-sync", wip, "native stash preservation evidence missing")
            require_stash_binding(admitted, stash_evidence)
            # Native sync may finish its own temporary stash after restoration.
            # Overlapping WIP remains held; its live stash must still be present.
            if wip & changed and stash.encode() not in git(target, "stash", "list", "--format=%H").splitlines():
                transaction_drift("checkout-sync", wip & changed, "held overlap stash is no longer retained")
        collisions = set(sync.get("untracked_collision_paths", []))
        for path in collisions:
            if path in old_tree or path in admitted["index"] or path not in changed:
                transaction_drift("checkout-sync", [path], "unadmitted collision")
        backups = sync.get("untracked_wip_backup_paths", [])
        if len(backups) != len(collisions):
            transaction_drift("checkout-sync", collisions, "collision backup evidence missing")
        for path in collisions:
            matches = [Path(p) for p in backups if str(p).endswith("/backup/" + path)]
            if len(matches) != 1 or tree_manifest(matches[0].parent).get(matches[0].name) != admitted["content"].get(path):
                transaction_drift("checkout-sync", [path], "collision backup differs from admission")

    expected = json.loads(encoded(admitted))
    expected["head"] = prepared
    expected["tracked_wip"] = sorted(wip - changed)
    for path in changed:
        if path in new_tree:
            expected["index"][path] = new_tree[path]
            expected["content"][path] = blob_record(target, new_tree[path])[0]
        else:
            expected["index"].pop(path, None)
            expected["content"].pop(path, None)
    expected["index_flags"] = "".join("H " + p + "\0" for p in sorted(expected["index"], key=os.fsencode))
    # Git creates/removes parents of changed tracked paths. Every surviving
    # original directory retains its mode; unrelated empty directories remain.
    parents = {str(parent) for p in changed for parent in Path(p).parents if str(parent) != "."}
    for path in sorted(parents, key=lambda p: len(Path(p).parts), reverse=True):
        children = any(p.startswith(path + "/") for p in expected["content"])
        if children:
            expected["content"].setdefault(path, dict(kind="directory", mode=0o755))
        elif expected["content"].get(path, {}).get("kind") == "directory":
            expected["content"].pop(path)
    if sync.get("behind_dev_signal_cleared"):
        signal = Path(sync["behind_dev_signal_path"])
        relative = signal.relative_to(source_path or target).as_posix()
        if len(Path(relative).parts) != 2 or not relative.startswith(".agent_bus") or signal.name != "behind_dev.json":
            transaction_drift("checkout-sync", [relative], "unexpected native signal removal")
        expected["content"].pop(relative, None)
    return expected


def apply_target(repo: Path, entry: dict, directory: Path, boundary,
                 *, r1_preservation: dict | None = None, residual: bool = False,
                 hold_record=None) -> dict:
    ident = entry["source_identity"]
    target, destination = Path(ident["path"]), Path(entry["destination"])
    outcome = dict(source_identity=ident, destination=str(destination), status="HOLD",
                   reason=None, prepared_head=None, boundary=None)
    starting_head = entry.get("action_time_head", ident["HEAD"])
    reconcile_r1 = r1_preservation is not None
    process_checks = [] if residual else None
    if r1_preservation is not None:
        process_checks = []
        outcome.update(action_time_head=starting_head, r1_outcome=entry["r1_outcome"],
                       process_checks=process_checks, residual=residual)
    if residual:
        outcome.update(owner=entry["owner"], process_checks=process_checks, residual=residual)
        if entry.get("landing_owner"):
            outcome["landing_owner"] = {**entry["landing_owner"], "retained_path": str(target)}
    preparation_started = False
    move_started = False
    preserved = {}
    admitted = None
    prepared_state = None
    stash_evidence = None
    phase = "admission"
    if residual:
        outcome["transaction_checks"] = []
        outcome["preservation_sha256"] = preserved

    def check_transaction(expected: dict, stage: str, path: Path = target):
        nonlocal phase
        phase = stage
        observed = require_transaction_state(path, expected, stage)
        outcome["transaction_checks"].append(dict(phase=stage, state_sha256=digest(encoded(observed))))
        return observed

    def check_preservation():
        if reconcile_r1:
            verify_r1_unchanged(repo, r1_preservation)
        if reconcile_r1 or residual:
            if any(file_hash(directory / name) != expected for name, expected in preserved.items()):
                raise Hold("Current preservation changed before mutation")

    def pin_preservation(*names):
        for name in names:
            actual = file_hash(directory / name)
            if name in preserved and preserved[name] != actual:
                raise Hold("Current preservation changed before mutation")
            preserved[name] = actual

    try:
        with preparation_lock(Path(ident["common_dir"])):
            check_preservation()
            tracked, before = inspect_target(repo, ident, head=starting_head,
                                             reconcile_r1=reconcile_r1, process_checks=process_checks, residual=residual,
                                             hold_record=hold_record)
            for record in entry.get("native_owner_records", []):
                if before.get(record["path"], {}).get("sha256") != record["sha256"]:
                    raise Hold("Native owner status differs from frozen retirement evidence")
            if residual:
                admitted = transaction_state(target)
                if admitted["head"] != starting_head or admitted["content"] != before:
                    transaction_drift(phase, admitted["index"], "source changed during admission")
            if entry.get("useful_work") is not None:
                try:
                    from .workingrcx_fleet_census import useful_work
                except ImportError:
                    from workingrcx_fleet_census import useful_work
                observed_useful = useful_work(str(target), entry["comparison_commit"])
                # JSON normalizes tuple-valued blob identities to arrays.
                if encoded(observed_useful) != encoded(entry["useful_work"]):
                    transaction_drift(phase, [c["path"] for c in observed_useful.get("changes", [])],
                                      "useful-work/index identity changed since the committed inventory")
                if entry.get("landing_owner"):
                    outcome["landing_owner"] = {**entry["landing_owner"],
                        "preserved_at": str(directory), "destination": str(destination),
                        "original_index_archive": str(directory / "gitdir-before.tar"),
                        "original_bytes_archive": str(directory / "before.tar"),
                        "history_bundle": str(directory / "history.bundle")}
            if residual:
                check_transaction(admitted, "admission")
                write_new(directory / "admitted-state.json", encoded(admitted))
                pin_preservation("admitted-state.json")
            if r1_preservation is not None and entry["source_index"] == 292:
                verify_r1_prepared_target(ident, before)
            if target.stat().st_dev != directory.stat().st_dev:
                raise Hold("Preservation destination is not on the source filesystem")
            git(target, "merge-base", "--is-ancestor", ident["HEAD"],
                entry["comparison_commit"] if residual else CLASSIFICATION_COMMIT)
            write_new(directory / "before.json", encoded(before))
            preserve_archive(target, directory / "before.tar", before)
            if residual:
                pin_preservation("before.json", "before.tar")
                check_transaction(admitted, "after-before.tar")
            admin = Path(ident["git_dir"])
            admin_before = tree_manifest(admin)
            write_new(directory / "gitdir-before.json", encoded(admin_before))
            preserve_archive(admin, directory / "gitdir-before.tar", admin_before)
            if residual:
                pin_preservation("gitdir-before.json", "gitdir-before.tar")
                check_transaction(admitted, "after-gitdir-before.tar")
                preserve_index_blobs(target, directory, admitted)
                pin_preservation("index-blobs.json", "index-blobs.tar")
                check_transaction(admitted, "after-index-blobs.tar")
            bundle = directory / "history.bundle"
            if residual:
                refs_before = git(target, "show-ref")
                stashes_before = git(target, "stash", "list", "--format=%H").splitlines()
                write_new(directory / "refs-before.txt", refs_before)
                write_new(directory / "stashes-before.json", encoded([line(v) for v in stashes_before]))
                git(target, "bundle", "create", str(bundle), "--all", "--reflog")
            else:
                git(target, "bundle", "create", str(bundle), ident["branch"])
            with bundle.open("rb") as stream:
                os.fsync(stream.fileno())
            sync_directory(directory)
            git(target, "bundle", "verify", str(bundle))
            if line(git(target, "bundle", "list-heads", str(bundle), ident["branch"])) != (
                    starting_head + " " + ident["branch"]):
                raise Hold("Original branch history was not preserved")
            if reconcile_r1 or residual:
                pin_preservation("before.json", "before.tar", "gitdir-before.json", "gitdir-before.tar", "history.bundle")
                if residual:
                    pin_preservation("admitted-state.json", "index-blobs.json", "index-blobs.tar",
                                     "refs-before.txt", "stashes-before.json")
                    check_transaction(admitted, "after-history.bundle")
                outcome["preservation_sha256"] = preserved
            # Preserve admin evidence (including any old FETCH_HEAD) before
            # the first target fetch, as well as before the fast-forward.
            git(target, "fetch", "origin", "dev")
            prepared = line(git(target, "rev-parse", "origin/dev"))
            git(target, "merge-base", "--is-ancestor", starting_head, prepared)
            _, check = inspect_target(repo, ident, head=starting_head,
                                      reconcile_r1=reconcile_r1, process_checks=process_checks, residual=residual,
                                      hold_record=hold_record)
            if check != before:
                raise Hold("Source changed while preservation was being verified")
            if residual:
                check_transaction(admitted, "before-preparation")
            check_preservation()
            preparation = dict(
                state="PREPARATION_STARTED_OUTCOME_UNKNOWN", original=ident,
                prepared_head=prepared, history_bundle_sha256=file_hash(bundle))
            if r1_preservation is not None:
                preparation["action_time_head"] = starting_head
            write_new(directory / "preparation.json", encoded(preparation))
            preparation_started = True
            # Legacy clean preparation is unchanged. Fresh residuals use the
            # native transaction with an explicit target, never default PRIMARY.
            if not residual:
                git(target, "merge", "--ff-only", "--no-overwrite-ignore", prepared)
        if residual:
            preparation_binding = boundary.bind_terminal_target_identity(target, base_branch="dev")
            if (preparation_binding.get("expected_head") != starting_head
                    or preparation_binding.get("expected_branch") != ident["branch"].removeprefix("refs/heads/")):
                raise Hold("Original checkout identity changed before safe preparation")
            check_transaction(admitted, "before-checkout-sync")

            def preparation_checkpoint(stage, _manifest):
                nonlocal stash_evidence, phase
                # This existing callback runs under the native sync lock before
                # stash creation, closing the lock handoff admission window.
                if stage == "after_prepared":
                    check_transaction(admitted, "checkout-sync-prepared")
                    if set(_manifest["tracked_paths"]) != set(admitted["tracked_wip"]):
                        transaction_drift("checkout-sync-prepared", admitted["tracked_wip"],
                                          "native journal omits admitted tracked intent")
                elif stage == "after_stash_before_publish":
                    phase = "checkout-sync-stashed"
                    oid = _manifest["stash_oid"]
                    stash_tree = git_entries(target, oid)
                    stash_evidence = dict(oid=oid, base=line(git(target, "rev-parse", oid + "^1")),
                        index=git_entries(target, oid + "^2"),
                        content={p: blob_record(target, stash_tree[p])[0] if p in stash_tree else None
                                 for p in _manifest["tracked_paths"]})
                    write_new(directory / "sync-stash.json", encoded(stash_evidence))
                    bundle = directory / "sync-stash.bundle"
                    git(target, "bundle", "create", str(bundle), "refs/stash")
                    with bundle.open("rb") as stream:
                        os.fsync(stream.fileno())
                    sync_directory(directory)
                    git(target, "bundle", "verify", str(bundle))
                    if line(git(target, "bundle", "list-heads", str(bundle))) != oid + " refs/stash":
                        transaction_drift(phase, _manifest["tracked_paths"], "native stash history changed during preservation")
                    pin_preservation("sync-stash.json", "sync-stash.bundle")
                    check_preservation()
                    require_stash_binding(admitted, stash_evidence)

            sync = boundary.sync_primary_worktree_to_base(
                repo, "dev", target_identity=preparation_binding, log=lambda _message: None,
                checkpoint=preparation_checkpoint)
            outcome["checkout_sync"] = sync
            write_new(directory / "checkout-sync.json", encoded(sync))
            if (line(git(target, "rev-parse", "HEAD")) != prepared or sync.get("recovery_hold")
                    or not (sync.get("synced") is True or
                            str(sync.get("reason") or "").startswith("primary worktree already current"))):
                raise Hold("Preservation-safe checkout sync did not reach a verified outcome")
            if not set(stashes_before).issubset(git(target, "stash", "list", "--format=%H").splitlines()):
                raise Hold("An existing held stash is no longer retained")
            phase = "checkout-sync"
            prepared_state = prepared_transaction_state(target, admitted, prepared, sync, stash_evidence=stash_evidence)
            check_transaction(prepared_state, "after-checkout-sync")
        with preparation_lock(Path(ident["common_dir"])):
            _, after = inspect_target(repo, ident, head=prepared,
                                      reconcile_r1=reconcile_r1, process_checks=process_checks, residual=residual,
                                      hold_record=hold_record)
            held_collisions = set(outcome.get("checkout_sync", {}).get("untracked_collision_paths", []))
            # Residual preparation has already derived exact producer-authorized
            # changes (including the bound native behind-dev signal removal).
            # Comparing to raw admission here contradicted that stronger check.
            verify_untracked_preserved(tracked | held_collisions,
                                       prepared_state["content"] if residual else before, after)
            git(target, "merge-base", "--is-ancestor", ident["HEAD"], prepared)
            write_new(directory / "prepared.json", encoded(after))
            outcome["prepared_head"] = prepared
            if residual:
                check_transaction(prepared_state, "prepared")
                write_new(directory / "prepared-state.json", encoded(prepared_state))
                pin_preservation("prepared-state.json")
        binding = boundary.bind_terminal_target_identity(target, base_branch="dev")
        write_new(directory / "terminal-identity.json", encoded(binding))
        if (binding.get("bound") is not True or binding.get("expected_head") != prepared
                or binding.get("expected_branch") != ident["branch"].removeprefix("refs/heads/")
                or binding.get("worktree_identity", {}).get("path") != str(target)):
            raise Hold("Existing API cannot bind the exact prepared target")

        def move_once():
            nonlocal move_started
            # Called only after the existing boundary's fresh fetch and
            # behind-zero proof, continuously under its common-directory lock.
            check_preservation()
            _, fresh = inspect_target(repo, ident, head=prepared,
                                      reconcile_r1=reconcile_r1, process_checks=process_checks, residual=residual,
                                      hold_record=hold_record)
            if fresh != after or os.path.lexists(destination):
                raise Hold("Prepared content or destination drifted before move")
            if residual:
                check_transaction(prepared_state, "before-terminal-move")
            write_new(directory / "move-started.json", encoded(dict(
                state="TERMINAL_MOVE_STARTED_OUTCOME_UNKNOWN", target_identity=binding)))
            if residual:
                check_transaction(prepared_state, "terminal-move-started")
            move_started = True
            sync_only = residual and entry["action"] == "SYNC_LOCAL_DEV"
            if not sync_only:
                git(repo, "worktree", "move", str(target), str(destination))
                sync_directory(target.parent)
                sync_directory(destination.parent)
            final_path = target if sync_only else destination
            inspect_identity(ident, path=final_path, head=prepared)
            observed = tree_manifest(final_path)
            if (not sync_only and os.path.lexists(target)) or observed != after:
                raise Hold("Moved worktree preservation verification incomplete")
            git(final_path, "merge-base", "--is-ancestor", ident["HEAD"], "HEAD")
            write_new(directory / "after.json", encoded(observed))
            if residual:
                retired = check_transaction(prepared_state, "after-terminal-move", final_path)
                write_new(directory / "retired-state.json", encoded(retired))
                pin_preservation("retired-state.json")
            return dict(destination=str(final_path), manifest_sha256=digest(encoded(observed)))

        result = boundary.execute_terminal_mutation_once(
            repo, binding, terminal_action=move_once, log=lambda _message: None)
        outcome["boundary"] = result
        if result.get("action_succeeded") is True:
            if residual:
                check_preservation()
                check_transaction(prepared_state, "after-terminal-boundary",
                                  target if entry["action"] == "SYNC_LOCAL_DEV" else destination)
            outcome["status"] = "SYNCED_LOCAL_DEV" if residual and entry["action"] == "SYNC_LOCAL_DEV" else "MOVED"
        elif move_started:
            outcome.update(status="INCOMPLETE", reason=result.get("reason"))
        else:
            outcome["reason"] = result.get("reason") or "Terminal boundary HOLD"
    except (Hold, OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        incomplete = move_started or (preparation_started and outcome["prepared_head"] is None)
        outcome.update(status="INCOMPLETE" if incomplete else "HOLD", reason=str(exc))
    if residual and outcome["status"] in {"HOLD", "INCOMPLETE"}:
        if admitted is not None:
            # The boundary may catch our callback exception. Always retain an
            # explicit landing obligation once an admitted transaction stops,
            # including drift discovered after the directory was moved.
            retained = destination if move_started and destination.is_dir() else target
            try:
                observed = transaction_state(retained)
                expected = prepared_state or admitted
                scope = {p for field in ("index", "content")
                         for p in set(expected[field]) | set(observed[field])
                         if expected[field].get(p) != observed[field].get(p)}
                write_new(directory / "unresolved-state.json", encoded(observed))
            except (Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
                scope = set()
                outcome["unresolved_inventory_error"] = str(exc)
            scope.update(admitted["tracked_wip"])
            scope.update(outcome.get("checkout_sync", {}).get("tracked_wip_paths", []))
            if stash_evidence:
                scope.update(p for p in set(stash_evidence["index"]) | set(admitted["index"])
                             if stash_evidence["index"].get(p) != admitted["index"].get(p))
            original_owner = entry.get("landing_owner") or {}
            outcome["landing_owner"] = {**original_owner,
                "task": "FLEET-CLEANUP-APPLY-ACTION-RECONCILIATION",
                "wave_id": original_owner.get("wave_id") or "fleet-transaction-drift-" + digest(os.fsencode(directory))[:20],
                "status": "UNRESOLVED_TRANSACTION_DRIFT", "phase": phase,
                "source_path": str(target), "retained_path": str(retained),
                "source_head": starting_head, "source_branch": ident["branch"],
                "comparison_commit": entry["comparison_commit"],
                "scope": sorted(scope | set(original_owner.get("scope", []))),
                "admitted_landing_owner": entry.get("landing_owner"),
                "preserved_at": str(directory), "live_index": ident["git_dir"] + "/index",
                "next_action": "Compare admitted, preserved, native stash/backup and retained index/content to dev; land missing hunks through fresh native authority before resolving this owner."}
        outcome["next_action"] = (
            f"Owner {outcome.get('owner', '[FLEET-CLEANUP-APPLY-ACTION-RECONCILIATION]')} must resolve "
            f"the exact target {target}: {outcome.get('reason')}. Verify {directory} before "
            "preparing fresh committed operation authority; this operation cannot be replayed.")
    write_new(directory / "outcome.json", encoded(outcome))
    return outcome


def apply_plan(repo: Path, plan: dict, *, reconcile_r1: bool = False) -> dict:
    # No caller-supplied plan can broaden the fixed targets or destinations.
    expected = build_plan(repo, repo / CLASSIFICATION_PATH, CLASSIFICATION_SHA256,
                          CLASSIFICATION_COMMIT, reconcile_r1=reconcile_r1)
    if plan != expected:
        raise Hold("Apply plan does not match its pinned classification")
    with safe_git_environment(network=True):
        landed = require_landed(repo, plan)
        operation_root = RECONCILE_OPERATION_ROOT if reconcile_r1 else OPERATION_ROOT
        wave_id = RECONCILE_WAVE_ID if reconcile_r1 else WAVE_ID
        plain_directory(operation_root.parent)
        plain_directory(COMMON_DIR)
        for entry in plan["entries"]:
            source = Path(entry["path"])
            if operation_root == source or source in operation_root.parents:
                raise Hold("Preservation output lies inside a source target")
        if os.path.lexists(operation_root):
            raise Hold("Operation already consumed or ambiguous; inspect local receipts, never replay")
        r1_preservation = verify_r1_preservation(repo) if reconcile_r1 else None
        intent = dict(wave_id=wave_id, state="OPERATION_STARTED_OUTCOME_UNKNOWN", landed=landed,
                      plan_sha256=digest(encoded(plan)), operation_root=str(operation_root))
        # This second fixed anchor also survives relocation of the receipt tree.
        write_new(COMMON_DIR / f"rcx_fleet_apply_{wave_id}.json", encoded(intent))
        new_directory(operation_root)
        write_new(operation_root / "intent.json", encoded(intent))
        write_new(operation_root / "plan.json", encoded(plan))
        try:
            from . import commit_executor as boundary
        except ImportError:
            import commit_executor as boundary
        outcomes = []
        for entry in plan["entries"]:
            if entry["action"] == "UNTOUCHED_HOLD":
                continue
            directory = operation_root / str(entry["source_index"])
            new_directory(directory)
            write_new(directory / "intent.json", encoded(entry))
            outcomes.append(apply_target(repo, entry, directory, boundary, r1_preservation=r1_preservation))
        summary = dict(wave_id=wave_id, outcomes=outcomes, untouched_holds=407,
                       outcome_counts=dict(Counter(o["status"] for o in outcomes)),
                       operation_outcomes_recorded=True, fleet_clean=False)
        write_new(operation_root / "summary.json", encoded(summary))
        return summary


RESIDUAL_WAVE_ID = "workingrcx-fleet-residual-completion-r1-2026-09-13"
RESIDUAL_CLASSIFICATION_PATH = Path(f"reports/control_plane/{RESIDUAL_WAVE_ID}_classification.json")
RESIDUAL_CENSUS_PATH = Path(f"reports/control_plane/{RESIDUAL_WAVE_ID}_census.json")
RESIDUAL_PLAN_PATH = Path(f"reports/control_plane/{RESIDUAL_WAVE_ID}_apply_plan.json")
RESIDUAL_ACTIONS = {"PRESERVE_WORKTREE", "PRESERVE_BUS_SHELL", "SYNC_LOCAL_DEV"}
RETIREMENT_ACTIONS = {"RETIRE_WORKTREE", "RETIRE_ARCHIVE", "RETIRE_CLONE",
                      "RETIRE_MISSING_REGISTRATION", "RETIRE_EMPTY_CONTAINER"}


def retirement_record_path(common: Path, source: Path) -> Path:
    return common / ("rcx_fleet_retired_" + digest(os.fsencode(source)) + ".json")


def missing_reference_files(common: Path, branch: str | None) -> dict:
    """Original symbolic-ref storage and branch reflog, without rewriting either."""
    if branch is None:
        return {}
    if (not branch.startswith("refs/heads/") or ".." in Path(branch).parts
            or str(Path(branch)) != branch):
        raise Hold("Missing source has an unsupported symbolic reference")
    names = [branch if os.path.lexists(common / branch) else "packed-refs"]
    if os.path.lexists(common / "logs" / branch):
        names.append("logs/" + branch)
    result = {}
    for name in names:
        data = read_plain(common / name)
        result[name] = dict(kind="file", mode=stat.S_IMODE((common / name).lstat().st_mode),
                            size=len(data), sha256=digest(data))
    return result


def preserve_missing_references(entry: dict, directory: Path) -> None:
    ident = entry["source_identity"]
    common = Path(ident["common_dir"])
    expected = ident["missing_registration"]["reference_files"]
    if missing_reference_files(common, ident["branch"]) != expected:
        raise Hold("Original missing-source ref/reflog bytes changed")
    write_new(directory / "reference-files.json", encoded(expected))
    with (directory / "reference-files.tar").open("xb") as stream:
        with tarfile.open(fileobj=stream, mode="w", dereference=False) as archive:
            for name in sorted(expected):
                archive.add(common / name, arcname=name, recursive=False)
        stream.flush()
        os.fsync(stream.fileno())
    verify_archive(directory / "reference-files.tar", expected)
    if missing_reference_files(common, ident["branch"]) != expected:
        raise Hold("Original missing-source ref/reflog drift during preservation")


def retirement_fifos(entry: dict) -> tuple[str, ...]:
    names = tuple(r["path"] for r in entry["retirement_evidence"].get("fifos", []))
    if any(not n.startswith(".scratch/") or not n.endswith(
            "/test_metadata_rejects_fifo_wit0/mu/tools/executors/executor_common.py") for n in names):
        raise Hold("Unrecognized FIFO owner; only captured idle pytest evidence is supported")
    return names


def retirement_state(entry: dict) -> dict:
    target = Path(entry["path"])
    inspect_identity(entry["source_identity"], retirement=True)
    if entry["action"] == "RETIRE_EMPTY_CONTAINER":
        return dict(head=None, index={}, index_sha256=None, content=tree_manifest(target))
    missing = entry["action"] == "RETIRE_MISSING_REGISTRATION"
    if missing:
        target = Path(entry["source_identity"]["git_dir"])
    else:
        clean_state(target, allow_wip=True)
    before_index = git_entries(target)
    state = dict(head=line(git(target, "rev-parse", "HEAD")), index=before_index,
        index_sha256=file_hash(Path(entry["source_identity"]["git_dir"]) / "index"),
        content=None if missing else tree_manifest(target, allowed_fifos=retirement_fifos(entry)))
    if before_index != git_entries(target):
        raise Hold("Retirement index changed during observation")
    return state


def prepared_owner_bindings(entry: dict, authority: dict) -> list[dict]:
    """Expose each device transition in the fresh, reviewed finite action plan."""
    bindings = []
    ident = entry["source_identity"]
    current = ident["filesystem_identity"]
    if not isinstance(current, dict):
        return bindings
    for record in (entry.get("retirement_evidence") or {}).get("journals", []):
        original = record.get("worktree_identity") or {}
        if (record.get("state") == "PREPARED" and record.get("stash_oid") is None
                and record.get("owner") == "commit_executor:primary_worktree_sync"
                and record.get("old_head") == ident["HEAD"] and original.get("path") == entry["path"]
                and original.get("inode") == current["inode"]
                and type(original.get("device")) is int and type(current["device"]) is int
                and original["device"] != current["device"]):
            bindings.append(dict(journal_path=record["path"], journal_sha256=record["sha256"],
                owner=record["owner"], transaction_id=record["transaction_id"],
                original_identity=original, current_identity=ident,
                retirement_authority=authority, recovery_replay_authorized=False))
    return bindings


def inspect_retirement(repo: Path, entry: dict) -> dict:
    try:
        from .workingrcx_fleet_census import retirement_observation
        from .worktree_lifecycle import retirement_owners
    except ImportError:
        from workingrcx_fleet_census import retirement_observation
        from worktree_lifecycle import retirement_owners
    target, ident = Path(entry["path"]), entry["source_identity"]
    common = repo / ".git"
    if target == repo or repo.is_relative_to(target) or os.path.lexists(retirement_record_path(common, target)):
        raise Hold("Active or previously retired source cannot acquire another retirement")
    if ident["common_dir"] == str(common) and ident.get("branch") in {
            "refs/heads/dev", "refs/heads/main", "refs/heads/master"}:
        raise Hold("Base checkout remains protected")
    if entry.get("readonly_source_review"):
        verified = verify_readonly_predecessor(repo, entry)
        if verified != entry["readonly_source_review"].get("consumed_predecessor"):
            raise Hold("Read-only consumed predecessor evidence changed")
    observed = retirement_observation(str(target), str(repo.parent), str(common))
    if observed != entry["retirement_evidence"] or observed.get("status") != "OBSERVED":
        raise Hold("Retirement original-owner evidence changed")
    state = retirement_state(entry)
    review = entry.get("readonly_source_review")
    if review:
        info = target.lstat()
        if review.get("root_permissions") != dict(device=info.st_dev, inode=info.st_ino,
                mode=stat.S_IMODE(info.st_mode), uid=info.st_uid, gid=info.st_gid):
            raise Hold("Read-only source root permission/owner drift")
        recovery = review.get("recovery_observation")
        if recovery and (recovery["content_sha256"] != digest(encoded(state["content"]))
                or recovery["raw_index_sha256"] != state["index_sha256"] or recovery["head"] != state["head"]
                or recovery["admin_manifest_sha256"] != digest(encoded(tree_manifest(Path(ident["git_dir"]))))):
            raise Hold("Read-only carrier content/index drift since independent recovery")
    if entry["action"] == "RETIRE_MISSING_REGISTRATION":
        process_idle(ident, directory=Path(ident["git_dir"]))
    else:
        native_idle(target, state["content"], reconcile_r1=True, retirement_evidence=observed)
        process_idle(ident)
    state["native_owners"] = retirement_owners(common, ident, observed.get("preserved_operation"))
    if review and review.get("stopped_candidate"):
        verify_stopped_readonly_state(entry, state)
    if review and "native_owners" in review and review["native_owners"] != state["native_owners"]:
        raise Hold("Read-only predecessor lifecycle claims or budgets changed")
    for record in observed["journals"]:
        journal = json.loads(read_plain(Path(record["path"])))
        if journal.get("owner") != "commit_executor:primary_worktree_sync":
            raise Hold("Unknown original sync journal owner")
        if journal["state"] == "PREPARED":
            if entry["action"] == "RETIRE_MISSING_REGISTRATION":
                raise Hold("Absent source has an unresolved PREPARED journal owner")
            # Observed owner b2f8568... never published a stash or started sync.
            # Preserve its journal and source, with a fresh external mapping;
            # never rewrite the journal or replay the original sync claim.
            wi = journal.get("worktree_identity", {})
            fi = ident["filesystem_identity"]
            device_bound = wi.get("device") == fi["device"]
            for binding in entry.get("prepared_owner_bindings", []):
                if binding.get("journal_path") == record["path"]:
                    authority = binding.get("retirement_authority", {})
                    if (authority.get("predecessor_commit") != entry["comparison_commit"]
                            or binding not in prepared_owner_bindings(entry, authority)):
                        raise Hold("PREPARED journal fresh owner/identity binding changed")
                    device_bound = True
            if (journal.get("stash_oid") is not None or journal.get("old_head") != ident["HEAD"]
                    or wi.get("path") != str(target)
                    or wi.get("inode") != fi["inode"] or not device_bound
                    or [h.get("state") for h in journal.get("state_history", [])] != ["PREPARED"]
                    or not journal.get("stash_marker")
                    or journal["stash_marker"].encode() in git(target, "stash", "list", "--format=%s")):
                raise Hold("Pending journal requires its exact original recovery owner")
        elif journal["state"] not in {"HELD", "RECOVERED"}:
            raise Hold("Pending journal requires its original recovery owner")
    return state


def verify_readonly_predecessor(repo: Path, entry: dict) -> dict | None:
    """Read the original finite owner and independently verify a spent failure."""
    try:
        from . import workingrcx_fleet_classification as classifier
        from . import commit_executor as terminal_boundary
    except ImportError:
        import workingrcx_fleet_classification as classifier
        import commit_executor as terminal_boundary
    review = entry["readonly_source_review"]
    binding = review["predecessor_plan"]
    raw = read_plain(Path(binding["path"]))
    previous = json.loads(raw)
    index = review["predecessor_index"]
    if review.get("stopped_candidate"):
        if (digest(raw) != binding["sha256"] or previous.get("wave_id") != classifier.MISSING_WAVE_ID
                or index is not None or entry["path"] not in {
                    str(repo.parent / name) for name in classifier.stopped_readonly_sources()}):
            raise Hold("Stopped read-only carrier is outside its exact renewal authority")
        return None
    if (digest(raw) != binding["sha256"] or previous.get("wave_id") != classifier.MISSING_WAVE_ID
            or index not in {2, 7, 8, 9}
            or entry["path"] != str(repo.parent / classifier.READONLY_PREDECESSORS[index])):
        raise Hold("Read-only renewal is outside its exact predecessor authority")
    old = previous["entries"][index]
    ident = entry["source_identity"]
    original = old["source_identity"]
    if old["source_index"] != index or old["path"] != entry["path"] or any(
            ident.get(k) != value for k, value in original.items() if k != "HEAD" or index != 2):
        raise Hold("Read-only predecessor source identity drift")
    if index == 2:
        # The previous carrier necessarily advanced while implementing PR1319.
        # Its original inode, branch and admin remain fixed; only landed history
        # may advance its HEAD, with exact fresh bytes bound by this new plan.
        git(repo, "merge-base", "--is-ancestor", original["HEAD"], ident["HEAD"])
        git(repo, "merge-base", "--is-ancestor", ident["HEAD"], entry["comparison_commit"])
        return None
    directory = Path(old["destination"]).parent
    receipt = json.loads(read_plain(directory / "outcome.json"))
    terminal = json.loads(read_plain(directory / "terminal-identity.json"))
    result = receipt.get("boundary") or {}
    started = json.loads(read_plain(directory / "retirement-started.json"))
    operation = terminal.get("operation_id", "")
    if not re.fullmatch(r"[0-9a-f]{32}", operation):
        raise Hold("Read-only predecessor has no exact consumed operation")
    claim = repo / ".git/rcx_terminal_mutation_attempts" / (operation + ".json")
    # The public success verifier intentionally rejects failed actions. Reuse
    # the native read-only claim reader without relabeling failure as success.
    consumed = terminal_boundary._existing_terminal_mutation_attempt_reason(
        claim, operation_id=operation,
        binding_digest=terminal_boundary._terminal_mutation_binding_digest(terminal))
    if (receipt.get("status") != "INCOMPLETE" or receipt.get("source_identity") != original
            or result.get("authority_consumed") is not True or result.get("action_succeeded") is not False
            or result.get("action_invoked") is not True or result.get("decision") != "ACTION_FAILED"
            or started.get("target_identity") != terminal or started.get("state") != "STARTED_OUTCOME_UNKNOWN"
            or "PermissionError: [Errno 13]" not in (result.get("action_error") or "")
            or os.path.lexists(old["destination"])
            or terminal.get("retirement") != dict(source_identity=original,
                preservation_directory=str(directory), preservation_sha256=receipt["preservation_sha256"])
            or result.get("operation_id") != operation or result.get("authority_record_path") != str(claim)
            or consumed != f"terminal operation {operation} was already attempted; single-use authority cannot be replayed"):
        raise Hold("Read-only predecessor is not the exact consumed permission failure")
    state = verify_retirement_preservation(directory, old, receipt["preservation_sha256"])
    if (tree_manifest(Path(entry["path"]), allowed_fifos=retirement_fifos(old)) != state["content"]
            or tree_manifest(Path(ident["git_dir"])) != json.loads(read_plain(directory / "gitdir-before.json"))):
        raise Hold("Read-only predecessor source/admin content or mode drift")
    return dict(directory=str(directory), operation_id=operation, replay_authorized=False,
        claim_path=str(claim), claim_sha256=file_hash(claim),
        files={name: file_hash(directory / name) for name in (
            "outcome.json", "terminal-identity.json", "retirement-started.json")},
        preservation_sha256=receipt["preservation_sha256"])


def verify_stopped_readonly_state(entry: dict, state: dict) -> None:
    """Bind each exact stopped packet, staged bytes and spent budgets after moving."""
    try:
        from . import workingrcx_fleet_classification as classifier
    except ImportError:
        import workingrcx_fleet_classification as classifier
    binding = entry["readonly_source_review"]["stopped_candidate"]
    raw = read_plain(Path(binding["path"]))
    manifest = json.loads(raw)
    ident = entry["source_identity"]
    root = Path(ident["common_dir"]).parent.parent
    spec = next((spec for name, spec in classifier.stopped_readonly_sources().items()
                 if ident["path"] == str(root / name)), None)
    if (spec is None or digest(raw) != binding["sha256"] or manifest.get("wave") != spec["wave_id"]
            or manifest.get("state") != spec["state"]
            or manifest.get("public_pairs_executed") != 0
            or any(manifest.get(k) != ident[v] for k, v in (
                ("path", "path"), ("head", "HEAD"), ("branch", "branch"), ("git_dir", "git_dir")))
            or state["head"] != manifest["head"] or state["index_sha256"] != manifest["index_sha256"]):
        raise Hold("Stopped read-only candidate manifest/index identity changed")
    files = manifest.get("files", [])
    if not files or len({f["path"] for f in files}) != len(files):
        raise Hold("Stopped read-only candidate has no exact file inventory")
    for record in files:
        name = record["path"]
        if (Path(name).is_absolute() or ".." in Path(name).parts
                or state["content"].get(name, {}).get("sha256") != record["worktree_sha256"]
                or state["index"].get(name, [None, None])[1] != record["index_blob"]):
            raise Hold("Stopped read-only candidate staged/worktree bytes changed")
    packet = "reports/control_plane/" + spec["wave_id"] + "_2026-09-27.md"
    if (state["content"].get(packet, {}).get("sha256") != manifest.get("packet_sha256")
            or state["content"].get(spec["receipt"], {}).get("sha256")
                != manifest.get("terminal_receipt_sha256")):
        raise Hold("Stopped read-only candidate failed packet/receipt changed")
    lifecycle = manifest["lifecycle"]
    directory = Path(lifecycle["path"])
    if directory.parent != Path(ident["common_dir"]) / "rcx_worktree_lifecycle":
        raise Hold("Stopped read-only candidate lifecycle owner changed")
    for record in lifecycle["records"]:
        if Path(record["name"]).name != record["name"] or file_hash(directory / record["name"]) != record["sha256"]:
            raise Hold("Stopped read-only candidate lifecycle evidence changed")


def git_input(root: Path, payload: bytes, *args: str) -> bytes:
    proc = subprocess.run(["git", "-C", str(root), *args], input=payload,
                          capture_output=True, timeout=120)
    if proc.returncode:
        raise Hold(f"Independent Git {args[0]} failed (exit {proc.returncode})")
    return proc.stdout


def preserve_retirement(repo: Path, entry: dict, directory: Path, state: dict) -> dict:
    """Produce a standalone object/index recovery without changing the source."""
    target = Path(entry["path"])
    write_new(directory / "admitted-state.json", encoded(state))
    write_new(directory / "before.json", encoded(state["content"]))
    if entry["action"] == "RETIRE_EMPTY_CONTAINER":
        preserve_archive(target, directory / "before.tar", state["content"])
        return {p.name: file_hash(p) for p in sorted(directory.iterdir()) if p.is_file()}
    admin = Path(entry["source_identity"]["git_dir"])
    missing = entry["action"] == "RETIRE_MISSING_REGISTRATION"
    if missing:
        # The absent directory has no bytes to archive. All Git commands below
        # read the original admin directly; no checkout/index normalization.
        target = admin
        preserve_missing_references(entry, directory)
    else:
        preserve_archive(target, directory / "before.tar", state["content"], allowed_fifos=retirement_fifos(entry))
    admin_state = tree_manifest(admin)
    write_new(directory / "gitdir-before.json", encoded(admin_state))
    preserve_archive(admin, directory / "gitdir-before.tar", admin_state)
    preserve_index_blobs(target, directory, state)
    held_stashes = sorted({j["stash_oid"] for j in entry["retirement_evidence"]["journals"] if j.get("stash_oid")})
    git(target, "bundle", "create", str(directory / "history.bundle"), "--all", "--reflog", "HEAD", *held_stashes)
    with (directory / "history.bundle").open("rb") as stream:
        os.fsync(stream.fileno())
    history = git(target, "rev-list", "--all", "--reflog", "HEAD").splitlines()
    refs = git(target, "for-each-ref", "--format=%(objectname) %(refname)")
    write_new(directory / "refs-before.txt", refs)
    recovery = directory / "recovery.git"
    new_directory(recovery)
    git(recovery, "init", "--bare")
    # Verify in an EMPTY repository: checking against the original object store
    # would not establish independent recoverability or detect prerequisites.
    git(recovery, "bundle", "verify", str(directory / "history.bundle"))
    git(recovery, "bundle", "unbundle", str(directory / "history.bundle"))
    for oid in held_stashes:
        git(recovery, "cat-file", "-e", oid + "^{commit}")
    for record in refs.splitlines():
        oid, ref = record.split(b" ", 1)
        git(recovery, "update-ref", os.fsdecode(ref), oid.decode())
    git(recovery, "update-ref", "--no-deref", "HEAD", state["head"])
    if missing:
        (recovery / "HEAD").write_bytes(read_plain(admin / "HEAD"))
        log_sources = [(admin / "logs/HEAD", "logs/HEAD")]
        log_sources.extend((Path(entry["source_identity"]["common_dir"]) / name, name)
                           for name in entry["source_identity"]["missing_registration"]["reference_files"]
                           if name.startswith("logs/"))
        for source, name in log_sources:
            if source.exists():
                output = recovery / name
                output.parent.mkdir(parents=True, exist_ok=True)
                write_new(output, read_plain(source))
    with tarfile.open(directory / "index-blobs.tar") as archive:
        for member in archive:
            with archive.extractfile(member) as stream:
                if line(git_input(recovery, stream.read(), "hash-object", "-w", "--stdin")) != member.name:
                    raise Hold("Independent staged blob differs from original index")
    for file in [admin / "index", *sorted(admin.glob("sharedindex.*"))]:
        write_new(recovery / file.name, read_plain(file))
    # Git's own index traversal includes TREE cache entries and their closure,
    # even when those trees are not reachable from refs/reflogs or staged blobs.
    # It reads the original index without refreshing, writing or normalizing it.
    index_objects = sorted(set(git(target, "rev-list", "--single-worktree", "--objects", "--indexed-objects",
                                  "--no-object-names").splitlines()))
    objects_input = b"".join(oid + b"\n" for oid in index_objects)
    object_types = git_input(target, objects_input, "cat-file", "--batch-check=%(objectname) %(objecttype)")
    if (len(object_types.splitlines()) != len(index_objects)
            or any(row.split() not in ([oid, b"blob"], [oid, b"tree"])
                   for oid, row in zip(index_objects, object_types.splitlines()))):
        raise Hold("Original raw-index object closure is unavailable")
    pack = git_input(target, objects_input, "pack-objects", "--stdout")
    write_new(directory / "index-objects.pack", pack)
    git_input(recovery, pack, "index-pack", "--stdin", "--strict")
    if (git_input(recovery, objects_input, "cat-file", "--batch-check=%(objectname) %(objecttype)") != object_types
            or file_hash(admin / "index") != state["index_sha256"]
            or file_hash(recovery / "index") != state["index_sha256"]):
        raise Hold("Independent raw-index bytes/object closure differs from source")
    checked = git_input(recovery, b"\n".join(history) + b"\n", "cat-file", "--batch-check=%(objectname) %(objecttype)")
    if checked.splitlines() != [oid + b" commit" for oid in history] or git_entries(recovery) != state["index"]:
        raise Hold("Independent history/index recovery is incomplete")
    git(recovery, "fsck", "--full", "--strict")
    journals = []
    for number, record in enumerate(entry["retirement_evidence"]["journals"]):
        source = Path(record["path"]).parent
        manifest = tree_manifest(source)
        stem = f"journal-{number}"
        write_new(directory / (stem + ".json"), encoded(manifest))
        preserve_archive(source, directory / (stem + ".tar"), manifest)
        journals.append(dict(original=record, archive=stem + ".tar", manifest=stem + ".json"))
    inherited = entry["retirement_evidence"].get("preserved_operation")
    if inherited:
        parent = Path(inherited["receipt_path"]).parent
        for name, expected in inherited["preservation_sha256"].items():
            if Path(name).name != name or file_hash(parent / name) != expected:
                raise Hold("Original spent operation preservation changed")
        # The historical receipts stay where their original owners published
        # them. Bind them rather than changing a MOVED claim to RETIRED.
        write_new(directory / "inherited-owner.json", encoded(inherited))
    proof = dict(source_identity=entry["source_identity"], head=state["head"],
        index=state["index"], raw_index_sha256=state["index_sha256"], journals=journals,
        index_objects=[line(v) for v in object_types.splitlines()],
        prepared_owner_bindings=entry.get("prepared_owner_bindings", []),
        history_commits=[line(v) for v in history], recovery_manifest=tree_manifest(recovery),
        inherited_owner=inherited, landing_owner=entry.get("landing_owner"),
        current_landing_review=entry.get("current_landing_review"),
        native_owners=state["native_owners"], prior_owners=entry["retirement_evidence"].get("prior_owners", []))
    if entry.get("readonly_source_review"):
        proof["readonly_source_review"] = entry["readonly_source_review"]
    write_new(directory / "recovery.json", encoded(proof))
    sync_directory(directory)
    return {p.name: file_hash(p) for p in sorted(directory.iterdir()) if p.is_file()}


def verify_retirement_preservation(directory: Path, entry: dict, hashes: dict) -> dict:
    if entry["action"] == "RETIRE_EMPTY_CONTAINER":
        if not {"admitted-state.json", "before.json", "before.tar"} <= hashes.keys():
            raise Hold("Empty container lacks exact preservation evidence")
        for name, expected in hashes.items():
            if Path(name).name != name or file_hash(directory / name) != expected:
                raise Hold("Empty container preservation changed")
        state = json.loads(read_plain(directory / "admitted-state.json"))
        manifest = json.loads(read_plain(directory / "before.json"))
        if state["content"] != manifest or set(manifest) != {"."}:
            raise Hold("Empty container archive contains undeclared content")
        verify_archive(directory / "before.tar", manifest)
        return state
    required = {"admitted-state.json", "before.json", "before.tar", "gitdir-before.json",
                "gitdir-before.tar", "index-blobs.json", "index-blobs.tar", "history.bundle",
                "recovery.json", "refs-before.txt"}
    missing = entry["action"] == "RETIRE_MISSING_REGISTRATION"
    if missing:
        required.remove("before.tar")
        required.update({"reference-files.json", "reference-files.tar"})
    if not required <= hashes.keys():
        raise Hold("Retirement lacks full independent recovery evidence")
    for name, expected in hashes.items():
        if Path(name).name != name or file_hash(directory / name) != expected:
            raise Hold("Retirement preservation bytes changed")
    state = json.loads(read_plain(directory / "admitted-state.json"))
    proof = json.loads(read_plain(directory / "recovery.json"))
    if proof.get("readonly_source_review") != entry.get("readonly_source_review"):
        raise Hold("Read-only predecessor recovery owner changed")
    review = proof.get("readonly_source_review")
    if review:
        previous = review["predecessor_plan"]
        if file_hash(Path(previous["path"])) != previous["sha256"]:
            raise Hold("Original read-only predecessor plan changed")
        if review.get("stopped_candidate"):
            verify_stopped_readonly_state(entry, state)
        consumed = review.get("consumed_predecessor")
        if consumed:
            if file_hash(Path(consumed["claim_path"])) != consumed["claim_sha256"]:
                raise Hold("Original read-only predecessor claim changed")
            for name, expected in {**consumed["files"], **consumed["preservation_sha256"]}.items():
                if Path(name).name != name or file_hash(Path(consumed["directory"]) / name) != expected:
                    raise Hold("Original read-only predecessor receipt or recovery changed")
    if "index_objects" in proof and "index-objects.pack" not in hashes:
        raise Hold("Retirement lacks raw-index object closure pack")
    if (proof["source_identity"] != entry["source_identity"] or proof["head"] != state["head"]
            or proof["head"] != entry["source_identity"]["HEAD"] or proof["index"] != state["index"]
            or proof["raw_index_sha256"] != state["index_sha256"]
            or proof["landing_owner"] != entry.get("landing_owner")
            or proof["current_landing_review"] != entry.get("current_landing_review")
            or proof.get("prepared_owner_bindings", []) != entry.get("prepared_owner_bindings", [])):
        raise Hold("Retirement source/index/owner proof changed")
    for stem in ("before", "gitdir-before", "index-blobs"):
        manifest = json.loads(read_plain(directory / (stem + ".json")))
        if missing and stem == "before":
            if manifest is not None or state["content"] is not None or os.path.lexists(directory / "before.tar"):
                raise Hold("Missing registration cannot claim absent worktree preservation")
            continue
        verify_archive(directory / (stem + ".tar"), manifest)
        if missing and stem == "gitdir-before" and manifest != entry["source_identity"]["missing_registration"]["admin_manifest"]:
            raise Hold("Missing original admin bytes differ from bound observation")
        if stem == "before" and manifest != state["content"]:
            raise Hold("Retirement admitted content differs from archive")
        if stem == "before" and manifest["."]["mode"] != stat.S_IMODE(entry["source_identity"]["filesystem_identity"]["mode"]):
            raise Hold("Retirement archive lost the original root permissions")
    recovery = directory / "recovery.git"
    if missing and read_plain(recovery / "HEAD").hex() != entry["source_identity"]["missing_registration"]["head_raw_hex"]:
        raise Hold("Independent missing HEAD/ref bytes changed")
    if missing:
        references = json.loads(read_plain(directory / "reference-files.json"))
        if references != entry["source_identity"]["missing_registration"]["reference_files"]:
            raise Hold("Original missing-source ref/reflog manifest changed")
        verify_archive(directory / "reference-files.tar", references)
    if (tree_manifest(recovery) != proof["recovery_manifest"]
            or file_hash(recovery / "index") != proof["raw_index_sha256"]
            or git_entries(recovery) != state["index"]
            or os.path.lexists(recovery / "objects/info/alternates")):
        raise Hold("Independent retirement recovery/index changed")
    git(recovery, "fsck", "--full", "--strict")
    if "index_objects" in proof:
        objects_input = b"".join(record.split()[0].encode() + b"\n" for record in proof["index_objects"])
        checked = git_input(recovery, objects_input, "cat-file", "--batch-check=%(objectname) %(objecttype)")
        if checked.decode().splitlines() != proof["index_objects"]:
            raise Hold("Independent raw-index object identities changed")
    for record in proof["journals"]:
        verify_archive(directory / record["archive"], json.loads(read_plain(directory / record["manifest"])))
        if file_hash(Path(record["original"]["path"])) != record["original"]["sha256"]:
            raise Hold("Original journal changed; retained owner needs reconciliation")
    inherited = proof["inherited_owner"]
    if inherited:
        if file_hash(Path(inherited["receipt_path"])) != inherited["sha256"]:
            raise Hold("Original spent receipt changed")
        for name, expected in inherited["preservation_sha256"].items():
            if file_hash(Path(inherited["receipt_path"]).parent / name) != expected:
                raise Hold("Inherited source evidence changed")
        if inherited.get("lifecycle_completion") and file_hash(Path(inherited["lifecycle_completion"])) != inherited["lifecycle_completion_sha256"]:
            raise Hold("Original lifecycle completion changed")
        try:
            from .commit_executor import verify_terminal_mutation_receipt
        except ImportError:
            from commit_executor import verify_terminal_mutation_receipt
        original = Path(inherited["receipt_path"])
        binding = json.loads(read_plain(original.parent / "terminal-identity.json"))
        previous = json.loads(read_plain(original))
        primary = Path(entry["source_identity"]["common_dir"]).parent
        if (binding.get("worktree_identity", {}).get("path") != inherited["source_identity"]["path"]
                or binding.get("expected_head") != previous.get("prepared_head")
                or not verify_terminal_mutation_receipt(primary, binding, previous["boundary"])):
            raise Hold("Original archive has no exact consumed native terminal claim")
    for owner in proof["native_owners"]:
        for name, expected in owner["files"].items():
            if file_hash(Path(owner["record"]) / name) != expected:
                raise Hold("Original native lifecycle claims or budgets changed")
    if proof["prior_owners"] != entry["retirement_evidence"].get("prior_owners", []):
        raise Hold("Prior useful-work owner continuity changed")
    for previous in proof["prior_owners"]:
        receipt = Path(previous["receipt_path"])
        if file_hash(receipt) != previous["sha256"]:
            raise Hold("Prior spent outcome changed")
        for name, expected in previous["preservation_sha256"].items():
            if Path(name).name != name or file_hash(receipt.parent / name) != expected:
                raise Hold("Prior independently preserved useful work changed")
    return state


def registration_paths(repo: Path) -> set[str]:
    try:
        from .workingrcx_fleet_census import _worktrees
    except ImportError:
        from workingrcx_fleet_census import _worktrees
    records, errors = _worktrees(git(repo, "worktree", "list", "--porcelain", "-z"))
    if errors:
        raise Hold("Registration enumeration is uncertain")
    return {r["path"] for r in records}


def rename_retirement_root(entry: dict, directory: Path) -> None:
    """Relocate the observed 0555 root, restoring its mode through the same FD.

    macOS requires directory write permission when changing its parent. Only
    owner-write on the admitted root is temporary; children and ACLs are never
    edited. The durable intent precedes chmod, so an interrupted process leaves
    an explicit recovery owner, never an implicit successful retirement.
    """
    source, destination = Path(entry["path"]), Path(entry["destination"])
    fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        identity = dict(device=info.st_dev, inode=info.st_ino, mode=info.st_mode)
        if identity != entry["source_identity"]["filesystem_identity"] or source.lstat() != info:
            raise Hold("Retirement root identity changed before rename")
        original = stat.S_IMODE(info.st_mode)
        transition = original == 0o555
        if transition:
            if info.st_uid != os.geteuid():
                raise Hold("Read-only retirement root is not owned by the current user")
            write_new(directory / "root-permission-transition.json", encoded(dict(
                source_identity=entry["source_identity"], destination=str(destination),
                uid=info.st_uid, gid=info.st_gid, original_mode=original,
                temporary_mode=original | stat.S_IWUSR, state="RESTORATION_REQUIRED")))
        try:
            if transition:
                os.fchmod(fd, original | stat.S_IWUSR)
            current = source.lstat()
            if (current.st_dev, current.st_ino, current.st_mode) != (
                    info.st_dev, info.st_ino, info.st_mode | (stat.S_IWUSR if transition else 0)):
                raise Hold("Retirement root changed during permission transition")
            os.rename(source, destination)
        finally:
            if transition:
                # Restore even if rename raised after moving the directory.
                # Never chmod by a pathname that may now name another inode.
                os.fchmod(fd, original)
                os.fsync(fd)
                restored = os.fstat(fd)
                if (restored.st_mode, restored.st_uid, restored.st_gid) != (
                        info.st_mode, info.st_uid, info.st_gid):
                    raise Hold("Retirement root permissions were not restored")
                write_new(directory / "root-permission-restored.json", encoded(dict(
                    filesystem_identity=identity, uid=restored.st_uid, gid=restored.st_gid,
                    state="ORIGINAL_MODE_RESTORED")))
        moved = destination.lstat()
        if (moved.st_dev, moved.st_ino, moved.st_mode) != (info.st_dev, info.st_ino, info.st_mode):
            raise Hold("Retirement destination root identity or mode changed")
    finally:
        os.close(fd)


def apply_retirement(repo: Path, entry: dict, directory: Path, boundary) -> dict:
    target, destination = Path(entry["path"]), Path(entry["destination"])
    missing = entry["action"] == "RETIRE_MISSING_REGISTRATION"
    empty = entry["action"] == "RETIRE_EMPTY_CONTAINER"
    linked = entry["action"] not in {"RETIRE_CLONE", "RETIRE_EMPTY_CONTAINER"}
    outcome = dict(source_identity=entry["source_identity"], destination=None if missing else str(destination),
        owner=entry["owner"], landing_owner=entry.get("landing_owner"), status="HOLD", reason=None,
        current_landing_review=entry.get("current_landing_review"),
        inherited_landing_owners=entry.get("inherited_landing_owners", []), boundary=None, registration_retired=False)
    started = False
    try:
        with preparation_lock(repo / ".git"):
            state = inspect_retirement(repo, entry)
            try:
                from .workingrcx_fleet_census import useful_work, missing_useful_work
            except ImportError:
                from workingrcx_fleet_census import useful_work, missing_useful_work
            useful = (missing_useful_work(entry["source_identity"]["missing_registration"], entry["comparison_commit"])
                      if missing else None if empty else useful_work(str(target), entry["comparison_commit"], comparison_repo=str(repo), coverage=True))
            if encoded(useful) != encoded(entry["useful_work"]):
                raise Hold("Useful-work/index evidence changed since committed retirement plan")
            if (not missing and target.stat().st_dev != directory.stat().st_dev) or os.path.lexists(destination):
                raise Hold("Retirement destination is occupied or on another filesystem")
            hashes = preserve_retirement(repo, entry, directory, state)
            outcome["preservation_sha256"] = hashes
            verify_retirement_preservation(directory, entry, hashes)
            if inspect_retirement(repo, entry) != state:
                raise Hold("Retirement source changed during independent recovery")
        binding = boundary.bind_terminal_retirement_identity(repo, source_identity=entry["source_identity"],
            preservation_directory=directory, preservation_sha256=hashes)
        write_new(directory / "terminal-identity.json", encoded(binding))

        def retire_once():
            nonlocal started
            verify_retirement_preservation(directory, entry, hashes)
            if inspect_retirement(repo, entry) != state or os.path.lexists(destination):
                raise Hold("Retirement source/destination changed under terminal lock")
            if not empty and git(Path(entry["source_identity"]["git_dir"]) if missing else target,
                    "for-each-ref", "--format=%(objectname) %(refname)") != read_plain(directory / "refs-before.txt"):
                raise Hold("Retirement source refs/stashes changed during preservation")
            before = registration_paths(repo)
            if (str(target) in before) != linked:
                raise Hold("Retirement registration ownership changed")
            write_new(directory / "retirement-started.json", encoded(dict(target_identity=binding,
                registrations_before=sorted(before), state="STARTED_OUTCOME_UNKNOWN")))
            started = True
            # Rename retains every source byte, including the original .git
            # pointer. Git then removes only this exact now-absent registration;
            # no force, prune, branch deletion or dirty-checkout rewrite.
            if not missing:
                rename_retirement_root(entry, directory)
                sync_directory(target.parent)
                sync_directory(destination.parent)
                if tree_manifest(destination, allowed_fifos=retirement_fifos(entry)) != state["content"]:
                    raise Hold("Retirement destination differs before registration removal")
            if linked:
                if tree_manifest(Path(entry["source_identity"]["git_dir"])) != json.loads(read_plain(directory / "gitdir-before.json")):
                    raise Hold("Retirement index/admin changed before registration removal")
                if os.path.lexists(target):
                    raise Hold("Absent source reappeared before registration removal")
                git(repo, "worktree", "remove", str(target))
                if missing and missing_reference_files(repo / ".git", entry["source_identity"]["branch"]) != entry["source_identity"]["missing_registration"]["reference_files"]:
                    raise Hold("Original missing-source reference/reflog changed during removal")
                if git(repo, "for-each-ref", "--format=%(objectname) %(refname)") != read_plain(directory / "refs-before.txt"):
                    raise Hold("Original branch/stash references changed during retirement")
            after = registration_paths(repo)
            if after != before - ({str(target)} if linked else set()) or os.path.lexists(target):
                raise Hold("Exact obsolete registration retirement was not verified")
            if linked and os.path.lexists(entry["source_identity"]["git_dir"]):
                raise Hold("Obsolete registration admin directory remains")
            verify_retirement_preservation(directory, entry, hashes)
            result = dict(destination=str(destination), source_absent=True,
                registration_retired=linked, registrations_before=sorted(before), registrations_after=sorted(after),
                manifest_sha256=digest(encoded(state["content"])))
            if (directory / "root-permission-transition.json").exists():
                result["root_permission_evidence"] = {name: file_hash(directory / name) for name in (
                    "root-permission-transition.json", "root-permission-restored.json")}
            if missing:
                result.update(destination=None, absent_worktree_bytes="UNKNOWN", admin_only=True)
            write_new(retirement_record_path(repo / ".git", target), encoded(dict(
                source_identity=entry["source_identity"], directory=str(directory), entry=entry,
                preservation_sha256=hashes, result=result)))
            return result

        outcome["boundary"] = boundary.execute_terminal_retirement_once(repo, binding,
            terminal_action=retire_once, log=lambda _: None)
        if outcome["boundary"].get("action_succeeded"):
            outcome.update(status="RETIRED", registration_retired=linked)
        else:
            outcome.update(status="INCOMPLETE" if started else "HOLD",
                reason=outcome["boundary"].get("action_error") or outcome["boundary"].get("reason"))
    except (Hold, OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        outcome.update(status="INCOMPLETE" if started else "HOLD", reason=str(exc))
    if outcome["status"] != "RETIRED":
        outcome["next_action"] = "Retain exact original and recovery owners; inspect this consumed operation before fresh authority. Never replay."
    write_new(directory / "outcome.json", encoded(outcome))
    return outcome


def verify_retirement_record(repo: Path, source: Path) -> dict:
    record = json.loads(read_plain(retirement_record_path(repo / ".git", source)))
    directory, entry = Path(record["directory"]), record["entry"]
    if entry["path"] != str(source) or entry["source_identity"] != record["source_identity"]:
        raise Hold("Retirement mapping source changed")
    state = verify_retirement_preservation(directory, entry, record["preservation_sha256"])
    for name, expected in record["result"].get("root_permission_evidence", {}).items():
        if Path(name).name != name or file_hash(directory / name) != expected:
            raise Hold("Retirement root permission restoration evidence changed")
    outcome = json.loads(read_plain(directory / "outcome.json"))
    binding = json.loads(read_plain(directory / "terminal-identity.json"))
    try:
        from .commit_executor import verify_terminal_mutation_receipt
    except ImportError:
        from commit_executor import verify_terminal_mutation_receipt
    if (binding.get("retirement") != dict(source_identity=entry["source_identity"],
            preservation_directory=str(directory), preservation_sha256=record["preservation_sha256"])
            or not verify_terminal_mutation_receipt(repo, binding, outcome["boundary"])):
        raise Hold("Retirement lost its exact consumed terminal authority")
    if (outcome["status"] != "RETIRED" or outcome.get("boundary", {}).get("action_succeeded") is not True
            or outcome["boundary"].get("action_outcome") != record["result"]
            or outcome["preservation_sha256"] != record["preservation_sha256"]
            or os.path.lexists(source) or str(source) in registration_paths(repo)
            or (entry["action"] != "RETIRE_MISSING_REGISTRATION" and
                tree_manifest(Path(entry["destination"]), allowed_fifos=retirement_fifos(entry)) != state["content"])
            or (entry["action"] == "RETIRE_MISSING_REGISTRATION" and (
                os.path.lexists(entry["source_identity"]["git_dir"]) or os.path.lexists(entry["destination"])))):
        raise Hold("Retired source/destination/registration proof changed")
    return record


def residual_paths(wave_id: str) -> tuple[Path, Path, Path]:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,160}", wave_id or ""):
        raise Hold("Invalid residual wave identity")
    if wave_id in {WAVE_ID, RECONCILE_WAVE_ID, "workingrcx-fleet-classification-r1-2026-09-11"}:
        raise Hold("Historical operation authority cannot be rebound as a fresh residual wave")
    return tuple(Path(f"reports/control_plane/{wave_id}_{suffix}.json")
                 for suffix in ("classification", "census", "apply_plan"))


def build_residual_plan(repo: Path, classification: Path, sha256: str,
                        *, wave_id: str = RESIDUAL_WAVE_ID) -> dict:
    """Pure manifest planning; all actions remain behind committed authority."""
    classification_path, census_path, plan_path = residual_paths(wave_id)
    fresh_wave = wave_id != RESIDUAL_WAVE_ID
    if classification.absolute() != repo / classification_path:
        raise Hold("Residual classification must use its exact wave-owned path")
    raw = read_plain(classification)
    if digest(raw) != sha256:
        raise Hold("Residual classification hash mismatch")
    data = json.loads(raw)
    census_raw = read_plain(repo / census_path)
    census = json.loads(census_raw)
    try:
        from . import workingrcx_fleet_classification as classifier
    except ImportError:
        import workingrcx_fleet_classification as classifier
    classifier._validate_inventory(census)
    retirement = data.get("retirement") is True
    authority = data.get("retirement_authority")
    if "retirement_authority" in data:
        if (not retirement or not isinstance(authority, dict)
                or type(authority.get("schema_version")) is not int):
            raise Hold("Malformed fresh retirement authority")
        try:
            expected_authority = classifier.retirement_authority_binding(census,
                wave_id=wave_id, predecessor=data.get("comparison_commit"), source_sha256=digest(census_raw))
        except ValueError as exc:
            raise Hold(str(exc)) from exc
        if authority != expected_authority:
            raise Hold("Fresh retirement wave/predecessor/census authority mismatch")
    if retirement and authority is None and str(census["fleet_root"]) == classifier.LANDED_FLEET and (
            wave_id != classifier.RETIREMENT_WAVE_ID
            or data.get("comparison_commit") != classifier.RETIREMENT_PREDECESSOR):
        raise Hold("Retirement requires explicit fresh predecessor authority")
    renewed_reports = {}
    if fresh_wave:
        useful_path = repo / f"reports/control_plane/{wave_id}_useful_work.json"
        useful_raw = read_plain(useful_path)
        if json.loads(useful_raw) != classifier.useful_work_report(data, sha256):
            raise Hold("Fresh useful-work/landing authority does not match classification")
        if authority is not None:
            coverage_raw = read_plain(repo / f"reports/control_plane/{wave_id}_useful_work_coverage.json")
            if json.loads(coverage_raw) != classifier.retirement_coverage_report(data, sha256):
                raise Hold("Fresh retirement coverage authority does not match classification")
            renewed_reports = dict(retirement_authority=authority,
                useful_work_sha256=digest(useful_raw), useful_work_coverage_sha256=digest(coverage_raw))
    if (data.get("wave_id") != wave_id or data.get("schema_version") != 1
            or data.get("coverage_complete") is not True or data.get("mutation_authorized") is not False
            or data.get("source_sha256") != digest(census_raw)
            or data.get("source_metadata") != {k: v for k, v in census.items() if k != "entries"}
            or data.get("entry_count") != census["entry_count"]
            or len(data.get("entries", [])) != census["entry_count"]
            or not classifier._oid(data.get("comparison_commit"))):
        raise Hold("Residual classification lacks complete fresh census authority")
    root = Path(census["fleet_root"])
    common = root / "WorkingRCX/.git"
    if data.get("policy", {}).get("canonical_common_dir") != str(common):
        raise Hold("Residual common-directory authority mismatch")
    # A captured orphan cohort pins its historical status bytes as well as the
    # census identity. This optional wave-owned input grants no liveness waiver;
    # all shared admission probes still run at each mutation boundary.
    evidence_path = Path(f"reports/control_plane/{wave_id}_orphan_owner_evidence.json")
    evidence_binding, owner_records = None, {}
    if os.path.lexists(repo / evidence_path):
        evidence_raw = read_plain(repo / evidence_path)
        evidence = json.loads(evidence_raw)
        if (not isinstance(evidence, dict) or evidence.get("schema_version") != 1
                or evidence.get("wave_id") != wave_id
                or evidence.get("comparison_commit") != data["comparison_commit"]
                or evidence.get("mutation_authorized") is not False
                or not isinstance(evidence.get("rows"), list)):
            raise Hold("Orphan owner evidence lacks exact wave/comparison binding")
        sources = {r["path"] for r in data["entries"]}
        for row in evidence["rows"]:
            if (not isinstance(row, dict) or not isinstance(row.get("source"), str)
                    or row["source"] not in sources or row["source"] in owner_records
                    or not isinstance(row.get("records"), list) or not row["records"]):
                raise Hold("Orphan owner evidence has ambiguous source identity")
            records = []
            for record in row["records"]:
                if not isinstance(record, dict) or not isinstance(record.get("path"), str):
                    raise Hold("Orphan owner evidence has an unknown record")
                parts = Path(record["path"]).parts
                if (len(parts) != 3 or not parts[0].startswith(".agent_bus")
                        or parts[1:] != ("recovery", "recovery_status.json")
                        or str(Path(record["path"])) != record["path"]
                        or not isinstance(record.get("sha256"), str)
                        or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])
                        or any(r["path"] == record["path"] for r in records)):
                    raise Hold("Orphan owner evidence has an ambiguous status binding")
                records.append(dict(path=record["path"], sha256=record["sha256"]))
            owner_records[row["source"]] = records
        evidence_binding = dict(path=str(evidence_path), sha256=digest(evidence_raw))
    selected, rows = [], []
    missing_paths = data["policy"].get("missing_registration_paths", [])
    historical_paths = data["policy"].get("reviewed_historical_paths", [])
    if (missing_paths or historical_paths) and (authority is None
            or not set(missing_paths + historical_paths) <= {r["path"] for r in census["entries"]}
            or (historical_paths and (wave_id not in {classifier.MISSING_WAVE_ID, classifier.READONLY_WAVE_ID}
                or not set(historical_paths) <= {str(root / p) for p in (
                    classifier.readonly_source_paths() if wave_id == classifier.READONLY_WAVE_ID
                    else classifier.HISTORICAL_SOURCES)}))):
        raise Hold("Missing/historical sources lack exact finite renewal authority")
    readonly = wave_id == classifier.READONLY_WAVE_ID
    if readonly and (authority is None or missing_paths or not census.get("readonly_predecessor")
            or data.get("readonly_predecessor") != census["readonly_predecessor"]):
        raise Hold("Read-only renewal lost its immutable predecessor ledger")
    missing_evidence_path = Path(f"reports/control_plane/{wave_id}_missing_registration_evidence.json")
    missing_evidence = None
    if missing_paths and (os.path.lexists(repo / missing_evidence_path) or str(root) == classifier.LANDED_FLEET):
        missing_raw = read_plain(repo / missing_evidence_path)
        inventory = json.loads(missing_raw)
        sources = {r["path"]: r for r in census["entries"]}
        if (inventory.get("wave_id") != wave_id or inventory.get("census_sha256") != digest(census_raw)
                or inventory.get("comparison_commit") != data["comparison_commit"]
                or inventory.get("mutation_authorized") is not False
                or inventory.get("entry_count") != len(missing_paths)
                or len(inventory.get("entries", [])) != len(missing_paths)
                or {r["path"] for r in inventory["entries"]} != set(missing_paths)
                or any(r.get("current") != sources[r["path"]].get("missing_registration")
                       or not r.get("owner") for r in inventory["entries"])):
            raise Hold("Missing registration evidence lost original cohort/owner authority")
        missing_evidence = dict(path=str(missing_evidence_path), sha256=digest(missing_raw))
    counts = Counter()
    for index, row in enumerate(data["entries"]):
        source = census["entries"][index]
        path = Path(source["path"])
        action = row.get("proposed_action")
        decision = row.get("decision")
        if (row.get("source_index") != index or row.get("source") != source
                or row.get("path") != str(path) or not row.get("owner")
                or row.get("mutation_authorized") is not False
                or decision not in {"HOLD", "CONDITIONAL_RETIRE_CANDIDATE"}
                or (decision == "HOLD") != (action == "UNTOUCHED_HOLD")):
            raise Hold("Residual row identity/ownership mismatch")
        counts[decision] += 1
        ident = identity_of(row)
        ident["filesystem_identity"] = source.get("filesystem_identity")
        missing = action == "RETIRE_MISSING_REGISTRATION"
        empty = action == "RETIRE_EMPTY_CONTAINER"
        historical = str(path) in historical_paths
        if missing:
            if str(path) not in missing_paths or not classifier.valid_missing_source(source, str(common)):
                raise Hold("Missing registration candidate lacks exact admin authority")
            ident["missing_registration"] = source["missing_registration"]
        if empty:
            if not historical or path != root / "WorkingRCX-worktrees":
                raise Hold("Empty container is not the exact reviewed historical source")
            ident.update(empty_container=True, common_dir=str(common))
        entry = dict(source_index=index, path=str(path), source_identity=ident,
                     action=action, owner=row["owner"], comparison_commit=data["comparison_commit"],
                     reason_codes=[r["code"] for r in row["reasons"]])
        if readonly:
            review = source.get("readonly_source_review", {})
            entry["readonly_source_review"] = review
            if action != "UNTOUCHED_HOLD" and (
                    not classifier.readonly_review_matches(ident, review, census["readonly_predecessor"], str(root))
                    or action != "RETIRE_WORKTREE"):
                raise Hold("Read-only source lacks exact identity/liveness/recovery authority")
        if str(path) in owner_records:
            entry["native_owner_records"] = owner_records[str(path)]
        if fresh_wave:
            useful = source.get("useful_work")
            entry.update(useful_work=useful, landing_owner=row.get("landing_owner"))
            if action not in {"UNTOUCHED_HOLD", "PRESERVE_BUS_SHELL", "RETIRE_EMPTY_CONTAINER"} and (
                    not isinstance(useful, dict) or useful.get("status") == "UNKNOWN"
                    or (useful.get("status") != "COVERED" and not row.get("landing_owner"))):
                raise Hold("Fresh residual lacks exact useful-work coverage or native landing owner")
        if retirement:
            entry["retirement_evidence"] = source.get("retirement_evidence")
            entry["inherited_landing_owners"] = row.get("inherited_landing_owners", [])
            entry["current_landing_review"] = row.get("current_landing_review")
            if authority is not None and action in RETIREMENT_ACTIONS:
                bindings = prepared_owner_bindings(entry, authority)
                if bindings:
                    entry["prepared_owner_bindings"] = bindings
        if action != "UNTOUCHED_HOLD":
            archive = retirement and action == "RETIRE_ARCHIVE"
            native_archive = (path.is_relative_to(common / "rcx_worktree_lifecycle")
                and len(path.relative_to(common / "rcx_worktree_lifecycle").parts) == 3
                and path.parent.name in {"attempt-1", "attempt-2", "attempt-3"} and path.name == "worktree"
                and bool((entry.get("retirement_evidence", {}).get("preserved_operation") or {}).get("lifecycle_completion")))
            exact_archive = (path.is_relative_to(root) and len(path.relative_to(root).parts) == 3
                and path.relative_to(root).parts[0].startswith("fleet-apply-preserved-")
                and path.parent.name.isdigit() and path.name == "worktree")
            if (action not in RESIDUAL_ACTIONS | (RETIREMENT_ACTIONS if retirement else set())
                    or any(path == Path(p) or path.is_relative_to(p) for p in data["policy"].get("explicit_protected_paths", []))
                    or (not archive and not missing and not historical and (path.parent != root or not path.name.casefold().startswith("workingrcx")))
                    or (archive and not (exact_archive or native_archive))
                    or source.get("availability_status") != ("missing" if missing else "present")
                    or source.get("entry_kind") != ("missing" if missing else "directory") or source.get("errors")
                    or (not missing and not isinstance(ident["filesystem_identity"], dict))
                    or (not native_archive and not historical and any(path == Path(p) or path.is_relative_to(p) for p in data["policy"]["protected_paths"]))):
                raise Hold("Residual candidate is outside the exact bounded policy")
            if action == "PRESERVE_BUS_SHELL":
                if (source.get("bus_only_shell") is not True or source["registered_worktrees"]
                        or source["repository_kind"] != "non_repository"):
                    raise Hold("Residual shell has ambiguous repository ownership")
                entry["shell_entries"] = source["shell_entries"]
            elif empty:
                if (source.get("shell_entries") != [] or source["registered_worktrees"]
                        or source["repository_kind"] != "non_repository"
                        or source["registration_status"] != "not_registered"):
                    raise Hold("Empty container has unknown content or registration")
            elif action in RETIREMENT_ACTIONS:
                evidence = entry["retirement_evidence"]
                branch = ident["branch"]
                detached = source["git"].get("branch_status") == "detached" and branch is None
                expected_reg = dict(path=str(path), HEAD=ident["HEAD"])
                expected_reg.update({"detached": True} if detached else {"branch": branch})
                if (not isinstance(evidence, dict) or evidence.get("status") != "OBSERVED" or evidence.get("errors")
                        or source["inspection_status"] != ("admin_only" if missing else "ok") or not classifier._oid(ident["HEAD"])
                        or (not detached and (source["git"].get("branch_status") != "symbolic"
                            or not isinstance(branch, str) or not branch.startswith("refs/heads/")))
                        or (not missing and source["git"]["dirty_counts"]["unmerged"] != 0)
                        or not source.get("useful_work", {}).get("coverage_method")):
                    raise Hold("Retirement source lacks exact ownership/coverage evidence")
                if action == "RETIRE_CLONE":
                    if (source["repository_kind"] != "standalone_repository"
                            or ident["common_dir"] != str(path / ".git") or ident["git_dir"] != str(path / ".git")
                            or source["registered_worktrees"] or source["registration_status"] != "not_registered"):
                        raise Hold("Standalone retirement repository authority mismatch")
                elif (source["repository_kind"] != ("missing_linked_worktree" if missing else "linked_worktree")
                        or ident["common_dir"] != str(common) or Path(ident["git_dir"]).parent != common / "worktrees"
                        or (not missing and source["registered_worktrees"] != [expected_reg])
                        or branch in {"refs/heads/dev", "refs/heads/main", "refs/heads/master"}
                        or (archive and not evidence.get("preserved_operation"))):
                    raise Hold("Retirement linked/archive authority mismatch")
                retirement_fifos(entry)
            else:
                if (source["repository_kind"] != "linked_worktree"
                        or ident["common_dir"] != str(common)
                        or Path(ident["git_dir"]).parent != common / "worktrees"
                        or row["ancestry"]["status"] != "ANCESTOR"
                        or source["registered_worktrees"] != [{k: ident[k] for k in ("path", "HEAD", "branch")}]
                        or ident["branch"] in {"refs/heads/main", "refs/heads/master"}
                        or (ident["branch"] == "refs/heads/dev") != (action == "SYNC_LOCAL_DEV")):
                    raise Hold("Residual candidate Git/history authority mismatch")
                if not fresh_wave and action == "SYNC_LOCAL_DEV" and path.name != "workingrcx_clarolesfull_20260627":
                    raise Hold("Only the explicit dev owner may use preservation-safe dev sync")
            selected.append(index)
        rows.append(entry)
    batches = [selected[i:i + 12] for i in range(0, len(selected), 12)]
    if data.get("batches") != batches or data.get("batch_size") != 12 or counts != data.get("decision_counts"):
        raise Hold("Residual batches do not account for every candidate exactly once")
    operations = []
    for number, indices in enumerate(batches, 1):
        operation_id = f"{wave_id}-{sha256[:16]}-{number:03d}"
        operation_root = root / ("fleet-apply-preserved-" + operation_id)
        operations.append(dict(batch=number, operation_id=operation_id,
                               operation_root=str(operation_root), source_indices=indices))
        for index in indices:
            rows[index]["destination"] = str(operation_root / str(index) / "worktree")
    return dict(**({"orphan_owner_evidence": evidence_binding} if evidence_binding else {}),
                **({"missing_registration_evidence": missing_evidence} if missing_evidence else {}),
                **({"retirement": True} if retirement else {}),
                **renewed_reports,
                schema_version=2, wave_id=wave_id, mutation_authorized=False,
                classification_path=str(classification_path), classification_sha256=sha256,
                census_path=str(census_path), census_sha256=digest(census_raw),
                comparison_commit=data["comparison_commit"], fleet_root=str(root), common_dir=str(common),
                entry_count=len(rows), conditional_candidates=len(selected), untouched_holds=counts["HOLD"],
                operations=operations, entries=rows,
                completion="PENDING_COMMITTED_FOREGROUND_APPLY_AND_VERIFY",
                command_template=(f"PYTHONDONTWRITEBYTECODE=1 python3 {TOOL_PATH} --residual"
                                  + (f" --wave-id {wave_id}" if fresh_wave else "")
                                  + f" --classification {classification_path} --classification-sha256 {sha256}"
                                  f" --plan-output {plan_path} --authority-commit <landed-commit>"
                                  " --batch <batch> --operation-root <exact-operation-root> --apply (then --verify)"))


def require_residual_authority(repo: Path, plan: dict, commit: str, *, fetch: bool) -> None:
    classification_path, census_path, plan_path = residual_paths(plan["wave_id"])
    if SCRIPT_PATH != repo / TOOL_PATH or re.fullmatch(r"[0-9a-f]{40}", commit or "") is None:
        raise Hold("Residual operation requires the committed native tool and exact authority commit")
    if (repo / line(git(repo, "rev-parse", "--git-common-dir"))).resolve() != Path(plan["common_dir"]):
        raise Hold("Residual carrier repository identity mismatch")
    if fetch:
        git(repo, "fetch", "origin", "dev")
    git(repo, "merge-base", "--is-ancestor", commit, "origin/dev")
    git(repo, "merge-base", "--is-ancestor", plan["comparison_commit"], commit)
    paths = (TOOL_PATH, TEST_PATH, plan_path, classification_path, census_path,
             Path("mu/tools/executors/workingrcx_fleet_census.py"),
             Path("mu/tools/executors/workingrcx_fleet_classification.py"),
             Path("mu/tools/executors/commit_executor.py"), Path("mu/tools/executors/executor_common.py"),
             Path("mu/tools/observability/pipeline_agent_pager.py"))
    if plan["wave_id"] != RESIDUAL_WAVE_ID:
        paths += (Path(f"reports/control_plane/{plan['wave_id']}_useful_work.json"),)
    if plan.get("retirement"):
        paths += (Path("mu/tools/executors/worktree_lifecycle.py"),)
    if "retirement_authority" in plan:
        # Renewals commit the complete coverage ledger as well as the plan.
        # Rebuild for verify callers too; a self-consistent JSON label is not
        # a substitute for the exact census/classification/report binding.
        if build_residual_plan(repo, repo / classification_path, plan["classification_sha256"],
                               wave_id=plan["wave_id"]) != plan:
            raise Hold("Fresh retirement plan differs from its bound authority")
        paths += (Path(f"reports/control_plane/{plan['wave_id']}_useful_work_coverage.json"),)
    if plan.get("orphan_owner_evidence"):
        evidence = plan["orphan_owner_evidence"]
        paths += (Path(evidence["path"]),)
        if file_hash(repo / evidence["path"]) != evidence["sha256"]:
            raise Hold("Frozen orphan owner evidence changed")
    if plan.get("missing_registration_evidence"):
        evidence = plan["missing_registration_evidence"]
        paths += (Path(evidence["path"]),)
        if file_hash(repo / evidence["path"]) != evidence["sha256"]:
            raise Hold("Missing registration cohort/owner evidence changed")
    for path in paths:
        committed = git(repo, "show", f"{commit}:{path}")
        if read_plain(repo / path) != committed:
            raise Hold(f"Residual authority is uncommitted or modified: {path}")
        tree = git(repo, "ls-tree", "-z", commit, "--", str(path))
        mode, _kind, rest = tree.split(b" ", 2)
        oid, name = rest.split(b"\t", 1)
        index = git(repo, "ls-files", "--stage", "-z", "--", str(path))
        if (index != mode + b" " + oid + b" 0\t" + name
                or bool((repo / path).stat().st_mode & 0o111) != (mode == b"100755")
                or git(repo, "ls-files", "-v", "-z", "--", str(path)) != b"H " + os.fsencode(path) + b"\0"):
            raise Hold(f"Residual authority index/mode identity differs from commit: {path}")
    if read_plain(repo / plan_path) != encoded(plan):
        raise Hold("Residual plan differs from committed authority")
    if fetch and (repo != Path(plan["common_dir"]).parent
                  or line(git(repo, "rev-parse", "HEAD")) != line(git(repo, "rev-parse", "origin/dev"))):
        raise Hold("Foreground apply requires separately synchronized surviving PRIMARY")


def inspect_shell(repo: Path, entry: dict) -> dict:
    target = Path(entry["path"])
    plain_directory(target)
    info = target.lstat()
    if entry["source_identity"]["filesystem_identity"] != dict(device=info.st_dev, inode=info.st_ino, mode=info.st_mode):
        raise Hold("Residual shell filesystem identity changed")
    children = sorted(p.name for p in target.iterdir())
    if children != entry["shell_entries"] or not children or any(
        not name.startswith(".agent_bus") or not (target / name).is_dir() or (target / name).is_symlink()
        for name in children
    ):
        raise Hold("Residual shell shape changed")
    try:
        from .workingrcx_fleet_census import _worktrees
    except ImportError:
        from workingrcx_fleet_census import _worktrees
    registrations, errors = _worktrees(git(repo, "worktree", "list", "--porcelain", "-z"))
    if errors or any(r["path"] == str(target) or r["path"].startswith(str(target) + "/") for r in registrations):
        raise Hold("Residual shell acquired or ambiguously owns a Git registration")
    manifest = tree_manifest(target)
    native_idle(target, manifest, reconcile_r1=True)
    process_idle(entry["source_identity"])
    return manifest


def apply_shell(repo: Path, entry: dict, directory: Path, boundary) -> dict:
    target, destination = Path(entry["path"]), Path(entry["destination"])
    outcome = dict(source_identity=entry["source_identity"], destination=str(destination),
                   owner=entry["owner"], status="HOLD", reason=None, boundary=None)
    moved = False
    try:
        before = inspect_shell(repo, entry)
        if target.stat().st_dev != directory.stat().st_dev:
            raise Hold("Shell preservation destination is on another filesystem")
        write_new(directory / "before.json", encoded(before))
        preserve_archive(target, directory / "before.tar", before)
        archive_hash = file_hash(directory / "before.tar")
        outcome["preservation_sha256"] = {name: file_hash(directory / name)
                                          for name in ("before.json", "before.tar")}
        # A shell has no Git HEAD. Bind the synchronized surviving carrier;
        # exact shell identity, bytes, registration absence and idleness are
        # rechecked inside that same consumed, fresh behind-zero callback.
        binding = boundary.bind_terminal_target_identity(repo, base_branch="dev")
        write_new(directory / "terminal-identity.json", encoded(binding))
        def move_once():
            nonlocal moved
            if (inspect_shell(repo, entry) != before or os.path.lexists(destination)
                    or file_hash(directory / "before.tar") != archive_hash):
                raise Hold("Shell/evidence/destination drift before terminal action")
            write_new(directory / "move-started.json", encoded(dict(target_identity=binding)))
            os.rename(target, destination)
            moved = True
            sync_directory(target.parent)
            sync_directory(destination.parent)
            after = tree_manifest(destination)
            if os.path.lexists(target) or after != before:
                raise Hold("Shell preservation verification incomplete")
            write_new(directory / "after.json", encoded(after))
            return dict(destination=str(destination), manifest_sha256=digest(encoded(after)))
        outcome["boundary"] = boundary.execute_terminal_mutation_once(
            repo, binding, terminal_action=move_once, log=lambda _message: None)
        if outcome["boundary"].get("action_succeeded") is True:
            outcome["status"] = "MOVED"
        else:
            outcome.update(status="INCOMPLETE" if moved else "HOLD", reason=outcome["boundary"].get("reason"))
    except (Hold, OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        outcome.update(status="INCOMPLETE" if moved else "HOLD", reason=str(exc))
    write_new(directory / "outcome.json", encoded(outcome))
    return outcome


def residual_operation(plan: dict, batch: int, operation_root: Path) -> dict:
    matches = [o for o in plan["operations"] if o["batch"] == batch]
    if len(matches) != 1 or Path(matches[0]["operation_root"]) != operation_root:
        raise Hold("Exact explicit residual batch/destination required")
    return matches[0]


def retirement_evidence_report(repo: Path, plan: dict, *, root_cause_evidence: Path | None = None) -> dict:
    classification = json.loads(read_plain(repo / plan["classification_path"]))
    census = json.loads(read_plain(repo / plan["census_path"]))
    bindings = {str(p): file_hash(repo / p) for p in (
        TOOL_PATH, Path("mu/tools/executors/workingrcx_fleet_census.py"),
        Path("mu/tools/executors/workingrcx_fleet_classification.py"),
        Path("mu/tools/executors/commit_executor.py"), Path("mu/tools/executors/worktree_lifecycle.py"))}
    root = Path(plan["fleet_root"])
    report = dict(schema_version=1, wave_id=plan["wave_id"], comparison_commit=plan["comparison_commit"],
        mutation_authorized=False, observation_kind="native_retirement_bindings",
        census_sha256=plan["census_sha256"], classification_sha256=plan["classification_sha256"],
        plan_sha256=digest(encoded(plan)), implementation_sha256=bindings,
        observed_counts=dict(entries=census["entry_count"],
            direct=census["enumeration"]["fleet_root"]["matching_entries"],
            registrations=census["enumeration"]["anchor_worktrees"]["records"],
            outside_fleet=sum(bool(r["registered_worktrees"]) and not Path(r["path"]).is_relative_to(root) for r in census["entries"])),
        action_counts=dict(Counter(r["action"] for r in plan["entries"])),
        individual_holds=[dict(path=r["path"], reasons=r["reasons"], owner=r["owner"])
                          for r in classification["entries"] if r["decision"] == "HOLD"],
        observed_native_shapes=[dict(path=r["path"],
            native_links=r["retirement_evidence"].get("native_links", []),
            fifos=r["retirement_evidence"].get("fifos", []),
            journals=[{k: j.get(k) for k in ("path", "sha256", "owner", "state", "transaction_id", "stash_oid")}
                      for j in r["retirement_evidence"].get("journals", [])])
            for r in plan["entries"] if r.get("retirement_evidence") and any(
                r["retirement_evidence"].get(k) for k in ("native_links", "fifos", "journals"))],
        operations=plan["operations"],
        action_contract=["Fresh committed plan on separately synchronized PRIMARY",
            "Exact identity/index/WIP/history/owner and independent empty-repository recovery",
            "Source and preservation bound to one consumed terminal action under the shared lock",
            "Present sources are renamed; already absent sources preserve only available admin/index/history; exact registered-source removal never uses force or prune",
            "The exact empty unregistered container needs only identity, empty-content and liveness proof; no Git history is synthesized",
            "Independent public verify; old receipts/journals/owners and budgets remain unchanged"],
        foreground=dict(state="PENDING_LANDING_PRIMARY_SYNC_AND_PUBLIC_APPLY_VERIFY", executed_pairs=0),
        useful_work_complete=False, fleet_complete=False)
    if "retirement_authority" in plan:
        report.update(retirement_authority=plan["retirement_authority"],
            useful_work_sha256=plan["useful_work_sha256"],
            useful_work_coverage_sha256=plan["useful_work_coverage_sha256"])
        # Preserve actual earlier batch outcomes, including all-HOLD batches.
        # Reading a summary neither verifies an old action again nor spends it.
        prior_roots = sorted({str(Path(owner["receipt_path"]).parent.parent)
            for row in plan["entries"] for owner in (row.get("retirement_evidence") or {}).get("prior_owners", [])})
        report["prior_operation_summaries"] = []
        for prior in prior_roots:
            summary_path = Path(prior) / "summary.json"
            raw = read_plain(summary_path)
            summary = json.loads(raw)
            report["prior_operation_summaries"].append(dict(path=str(summary_path), sha256=digest(raw),
                recorded_outcome_counts=summary.get("outcome_counts"),
                before_prefix_directories=summary.get("before_prefix_directories"),
                after_prefix_directories=summary.get("after_prefix_directories"),
                registration_delta=summary.get("registration_delta"), replay_authorized=False))
        checks = []
        with safe_git_environment():
            for entry in plan["entries"]:
                if entry["action"] == "UNTOUCHED_HOLD":
                    continue
                check = dict(source_index=entry["source_index"], path=entry["path"], status="MATCH")
                try:
                    if entry["action"] == "PRESERVE_BUS_SHELL":
                        info = Path(entry["path"]).lstat()
                        if entry["source_identity"]["filesystem_identity"] != dict(
                                device=info.st_dev, inode=info.st_ino, mode=info.st_mode):
                            raise Hold("Shell filesystem identity drift")
                    else:
                        inspect_identity(entry["source_identity"], retirement=entry["action"] in RETIREMENT_ACTIONS)
                except (Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
                    check.update(status="HOLD", reason=str(exc))
                checks.append(check)
        report["current_identity_checks"] = checks
        report["identity_check_policy"] = "Read-only identity observation; action-time liveness, ownership, preservation and committed authority remain required. Drift holds the exact source."
        note = f", {plan['wave_id']}):"
        report["tracker_sync_note"] = next((line for line in (repo / "TASKS.md").read_text().splitlines()
            if line.startswith("- Tracker sync note (") and note in line), None)
    if census.get("readonly_predecessor"):
        report["readonly_predecessor"] = census["readonly_predecessor"]
        report["readonly_source_reviews"] = [r["readonly_source_review"] for r in census["entries"]
                                             if r.get("readonly_source_review")]
        report["protected_files"] = []
        for retained in census["readonly_predecessor"].get("retained_evidence", []):
            captured = retained.get("evidence", {})
            for protected in captured.get("fresh_truth", {}).get("protected_files", []):
                report["protected_files"].append(dict(path=protected["path"], expected=protected["sha256"],
                    observed=file_hash(Path(protected["path"]))))
        if any(r["expected"] != r["observed"] for r in report["protected_files"]):
            raise Hold("Protected original WIP changed")
    if root_cause_evidence is not None:
        raw = read_plain(root_cause_evidence)
        captured = json.loads(raw)
        if (captured.get("authority_commit") != plan["comparison_commit"]
                or captured.get("all_operations_consumed") is not True):
            raise Hold("Root-cause evidence does not bind the consumed predecessor")
        completed_path = Path(captured["completed_action_evidence"])
        completed_raw = read_plain(completed_path)
        completed = json.loads(completed_raw)
        sources = {r["path"]: r for r in plan["entries"]}
        report["root_cause_evidence"] = dict(path=str(root_cause_evidence), sha256=digest(raw), captured=captured)
        report["completed_action_evidence"] = dict(path=str(completed_path), sha256=digest(completed_raw),
            totals=completed["totals"], held_sources=completed["held_sources"],
            verified_pairs=completed["verified_pairs"], replay_authorized=False)
        report["renewed_held_sources"] = [dict(path=r["path"], previous_reason=r["reason"],
            action=sources[r["path"]]["action"], source_identity=sources[r["path"]]["source_identity"],
            prepared_owner_bindings=sources[r["path"]].get("prepared_owner_bindings", []),
            terminal_check="Fresh foreground fetch and all admission checks required; not executed in Phase B")
            for r in completed["held_sources"]]
        report["protected_files"] = [dict(path=r["path"], expected=r["expected"],
            observed=file_hash(Path(r["path"]))) for r in completed["protected_files"]]
        if any(r["expected"] != r["observed"] for r in report["protected_files"]):
            raise Hold("Protected original WIP changed")
        report["original_index_checks"] = []
        for case in captured["raw_index_object_omission"]["proof"]["cases"]:
            admitted_path = Path(case["directory"]) / "admitted-state.json"
            admitted_raw = read_plain(admitted_path)
            original = json.loads(admitted_raw)["index_sha256"]
            current = file_hash(Path(sources[case["path"]]["source_identity"]["git_dir"]) / "index")
            if current != original:
                raise Hold("Original held raw index changed since the consumed operation")
            report["original_index_checks"].append(dict(path=case["path"], raw_index_sha256=current,
                prior_admitted_state=str(admitted_path), prior_admitted_state_sha256=digest(admitted_raw)))
        report["historical_lock_bindings"] = []
        for case in captured["historical_lock_binding"]["proof"]["cases"]:
            target = Path(case["path"])
            for lock in case["locks"]:
                path = target / lock["relative_path"]
                raw = read_plain(path)
                if digest(raw) != lock["sha256"]:
                    raise Hold("Captured historical lock bytes changed")
                record = dict(kind="file", size=len(raw), mode=stat.S_IMODE(path.stat().st_mode), sha256=digest(raw))
                binding = historical_native_record(target, lock["relative_path"], record,
                    sources[case["path"]]["retirement_evidence"])
                report["historical_lock_bindings"].append(dict(path=str(path), sha256=digest(raw), **binding))
        report["captured_status_records"] = []
        for record in captured["historical_pid_reuse"]["status_case"]["ownership_records"]:
            status_raw = read_plain(Path(record["file"]))
            report["captured_status_records"].append(dict(path=record["file"], sha256=digest(status_raw),
                value=json.loads(status_raw)))
    return report


def prefix_directory_count(root: Path) -> int:
    return sum(p.name.casefold().startswith("workingrcx") and p.is_dir() and not p.is_symlink()
               for p in root.iterdir())


def apply_residual_plan(repo: Path, plan: dict, *, authority_commit: str,
                        batch: int, operation_root: Path) -> dict:
    classification_path, _, _ = residual_paths(plan["wave_id"])
    expected = build_residual_plan(repo, repo / classification_path, plan["classification_sha256"], wave_id=plan["wave_id"])
    if expected != plan:
        raise Hold("Residual plan does not match fresh classification")
    operation = residual_operation(plan, batch, operation_root)
    with safe_git_environment(network=True):
        require_residual_authority(repo, plan, authority_commit, fetch=True)
        common = Path(plan["common_dir"])
        if os.path.lexists(operation_root):
            raise Hold("Residual operation consumed; inspect/verify receipts, never replay")
        intent = dict(operation=operation, plan_sha256=digest(encoded(plan)),
                      authority_commit=authority_commit, state="OPERATION_STARTED_OUTCOME_UNKNOWN")
        write_new(common / ("rcx_fleet_apply_" + operation["operation_id"] + ".json"), encoded(intent))
        new_directory(operation_root)
        write_new(operation_root / "intent.json", encoded(intent))
        write_new(operation_root / "plan.json", encoded(plan))
        before_count = prefix_directory_count(Path(plan["fleet_root"]))
        before_registrations = registration_paths(repo)
        write_new(operation_root / "before-count.json", encoded(dict(prefix_directories=before_count)))
        try:
            from . import commit_executor as boundary
        except ImportError:
            import commit_executor as boundary
        outcomes = []
        for index in operation["source_indices"]:
            entry = plan["entries"][index]
            directory = operation_root / str(index)
            new_directory(directory)
            write_new(directory / "intent.json", encoded(entry))
            action = (apply_retirement if entry["action"] in RETIREMENT_ACTIONS else
                      apply_shell if entry["action"] == "PRESERVE_BUS_SHELL" else apply_target)
            kwargs = {"residual": True} if action is apply_target else {}
            outcomes.append(action(repo, entry, directory, boundary, **kwargs))
        summary = dict(wave_id=plan["wave_id"], operation=operation, outcomes=outcomes,
                       outcome_counts=dict(Counter(o["status"] for o in outcomes)),
                       before_prefix_directories=before_count,
                       after_prefix_directories=prefix_directory_count(Path(plan["fleet_root"])),
                       untouched_holds=plan["untouched_holds"], fleet_clean=False)
        if plan.get("retirement"):
            after_registrations = registration_paths(repo)
            summary.update(before_registrations=sorted(before_registrations), after_registrations=sorted(after_registrations),
                registration_delta=len(after_registrations) - len(before_registrations))
        write_new(operation_root / "summary.json", encoded(summary))
        return summary


def verify_residual_plan(repo: Path, plan: dict, *, authority_commit: str,
                         batch: int, operation_root: Path) -> dict:
    """Re-read actual destinations and preserved bytes; never resume a mutation."""
    operation = residual_operation(plan, batch, operation_root)
    with safe_git_environment():
        require_residual_authority(repo, plan, authority_commit, fetch=False)
        intent = dict(operation=operation, plan_sha256=digest(encoded(plan)),
                      authority_commit=authority_commit, state="OPERATION_STARTED_OUTCOME_UNKNOWN")
        if (read_plain(operation_root / "intent.json") != encoded(intent)
                or read_plain(Path(plan["common_dir"]) / ("rcx_fleet_apply_" + operation["operation_id"] + ".json")) != encoded(intent)
                or read_plain(operation_root / "plan.json") != encoded(plan)):
            raise Hold("Residual consumed operation authority changed")
        summary = json.loads(read_plain(operation_root / "summary.json"))
        verified = []
        for index in operation["source_indices"]:
            entry = plan["entries"][index]
            directory = operation_root / str(index)
            if read_plain(directory / "intent.json") != encoded(entry):
                raise Hold("Residual per-target intent changed")
            outcome = json.loads(read_plain(directory / "outcome.json"))
            if outcome.get("source_identity") != entry["source_identity"] or outcome.get("owner") != entry["owner"]:
                raise Hold("Residual per-target outcome identity changed")
            if outcome["status"] == "RETIRED":
                record = verify_retirement_record(repo, Path(entry["path"]))
                if record["entry"] != entry or record["directory"] != str(directory):
                    raise Hold("Retirement mapping differs from committed action")
            elif entry["action"] in RETIREMENT_ACTIONS and outcome.get("preservation_sha256"):
                # A failed or interrupted action retains independent evidence;
                # verification reports it without finishing the consumed action.
                verify_retirement_preservation(directory, entry, outcome["preservation_sha256"])
            if outcome["status"] in {"MOVED", "SYNCED_LOCAL_DEV"}:
                target = Path(entry["path"])
                destination = target if outcome["status"] == "SYNCED_LOCAL_DEV" else Path(entry["destination"])
                if outcome["status"] == "MOVED" and os.path.lexists(target):
                    raise Hold("Retired source exists again")
                if outcome.get("boundary", {}).get("action_succeeded") is not True:
                    raise Hold("Residual successful outcome lacks terminal-boundary evidence")
                before = json.loads(read_plain(directory / "before.json"))
                verify_archive(directory / "before.tar", before)
                after = json.loads(read_plain(directory / "after.json"))
                for name, expected_hash in outcome["preservation_sha256"].items():
                    if file_hash(directory / name) != expected_hash:
                        raise Hold("Residual preservation artifact changed")
                if outcome["boundary"].get("action_outcome", {}).get("manifest_sha256") != digest(encoded(after)):
                    raise Hold("Residual terminal manifest receipt changed")
                if tree_manifest(destination) != after:
                    raise Hold("Residual destination bytes changed")
                if entry["action"] != "PRESERVE_BUS_SHELL":
                    inspect_identity(entry["source_identity"], path=destination, head=outcome["prepared_head"])
                    verify_archive(directory / "gitdir-before.tar", json.loads(read_plain(directory / "gitdir-before.json")))
                    git(repo, "bundle", "verify", str(directory / "history.bundle"))
                    held = json.loads(read_plain(directory / "stashes-before.json"))
                    if not set(held).issubset(git(repo, "stash", "list", "--format=%H").decode().splitlines()):
                        raise Hold("Previously held stash is no longer retained")
                    if entry.get("useful_work") is not None:
                        required = {"admitted-state.json", "prepared-state.json", "retired-state.json",
                                    "index-blobs.json", "index-blobs.tar"}
                        if not required <= outcome["preservation_sha256"].keys():
                            raise Hold("Residual success lacks preservation transaction binding")
                        admitted = json.loads(read_plain(directory / "admitted-state.json"))
                        prepared_state = json.loads(read_plain(directory / "prepared-state.json"))
                        retired_state = json.loads(read_plain(directory / "retired-state.json"))
                        stash_evidence = None
                        if admitted["tracked_wip"] and admitted["head"] != outcome["prepared_head"]:
                            if not {"sync-stash.json", "sync-stash.bundle"} <= outcome["preservation_sha256"].keys():
                                raise Hold("Residual success lacks native stash preservation")
                            stash_evidence = json.loads(read_plain(directory / "sync-stash.json"))
                            bundle = directory / "sync-stash.bundle"
                            git(repo, "bundle", "verify", str(bundle))
                            if line(git(repo, "bundle", "list-heads", str(bundle))) != stash_evidence["oid"] + " refs/stash":
                                raise Hold("Residual native stash history differs from its receipt")
                        expected = prepared_transaction_state(destination, admitted, outcome["prepared_head"],
                            outcome["checkout_sync"], source_path=target, stash_evidence=stash_evidence)
                        if (admitted["content"] != before or admitted["head"] != entry["source_identity"]["HEAD"]
                                or prepared_state != expected or retired_state != expected
                                or retired_state["content"] != after):
                            raise Hold("Residual preservation transaction receipts disagree")
                        require_transaction_state(destination, retired_state, "verification")
                        verify_archive(directory / "index-blobs.tar", json.loads(read_plain(directory / "index-blobs.json")))
                        if any(outcome.get("landing_owner", {}).get(k) != v
                               for k, v in (entry.get("landing_owner") or {}).items()):
                            raise Hold("Residual useful-work landing ownership changed")
            verified.append(outcome)
        if summary.get("operation") != operation or summary.get("outcomes") != verified:
            raise Hold("Residual summary does not match per-target receipts")
        counts = dict(Counter(o["status"] for o in verified))
        if counts != summary.get("outcome_counts"):
            raise Hold("Residual outcome counts changed")
        if plan.get("retirement"):
            before_regs, after_regs = set(summary["before_registrations"]), set(summary["after_registrations"])
            removed = {o["source_identity"]["path"] for o in verified
                       if o["status"] == "RETIRED" and o["registration_retired"]}
            # An interrupted action can leave a partial delta, but it cannot be
            # reported as a completely verified retirement cohort.
            if all(o["status"] != "INCOMPLETE" for o in verified) and (
                    after_regs != before_regs - removed or summary["registration_delta"] != -len(removed)):
                raise Hold("Retirement registration delta disagrees with exact outcomes")
        return dict(operation=operation, verified_outcomes=counts,
                    batch_complete=all(o["status"] in {"MOVED", "SYNCED_LOCAL_DEV", "RETIRED"} for o in verified),
                    **({"actual_registrations": sorted(registration_paths(repo)),
                        "recorded_registration_delta": summary["registration_delta"]} if plan.get("retirement") else {}),
                    actual_prefix_directories=prefix_directory_count(Path(plan["fleet_root"])),
                    recorded_before=summary["before_prefix_directories"],
                    recorded_after=summary["after_prefix_directories"], fleet_clean=False)


SYNC_RECOVERY_DEPENDENCIES = (
    TOOL_PATH,
    Path("mu/tools/executors/worktree_lifecycle.py"),
    Path("mu/tools/executors/commit_executor.py"),
    Path("mu/tools/executors/executor_common.py"),
    # commit_executor eagerly imports both, even when only native sync is used.
    Path("mu/tools/agents/bridge_adapters.py"),
    Path("mu/tools/executors/tracker_sync_note.py"),
    Path("mu/tools/executors/workingrcx_fleet_census.py"),
    Path("mu/tools/executors/workingrcx_fleet_classification.py"),
    Path("mu/tools/observability/pipeline_agent_pager.py"),
)
SYNC_RECOVERY_OWNER = "workingrcx_fleet_apply:original_owner_sync"


def require_sync_recovery_authority(primary: Path, authority_commit: str) -> str:
    """Admit only the landed tool and dependencies in surviving PRIMARY."""
    if (SCRIPT_PATH != primary / TOOL_PATH
            or re.fullmatch(r"[0-9a-f]{40}", authority_commit or "") is None):
        raise Hold("Recovery requires the committed native tool in PRIMARY and exact authority commit")
    plain_directory(primary)
    common = primary / ".git"
    plain_directory(common)
    if ((primary / line(git(primary, "rev-parse", "--git-common-dir"))).resolve() != common
            or line(git(primary, "rev-parse", "--show-toplevel")) != str(primary)):
        raise Hold("Recovery PRIMARY/common-dir identity mismatch")
    git(primary, "fetch", "origin", "dev")
    git(primary, "merge-base", "--is-ancestor", authority_commit, "origin/dev")
    landed = line(git(primary, "rev-parse", "origin/dev"))
    if line(git(primary, "rev-parse", "HEAD")) != landed:
        raise Hold("Recovery requires synchronized surviving PRIMARY")
    committed_tree, index = git_entries(primary, authority_commit), git_entries(primary)
    for rel in SYNC_RECOVERY_DEPENDENCIES:
        source = primary / rel
        if read_plain(source) != git(primary, "show", f"{authority_commit}:{rel}"):
            raise Hold(f"Native recovery executing dependency differs from committed authority: {rel}")
        entry = committed_tree.get(str(rel))
        if (entry is None or index.get(str(rel)) != entry
                or bool(source.stat().st_mode & 0o111) != (entry[0] == "100755")
                or git(primary, "ls-files", "-v", "-z", "--", str(rel)) != b"H " + os.fsencode(rel) + b"\0"):
            raise Hold(f"Native recovery dependency index/mode drift: {rel}")
    return landed


def sync_recovery_retained_state(target: Path, manifests: list[Path]) -> dict:
    """Bind native journals/backups and the full retained checkout and stash list."""
    journals = {}
    for path in manifests:
        journals[str(path)] = dict(manifest_sha256=file_hash(path), **{
            name: tree_manifest(path.parent / name) if (path.parent / name).exists() else None
            for name in ("backup", "restore")
        })
    return dict(checkout=transaction_state(target), journals=journals,
                stashes=git(target, "stash", "list", "--format=%H%x00%gs").hex())


def sync_recovery_completed(manifest_path: Path, sync: dict, retained: dict,
                            stashes_before: list[str]) -> bool:
    """Derive completion from the bound native outcomes and retained WIP."""
    paths = {str(manifest_path)}
    current = sync.get("primary_sync_transaction_path")
    if current:
        paths.add(current)
    if set(retained["journals"]) != paths:
        raise Hold("Native recovery journal binding changed; no replay")
    journals = {}
    for path in paths:
        raw = read_plain(Path(path))
        if digest(raw) != retained["journals"][path]["manifest_sha256"]:
            raise Hold("Native recovery journal drift; no replay")
        journal = json.loads(raw)
        if not isinstance(journal, dict):
            raise Hold("Native recovery journal is ambiguous; no replay")
        journals[path] = journal
    terminal = journals[str(manifest_path)]
    final = journals[current] if current else terminal
    if current and sync.get("primary_sync_transaction_state") != final.get("state"):
        raise Hold("Saved recovery outcome disagrees with native journal; no replay")
    # Native sync may finish its own temporary stash after exact restoration.
    # Every other preexisting stash must remain in the retained observation.
    completed_oid = terminal.get("stash_oid") if terminal.get("state") == "RECOVERED" else None
    required_stashes = set(stashes_before) - ({completed_oid} if completed_oid else set())
    retained_stashes = {line(row.split(b"\0", 1)[0])
                        for row in bytes.fromhex(retained["stashes"]).splitlines()}
    return (all(journal.get("state") == "RECOVERED"
                and not journal.get("held_tracked_paths") and not journal.get("held_untracked_paths")
                for journal in journals.values())
            and not sync.get("recovery_hold") and not sync.get("tracked_wip_held_paths")
            and not sync.get("untracked_collision_paths")
            and retained["checkout"]["head"] == sync.get("new_sha")
            and (not current or retained["checkout"]["head"] == final.get("target_sha"))
            and required_stashes <= retained_stashes)


def recover_pending_sync(manifest_path: Path, *, authority_commit: str) -> dict:
    """Delegate one exact original-owner recovery to native sync; never replay."""
    original = read_plain(manifest_path)
    manifest = json.loads(original)
    if not isinstance(manifest, dict):
        raise Hold("Recovery requires a native transaction object")
    common_identity, owner_identity = (manifest.get(name) for name in
                                       ("common_dir_identity", "worktree_identity"))
    if any(not isinstance(value, dict) or not isinstance(value.get("path"), str)
           for value in (common_identity, owner_identity)):
        raise Hold("Native recovery owner/common-dir identity is uncertain")
    common, target = Path(common_identity["path"]), Path(owner_identity["path"])
    transaction_id = manifest.get("transaction_id")
    if (not isinstance(transaction_id, str) or re.fullmatch(r"[0-9a-f]{32}", transaction_id) is None
            or manifest.get("owner") != "commit_executor:primary_worktree_sync"
            or manifest.get("version") != 1
            or manifest_path != common / "rcx_primary_worktree_sync_transactions" / transaction_id / "manifest.json"
            or manifest.get("manifest_path") != str(manifest_path)
            or manifest.get("target_ref") != "origin/dev"
            or manifest.get("stash_marker") != "commit_executor:primary_ffsync_transaction:" + transaction_id):
        raise Hold("Recovery requires the exact canonical native manifest")
    for path, expected in ((common, common_identity), (target, owner_identity)):
        plain_directory(path)
        info = path.stat()
        if expected != dict(path=str(path), device=info.st_dev, inode=info.st_ino):
            raise Hold("Pending recovery owner/common-dir identity changed")
    primary = common.parent
    with safe_git_environment(network=True):
        landed = require_sync_recovery_authority(primary, authority_commit)
        # Import the native mutation boundary only after verifying all dependencies.
        import commit_executor as boundary
        if (Path(boundary.__file__).resolve() != primary / "mu/tools/executors/commit_executor.py"
                or Path(boundary.agent_bus_path.__code__.co_filename).resolve()
                != primary / "mu/tools/executors/executor_common.py"):
            raise Hold("Recovery imported dependencies outside committed PRIMARY")
        binding = boundary.bind_terminal_target_identity(target, base_branch="dev")
        if (not binding.get("bound") or binding.get("worktree_identity") != owner_identity
                or binding.get("common_dir_identity") != common_identity
                or binding.get("expected_branch") != manifest.get("branch")):
            raise Hold("Pending recovery recorded worktree/branch identity changed")
        ident = dict(path=str(target), common_dir=str(common),
                     git_dir=line(git(target, "rev-parse", "--absolute-git-dir")),
                     branch="refs/heads/" + binding["expected_branch"], HEAD=binding["expected_head"])
        if target != primary:
            inspect_identity(ident)
        clean_state(target, allow_wip=True)
        directory = manifest_path.parent
        claim_path, result_path = (directory / name for name in
                                   ("fleet-recovery-claim.json", "fleet-recovery-result.json"))
        # An observed result has no mutation path, including no native sync.
        if os.path.lexists(result_path):
            claim_bytes = read_plain(claim_path)
            claim, value = json.loads(claim_bytes), json.loads(read_plain(result_path))
            if (not isinstance(claim, dict) or not isinstance(value, dict)
                    or claim.get("owner") != SYNC_RECOVERY_OWNER
                    or claim.get("authority_commit") != authority_commit
                    or claim.get("manifest_path") != str(manifest_path)
                    or claim.get("worktree_identity") != owner_identity
                    or claim.get("common_dir_identity") != common_identity
                    or value.get("claim_sha256") != digest(claim_bytes)):
                raise Hold("Consumed recovery authority/result binding changed; no replay")
            try:
                observed = sync_recovery_retained_state(target, [Path(p) for p in value["retained_state"]["journals"]])
                if observed != value["retained_state"]:
                    raise Hold("Native recovery retained state drift; no replay")
                recovered = sync_recovery_completed(manifest_path, value["checkout_sync"], observed,
                                                     claim["stashes_before"])
            except (AttributeError, KeyError, TypeError) as exc:
                raise Hold("Saved native recovery evidence is incomplete; no replay") from exc
            if (value.get("state") not in ("RECOVERED", "INCOMPLETE")
                    or (value["state"] == "RECOVERED" and not recovered)):
                raise Hold("saved recovery result contradicts native outcome; no replay")
            return value
        if os.path.lexists(claim_path):
            raise Hold("Interrupted native sync recovery claim; preserve evidence, no replay")
        if (manifest.get("state") not in {"PREPARED", "STASHED", "ISOLATED", "FF_APPLIED", "HOLD"}
                or binding["expected_head"] not in {manifest.get("old_head"), manifest.get("target_sha")}):
            raise Hold("Native recovery is terminal or has ambiguous HEAD/state; no replay")
        # The native discovery path can resume all journals for an owner. More
        # than this one pending transaction is not this command's authority.
        for other in directory.parent.glob("*/manifest.json"):
            if other == manifest_path:
                continue
            pending = json.loads(read_plain(other))
            if (not isinstance(pending, dict)
                    or (pending.get("state") not in {"HELD", "RECOVERED"}
                        and pending.get("worktree_identity") == owner_identity)):
                raise Hold("Additional or ambiguous native owner journal; preserve evidence")
        process_idle(ident)
        native_idle(target, tree_manifest(target), reconcile_r1=True)
        if read_plain(manifest_path) != original:
            raise Hold("Native recovery manifest changed before admission")
        before = transaction_state(target)
        stashes_before = git(target, "stash", "list", "--format=%H").splitlines()
        claim = dict(owner=SYNC_RECOVERY_OWNER, authority_commit=authority_commit,
                     manifest_path=str(manifest_path), manifest_sha256=digest(original),
                     worktree_identity=owner_identity, common_dir_identity=common_identity,
                     identity=ident, admitted_state=before,
                     stashes_before=[line(oid) for oid in stashes_before])
        # Exclusive durable publication is the single-use boundary. A crash at
        # any later point leaves this claim consumed, including before sync.
        claim_bytes = encoded(claim)
        write_new(claim_path, claim_bytes)
        sync = boundary.sync_primary_worktree_to_base(primary, "dev", target_identity=binding, log=lambda _: None)
        journals = [manifest_path]
        if sync.get("primary_sync_transaction_path"):
            current = Path(sync["primary_sync_transaction_path"])
            if current not in journals:
                journals.append(current)
        retained = sync_recovery_retained_state(target, journals)
        recovered = (sync_recovery_completed(manifest_path, sync, retained, claim["stashes_before"])
                     and retained["checkout"]["head"] == landed)
        value = dict(state="RECOVERED" if recovered else "INCOMPLETE", owner=SYNC_RECOVERY_OWNER,
                     source=str(target), claim_sha256=digest(claim_bytes), checkout_sync=sync,
                     retained_state=retained,
                     next_action="Verify retained work and continue compatible unconsumed batches under committed fleet authority; consumed operations remain immutable.")
        write_new(result_path, encoded(value))
        return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--classification", type=Path)
    parser.add_argument("--classification-sha256")
    parser.add_argument("--classification-commit")
    parser.add_argument("--residual", action="store_true")
    parser.add_argument("--wave-id", help="Fresh residual owner; no rebinding of a consumed operation")
    parser.add_argument("--authority-commit")
    parser.add_argument("--batch", type=int)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--plan-output", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--reconcile-r1", action="store_true",
                        help="Plan the fixed follow-up to the four pinned R1 zero-move outcomes")
    parser.add_argument("--operation-root", type=Path)
    parser.add_argument("--root-cause-evidence", type=Path,
                        help="Bind immutable predecessor evidence into a fresh retirement planning report")
    parser.add_argument("--recover-sync", type=Path, metavar="MANIFEST",
                        help="Recover the exact native journal owner once using landed PRIMARY authority")
    args = parser.parse_args(argv)
    if args.recover_sync is not None:
        if (not args.authority_commit or any((args.classification, args.classification_sha256,
                args.classification_commit, args.residual, args.wave_id, args.batch is not None,
                args.verify, args.plan_output, args.apply, args.reconcile_r1, args.operation_root))):
            parser.error("--recover-sync requires --authority-commit and excludes fleet plan/apply/verify options")
    elif args.classification is None or args.classification_sha256 is None or args.plan_output is None:
        parser.error("--classification, --classification-sha256 and --plan-output are required")
    try:
        if args.root_cause_evidence is not None and (not args.residual or args.apply or args.verify or args.recover_sync):
            raise Hold("Root-cause evidence is a read-only retirement planning input")
        if args.recover_sync is not None:
            result = recover_pending_sync(args.recover_sync, authority_commit=args.authority_commit)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["state"] == "RECOVERED" else 3
        repo = Path.cwd().resolve()
        if args.residual:
            if args.reconcile_r1 or args.classification_commit or (args.apply and args.verify):
                raise Hold("Residual, legacy and verification modes cannot be mixed")
            wave_id = args.wave_id or RESIDUAL_WAVE_ID
            plan = build_residual_plan(repo, args.classification, args.classification_sha256, wave_id=wave_id)
            if args.plan_output.absolute() != repo / residual_paths(wave_id)[2]:
                raise Hold("Residual plan may write only its wave-owned output")
            if args.apply or args.verify:
                action = apply_residual_plan if args.apply else verify_residual_plan
                result = action(repo, plan, authority_commit=args.authority_commit,
                                batch=args.batch, operation_root=args.operation_root)
                print(json.dumps(result, sort_keys=True))
                counts = result.get("outcome_counts", result.get("verified_outcomes", {}))
                return 3 if any(k not in {"MOVED", "SYNCED_LOCAL_DEV", "RETIRED"} for k in counts) else 0
            if any(v is not None for v in (args.batch, args.authority_commit, args.operation_root)):
                raise Hold("Residual batch authority requires explicit --apply or --verify")
            write_new(args.plan_output, encoded(plan), verify_existing=True)
            if plan.get("retirement"):
                report = retirement_evidence_report(repo, plan, root_cause_evidence=args.root_cause_evidence)
                write_new(repo / f"reports/control_plane/{wave_id}_retirement_evidence.json",
                          encoded(report), verify_existing=True)
            print(json.dumps({k: plan[k] for k in ("entry_count", "conditional_candidates", "untouched_holds")}
                             | {"bounded_operations": len(plan["operations"])}))
            return 0
        if args.verify or args.batch is not None or args.authority_commit is not None or args.wave_id:
            raise Hold("Fresh verification/batch authority requires --residual")
        plan = build_plan(repo, args.classification, args.classification_sha256,
                          args.classification_commit, reconcile_r1=args.reconcile_r1)
        plan_path = RECONCILE_PLAN_PATH if args.reconcile_r1 else PLAN_PATH
        operation_root = RECONCILE_OPERATION_ROOT if args.reconcile_r1 else OPERATION_ROOT
        if args.plan_output.absolute() != repo / plan_path:
            raise Hold("Only the wave-owned plan output is allowed")
        if args.apply:
            if args.operation_root != operation_root:
                raise Hold("Apply requires the exact explicit preservation destination")
            result = apply_plan(repo, plan, reconcile_r1=args.reconcile_r1)
            print(json.dumps(dict(receipts=str(operation_root / "summary.json"),
                                  outcome_counts=result["outcome_counts"], untouched_holds=407)))
            return 0 if result["outcome_counts"] == {"MOVED": 4} else 3
        if args.operation_root is not None:
            raise Hold("--operation-root requires explicit --apply")
        write_new(args.plan_output, encoded(plan), verify_existing=True)
        print("Plan verified: 411 rows; 4 conditional targets; 407 untouched HOLDs; no fleet actions.")
        return 0
    except (Hold, OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"HOLD: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
