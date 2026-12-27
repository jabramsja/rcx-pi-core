#!/usr/bin/env python3
"""Durable ownership of one registered native lane's terminal completion.

The common Git directory survives the lane. Native launch/dispatch/commit
publish ownership there before returning. A finite mechanical child retries
only pre-mutation holds; interrupted mutations require verification and fresh
authority. This is neither a dispatcher nor a polling service.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    # Run as a script, the way each published command runs it (a dry run
    # among them), the module writes no bytecode: no import below or later,
    # of a sibling module or of what a sibling imports, writes or refreshes a
    # .pyc beside its source in the checkout. Imported as a module, it leaves
    # the caller's setting as it is.
    sys.dont_write_bytecode = True

try:
    from . import workingrcx_fleet_apply as fleet
    from .workingrcx_fleet_census import useful_work
except ImportError:
    import workingrcx_fleet_apply as fleet
    from workingrcx_fleet_census import useful_work


OWNER = "FLEET-CLEANUP-APPLY-ACTION-RECONCILIATION"
MAX_ATTEMPTS = 3
REGISTRY = "rcx_worktree_lifecycle"
FAILED_CLOSEOUT_REASON = "Native closeout failed; source/config and correction owner retained"
READER_RELEASE_SECONDS = 2.0
LOG_READER_PROTOCOL = "rcx-log-reader-v2"


def _reader_process(pid: int) -> dict | None:
    """Observe a PID's birth and full command; PID reuse is never adoption."""
    proc = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "pid=,ppid=,lstart=,command="],
        capture_output=True, text=True, timeout=10, env={**os.environ, "LC_ALL": "C"})
    if proc.returncode == 1 and not proc.stdout.strip() and not proc.stderr:
        return None
    parts = proc.stdout.rstrip("\n").split(None, 7)
    if proc.returncode or proc.stderr or len(parts) != 8 or int(parts[0]) != pid:
        raise fleet.Hold("Log watcher process identity is uncertain")
    return dict(pid=pid, ppid=int(parts[1]), started=" ".join(parts[2:7]), command=parts[7])


def _watcher_script(process: dict | None) -> Path | None:
    if not process:
        return None
    # ps displays argv without shell quoting. Quotes/backslashes are literal;
    # whitespace in a pathname cannot prove the exact generated launch shape.
    args = process["command"].split(" ")
    if (len(args) not in {2, 3} or Path(args[0]).name != "bash"
            or any(character.isspace() for character in args[1])
            or (len(args) == 3 and args[2] != "--" + LOG_READER_PROTOCOL)):
        return None
    script = Path(args[1])
    if (not script.is_absolute() or script.name != "rcx_log_watcher.sh"
            or not any(script.resolve().is_relative_to(root.resolve())
                       for root in (Path("/tmp"), Path(tempfile.gettempdir())))
            or script.is_symlink()):
        return None
    return script


def _reader_panes(session: str | None = None) -> list[dict]:
    proc = subprocess.run(["tmux", "list-panes", *(["-t", session] if session else ["-a"]),
        "-F", "#{pane_id}\t#{pane_pid}\t#{pane_title}\t#{pane_start_command}\t#{@rcx_log_reader_protocol}"],
        capture_output=True, text=True, timeout=10)
    if proc.returncode or proc.stderr:
        raise fleet.Hold("Live log watcher pane ownership is unavailable")
    panes = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 5 or not parts[0].startswith("%") or not parts[1].isdigit():
            raise fleet.Hold("Live log watcher pane identity is malformed")
        if parts[2] == "PANE 1 · LIVE PIPELINE LOG":
            panes.append(dict(pane=parts[0], pid=int(parts[1]), title=parts[2],
                              command=parts[3], acknowledgment=parts[4]))
    return panes


def _reader_adopted(pane: dict, process: dict | None) -> bool:
    return bool(_watcher_script(process)
        and process["command"].split(" ")[-1] == "--" + LOG_READER_PROTOCOL
        and pane["pid"] == process["pid"]
        and pane["acknowledgment"] == f"{process['pid']}|{process['started']}|{LOG_READER_PROTOCOL}")


def _adopt_monitor_pane(pane: dict, *, expected: dict | None = None) -> dict:
    """Gracefully replace only the exact old generated watcher in its own pane.

    The old trap reaps its own tail. There is no forced kill, process-name-wide
    signal or dead-PID reuse. A missing acknowledgment holds before any claim.
    """
    process = _reader_process(pane["pid"])
    script = _watcher_script(process)
    if script is None or (expected is not None and process != expected):
        raise fleet.Hold("Old log watcher identity changed or is unknown; no adoption")
    if _reader_adopted(pane, process):
        return dict(previous=process, current=process, pane=pane["pane"])
    # A new watcher may still be initializing; wait for its own live ack rather
    # than restarting it. Only the observed two-argument legacy Bash is replaced.
    if len(process["command"].split(" ")) == 2:
        command = pane["command"]
        # tmux shell-quotes a single original command in pane_start_command.
        # Decode exactly that wrapper before comparing or respawning it.
        arguments = shlex.split(command)
        if len(arguments) == 1:
            command = arguments[0]
        suffixes = ("bash " + str(script), "bash " + shlex.quote(str(script)))
        if not any(command.endswith(suffix) for suffix in suffixes):
            raise fleet.Hold("Old log watcher launch command is not owned by this pane")
        # Render the same bounded heredoc used by the monitor. New disk bytes
        # are an input to respawn; only a new process's acknowledgment proves it.
        monitor = Path(__file__).resolve().parents[1] / "observability/pipeline_monitor.sh"
        source = monitor.read_text()
        rendered = source.split("  cat <<'WATCHER_EOF'\n", 1)[1].split("\nWATCHER_EOF", 1)[0] + "\n"
        fleet.read_plain(script)  # Refuse symlinks, special files and ambiguous ownership.
        subprocess.run(["tmux", "set-option", "-p", "-t", pane["pane"], "remain-on-exit", "on"],
                       check=True, capture_output=True, timeout=10)
        current_panes = {p["pane"]: p for p in _reader_panes()}
        if current_panes.get(pane["pane"]) != pane or _reader_process(process["pid"]) != process:
            raise fleet.Hold("Old log watcher PID/start/pane changed before adoption")
        os.kill(process["pid"], signal.SIGTERM)
        deadline = time.monotonic() + READER_RELEASE_SECONDS
        # Both observations must acknowledge exit before the pane can respawn.
        # A missing ps row cannot release a still-present or unobservable PID.
        while True:
            observed = _reader_process(process["pid"])
            absent = fleet._absent_pid(process["pid"]) if observed is None else None
            if observed is None and absent:
                break
            if time.monotonic() >= deadline:
                # Preserve the observations that actually failed the gate;
                # a later process snapshot may miss an exit or PID reuse.
                evidence = dict(expected=process, last_process=observed, pid_absent=absent)
                raise fleet.Hold("Old log watcher exit not acknowledged; no new retirement claim; evidence="
                                 + json.dumps(evidence, sort_keys=True))
            time.sleep(0.05)
        if {p["pane"]: p for p in _reader_panes()}.get(pane["pane"]) != pane:
            raise fleet.Hold("Old log watcher pane changed after exit; no respawn")
        fd, pending = tempfile.mkstemp(prefix=".rcx-reader-", dir=script.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                os.fchmod(stream.fileno(), 0o700)
                stream.write(rendered)
            os.replace(pending, script)
        finally:
            Path(pending).unlink(missing_ok=True)
        # No -k: if another process acquired the pane, tmux refuses this respawn.
        subprocess.run(["tmux", "respawn-pane", "-t", pane["pane"], command],
                       check=True, capture_output=True, timeout=10)
    deadline = time.monotonic() + READER_RELEASE_SECONDS
    while True:
        current = next((p for p in _reader_panes() if p["pane"] == pane["pane"]), None)
        live = _reader_process(current["pid"]) if current else None
        if current and _reader_adopted(current, live):
            return dict(previous=process, current=live, pane=pane["pane"])
        if time.monotonic() >= deadline:
            raise fleet.Hold("Live log watcher protocol adoption not acknowledged; no new retirement claim")
        time.sleep(0.05)


def monitor_reader_protocol(session: str, *, adopt: bool = False) -> bool:
    """Monitor health must describe the live process, not a generated file."""
    panes = _reader_panes(session)
    if len(panes) != 1:
        return False
    pane = panes[0]
    if _reader_adopted(pane, _reader_process(pane["pid"])):
        return True
    if not adopt:
        return False
    _adopt_monitor_pane(pane)
    return monitor_reader_protocol(session, adopt=False)


def _legacy_log_readers(identity: dict) -> list[dict]:
    proc = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,ppid=,command="],
                          capture_output=True, text=True, timeout=10)
    if proc.returncode or proc.stderr or not proc.stdout.strip():
        raise fleet.Hold("Owned log reader process evidence is unavailable")
    parents = {}
    for line in proc.stdout.splitlines():
        parts = line.lstrip().split(None, 2)
        if len(parts) != 3 or not all(p.isdigit() for p in parts[:2]):
            raise fleet.Hold("Owned log reader process evidence is malformed")
        # Parse only an actual tail command, never prose in an executor argv.
        if not parts[2].startswith(("tail ", "/usr/bin/tail ", "/bin/tail ")):
            continue
        # The remainder is literal ps text, not a shell-escaped argument.
        # Scope it before inspecting the parent: an unrelated filename's
        # apostrophes or spaces must not become this lane's completion hold.
        args = parts[2].split(" ", 2)
        if len(args) != 3 or args[1] != "-f" or not Path(args[2]).is_relative_to(identity["path"]):
            continue
        if any(character.isspace() for character in args[2]):
            # ps cannot distinguish one spaced pathname from extra arguments.
            # Never broaden adoption authority or spend a claim on that guess.
            raise fleet.Hold("Owned log reader arguments are ambiguous; no new retirement claim")
        parent = _reader_process(int(parts[1]))
        if _watcher_script(parent):
            parents[parent["pid"]] = parent
    return list(parents.values())


def _adopt_terminal_log_readers(directory: Path, registration: dict, terminal: dict) -> list[dict]:
    readers = _legacy_log_readers(terminal["identity"])
    if not readers:
        return []
    if terminal_log_record(Path(terminal["identity"]["path"]), registration["bus_dir"],
                           record=directory) != terminal["record"]:
        raise fleet.Hold("Old log reader lacks exact exited terminal ownership")
    panes = _reader_panes()
    adoptions = []
    for reader in readers:
        matches = [p for p in panes if p["pid"] == reader["pid"]]
        if len(matches) != 1:
            raise fleet.Hold("Old raw log reader lacks an exact owned pane; no new retirement claim")
        adoptions.append(_adopt_monitor_pane(matches[0], expected=reader))
    if _legacy_log_readers(terminal["identity"]):
        raise fleet.Hold("Raw log reader remains after adoption; no new retirement claim")
    return adoptions


def sync_primary_from_landed_source(repo: Path, *, base_branch: str, authority_commit: str) -> dict:
    """Use landed bytes in a fresh interpreter, then the existing locked API.

    PRIMARY may still contain the old checkout and unrelated WIP, and this
    caller may have imported its mutation code before the PR landed. Neither
    is an executing-source authority for the new merge's sync transaction.
    """
    if len(authority_commit) != 40 or any(c not in "0123456789abcdef" for c in authority_commit):
        raise fleet.Hold("PRIMARY handoff requires an exact landed commit")
    with fleet.safe_git_environment(network=True):
        common = Path(fleet.line(fleet.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")))
        primary = common.parent
        fleet.plain_directory(common)
        fleet.plain_directory(primary)
        fleet.git(primary, "merge-base", "--is-ancestor", authority_commit, "origin/" + base_branch)
        tree = fleet.git_entries(primary, authority_commit)
        identity = {str(path): dict(device=path.stat().st_dev, inode=path.stat().st_ino)
                    for path in (primary, common)}
        with tempfile.TemporaryDirectory(prefix="rcx-landed-primary-sync-") as temporary:
            root = Path(temporary)
            for rel in fleet.SYNC_RECOVERY_DEPENDENCIES:
                entry = tree.get(str(rel))
                if entry is None or entry[0] not in {"100644", "100755"}:
                    raise fleet.Hold(f"Landed sync dependency is missing or nonregular: {rel}")
                source = root / rel
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(fleet.git(primary, "cat-file", "blob", entry[1]))
                source.chmod(0o755 if entry[0] == "100755" else 0o644)
            program = (
                "import json,sys; from pathlib import Path; "
                "sys.path.insert(0,sys.argv[1]); import worktree_lifecycle as lifecycle; "
                "primary=Path(sys.argv[2]); identity=json.loads(sys.argv[4]); "
                "assert all({'device':Path(p).stat().st_dev,'inode':Path(p).stat().st_ino}==v "
                "for p,v in identity.items()), 'PRIMARY identity changed'; "
                "print(json.dumps(lifecycle.sync_landed_checkout_owners(primary,sys.argv[3])))"
            )
            process = subprocess.run([sys.executable, "-I", "-B", "-c", program,
                str(root / "mu/tools/executors"), str(primary), base_branch, json.dumps(identity)],
                cwd=primary, capture_output=True, text=True, check=True, timeout=600)
            outcome = json.loads(process.stdout)
            if not isinstance(outcome, dict):
                raise fleet.Hold("Landed PRIMARY sync returned no outcome")
            return {**outcome, "source_authority_commit": authority_commit}


def sync_landed_checkout_owners(primary: Path, base_branch: str) -> dict:
    """Coordinate PRIMARY and the exact checked-out base in the landed child.

    Each owner uses the shared identity/lock-bound WIP transaction. A held
    sibling is a separate outcome, never hidden by PRIMARY's successful sync.
    """
    from importlib import import_module
    boundary = import_module("mu.tools.executors.commit_executor" if __package__ else "commit_executor")
    common = Path(fleet.line(fleet.git(primary, "rev-parse", "--path-format=absolute", "--git-common-dir")))
    entries = boundary._parse_worktree_list(fleet.line(fleet.git(primary, "worktree", "list", "--porcelain")))
    base_entries = [entry for entry in entries if entry.get("branch") == "refs/heads/" + base_branch]
    base_binding = None
    base_identity = None
    base_outcome = dict(state="NOT_CHECKED_OUT", current=True, synced=False, skipped=True,
                        primary=None, behind_count=None, reason=None)
    # Bind before PRIMARY synchronization; any change during that transaction
    # must be rejected by the sibling's own locked identity check.
    if base_entries:
        base_outcome.update(state="HOLD", current=False, reason="Checked-out base ownership is uncertain")
        if len(base_entries) == 1:
            entry = base_entries[0]
            target = Path(entry["worktree"])
            base_outcome["primary"] = str(target)
            try:
                if any(k in entry for k in ("locked", "prunable", "bare", "detached")):
                    raise fleet.Hold("Checked-out base registration is locked or uncertain")
                if target != primary:
                    base_identity = lane_identity(target)
                    if (base_identity["common_dir"] != str(common)
                            or base_identity["HEAD"] != entry.get("HEAD")
                            or base_identity["branch"] != "refs/heads/" + base_branch):
                        raise fleet.Hold("Checked-out base Git identity changed")
                base_binding = boundary.bind_terminal_target_identity(target, base_branch=base_branch)
                if (not base_binding.get("bound") or base_binding.get("expected_branch") != base_branch
                        or base_binding.get("expected_head") != entry.get("HEAD")):
                    raise fleet.Hold("Checked-out base binding changed")
            except (fleet.Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
                base_binding = None
                base_outcome["reason"] = str(exc)

    def observed(target: Path, outcome: dict) -> dict:
        value = dict(outcome, primary=str(target), current=False, state="HOLD")
        try:
            value["behind_count"] = int(fleet.git(target, "rev-list", "--count", "HEAD..origin/" + base_branch))
            value["ahead_count"] = int(fleet.git(target, "rev-list", "--count", "origin/" + base_branch + "..HEAD"))
            value["current"] = (value["behind_count"] == value["ahead_count"] == 0
                and not value.get("recovery_hold") and (value.get("synced") is True
                    or "already current" in str(value.get("reason") or "")))
            if value["current"]:
                value["state"] = ("CURRENT_WITH_HELD_WIP" if value.get("primary_sync_transaction_state") == "HELD"
                                  else "CURRENT")
        except (fleet.Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
            value.update(behind_count=None, ahead_count=None, reason=str(exc))
        return value

    primary_binding = boundary.bind_terminal_target_identity(primary, base_branch=base_branch)
    primary_outcome = observed(primary, boundary.sync_primary_worktree_to_base(
        primary, base_branch, target_identity=primary_binding, log=lambda _: None))
    if base_binding is not None:
        target = Path(base_binding["worktree_identity"]["path"])
        if target == primary:
            base_outcome = dict(primary_outcome)
        else:
            admitted = None
            recovered_transactions = []
            recovery_error = None

            def guard(stage, _manifest):
                nonlocal admitted, recovered_transactions, recovery_error
                if stage not in {"before_recovery", "after_prepared", "before_fast_forward"}:
                    return
                # Called continuously under the existing common-directory lock,
                # before journal recovery and before either stash or ff mutation.
                fleet.inspect_identity(base_identity)
                fleet.native_idle(target, fleet.tree_manifest(target), reconcile_r1=True)
                fleet.process_idle(base_identity)
                if stage == "before_recovery":
                    # Recover under the sync lock before admitting index/WIP:
                    # an interrupted isolation may have changed both. The sync
                    # API's subsequent discovery skips these terminal journals.
                    recovered_transactions, recovery_error = (
                        boundary._discover_and_recover_primary_sync_transactions(
                            common_dir=common, primary=target, log=lambda _: None))
                    if recovery_error:
                        raise fleet.Hold("durable primary-sync recovery HOLD: " + recovery_error)
                    if recovered_transactions:
                        fleet.inspect_identity(base_identity)
                        fleet.native_idle(target, fleet.tree_manifest(target), reconcile_r1=True)
                        fleet.process_idle(base_identity)
                    admitted = fleet.transaction_state(target)
                elif stage == "after_prepared":
                    fleet.require_transaction_state(target, admitted, "automatic-base-sync-prepared")

            base_sync = boundary.sync_primary_worktree_to_base(
                primary, base_branch, target_identity=base_binding, checkpoint=guard, log=lambda _: None)
            base_sync["recovered_transactions"] = recovered_transactions + base_sync.get("recovered_transactions", [])
            if recovery_error:
                base_sync["recovery_hold"] = recovery_error
            base_outcome = observed(target, base_sync)
    elif base_outcome.get("primary"):
        base_outcome = observed(Path(base_outcome["primary"]), base_outcome)
    return {**primary_outcome, "base_worktree_sync": base_outcome,
            "all_owners_current": primary_outcome["current"] and base_outcome["current"]}


def terminal_log_record(repo: Path, bus_dir: str = ".agent_bus", *, record: Path | None = None) -> str | None:
    """Read-only reader release; this grants no retirement or retry authority.

    Require an exact native terminal identity and exited registered owners.
    A live/restarted owner, changed HEAD, wrong bus or uncertain record keeps
    active monitoring. Generic process/writer checks still govern retirement.
    When a record is supplied, validate only that registration; sibling waves
    must not select or veto the terminal being adopted.
    """
    repo = repo.resolve(strict=True)
    if not (repo / ".git").is_file():
        return None
    bus = Path(bus_dir)
    if not bus.is_absolute():
        bus = repo / bus
    with fleet.safe_git_environment():
        common = Path(fleet.line(fleet.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")))
        if record is not None:
            if record.parent != common / REGISTRY:
                return None
            fleet.plain_directory(record)
            paths = (record / "registration.json",)
        else:
            paths = (common / REGISTRY).glob("*/registration.json")
        matches = []
        for path in paths:
            registration = json.loads(fleet.read_plain(path))
            if registration.get("identity", {}).get("path") == str(repo) and registration.get("bus_dir") == str(bus):
                matches.append((path.parent, registration))
        if not matches:
            return None
        current = lane_identity(repo)
        released = None
        for directory, registration in matches:
            identity = registration["identity"]
            if any(identity.get(k) != current[k] for k in ("path", "git_dir", "common_dir", "filesystem_identity")):
                continue  # An older physical checkout cannot describe this owner.
            owners = list(directory.glob("owner-*.json"))
            if not owners:
                return None
            for path in owners:
                owner = json.loads(fleet.read_plain(path))
                if owner.get("wave_id") != registration.get("wave_id") or not fleet._absent_pid(owner.get("pid")):
                    return None
            path = directory / "terminal.json"
            if not path.exists():
                return None
            terminal = json.loads(fleet.read_plain(path))
            if terminal.get("identity") != current:
                continue
            if (registration.get("owner") != OWNER or terminal.get("owner") != OWNER
                    or terminal.get("wave_id") != registration.get("wave_id")
                    or terminal.get("record") != str(directory) or terminal.get("state") != "PENDING"):
                return None
            _surviving_root(terminal)
            released = str(directory)
        return released


def log_reader_lock(identity: dict, bus_dir: str):
    """Open the shared reader/completion rendezvous for an exact checkout/bus.

    The caller owns the returned stream and selects a shared or exclusive
    flock. Holding this lock grants no retirement or recovery authority.
    """
    bus = Path(bus_dir)
    if not bus.is_absolute():
        bus = Path(identity["path"]) / bus
    binding = {k: identity[k] for k in ("path", "git_dir", "common_dir", "filesystem_identity")}
    key = fleet.digest(fleet.encoded(dict(identity=binding, bus_dir=str(bus))))
    root = Path(identity["common_dir"]) / REGISTRY
    root.mkdir(mode=0o700, exist_ok=True)
    fleet.plain_directory(root)
    fd = os.open(root / ("reader-" + key + ".lock"),
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "rb")


def follow_terminal_log(repo: Path, bus_dir: str, log: Path) -> None:
    """Own one tail independently of the watcher's potentially slow refresh.

    The shared lock covers attachment through child reaping. Completion's
    exclusive acquisition acknowledges release and fences heartbeat/restart
    attachment until its unchanged mutation gates have finished.
    """
    def terminal():
        try:
            return terminal_log_record(repo, bus_dir)
        except (fleet.Hold, OSError, ValueError, KeyError, subprocess.SubprocessError):
            return None  # Unknown ownership retains monitoring and holds retirement.

    def stop(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with ExitStack() as stack:
        lock = None
        if (repo / ".git").is_file():
            lock = stack.enter_context(log_reader_lock(lane_identity(repo), bus_dir))
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # Exact native completion already owns the attachment fence.
        record = terminal()
        if record:
            print(f"\nTerminal lane; live log reader released.\nEvidence: {record}", flush=True)
            return
        child = None
        try:
            # Inheritance keeps the rendezvous held even if this supervisor
            # dies unexpectedly while its tail still has the source open.
            child = subprocess.Popen(["tail", "-f", str(log)],
                pass_fds=(lock.fileno(),) if lock is not None else ())
            while child.poll() is None:
                record = terminal()
                if record:
                    break
                time.sleep(0.1)
        finally:
            if child is not None:
                if child.poll() is None:
                    child.terminate()  # Only the child created by this follower.
                child.wait()
        if record:
            print(f"\nTerminal lane; live log reader released.\nEvidence: {record}", flush=True)


@contextmanager
def _released_log_readers(directory: Path, registration: dict, terminal: dict):
    """Bounded acknowledgment before a new claim; never bypass process gates."""
    adoptions = _adopt_terminal_log_readers(directory, registration, terminal)
    with log_reader_lock(terminal["identity"], registration["bus_dir"]) as lock:
        deadline = time.monotonic() + READER_RELEASE_SECONDS
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise fleet.Hold("Owned log reader release not acknowledged; no new retirement claim")
                time.sleep(0.05)
        fleet.write_new(directory / "reader-release.json", fleet.encoded(dict(
            state="RELEASED", terminal_sha256=fleet.digest(fleet.read_plain(directory / "terminal.json")),
            identity=terminal["identity"], bus_dir=registration["bus_dir"],
            watcher_adoptions=adoptions,
            acknowledgment="exclusive lock after owned tail exit; not retirement authority")), verify_existing=True)
        yield


def retirement_owners(common: Path, identity: dict, preserved_operation: dict | None = None) -> list[dict]:
    """Observe surviving native owners; fresh fleet authority never resets them."""
    paths = {identity["path"]}
    if preserved_operation:
        paths.add(preserved_operation["source_identity"]["path"])
    records = []
    for path in sorted((common / REGISTRY).glob("*/registration.json")):
        registration = json.loads(fleet.read_plain(path))
        if registration.get("identity", {}).get("path") not in paths:
            continue
        for owner in sorted(path.parent.glob("owner-*.json")):
            raw = fleet.read_plain(owner)
            value = json.loads(raw)
            if not fleet._absent_pid(value.get("pid")):
                raise fleet.Hold("Registered native retirement owner remains live or uncertain")
        metadata = sorted([*path.parent.glob("*.json"), *path.parent.glob("attempt-*/*.json")])
        records.append(dict(record=str(path.parent), registration_sha256=fleet.file_hash(path),
            files={str(p.relative_to(path.parent)): fleet.file_hash(p) for p in metadata},
            max_attempts=registration.get("max_attempts"), original_budget_unchanged=True))
    return records


def lane_identity(repo: Path) -> dict:
    repo = repo.absolute()
    fleet.plain_directory(repo)
    with fleet.safe_git_environment():
        info = repo.lstat()
        ident = dict(path=str(repo), filesystem_identity=dict(
            device=info.st_dev, inode=info.st_ino, mode=info.st_mode))
        for key, args in {
            "HEAD": ("rev-parse", "HEAD"),
            "git_dir": ("rev-parse", "--absolute-git-dir"),
            "common_dir": ("rev-parse", "--path-format=absolute", "--git-common-dir"),
        }.items():
            ident[key] = fleet.line(fleet.git(repo, *args))
        ident["branch"] = fleet.line(fleet.git(repo, "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1)))
        if ident["branch"]:
            fleet.inspect_identity(ident)
        elif (fleet.line(fleet.git(repo, "rev-parse", "--show-toplevel")) != str(repo)
                or Path(ident["git_dir"]).parent != Path(ident["common_dir"]) / "worktrees"
                or fleet.read_plain(repo / ".git").strip() != b"gitdir: " + os.fsencode(ident["git_dir"])):
            raise fleet.Hold("Detached native registration identity is uncertain")
    return ident


def register_lane(repo: Path, wave_id: str, *, bus_dir: str | Path | None = None,
                  base_branch: str = "dev", role: str = "native") -> Path | None:
    """Register exact linked identity; PRIMARY is never a retirement target."""
    repo = repo.resolve(strict=True)
    if not (repo / ".git").is_file():
        return None
    if not wave_id or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_." for c in wave_id):
        raise fleet.Hold("Lifecycle registration requires a safe native wave ID")
    ident = lane_identity(repo)
    bus = Path(bus_dir or ".agent_bus")
    if not bus.is_absolute():
        bus = repo / bus
    if bus.parent != repo or bus.is_symlink() or not bus.name.startswith(".agent_bus"):
        raise fleet.Hold("Lifecycle bus must be an exact direct native lane bus")
    key = fleet.digest(fleet.encoded(dict(wave_id=wave_id, path=ident["path"],
        git_dir=ident["git_dir"], filesystem_identity=ident["filesystem_identity"])))
    root = Path(ident["common_dir"]) / REGISTRY
    root.mkdir(mode=0o700, exist_ok=True)
    fleet.plain_directory(root)
    directory = root / key
    directory.mkdir(mode=0o700, exist_ok=True)
    fleet.plain_directory(directory)
    registration = dict(schema_version=1, owner=OWNER, wave_id=wave_id,
        identity=ident, base_branch=base_branch, bus_dir=str(bus), max_attempts=MAX_ATTEMPTS)
    path = directory / "registration.json"
    if path.exists():
        previous = json.loads(fleet.read_plain(path))
        # Native Phase B may advance HEAD/branch. The original registration is
        # immutable; the terminal observation captures their final exact values.
        if any(previous.get(k) != registration[k] for k in (
                "owner", "wave_id", "base_branch", "bus_dir", "max_attempts")) or any(
                previous["identity"].get(k) != ident[k] for k in (
                    "path", "git_dir", "common_dir", "filesystem_identity")):
            raise fleet.Hold("Lifecycle registration identity drift")
    else:
        fleet.write_new(path, fleet.encoded(registration))
    fleet.write_new(directory / f"owner-{os.getpid()}-{role}.json", fleet.encoded(dict(
        pid=os.getpid(), wave_id=wave_id, identity=key, role=role)), verify_existing=True)
    return directory


def request_completion(directory: Path, *, status: str, result: dict | None = None,
                       closeout: dict | None = None) -> dict:
    """Publish terminal responsibility without claiming successful cleanup."""
    with completion_lock(directory):
        terminal = _request_completion(directory, status=status, result=result or {}, closeout=closeout)
        if closeout is not None and terminal["record"] == str(directory):
            # Completion cannot claim this record until its authentic result is
            # durable. Recursive successors publish before exposing their link.
            if isinstance((result or {}).get("post_merge_cleanup"), dict):
                result["post_merge_cleanup"]["lifecycle_record"] = str(directory)
            closeout_path = directory / "closeout.json"
            if os.path.lexists(closeout_path):
                saved = json.loads(fleet.read_plain(closeout_path))
                saved_result = saved.get("result", {})
                if saved_result.get("status") == "success" and (result or {}).get("status") == "success":
                    if (saved.get("owner") != OWNER
                            or saved.get("wave_id") != terminal["wave_id"]
                            or saved.get("source") != terminal["identity"]["path"]
                            or saved.get("source") != str(closeout["repo"])
                            or saved.get("authority") != "historical_closeout_not_replay_authority"
                            or saved.get("handoff") != closeout["handoff"]
                            or saved_result.get("merge_sha") != terminal.get("merge_sha")
                            or any(saved_result.get(key) != result.get(key)
                                   for key in ("merge_sha", "commit_sha", "pr_number"))):
                        raise fleet.Hold("Successful closeout retry identity differs")
                    # A crash can leave the continuation after publication.
                    # Keep the original evidence: sync outcomes and captured
                    # artifacts may legitimately differ on a successful retry.
                    return terminal
            publish_closeout(directory, repo=closeout["repo"], handoff=closeout["handoff"],
                             result=result or {})
        return terminal


def publish_closeout(directory: Path, *, repo: Path, handoff: dict, result: dict) -> Path:
    """Preserve real closeout/config/receipt bytes before the lane can retire.

    These are historical copies, never new receipt or replay authority. A
    failed closeout keeps the source and its native correction owner alive.
    """
    registration = json.loads(fleet.read_plain(directory / "registration.json"))
    bus = Path(registration["bus_dir"])
    artifacts = {}
    paths = [bus / name for name in ("bridge_config.json", "executors/phase_b_handoff.json",
             "meta/post_merge_routing.json", "meta/post_merge_package.json")]
    for value in (handoff.get("pre_commit_receipt_path"), handoff.get("plan_path"),
                  handoff.get("tracked_packet")):
        if value:
            path = Path(value)
            paths.append(path if path.is_absolute() else repo / path)
    if result.get("post_merge_package_path"):
        paths.append(Path(result.get("post_merge_authority_root") or repo) / result["post_merge_package_path"])
    for path in paths:
        if os.path.lexists(path):
            raw = fleet.read_plain(path)
            artifacts[str(path)] = dict(sha256=fleet.digest(raw), bytes_hex=raw.hex())
    value = dict(owner=OWNER, wave_id=registration["wave_id"], source=str(repo),
                 authority="historical_closeout_not_replay_authority", handoff=handoff,
                 result=result, artifacts=artifacts)
    path = directory / "closeout.json"
    fleet.write_new(path, fleet.encoded(value), verify_existing=True)
    return path


def _pre_merge_evidence(directory: Path, *, ancestors: frozenset[Path] = frozenset()) -> dict:
    """Bind pre-mutation failure without requiring a live parent's retirement."""
    if directory in ancestors:
        raise fleet.Hold("Same-HEAD successor predecessor cycle; no replay")
    final_path = directory / "completion.json"
    attempts = sorted(directory.glob("attempt-*"))
    finished = final_path.exists()
    # A commit child publishes failure before returning to its live dispatcher.
    # start_completion deliberately leaves every completion attempt to that
    # parent. The immutable failed closeout is sufficient retry evidence only
    # while NO attempt has started; an interrupted claim still fails closed.
    if not finished and (attempts or not (directory / "closeout.json").exists()):
        raise fleet.Hold("Same-HEAD successor requires finished pre-mutation evidence")
    registration = json.loads(fleet.read_plain(directory / "registration.json"))
    terminal = json.loads(fleet.read_plain(directory / "terminal.json"))
    final = json.loads(fleet.read_plain(final_path)) if finished else {}
    failed_closeout = not finished or final.get("reason") == FAILED_CLOSEOUT_REASON
    evidence = {name: fleet.file_hash(directory / name)
                for name in ("registration.json", "terminal.json")}
    if finished:
        evidence["completion.json"] = fleet.file_hash(final_path)
    attempts_used = 0
    predecessor_path = directory / "predecessor.json"
    if predecessor_path.exists():
        predecessor = json.loads(fleet.read_plain(predecessor_path))
        parent = Path(predecessor["record"])
        if (parent.parent != directory.parent or parent == directory
                or predecessor != _pre_merge_evidence(parent, ancestors=ancestors | {directory})
                or json.loads(fleet.read_plain(parent / "terminal.json"))["identity"] != terminal["identity"]):
            raise fleet.Hold("Same-HEAD successor predecessor evidence changed")
        attempts_used = predecessor["attempts_used"]
        evidence["predecessor.json"] = fleet.file_hash(predecessor_path)
    if finished and (not 0 < len(attempts) <= MAX_ATTEMPTS - attempts_used
            or [p.name for p in attempts] != [f"attempt-{n}" for n in range(
                attempts_used + 1, attempts_used + len(attempts) + 1)]
            or final.get("state") != "ESCALATED"
            or not (final.get("landing_owner") or failed_closeout)
            or final.get("outcome") is not None):
        raise fleet.Hold("Same-HEAD successor lacks verified pre-mutation escalation")
    for number, attempt in enumerate(attempts, attempts_used + 1):
        fleet.plain_directory(attempt)
        names = {p.name for p in attempt.iterdir()}
        if (not {"claim.json", "result.json"} <= names
                or names - {"claim.json", "result.json", "primary-sync.json", "useful-work.json"}):
            raise fleet.Hold("Same-HEAD successor has interrupted or non-pre-mutation evidence; no replay")
        claim = json.loads(fleet.read_plain(attempt / "claim.json"))
        outcome = json.loads(fleet.read_plain(attempt / "result.json"))
        if (claim != dict(number=number, terminal_sha256=fleet.digest(fleet.encoded(terminal)))
                or (attempt != attempts[-1] and (outcome.get("state") != "PENDING" or outcome.get("outcome")))
                or (attempt == attempts[-1] and outcome != final)):
            raise fleet.Hold("Same-HEAD successor pre-mutation claims/outcomes disagree")
        evidence.update({f"{attempt.name}/{name}": fleet.file_hash(attempt / name) for name in names})
    if failed_closeout:
        closeout_path = directory / "closeout.json"
        saved = json.loads(fleet.read_plain(closeout_path))
        if ((finished and final.get("evidence") != str(closeout_path))
                or saved.get("owner") != OWNER
                or saved.get("wave_id") != registration["wave_id"]
                or saved.get("source") != terminal["identity"]["path"]
                or saved.get("authority") != "historical_closeout_not_replay_authority"
                or not saved.get("result", {}).get("status")
                or saved["result"]["status"] == "success"
                or not any(json.loads(fleet.read_plain(path)).get("role") == "commit"
                           for path in directory.glob("owner-*.json"))):
            raise fleet.Hold("Same-HEAD successor failed closeout evidence differs")
        evidence["closeout.json"] = fleet.file_hash(closeout_path)
    else:
        owner = final["landing_owner"]
        inventory_path = attempts[-1] / "useful-work.json"
        if (owner.get("head") != terminal["identity"]["HEAD"]
                or owner.get("source") != terminal["identity"]["path"]
                or owner.get("evidence") != str(inventory_path)
                or json.loads(fleet.read_plain(inventory_path)).get("status") != "NEEDS_LANDING"):
            raise fleet.Hold("Same-HEAD successor pre-mutation landing identity differs")
    return dict(record=str(directory), attempts_used=attempts_used + len(attempts), evidence_sha256=evidence)


def _verify_merge_authority(registration: dict, identity: dict, merge_sha: str) -> None:
    """Require the exact retained HEAD to have landed through the named merge."""
    if (not isinstance(merge_sha, str) or len(merge_sha) != 40
            or any(c not in "0123456789abcdef" for c in merge_sha)):
        raise fleet.Hold("Same-HEAD completion requires exact merge authority")
    primary = Path(identity["common_dir"]).parent
    with fleet.safe_git_environment(network=True):
        fleet.git(primary, "fetch", "origin", registration["base_branch"])
        base = fleet.line(fleet.git(primary, "rev-parse", "origin/" + registration["base_branch"]))
        for ancestor, descendant in ((identity["HEAD"], merge_sha), (merge_sha, base)):
            if fleet.line(fleet.git(primary, "merge-base", ancestor, descendant)) != ancestor:
                raise fleet.Hold("Same-HEAD completion merge authority is not landed")


def _request_completion(directory: Path, *, status: str, result: dict,
                        closeout: dict | None = None) -> dict:
    registration = json.loads(fleet.read_plain(directory / "registration.json"))
    source = Path(registration["identity"]["path"])
    request = directory / "terminal.json"
    if request.exists():
        previous = json.loads(fleet.read_plain(request))
        merged_link = directory / "merged-successor.json"
        if merged_link.exists():
            successor = Path(json.loads(fleet.read_plain(merged_link))["record"])
            if (successor.parent != directory.parent or successor == directory
                    or json.loads(fleet.read_plain(successor / "predecessor.json")) != _pre_merge_evidence(directory)):
                raise fleet.Hold("Same-HEAD successor predecessor evidence changed")
            for owner in directory.glob("owner-*.json"):
                fleet.write_new(successor / owner.name, fleet.read_plain(owner), verify_existing=True)
            return request_completion(successor, status=status, result=result, closeout=closeout)
        if not source.exists():
            return previous
        current = lane_identity(source)
        if current == previous["identity"]:
            if status not in {"merged", "success"} or not result.get("merge_sha"):
                return previous
            if previous.get("merge_sha"):
                final = directory / "completion.json"
                if final.exists():
                    if json.loads(fleet.read_plain(final)).get("reason") != FAILED_CLOSEOUT_REASON:
                        return previous
                else:
                    closeout_path = directory / "closeout.json"
                    if (not closeout_path.exists() or json.loads(fleet.read_plain(closeout_path)).get(
                            "result", {}).get("status") in {None, "", "success"}):
                        return previous
                if previous["merge_sha"] != result["merge_sha"]:
                    raise fleet.Hold("Same-HEAD successor changed the recorded merge authority")
            predecessor = _pre_merge_evidence(directory)
            _verify_merge_authority(registration, current, result["merge_sha"])
            key = fleet.digest(fleet.encoded(dict(identity=current, merge_sha=result["merge_sha"])))[:16]
            successor = directory.parent / (directory.name + "-" + key)
            successor.mkdir(mode=0o700, exist_ok=True)
            fleet.plain_directory(successor)
            fleet.write_new(successor / "registration.json", fleet.encoded(registration), verify_existing=True)
            fleet.write_new(successor / "predecessor.json", fleet.encoded(predecessor), verify_existing=True)
            for owner in directory.glob("owner-*.json"):
                fleet.write_new(successor / owner.name, fleet.read_plain(owner), verify_existing=True)
            value = request_completion(successor, status=status, result=result, closeout=closeout)
            fleet.write_new(merged_link, fleet.encoded(dict(record=str(successor), identity=current,
                merge_sha=result["merge_sha"])), verify_existing=True)
            return value
        # A later native commit can advance this lane after a stopped attempt.
        # Its completion has a fresh immutable identity/budget; the old claim
        # and any interrupted mutation are never edited or retried.
        if any(current[k] != registration["identity"][k]
               for k in ("path", "git_dir", "common_dir", "filesystem_identity")):
            raise fleet.Hold("Native successor changed the registered lane identity")
        successor = directory.parent / (directory.name + "-" + fleet.digest(fleet.encoded(current))[:16])
        successor.mkdir(mode=0o700, exist_ok=True)
        fleet.write_new(successor / "registration.json", fleet.encoded(registration), verify_existing=True)
        for owner in directory.glob("owner-*.json"):
            fleet.write_new(successor / owner.name, fleet.read_plain(owner), verify_existing=True)
        fleet.write_new(directory / ("successor-" + successor.name[-16:] + ".json"),
                        fleet.encoded(dict(record=str(successor), identity=current)), verify_existing=True)
        return request_completion(successor, status=status, result=result, closeout=closeout)
    ident = lane_identity(source)
    for key in ("path", "git_dir", "common_dir", "filesystem_identity"):
        if ident[key] != registration["identity"][key]:
            raise fleet.Hold("Terminal lifecycle identity differs from registered lane")
    primary = Path(ident["common_dir"]).parent
    info = primary.stat()
    value = dict(schema_version=1, state="PENDING", status=status, identity=ident, record=str(directory),
        owner=OWNER, wave_id=registration["wave_id"], merge_sha=result.get("merge_sha"),
        surviving_root=dict(path=str(primary), device=info.st_dev, inode=info.st_ino),
        pr_lifecycle=result.get("pr_lifecycle"), pr_number=result.get("pr_number"),
        next_action=f"python3 mu/tools/executors/worktree_lifecycle.py --record {directory} --complete")
    fleet.write_new(request, fleet.encoded(value))
    return value


def _surviving_root(terminal: dict) -> Path:
    identity = terminal["surviving_root"]
    root = Path(identity["path"])
    fleet.plain_directory(root)
    info = root.stat()
    if (info.st_dev, info.st_ino) != (identity["device"], identity["inode"]):
        raise fleet.Hold("Surviving lifecycle root identity changed")
    return root


@contextmanager
def completion_lock(directory: Path):
    """Exclusively fence a lifecycle record without granting mutation authority."""
    fd = os.open(directory / "completion.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


# The most any record an attempt persists holds of one hold's diagnostic,
# measured as JSON with "," and ":" separators and every non-ASCII character
# escaped. Each record holds that hold's summary once and nothing else of it.
HOLD_SUMMARY_LIMIT = 4096
_LSOF_PROCESS_FIELD = re.compile(r"^([pc])(.*)$", re.MULTILINE)


# The summary helpers accept any value and never raise: an exception while
# handling a hold would leave its claimed attempt without a result.
def _summary_int(value: object) -> int | None:
    return value if type(value) is int and abs(value) < 2 ** 63 else None


def _summary_text(value: object) -> str | None:
    return value if type(value) is str else None


def _summary_size(summary: dict) -> int:
    return len(json.dumps(summary, separators=(",", ":")).encode())


def _command_line_holder(process: object) -> dict:
    """One command-line holder: its pid, parent pid, start time and matched values only.

    No program name is derived and no command text is copied: a command line
    joins argv with spaces, so no part of it reliably names a program.
    """
    process = process if type(process) is dict else {}
    matched = process.get("matched") if type(process.get("matched")) is dict else {}
    return dict(pid=_summary_int(process.get("pid")), ppid=_summary_int(process.get("ppid")),
                started=_summary_text(process.get("started")),
                matched={name: value for name, value in matched.items()
                         if type(name) is str and type(value) is str})


def _lsof_observed(stdout: object, returncode: int | None) -> tuple[list[dict], bool]:
    """The pid and command-name pairs of the complete records in lsof -F output, and no other field.

    lsof ends every field with a newline, and starts each process's record
    with its pid field, then its command-name field, then the fields of the
    files it has open, each file's ending with its name field. Whatever
    follows the last newline is a field the capture cut, so it is never
    read as a value. A record is complete once lsof has ended it: once the
    next record has begun, or once lsof has finished its output, which it
    has only when it exited by itself with 0 or 1, the return codes
    process_idle accepts from it, right after a name field. A capture that
    ends anywhere else, or a probe that ended any other way, leaves the
    last record begun unfinished: more of its fields could follow, however
    many of them ended. So the only record a capture can end inside is the
    last one it began: when that record is not complete, neither its pid
    nor its command name is listed, and the second value returned is True.
    A process field that is not a pid is kept as None, so a command name
    that follows it is never attributed to another process.
    """
    text = _summary_text(stdout) or ""
    ended = text[:text.rfind("\n") + 1]
    cut = text[len(ended):]
    observed = []
    for key, value in (field.groups() for field in _LSOF_PROCESS_FIELD.finditer(ended)):
        if key == "p":
            observed.append(dict(pid=int(value) if re.fullmatch("[0-9]{1,18}", value) else None,
                                 command_name=None))
        elif observed and observed[-1]["command_name"] is None:
            observed[-1]["command_name"] = value
    if cut.startswith("p"):
        # The capture ends inside the pid field of a record it began, so every record before it is complete.
        return observed, True
    # lsof finished its output: it exited by itself with 0 or 1 right after a name field, and nothing follows.
    finished = (not cut and ended[:-1].rpartition("\n")[2].startswith("n")
                and type(returncode) is int and returncode in (0, 1))
    if observed and not finished:
        # Neither a next record nor lsof's finished output ended the last record begun: the capture ends inside it.
        return observed[:-1], True
    return observed, False


def _hold_summary(diagnostic: object) -> dict | None:
    """What a completion attempt persists of a process hold's diagnostic.

    Command-line holders keep their pid, parent pid, start time and matched
    identity values. lsof evidence keeps its return code, None when the probe
    gave none, and the pid and command-name pairs of the complete records it
    observed, possibly none; lsof reports those names itself. When its
    capture ended inside a record, that record yields neither field and
    `incomplete` is True; otherwise the summary has no `incomplete`.
    Nothing else is copied: no program name, command line, unparsed row,
    probe output, stderr or error. Entries keep observation order; each is
    listed if the summary still fits HOLD_SUMMARY_LIMIT with it, and
    `omitted` counts those that did not fit. Any other diagnostic has no
    summary, so its attempt result is unchanged.
    """
    if type(diagnostic) is not dict:
        return None
    if diagnostic.get("probe") == "ps":
        processes = diagnostic.get("processes")
        processes = processes if type(processes) is list else []
        summary, key = dict(probe="ps"), "holders"
        entries = [_command_line_holder(p) for p in processes]
    elif diagnostic.get("probe") == "lsof":
        returncode = _summary_int(diagnostic.get("returncode"))
        entries, incomplete = _lsof_observed(diagnostic.get("stdout"), returncode)
        summary, key = dict(probe="lsof", returncode=returncode), "observed"
        if incomplete:
            # Before the byte cap, so every listing it allows still fits with the mark.
            summary["incomplete"] = True
    else:
        return None
    listed = []
    for entry in entries:
        if _summary_size({**summary, key: [*listed, entry],
                          "omitted": len(entries) - len(listed) - 1}) <= HOLD_SUMMARY_LIMIT:
            listed.append(entry)
    return {**summary, key: listed, "omitted": len(entries) - len(listed)}


def _preservation_hold_record(diagnostic: object) -> object:
    """What preservation's process checks record of a hold's diagnostic.

    A process hold's summary replaces its diagnostic, so the outcome file and
    the attempt result, which carries that outcome, each hold that one
    summary and nothing else of the diagnostic. A diagnostic with no summary
    is recorded as it always was.
    """
    summary = _hold_summary(diagnostic)
    return diagnostic if summary is None else summary


def _attempt(directory: Path, registration: dict, terminal: dict, attempt: Path) -> dict:
    ident = terminal["identity"]
    primary = Path(ident["common_dir"]).parent
    target = Path(ident["path"])
    try:
        for owner in directory.glob("owner-*.json"):
            pid = json.loads(fleet.read_plain(owner)).get("pid")
            if not fleet._absent_pid(pid):
                raise fleet.Hold("Registered native owner remains live or uncertain")
        commit_owned = any(json.loads(fleet.read_plain(path)).get("role") == "commit"
                           for path in directory.glob("owner-*.json"))
        if commit_owned:
            closeout = directory / "closeout.json"
            if not closeout.exists():
                raise fleet.Hold("Native commit closeout is not durably published; source retained")
            saved = json.loads(fleet.read_plain(closeout))
            if saved["result"].get("status") != "success":
                return dict(state="ESCALATED", owner=OWNER, evidence=str(closeout),
                    reason=FAILED_CLOSEOUT_REASON,
                    next_action=terminal["next_action"].replace(" --complete", ""))
        if terminal.get("pr_number") and not terminal.get("merge_sha"):
            return dict(state="ESCALATED", owner=OWNER,
                        reason="Stopped PR retains native disposition ownership",
                        pr_owner=terminal.get("pr_lifecycle"), pr_number=terminal["pr_number"],
                        next_action="Resolve this exact PR through the native disposition owner; retain the lane and its history.")
        with fleet.safe_git_environment(network=True):
            detached = not ident["branch"]
            if detached:
                # Detached lanes can own useful work but have no branch-based
                # retirement authority. Recheck their registered identity only
                # for inventory; they never reach preservation admission.
                if lane_identity(target) != ident:
                    raise fleet.Hold("Detached native completion identity drift")
            else:
                fleet.inspect_identity(ident)
            fleet.process_idle(ident)
            fleet.native_idle(target, fleet.tree_manifest(target), reconcile_r1=True)
            from importlib import import_module
            boundary = import_module("mu.tools.executors.commit_executor" if __package__ else "commit_executor")
            sync = boundary.sync_primary_worktree_to_base(primary, registration["base_branch"], log=lambda _: None)
            fleet.write_new(attempt / "primary-sync.json", fleet.encoded(sync))
            fleet.git(primary, "fetch", "origin", registration["base_branch"])
            base = fleet.line(fleet.git(primary, "rev-parse", "origin/" + registration["base_branch"]))
            if fleet.line(fleet.git(primary, "rev-parse", "HEAD")) != base:
                raise fleet.Hold("Surviving PRIMARY still requires preservation-safe base synchronization")
            inventory = useful_work(str(target), base)
            fleet.write_new(attempt / "useful-work.json", fleet.encoded(inventory))
            if detached or inventory["status"] != "COVERED":
                return dict(state="ESCALATED", owner=OWNER,
                    reason=("Detached native lane retains retirement and useful-work ownership" if detached
                            else "Retained useful work requires native landing review"),
                    landing_owner=dict(wave_id=registration["wave_id"], branch=ident["branch"],
                        head=ident["HEAD"], source=str(target), evidence=str(attempt / "useful-work.json")),
                    next_action=("Native owner must review the exact detached HEAD/index/WIP and prove dev coverage; "
                                 "retain this lane pending fresh reviewed retirement authority." if detached else
                                 "Native owner must land or prove dev coverage of the recorded local commits/index/WIP; retain this lane."))
            if ident["branch"] in {"refs/heads/" + registration["base_branch"], "refs/heads/main", "refs/heads/master"}:
                raise fleet.Hold("Base checkout remains a retained synchronization owner")
            # Bind the coverage receipt to preservation admission. The shared
            # transaction rechecks index/content under its preparation lock;
            # drift must HOLD before it can retire newly useful work.
            entry = dict(source_index=0, path=str(target), source_identity=ident,
                destination=str(attempt / "worktree"), action="PRESERVE_WORKTREE",
                owner=OWNER, comparison_commit=base, useful_work=inventory)
            # Only preservation's own checks see a process hold during
            # preservation, in the boundary's callback too. They record its
            # diagnostic as its summary in the outcome's process checks, so
            # the outcome file and this result, which carries that outcome,
            # each hold that summary once.
            outcome = fleet.apply_target(primary, entry, attempt, boundary, residual=True,
                                         hold_record=_preservation_hold_record)
            if outcome["status"] == "MOVED":
                return dict(state="COMPLETE", owner=OWNER, destination=entry["destination"],
                            source_absent=not os.path.lexists(target), outcome=outcome)
            return dict(state="ESCALATED" if outcome["status"] == "INCOMPLETE" else "PENDING",
                        owner=OWNER, reason=outcome.get("reason"), outcome=outcome,
                        landing_owner=outcome.get("landing_owner"),
                        next_action="Verify captured preservation/terminal receipts; a started mutation is never replayed.")
    except (fleet.Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
        value = dict(state="PENDING", owner=OWNER, reason=str(exc),
                     next_action="Resolve only this exact owner/identity/preservation hold; request fresh bounded authority if the budget is consumed.")
        summary = _hold_summary(exc.diagnostic) if isinstance(exc, fleet.Hold) else None
        if summary is not None:
            value["hold_summary"] = summary
        return value


def complete_pending(directory: Path, *, delay: float = 2.0) -> dict:
    """At most three durable claims; no retry after an interrupted mutation."""
    fleet.plain_directory(directory)
    registration = json.loads(fleet.read_plain(directory / "registration.json"))
    common = Path(registration["identity"]["common_dir"])
    if directory.parent != common / REGISTRY or registration.get("max_attempts") != MAX_ATTEMPTS:
        raise fleet.Hold("Unrecognized bounded lifecycle registration")
    inspection = shlex.join([sys.executable, str(Path(__file__).resolve()), "--record", str(directory)])

    def retained_action(value: dict, evidence: Path) -> dict:
        if value["state"] == "COMPLETE" or value.get("next_action") == inspection:
            return value
        return {**value, "evidence": value.get("evidence", str(evidence)),
                "required_resolution": value.get("next_action", "Reconcile the recorded owner before fresh authority."),
                "next_action": inspection}

    with completion_lock(directory), ExitStack() as readers:
        final = directory / "completion.json"
        if final.exists():
            value = json.loads(fleet.read_plain(final))
            if value["state"] == "COMPLETE":
                target = Path(registration["identity"]["path"])
                destination = Path(value["destination"])
                retirement = fleet.retirement_record_path(common, destination)
                if os.path.lexists(retirement):
                    # Historical MOVED stays immutable. A separate committed
                    # fleet operation may retire its obsolete registration;
                    # reading completion follows independently verified evidence
                    # without recreating the source or spending another claim.
                    with fleet.safe_git_environment():
                        record = fleet.verify_retirement_record(common.parent, destination)
                    return {**value, "registration_state": "RETIRED",
                            "retirement": record["result"], "retirement_evidence": str(retirement)}
                manifest = json.loads(fleet.read_plain(destination.parent / "after.json"))
                if os.path.lexists(target) or fleet.tree_manifest(destination) != manifest:
                    raise fleet.Hold("Completed lifecycle destination/source verification failed")
                fleet.require_transaction_state(destination, json.loads(fleet.read_plain(
                    destination.parent / "retired-state.json")), "completion-verification")
            return value
        merged_link = directory / "merged-successor.json"
        if merged_link.exists():
            successor = Path(json.loads(fleet.read_plain(merged_link))["record"])
            if (successor.parent != directory.parent or successor == directory
                    or json.loads(fleet.read_plain(successor / "predecessor.json")) != _pre_merge_evidence(directory)):
                raise fleet.Hold("Same-HEAD successor predecessor evidence changed")
            # A deferred predecessor is sealed by the successor's hashes. Never
            # start a late attempt there and invalidate that preserved evidence.
            return complete_pending(successor, delay=delay)
        terminal = json.loads(fleet.read_plain(directory / "terminal.json"))
        if any(terminal["identity"].get(key) != registration["identity"][key]
               for key in ("path", "git_dir", "common_dir", "filesystem_identity")):
            raise fleet.Hold("Terminal ownership does not match the registered lane")
        _surviving_root(terminal)
        attempts_used = 0
        predecessor_path = directory / "predecessor.json"
        if predecessor_path.exists():
            predecessor = json.loads(fleet.read_plain(predecessor_path))
            parent = Path(predecessor["record"])
            if (parent.parent != common / REGISTRY or parent == directory
                    or predecessor != _pre_merge_evidence(parent)
                    or json.loads(fleet.read_plain(parent / "terminal.json"))["identity"] != terminal["identity"]):
                raise fleet.Hold("Same-HEAD successor predecessor evidence changed")
            _verify_merge_authority(registration, terminal["identity"], terminal.get("merge_sha"))
            attempts_used = predecessor["attempts_used"]
        value = dict(state="ESCALATED", owner=OWNER, reason="Bounded native completion budget exhausted",
                     attempts_exhausted=MAX_ATTEMPTS)
        numbers = range(attempts_used + 1, MAX_ATTEMPTS + 1)
        # Historical/exhausted claims are inspected exactly as before. Only a
        # still-unspent attempt needs the reader rendezvous; failures consume
        # no claim and are sealed as a retained completion, never auto-retried.
        if any(not (directory / f"attempt-{number}").exists() for number in numbers):
            try:
                readers.enter_context(_released_log_readers(directory, registration, terminal))
            except (fleet.Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
                value = dict(state="ESCALATED", owner=OWNER, reason=str(exc),
                    next_action="Resolve this exact reader release hold; retain all original claims and request fresh authority.")
                numbers = ()
        for number in numbers:
            attempt = directory / f"attempt-{number}"
            if attempt.exists():
                outcome_path = attempt / "result.json"
                if not outcome_path.exists():
                    value = dict(state="ESCALATED", owner=OWNER,
                        reason="Interrupted completion attempt; outcome unknown, no replay",
                        next_action=f"Verify exact receipts in {attempt}; issue fresh authority for any remaining mutation.")
                    break
                value = json.loads(fleet.read_plain(outcome_path))
            else:
                fleet.new_directory(attempt)
                fleet.write_new(attempt / "claim.json", fleet.encoded(dict(number=number, terminal_sha256=fleet.digest(fleet.encoded(terminal)))))
                value = _attempt(directory, registration, terminal, attempt)
                value = retained_action(value, attempt)
                fleet.write_new(attempt / "result.json", fleet.encoded(value))
            if value["state"] != "PENDING":
                break
            if number < MAX_ATTEMPTS:
                time.sleep(delay)
        if value["state"] == "PENDING":
            value = {**value, "state": "ESCALATED", "attempts_exhausted": MAX_ATTEMPTS}
        value = retained_action(value, directory)
        fleet.write_new(final, fleet.encoded(value))
        if value["state"] == "ESCALATED":
            try:
                try:
                    from ..observability.pipeline_agent_pager import emit_transition_event
                except ImportError:
                    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "observability"))
                    from pipeline_agent_pager import emit_transition_event
                event = emit_transition_event(_surviving_root(terminal), event_type="pipeline_hard_fail",
                    wave_id=registration["wave_id"], task_id="[" + OWNER + "]",
                    phase="worktree_lifecycle", state="incomplete", transition_key=directory.name,
                    summary="Native worktree completion remains incomplete: " + str(value.get("reason", "")),
                    artifact_paths={"completion": str(final)}, route="codex")
                fleet.write_new(directory / "pager.json", fleet.encoded(event))
            except Exception as exc:
                fleet.write_new(directory / "pager-error.json", fleet.encoded(dict(error=str(exc))))
        return value


def start_completion(directory: Path) -> dict:
    """Launch a finite providerless child from surviving common-dir authority."""
    registration = json.loads(fleet.read_plain(directory / "registration.json"))
    primary = Path(registration["identity"]["common_dir"]).parent
    for path in directory.glob("owner-*.json"):
        owner = json.loads(fleet.read_plain(path))
        if (owner.get("role") == "dispatcher" and owner.get("pid") != os.getpid()
                and not fleet._absent_pid(owner.get("pid"))):
            return dict(state="PENDING", owner=OWNER, record=str(directory),
                        continuation="dispatcher terminal finally owns the bounded child")
    # The script is loaded before it can retire a source. Its cwd/log/output
    # always survive. No pager writes ever use a retired source path here.
    with (directory / "worker.log").open("ab") as log:
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
            "--record", str(directory), "--complete"], cwd=primary,
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True, close_fds=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    return dict(state="PENDING", owner=OWNER, record=str(directory), worker_pid=process.pid)


def recover_pending_sync(manifest_path: Path, *, authority_commit: str) -> dict:
    """Use the landed fleet recovery API and its existing single-use claim."""
    manifest = json.loads(fleet.read_plain(manifest_path))
    primary = Path(manifest["common_dir_identity"]["path"]).parent
    with fleet.safe_git_environment(network=True):
        if len(authority_commit) != 40 or any(c not in "0123456789abcdef" for c in authority_commit):
            raise fleet.Hold("Recovery requires an exact landed commit")
        fleet.git(primary, "merge-base", "--is-ancestor", authority_commit, "origin/dev")
        for rel in fleet.SYNC_RECOVERY_DEPENDENCIES:
            if fleet.read_plain(primary / rel) != fleet.git(primary, "show", f"{authority_commit}:{rel}"):
                raise fleet.Hold(f"Native recovery dependency differs from committed authority: {rel}")
        # A new interpreter prevents cached imports from an old source checkout.
        # The public command rechecks all dependency, identity, lock and receipt
        # bindings before using the original owner's transaction. No second claim.
        program = ("import sys; sys.path.insert(0,sys.argv[1]); "
                   "import workingrcx_fleet_apply as fleet; raise SystemExit(fleet.main(sys.argv[2:]))")
        process = subprocess.run([sys.executable, "-I", "-B", "-c", program,
            str(primary / "mu/tools/executors"),
            "--recover-sync", str(manifest_path), "--authority-commit", authority_commit],
            cwd=primary, capture_output=True, text=True, timeout=600)
        if process.returncode not in {0, 3}:
            raise fleet.Hold("Native sync recovery failed: " + (process.stderr or process.stdout)[-6000:])
        value = json.loads(process.stdout)
        if not isinstance(value, dict) or value.get("state") not in {"RECOVERED", "INCOMPLETE"}:
            raise fleet.Hold("Native sync recovery returned no verified outcome")
        return value


def _sealed_closeout_records(directory: Path, identity: dict) -> dict:
    """Hash every original owner and reject any possibly started mutation."""
    records = {}
    for path in sorted(directory.parent.glob("*/registration.json")):
        registration = json.loads(fleet.read_plain(path))
        if registration.get("identity", {}).get("path") != identity["path"]:
            continue
        record = path.parent
        fleet.plain_directory(record)
        terminal = json.loads(fleet.read_plain(record / "terminal.json"))
        final = json.loads(fleet.read_plain(record / "completion.json"))
        if (registration.get("owner") != OWNER or registration.get("max_attempts") != MAX_ATTEMPTS
                or registration.get("base_branch") != "dev" or terminal.get("identity") != identity
                or terminal.get("record") != str(record) or terminal.get("owner") != OWNER
                or terminal.get("wave_id") != registration.get("wave_id")
                or final.get("state") != "ESCALATED" or final.get("outcome") is not None):
            raise fleet.Hold("Recovery requires sealed pre-mutation ownership of this exact lane")
        for key in ("path", "git_dir", "common_dir", "filesystem_identity"):
            if registration["identity"].get(key) != identity[key]:
                raise fleet.Hold("Recovery registration identity differs")
        bus = Path(registration["bus_dir"])
        if bus.parent != Path(identity["path"]) or not bus.name.startswith(".agent_bus") or bus.is_symlink():
            raise fleet.Hold("Recovery bus identity differs")
        _surviving_root(terminal)
        owners = sorted(record.glob("owner-*.json"))
        if not owners:
            raise fleet.Hold("Recovery lacks native owner provenance")
        for owner in owners:
            value = json.loads(fleet.read_plain(owner))
            if value.get("wave_id") != registration["wave_id"] or not fleet._absent_pid(value.get("pid")):
                raise fleet.Hold("Recovery owner is foreign, live or uncertain")
        predecessor = record / "predecessor.json"
        used = 0
        if predecessor.exists():
            value = json.loads(fleet.read_plain(predecessor))
            parent = Path(value["record"])
            if parent.parent != directory.parent or value != _pre_merge_evidence(parent):
                raise fleet.Hold("Recovery predecessor receipt drift")
            used = value["attempts_used"]
        attempts = sorted(record.glob("attempt-*"))
        if ([p.name for p in attempts] != [f"attempt-{n}" for n in range(used + 1, used + len(attempts) + 1)]
                or used + len(attempts) > MAX_ATTEMPTS):
            raise fleet.Hold("Recovery original attempt budget differs")
        for number, attempt in enumerate(attempts, used + 1):
            names = {p.name for p in attempt.iterdir()}
            if (not {"claim.json", "result.json"} <= names
                    or names - {"claim.json", "result.json", "primary-sync.json", "useful-work.json"}):
                raise fleet.Hold("Interrupted or mutated original attempt; no recovery replay")
            claim = json.loads(fleet.read_plain(attempt / "claim.json"))
            outcome = json.loads(fleet.read_plain(attempt / "result.json"))
            if (claim != dict(number=number, terminal_sha256=fleet.digest(fleet.encoded(terminal)))
                    or outcome.get("state") not in {"PENDING", "ESCALATED"}
                    or outcome.get("outcome") is not None):
                raise fleet.Hold("Recovery original claim/outcome differs")
        # Include all historical receipts, including failed closeouts and any
        # absent-publication successor. The new recovery lives in its own dir.
        paths = sorted([*record.glob("*.json"), *record.glob("attempt-*/*.json")])
        records[str(record)] = {str(p.relative_to(record)): fleet.file_hash(p) for p in paths}
    if str(directory) not in records:
        raise fleet.Hold("Recovery record is not a registered owner")
    return records


@contextmanager
def _closeout_recovery_locks(directory: Path, registration: dict):
    """Fence every same-checkout producer and reader through the new claim."""
    identity = registration["identity"]
    with ExitStack() as locks:
        records = []
        for path in sorted(directory.parent.glob("*/registration.json")):
            other = json.loads(fleet.read_plain(path))
            if other.get("identity", {}).get("path") == identity["path"]:
                records.append(path.parent)
                locks.enter_context(completion_lock(path.parent))
        if directory not in records:
            raise fleet.Hold("Recovery record is not registered")
        if any(os.path.lexists(p / "landed-recovery") for p in records):
            raise fleet.Hold("Existing recovery intent is consumed or interrupted; no replay or new budget")
        buses = {json.loads(fleet.read_plain(p / "registration.json"))["bus_dir"] for p in records}
        for bus in sorted(buses):
            reader = locks.enter_context(log_reader_lock(identity, bus))
            fcntl.flock(reader, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _legacy_log_readers(identity):
            raise fleet.Hold("Recovery requires acknowledged native log reader release")
        yield


def _closeout_recovery_authority(directory: Path, authority_commit: str):
    """The public command must execute the landed dependencies in PRIMARY."""
    registration = json.loads(fleet.read_plain(directory / "registration.json"))
    primary = Path(registration["identity"]["common_dir"]).parent
    if (directory.parent != primary / ".git" / REGISTRY
            or Path(__file__).resolve() != primary / "mu/tools/executors/worktree_lifecycle.py"):
        raise fleet.Hold("Closeout recovery requires the exact landed tool in surviving PRIMARY")
    landed = fleet.require_sync_recovery_authority(primary, authority_commit)
    config = Path("mu/tools/executors/executor_config.json")
    entry = fleet.git_entries(primary, authority_commit).get(str(config))
    if (entry is None or fleet.git_entries(primary).get(str(config)) != entry
            or fleet.read_plain(primary / config) != fleet.git(primary, "show", f"{authority_commit}:{config}")
            or bool((primary / config).stat().st_mode & 0o111) != (entry[0] == "100755")
            or fleet.git(primary, "ls-files", "-v", "-z", "--", str(config)) != b"H " + os.fsencode(config) + b"\0"):
        raise fleet.Hold("Recovery executor configuration differs from landed authority")
    if __package__:
        from . import commit_executor as boundary
    else:
        import commit_executor as boundary
    if Path(boundary.__file__).resolve() != primary / "mu/tools/executors/commit_executor.py":
        raise fleet.Hold("Recovery imported a foreign mutation boundary")
    return registration, primary, landed, boundary


def _closeout_git_config(identity: dict) -> dict:
    common, admin = Path(identity["common_dir"]), Path(identity["git_dir"])
    paths = {common / "config", common / "config.worktree", admin / "config.worktree"}
    return {str(p): dict(sha256=fleet.file_hash(p), mode=p.stat().st_mode)
            if os.path.lexists(p) else None for p in sorted(paths)}


def _closeout_sync_journals(identity: dict, boundary) -> dict:
    """Do not let the existing sync API resume an interrupted historical job."""
    common, target = Path(identity["common_dir"]), Path(identity["path"])
    root = common / "rcx_primary_worktree_sync_transactions"
    manifests = []
    if root.exists():
        fleet.plain_directory(root)
        for directory in sorted(root.iterdir()):
            fleet.plain_directory(directory)
            path = directory / "manifest.json"
            value = json.loads(fleet.read_plain(path))
            owner = value.get("worktree_identity")
            if not isinstance(owner, dict) or not isinstance(owner.get("path"), str):
                raise fleet.Hold("Recovery native sync journal owner is uncertain")
            if owner["path"] != str(target):
                continue
            if value.get("state") not in {"HELD", "RECOVERED"}:
                raise fleet.Hold("Interrupted original sync mutation; no closeout recovery replay")
            error = boundary._validate_primary_sync_transaction(path, value, common_dir=common, primary=target)
            if error:
                raise fleet.Hold("Original sync preservation is invalid: " + error)
            for rel in value.get("held_untracked_paths", []):
                fleet.read_plain(directory / "backup" / rel)
            if value.get("held_tracked_paths"):
                oid = value.get("stash_oid")
                if not isinstance(oid, str) or re.fullmatch(r"[0-9a-f]{40}", oid) is None:
                    raise fleet.Hold("Original held tracked work lacks stash preservation")
                fleet.git(target, "cat-file", "-e", oid + "^{commit}")
            manifests.append(path)
    return fleet.sync_recovery_retained_state(target, manifests)["journals"]


def _closeout_recovery_observation(directory: Path, registration: dict, primary: Path,
                                    landed: str, boundary, merge_sha: str) -> dict:
    terminal = json.loads(fleet.read_plain(directory / "terminal.json"))
    identity = terminal["identity"]
    target = Path(identity["path"])
    if lane_identity(target) != identity or not identity["branch"]:
        raise fleet.Hold("Recovery source/filesystem/gitdir/HEAD changed")
    records = _sealed_closeout_records(directory, identity)
    _verify_merge_authority(registration, identity, merge_sha)
    number = terminal.get("pr_number")
    if not str(number or "").isdigit() or int(number) <= 0:
        raise fleet.Hold("Recovery requires the original exact PR number")
    owner, name = boundary._parse_origin_owner_repo(target)
    remote = boundary._query_pr_review_state(target, repo_owner=owner, repo_name=name, pr_number=str(number))
    if (type(remote.get("number")) is not int or remote["number"] != int(number)
            or remote.get("url") != f"https://github.com/{owner}/{name}/pull/{number}"
            or boundary._verified_remote_merge_sha(remote, head_sha=identity["HEAD"],
                target_branch=identity["branch"].removeprefix("refs/heads/"), base_branch="dev") != merge_sha):
        raise fleet.Hold("Recovery lacks exact remote PR/head/base/merge proof")
    if terminal.get("merge_sha") not in (None, merge_sha):
        raise fleet.Hold("Recovery cannot change recorded merge authority")
    fleet.process_idle(identity)
    fleet.native_idle(target, fleet.tree_manifest(target), reconcile_r1=True)
    coverage = useful_work(str(target), landed)
    if coverage.get("status") != "COVERED":
        raise fleet.Hold("Recovery source/index/WIP lacks exact landed coverage")
    state = fleet.transaction_state(target)
    admin = Path(identity["git_dir"])
    return dict(identity=identity, records=records, source_state=state,
        git_config=_closeout_git_config(identity), journals=_closeout_sync_journals(identity, boundary),
        gitdir_identity=dict(path=str(admin), device=admin.stat().st_dev, inode=admin.stat().st_ino),
        primary_state=fleet.transaction_state(primary), coverage=coverage,
        refs=fleet.git(primary, "show-ref").hex(),
        stashes=fleet.git(primary, "stash", "list", "--format=%H%x00%gs").hex(),
        remote=dict(number=int(number), url=remote["url"], head=identity["HEAD"],
                    branch=identity["branch"], base="dev", merge_sha=merge_sha))


def plan_closeout_recovery(directory: Path, *, authority_commit: str,
                          merge_sha: str, request_id: str) -> dict:
    """Prepare a reviewable request; planning never consumes an old attempt."""
    if re.fullmatch(r"[0-9a-f]{32}", request_id or "") is None:
        raise fleet.Hold("Recovery request requires a fresh 32-hex request ID")
    with fleet.safe_git_environment(network=True):
        registration, primary, landed, boundary = _closeout_recovery_authority(directory, authority_commit)
        with _closeout_recovery_locks(directory, registration), fleet.preparation_lock(primary / ".git"):
            observed = _closeout_recovery_observation(directory, registration, primary, landed, boundary, merge_sha)
            return dict(schema_version=1, owner=OWNER, operation="landed_closeout_recovery",
                record=str(directory), request_id=request_id, max_attempts=1,
                authority_commit=authority_commit, landed=landed, merge_sha=merge_sha, observed=observed)


class _CloseoutRecoveryBoundary:
    """Use the existing mutation API with request checks at its locked callback."""

    def __init__(self, boundary, directory: Path, request: dict):
        self.boundary, self.directory, self.request = boundary, directory, request

    def bind_terminal_target_identity(self, *args, **kwargs):
        return self.boundary.bind_terminal_target_identity(*args, **kwargs)

    def _receipts(self):
        observed = self.request["observed"]
        if _sealed_closeout_records(self.directory, observed["identity"]) != observed["records"]:
            raise fleet.Hold("Recovery prior receipts/owners changed before mutation")
        if _closeout_git_config(observed["identity"]) != observed["git_config"]:
            raise fleet.Hold("Recovery Git configuration changed before mutation")
        journals = _closeout_sync_journals(observed["identity"], self.boundary)
        if any(journals.get(path) != value for path, value in observed["journals"].items()):
            raise fleet.Hold("Recovery original sync preservation changed")
        return journals

    def sync_primary_worktree_to_base(self, *args, checkpoint, **kwargs):
        def guarded(stage, manifest):
            if stage == "before_recovery":
                if self._receipts() != self.request["observed"]["journals"]:
                    raise fleet.Hold("Recovery sync journal set changed before preparation")
                fleet.require_transaction_state(Path(self.request["observed"]["identity"]["path"]),
                                                self.request["observed"]["source_state"], "recovery-request")
                if fleet.line(fleet.git(args[0], "rev-parse", "origin/dev")) != self.request["landed"]:
                    raise fleet.Hold("Recovery landed base changed")
            checkpoint(stage, manifest)
        return self.boundary.sync_primary_worktree_to_base(*args, checkpoint=guarded, **kwargs)

    def execute_terminal_mutation_once(self, *args, terminal_action, **kwargs):
        def guarded():
            self._receipts()
            if fleet.line(fleet.git(args[0], "rev-parse", "origin/dev")) != self.request["landed"]:
                raise fleet.Hold("Recovery landed base changed before terminal mutation")
            return terminal_action()
        return self.boundary.execute_terminal_mutation_once(*args, terminal_action=guarded, **kwargs)


def recover_closeout(directory: Path, *, request_path: Path, request_sha256: str,
                     authority_commit: str) -> dict:
    """Consume one fresh request; never unseal or spend any predecessor claim."""
    raw = fleet.read_plain(request_path)
    if fleet.digest(raw) != request_sha256:
        raise fleet.Hold("Recovery request hash differs")
    request = json.loads(raw)
    if (request.get("schema_version") != 1 or request.get("owner") != OWNER
            or request.get("operation") != "landed_closeout_recovery"
            or request.get("record") != str(directory) or request.get("max_attempts") != 1
            or request.get("authority_commit") != authority_commit
            or re.fullmatch(r"[0-9a-f]{32}", request.get("request_id", "")) is None):
        raise fleet.Hold("Recovery request authority or bound differs")
    with fleet.safe_git_environment(network=True):
        registration, primary, landed, boundary = _closeout_recovery_authority(directory, authority_commit)
        with _closeout_recovery_locks(directory, registration):
            with fleet.preparation_lock(primary / ".git"):
                current = _closeout_recovery_observation(
                    directory, registration, primary, landed, boundary, request["merge_sha"])
                if fleet.encoded(current) != fleet.encoded(request["observed"]) or landed != request["landed"]:
                    raise fleet.Hold("Recovery source/index/config/receipts/base drift since request")
                recovery = directory / "landed-recovery"
                # mkdir is the single fresh intent boundary. A crash immediately
                # afterward is consumed, including before claim publication.
                fleet.new_directory(recovery)
                fleet.write_new(recovery / "request.json", raw)
                fleet.write_new(recovery / "claim.json", fleet.encoded(dict(
                    owner=OWNER, request_sha256=request_sha256, authority_commit=authority_commit,
                    number=1, original_records=current["records"])))
                attempt = recovery / "attempt-1"
                fleet.new_directory(attempt)
            entry = dict(source_index=0, path=current["identity"]["path"],
                source_identity=current["identity"], destination=str(attempt / "worktree"),
                action="PRESERVE_WORKTREE", owner=OWNER, comparison_commit=landed,
                useful_work=current["coverage"])
            outcome = fleet.apply_target(primary, entry, attempt,
                _CloseoutRecoveryBoundary(boundary, directory, request), residual=True)
            value = dict(state="RECOVERED" if outcome["status"] == "MOVED" else "INCOMPLETE",
                owner=OWNER, request_sha256=request_sha256, claim_sha256=fleet.file_hash(recovery / "claim.json"),
                outcome=outcome, original_records=current["records"], merge_sha=request["merge_sha"],
                closeout_scope="New landed preservation result; prior failed closeouts remain immutable",
                next_action="Inspect the retained request and preservation receipts; this intent cannot be replayed.")
            fleet.write_new(recovery / "result.json", fleet.encoded(value))
            return value


# --- Lane archive -------------------------------------------------------------
#
# One command keeps what the history of origin/dev lacks of one lane and gives
# that archive its name of its own only after a rebuild from it has been found
# equal to the lane; a second one rebuilds a lane from such an archive. Neither
# takes a lane away. mu/docs/agents/WorktreeLifecycle.v0.md describes both.

LANE_ARCHIVES = "rcx_lane_archives"
LANE_ARCHIVE_SCHEMA = 1
LANE_ARCHIVE_BASE_REF = "refs/remotes/origin/dev"
LANE_LIST = "lane-list.json"
GIT_FOLDER_LIST = "git-folder-list.json"
LANE_PACK = "objects.pack"
LANE_CONTENTS = "lane-contents"
GIT_FOLDER_CONTENTS = "git-folder-contents"
RESTORED_LANE = "lane"
RESTORED_GIT_FOLDER = "git-folder"
LANE_ARCHIVE_LIMIT = (
    "An archive with a name of its own is a proven copy only of a lane that was at rest while the "
    "command ran, and it says nothing about the time after: the lane can have changed since, the "
    "archive can have been damaged, and the origin/dev commit that it counts on can have gone. A "
    "lane in use can change during the proof in a way that no reading sees, so its archive promises nothing.")
LANE_ARCHIVE_REMOVES_NOTHING = (
    "This command takes no lane away. Before a lane goes, its archive has to be rebuilt afresh, with "
    "the check of its objects and of the origin/dev commit that it counts on, and compared with the "
    "lane while nobody can change it: that is the task of the lane removal command, not of a hand.")
_LANE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ARCHIVE_NAME = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)\+([0-9]{8}T[0-9]{6}\.[0-9]{6}Z)\+([0-9a-f]{64})")
_TOLERATED_XATTRS = frozenset({"com.apple.provenance", "com.apple.macl"})
_GIT_FOLDER_FILES = frozenset({"HEAD", "logs/HEAD", "ORIG_HEAD", "FETCH_HEAD", "index",
                               "commondir", "gitdir", "COMMIT_EDITMSG", "locked"})
_OBJECT_ID_LENGTH = {"sha1": 40, "sha256": 64}
_ARCHIVE_ERRORS = (fleet.Hold, OSError, ValueError, KeyError, TypeError, IndexError,
                   subprocess.SubprocessError)
# File flags: macOS shows them in an entry's status. Linux keeps them out of
# it, so there the file system is asked with the call that lsattr uses,
# FS_IOC_GETFLAGS, which is _IOR('f', 1, long) in the generic layout of Linux
# ioctl numbers. Of its answer, the flags that a file system sets by itself
# for its own storage do not count: a hashed folder index (0x1000), a huge
# file (0x40000), extents (0x80000) and inline data (0x10000000).
_FLAGS_BY_CALL = sys.platform.startswith("linux")
_FS_IOC_GETFLAGS = 0x80006601 | (struct.calcsize("l") << 16)
_FS_STORAGE_FLAGS = 0x00001000 | 0x00040000 | 0x00080000 | 0x10000000


class LaneArchiveRefused(fleet.Hold):
    """Refused before anything was written."""


class LaneArchiveFailed(fleet.Hold):
    """Ended with an error after writing began.

    Every temporary folder of the call has been taken away, except the
    entries that `leftovers` names: the system did not let them be deleted.
    """

    def __init__(self, message: str, *, leftovers: list | None = None):
        super().__init__(message)
        self.leftovers = list(leftovers or [])


def _shown(value: object) -> str:
    """A name in a message, quoted so that a space or a line break stays visible."""
    return json.dumps(value)


def _archive_git(cwd: Path, *args: str, stdin: bytes | None = None,
                 allowed: tuple[int, ...] | None = (0,),
                 git_dir: Path | None = None) -> subprocess.CompletedProcess:
    """Run one Git command in the caller's safe Git environment.

    A lane is always the working directory and never a command-line
    argument, so the process check that finds command lines holding a lane's
    path meets none of these. Output stays bytes: callers read object ids,
    single values or NUL-delimited records only.
    """
    command = ["git", *(["--git-dir", str(git_dir)] if git_dir is not None else []), *args]
    feed = dict(input=stdin) if stdin is not None else dict(stdin=subprocess.DEVNULL)
    process = subprocess.run(command, cwd=cwd, capture_output=True, timeout=600, **feed)
    if allowed is not None and process.returncode not in allowed:
        raise fleet.Hold(f"Git {args[0]} failed (exit {process.returncode})")
    return process


def _is_object_id(value: object, object_format: str) -> bool:
    return (isinstance(value, str) and len(value) == _OBJECT_ID_LENGTH[object_format]
            and all(c in "0123456789abcdef" for c in value))


def _blob_id(data: bytes, object_format: str) -> str:
    """The object id that Git gives this content as a blob, without any filter."""
    h = hashlib.new(object_format)
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


@functools.cache
def _libc():
    import ctypes
    return ctypes.CDLL(None, use_errno=True)


def _xattr_names(path: Path) -> list[str]:
    """The names of the extended attributes of the entry itself, never of a link's target."""
    if hasattr(os, "listxattr"):
        try:
            return os.listxattr(path, follow_symlinks=False)
        except OSError as exc:
            if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                return []
            raise
    if sys.platform != "darwin":
        raise fleet.Hold("Extended attributes cannot be read on this platform")
    import ctypes
    call = _libc().listxattr
    call.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
    call.restype = ctypes.c_ssize_t
    encoded = os.fsencode(path)
    while True:
        size = call(encoded, None, 0, 0x0001)  # XATTR_NOFOLLOW
        if size < 0:
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number), str(path))
        if size == 0:
            return []
        buffer = ctypes.create_string_buffer(size)
        got = call(encoded, buffer, size, 0x0001)
        if got >= 0:
            return [os.fsdecode(name) for name in buffer.raw[:got].split(b"\0") if name]
        number = ctypes.get_errno()
        if number != errno.ERANGE:
            raise OSError(number, os.strerror(number), str(path))


def _has_access_list(path: Path) -> bool:
    """Whether the entry itself has an access list.

    Linux keeps access lists as extended attributes, which the attribute
    check already sees; macOS keeps them apart.
    """
    if sys.platform != "darwin":
        return False
    import ctypes
    libc = _libc()
    call = libc.acl_get_link_np
    call.argtypes = [ctypes.c_char_p, ctypes.c_int]
    call.restype = ctypes.c_void_p
    release = libc.acl_free
    release.argtypes = [ctypes.c_void_p]
    release.restype = ctypes.c_int
    ctypes.set_errno(0)
    acl = call(os.fsencode(path), 0x00000100)  # ACL_TYPE_EXTENDED
    if acl:
        release(acl)
        return True
    number = ctypes.get_errno()
    if number == errno.ENOENT:
        return False
    raise OSError(number, os.strerror(number), str(path))


def _file_flags(path: Path, info: os.stat_result, kind: str) -> int:
    """The entry's file flags, without those that a file system sets by itself for its own storage.

    macOS shows them in the entry's status. On Linux, where Python's status
    holds none, the file system is asked with FS_IOC_GETFLAGS for those of
    each file and each folder, on the opened entry; a link is not asked,
    because the call needs an opened file or folder. An error of the call,
    also the one that says that the file system has no such call, is raised:
    then nobody knows whether the entry has a flag.
    """
    if not _FLAGS_BY_CALL:
        if not hasattr(info, "st_flags"):
            raise OSError(errno.ENOTSUP, "this system shows no file flags", str(path))
        return info.st_flags
    if kind == "link":
        return 0
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_DIRECTORY if kind == "folder" else 0))
    try:
        if fleet.stable_stat(os.fstat(fd)) != fleet.stable_stat(info):
            raise fleet.Hold(f"The entry {_shown(str(path))} changed while it was read")
        answer = fcntl.ioctl(fd, _FS_IOC_GETFLAGS, bytes(struct.calcsize("l")))
    finally:
        os.close(fd)
    return int.from_bytes(answer[:4], sys.byteorder) & ~_FS_STORAGE_FLAGS


def _read_regular(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise fleet.Hold(f"{_shown(str(path))} is no regular file")
        data = stream.read()
        if fleet.stable_stat(os.fstat(stream.fileno())) != fleet.stable_stat(info):
            raise fleet.Hold(f"{_shown(str(path))} changed while it was read")
    return data


def _file_record(path: Path, info: os.stat_result, object_format: str,
                 keep: bool) -> tuple[dict, bytes | None]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if fleet.stable_stat(os.fstat(stream.fileno())) != fleet.stable_stat(info):
            raise fleet.Hold(f"The entry {_shown(str(path))} changed while it was read")
        content = hashlib.sha256()
        oid = hashlib.new(object_format)
        oid.update(b"blob %d\0" % info.st_size)
        chunks, total = [], 0
        while chunk := stream.read(1024 * 1024):
            content.update(chunk)
            oid.update(chunk)
            total += len(chunk)
            if keep:
                chunks.append(chunk)
        if total != info.st_size or fleet.stable_stat(os.fstat(stream.fileno())) != fleet.stable_stat(info):
            raise fleet.Hold(f"The entry {_shown(str(path))} changed while it was read")
    record = dict(kind="file", mode=stat.S_IMODE(info.st_mode), size=info.st_size,
                  sha256=content.hexdigest(), oid=oid.hexdigest(), mtime_ns=info.st_mtime_ns)
    return record, (b"".join(chunks) if keep else None)


def _scan_folder(root: Path, *, role: str, object_format: str,
                 keep_contents: bool = False, copy: bool = False) -> tuple[dict, dict]:
    """Read a lane's folder (role "lane") or its Git folder (role "git-folder") from its top.

    Every entry, the top included, is checked for refused content before it
    is listed: anything but a file, folder or link on the top's own file
    system; an extended attribute other than the two that macOS sets by
    itself; a file flag (_file_flags), or flags that cannot be read; an
    access list; a file that its owner cannot read or a folder that its
    owner cannot read, write and enter. Below a lane's top an entry named
    .git in whatever case, or a folder with HEAD, objects and refs, is a
    repository of its own. A Git folder holds nothing but the files of
    _GIT_FOLDER_FILES and folders. The list holds each entry's path, kind
    and permission bits; a file's size, sha256, blob id and modification
    time; a link's target. With keep_contents the file contents come back
    too. copy marks a rebuilt copy, which messages name as such.
    """
    fleet.plain_directory(root)
    device = root.lstat().st_dev
    entries, contents = {}, {}
    pending = [(root, ".")]
    where = {("lane", False): "the lane", ("git-folder", False): "its Git folder",
             ("lane", True): "the rebuilt lane", ("git-folder", True): "the rebuilt Git folder"}[role, copy]
    while pending:
        path, rel = pending.pop()
        info = os.lstat(path)
        shown = _shown(str(root) if rel == "." else rel)
        if stat.S_ISDIR(info.st_mode):
            kind = "folder"
        elif stat.S_ISREG(info.st_mode):
            kind = "file"
        elif stat.S_ISLNK(info.st_mode):
            kind = "link"
        else:
            raise LaneArchiveRefused(f"The entry {shown} of {where} is no file, folder or link")
        if info.st_dev != device:
            raise LaneArchiveRefused(f"The entry {shown} of {where} lies on another file system")
        # The permission bits come first: macOS lets nobody read the extended
        # attributes of a file that cannot be read.
        mode = stat.S_IMODE(info.st_mode)
        if kind == "file" and not mode & 0o400:
            raise LaneArchiveRefused(f"The owner of the file {shown} of {where} cannot read it")
        if kind == "folder" and mode & 0o700 != 0o700:
            raise LaneArchiveRefused(f"The owner of the folder {shown} of {where} cannot read, write and enter it")
        try:
            other = sorted(set(_xattr_names(path)) - _TOLERATED_XATTRS)
            access_list = _has_access_list(path)
        except OSError as exc:
            raise LaneArchiveRefused(f"The extended attributes or the access list of the entry {shown} of {where} "
                                     f"cannot be read ({exc.strerror})") from exc
        if other:
            raise LaneArchiveRefused(f"The entry {shown} of {where} has the extended attribute {_shown(other[0])}")
        try:
            flags = _file_flags(path, info, kind)
        except OSError as exc:
            raise LaneArchiveRefused(f"The file flags of the entry {shown} of {where} cannot be read "
                                     f"({exc.strerror or exc})") from exc
        if flags:
            raise LaneArchiveRefused(f"The entry {shown} of {where} has file flags ({flags:#x})")
        if access_list:
            raise LaneArchiveRefused(f"The entry {shown} of {where} has an access list")
        name = rel.rpartition("/")[2]
        if role == "lane":
            if name.casefold() == ".git" and (rel != ".git" or kind != "file"):
                raise LaneArchiveRefused(f"The lane holds a repository of its own: the entry {shown}")
        elif kind == "link" or (kind == "file" and rel not in _GIT_FOLDER_FILES):
            raise LaneArchiveRefused(
                f"The Git folder holds {shown}, which is none of HEAD, its reflog, ORIG_HEAD, FETCH_HEAD, "
                "index, commondir, gitdir, COMMIT_EDITMSG, locked and empty folders")
        if kind == "folder":
            entries[rel] = dict(kind=kind, mode=mode)
            with os.scandir(path) as children:
                names = sorted(child.name for child in children)
            if role == "lane" and {"head", "objects", "refs"} <= {n.casefold() for n in names}:
                raise LaneArchiveRefused(
                    f"The lane holds a repository of its own: the folder {shown} has HEAD, objects and refs")
            for child in reversed(names):
                pending.append((path / child, child if rel == "." else rel + "/" + child))
        elif kind == "link":
            entries[rel] = dict(kind=kind, mode=mode, target=os.readlink(path))
        else:
            entries[rel], data = _file_record(path, info, object_format, keep_contents)
            if keep_contents:
                contents[rel] = data
    return entries, contents


def _compare_entries(expected: dict, observed: dict, *, what: str, left: str, right: str) -> None:
    """Name the first entry that only one side has, or that is not equal."""
    for rel in sorted(set(expected) | set(observed)):
        first, second = expected.get(rel), observed.get(rel)
        if first == second:
            continue
        if first is None:
            raise fleet.Hold(f"{what}: the entry {_shown(rel)} is only in {right}")
        if second is None:
            raise fleet.Hold(f"{what}: the entry {_shown(rel)} is only in {left}")
        fields = sorted(k for k in set(first) | set(second) if first.get(k) != second.get(k))
        raise fleet.Hold(f"{what}: the entry {_shown(rel)} is not equal ({', '.join(fields)})")


def _named_path(data: bytes, relative_to: Path, prefix: bytes = b"") -> Path | None:
    if not data.startswith(prefix):
        return None
    value = data[len(prefix):]
    value = value[:-1] if value.endswith(b"\n") else value
    if not value or b"\n" in value or b"\0" in value:
        return None
    path = Path(os.fsdecode(value))
    return Path(os.path.normpath(path if path.is_absolute() else relative_to / path))


def _common_dir(repo: Path) -> Path:
    found = _archive_git(Path(repo), "rev-parse", "--path-format=absolute", "--git-common-dir", allowed=None)
    if found.returncode:
        raise LaneArchiveRefused(f"{_shown(str(repo))} is not inside a Git repository")
    common = Path(fleet.line(found.stdout))
    fleet.plain_directory(common)
    return common


def _worktree_records(primary: Path) -> list[dict]:
    """`git worktree list --porcelain -z`: one dict per worktree, read at NUL."""
    records, current = [], {}
    for field in _archive_git(primary, "worktree", "list", "--porcelain", "-z").stdout.split(b"\0"):
        if not field:
            if current:
                records.append(current)
            current = {}
            continue
        key, _, value = field.partition(b" ")
        current[os.fsdecode(key)] = os.fsdecode(value)
    if current:
        records.append(current)
    return records


def _locate_lane(repo: Path, name: str) -> dict:
    """The lane named by its folder in .scratch/worktrees of the main checkout.

    It must be a registered linked worktree of this repository, and it and
    its Git folder must name each other.
    """
    if not isinstance(name, str) or _LANE_NAME.fullmatch(name) is None:
        raise LaneArchiveRefused("A lane is given by the name of its folder in .scratch/worktrees, "
                                 "not by a path: " + _shown(name))
    common = _common_dir(repo)
    primary = common.parent
    records = _worktree_records(primary)
    if not records or records[0].get("worktree") != str(primary) or "bare" in records[0]:
        raise LaneArchiveRefused(f"{_shown(str(primary))} is not the main checkout of this repository")
    lanes = primary / ".scratch" / "worktrees"
    lane = lanes / name
    shown = _shown(name)
    if not os.path.lexists(lane):
        raise LaneArchiveRefused(f"There is no lane folder {shown} in {_shown(str(lanes))}")
    if not stat.S_ISDIR(lane.lstat().st_mode) or lane.resolve(strict=True) != lane:
        raise LaneArchiveRefused(f"The lane {shown} is no plain folder")
    gitfile = lane / ".git"
    if not os.path.lexists(gitfile) or not stat.S_ISREG(gitfile.lstat().st_mode):
        raise LaneArchiveRefused(f"The folder {shown} is no registered worktree of this repository: it has no .git file")
    admin = _named_path(fleet.read_plain(gitfile), lane, b"gitdir: ")
    if admin is None or admin.parent != common / "worktrees" or not os.path.lexists(admin):
        raise LaneArchiveRefused(f"The .git file of the lane {shown} names no Git folder of this repository")
    fleet.plain_directory(admin)
    named = _named_path(fleet.read_plain(admin / "gitdir"), admin) if os.path.lexists(admin / "gitdir") else None
    if named != gitfile:
        raise LaneArchiveRefused(f"The Git folder of the lane {shown} names another place: {_shown(str(named))}")
    if not any(record.get("worktree") == str(lane) for record in records[1:]):
        raise LaneArchiveRefused(f"The folder {shown} is no registered worktree of this repository")
    if (fleet.line(_archive_git(lane, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout) != str(common)
            or fleet.line(_archive_git(lane, "rev-parse", "--absolute-git-dir").stdout) != str(admin)
            or fleet.line(_archive_git(lane, "rev-parse", "--show-toplevel").stdout) != str(lane)):
        raise LaneArchiveRefused(f"Git, asked in the lane {shown}, names another repository or Git folder")
    object_format = fleet.line(_archive_git(common, "rev-parse", "--show-object-format", git_dir=common).stdout)
    if object_format not in _OBJECT_ID_LENGTH:
        raise LaneArchiveRefused("The repository has the unknown object format " + _shown(object_format))
    return dict(name=name, primary=primary, common=common, path=lane, git_folder=admin,
                object_format=object_format)


def _whole_history(common: Path, object_format: str, *, commit: str | None = None) -> dict:
    """The origin/dev commit and D, the set of the objects in its history.

    Refused when the repository is shallow, because Git's list of the history
    stops at the cut without an error; when Git lacks the commit; and when
    Git's list of the objects of its history ends with an error, as it does
    for a missing old blob, tree or commit (with the commit-graph switched
    off, as the safe Git environment has it) and in a partial clone. Whether
    the content of each object is undamaged stays the business of git fsck.
    """
    shallow = _archive_git(common, "rev-parse", "--is-shallow-repository", git_dir=common)
    if fleet.line(shallow.stdout) != "false":
        raise LaneArchiveRefused("The repository is shallow: Git's list of the history of origin/dev "
                                 "stops at the cut without an error, so that history cannot be shown whole")
    if commit is None:
        found = _archive_git(common, "rev-parse", "--verify", "--quiet", LANE_ARCHIVE_BASE_REF + "^{commit}",
                             git_dir=common, allowed=None)
        commit = fleet.line(found.stdout)
        if found.returncode or not _is_object_id(commit, object_format):
            raise LaneArchiveRefused("The repository has no origin/dev commit")
    else:
        found = _archive_git(common, "rev-parse", "--verify", "--quiet", str(commit) + "^{commit}",
                             git_dir=common, allowed=None)
        if found.returncode or not _is_object_id(commit, object_format) or fleet.line(found.stdout) != commit:
            raise LaneArchiveRefused(f"Git does not have the origin/dev commit {commit} that the archive counts on")
    listing = _archive_git(common, "rev-list", "--objects", "--no-object-names", "--stdin",
                           stdin=(commit + "\n").encode("ascii"), git_dir=common, allowed=None)
    if listing.returncode:
        raise LaneArchiveRefused(f"The history of the origin/dev commit {commit} is not whole in this repository: "
                                 f"Git's list of its objects ends with exit code {listing.returncode}")
    return dict(commit=commit, objects=frozenset(listing.stdout.decode("ascii").split()))


def _lane_head(lane: dict) -> dict:
    """The branch that the lane's HEAD names, if it names one, and the commit that it stands for."""
    branch = _archive_git(lane["path"], "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1))
    commit = _archive_git(lane["path"], "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=None)
    value = fleet.line(commit.stdout)
    if commit.returncode or not _is_object_id(value, lane["object_format"]):
        raise LaneArchiveRefused(f"The HEAD of the lane {_shown(lane['name'])} stands for no commit")
    return dict(branch=fleet.line(branch.stdout) if branch.returncode == 0 else None, commit=value)


def _lines(data: bytes) -> list[bytes]:
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _reflog_roots(data: bytes, object_format: str) -> list[tuple[str, str]]:
    """Both object ids of each line of the reflog of HEAD."""
    n = _OBJECT_ID_LENGTH[object_format]
    pattern = re.compile(rb"([0-9a-f]{%d}) ([0-9a-f]{%d}) " % (n, n))
    roots = []
    for number, line in enumerate(_lines(data), 1):
        match = pattern.match(line)
        if match is None:
            raise fleet.Hold(f"Line {number} of the reflog of HEAD names no objects")
        roots += [(oid.decode("ascii"), f"line {number} of the reflog of HEAD")
                  for oid in match.groups() if oid.strip(b"0")]
    return roots


def _orig_head_roots(data: bytes, object_format: str) -> list[tuple[str, str]]:
    match = re.fullmatch(rb"([0-9a-f]{%d})\n?" % _OBJECT_ID_LENGTH[object_format], data)
    if match is None:
        raise fleet.Hold("ORIG_HEAD names no object")
    return [(match[1].decode("ascii"), "ORIG_HEAD")] if match[1].strip(b"0") else []


def _fetch_head_roots(data: bytes, object_format: str) -> list[tuple[str, str]]:
    pattern = re.compile(rb"([0-9a-f]{%d})\t" % _OBJECT_ID_LENGTH[object_format])
    roots = []
    for number, line in enumerate(_lines(data), 1):
        match = pattern.match(line)
        if match is None:
            raise fleet.Hold(f"Line {number} of FETCH_HEAD names no object")
        roots.append((match[1].decode("ascii"), f"line {number} of FETCH_HEAD"))
    return roots


def _index_varint(data: bytes, position: int) -> tuple[int, int]:
    byte = data[position]
    position += 1
    value = byte & 0x7F
    while byte & 0x80:
        byte = data[position]
        position += 1
        value = ((value + 1) << 7) | (byte & 0x7F)
    return value, position


def _cache_tree_roots(data: bytes, size: int) -> list[tuple[str, str]]:
    roots, position = [], 0
    while position < len(data):
        end = data.index(b"\0", position)
        space = data.index(b" ", end + 1)
        newline = data.index(b"\n", space + 1)
        entries = int(data[end + 1:space])
        int(data[space + 1:newline])
        position = newline + 1
        if entries >= 0:
            oid = data[position:position + size]
            if len(oid) != size:
                raise fleet.Hold("The trees that the index caches are unreadable")
            roots.append((oid.hex(), "a tree that the index caches"))
            position += size
    return roots


def _resolve_undo_roots(data: bytes, size: int) -> list[tuple[str, str]]:
    roots, position = [], 0
    while position < len(data):
        end = data.index(b"\0", position)
        path = os.fsdecode(data[position:end])
        position = end + 1
        modes = []
        for _ in range(3):
            end = data.index(b"\0", position)
            modes.append(int(data[position:end], 8))
            position = end + 1
        for stage, mode in enumerate(modes, 1):
            if not mode:
                continue
            oid = data[position:position + size]
            if len(oid) != size:
                raise fleet.Hold("The settled conflicts that the index keeps are unreadable")
            position += size
            # Git's rev-list counts only regular-file versions (S_ISREG) of a settled conflict.
            if mode & 0o170000 == 0o100000:
                roots.append((oid.hex(), f"version {stage} of the settled conflict {_shown(path)} in the index"))
    return roots


def _index_roots(data: bytes, object_format: str) -> list[tuple[str, str]]:
    """Every object that Git's rev-list counts to an index (--indexed-objects).

    Its entries except gitlinks, the trees that it caches and the
    regular-file versions of a settled conflict that it keeps. Index format
    versions 2, 3 and 4; an extension that Git requires and this reader does
    not know, a split index among them, is refused.
    """
    size = _OBJECT_ID_LENGTH[object_format] // 2
    try:
        if len(data) < 12 + size or data[:4] != b"DIRC":
            raise fleet.Hold("The index is unreadable")
        body, trailer = data[:-size], data[-size:]
        if trailer != bytes(size) and hashlib.new(object_format, body).digest() != trailer:
            raise fleet.Hold("The index does not have its own checksum")
        version, count = int.from_bytes(body[4:8], "big"), int.from_bytes(body[8:12], "big")
        if version not in (2, 3, 4):
            raise fleet.Hold(f"The index has the version {version}, which this command cannot read")
        roots, position, previous = [], 12, b""
        for _ in range(count):
            start = position
            fixed = start + 40 + size + 2
            if fixed > len(body):
                raise fleet.Hold("The index is unreadable")
            mode = int.from_bytes(body[start + 24:start + 28], "big")
            oid = body[start + 40:start + 40 + size].hex()
            flags = int.from_bytes(body[fixed - 2:fixed], "big")
            position = fixed
            if flags & 0x4000:
                if version < 3:
                    raise fleet.Hold("The index is unreadable")
                position += 2
            if version == 4:
                strip, position = _index_varint(body, position)
                end = body.index(b"\0", position)
                if strip > len(previous):
                    raise fleet.Hold("The index is unreadable")
                name = previous[:len(previous) - strip] + body[position:end]
                position = end + 1
            else:
                end = body.index(b"\0", position)
                name = body[position:end]
                position = start + ((end - start + 8) & ~7)
            previous = name
            if mode & 0o170000 != 0o160000:
                roots.append((oid, "the index entry " + _shown(os.fsdecode(name))))
        while position < len(body):
            signature = body[position:position + 4]
            length = int.from_bytes(body[position + 4:position + 8], "big")
            extension = body[position + 8:position + 8 + length]
            if len(signature) != 4 or len(extension) != length:
                raise fleet.Hold("The index is unreadable")
            if signature == b"TREE":
                roots += _cache_tree_roots(extension, size)
            elif signature == b"REUC":
                roots += _resolve_undo_roots(extension, size)
            elif not 0x41 <= signature[0] <= 0x5A and signature != b"sdir":
                raise fleet.Hold("The index uses the extension " + _shown(signature.decode("latin-1"))
                                 + ", which this command cannot read")
            position += 8 + length
        return roots
    except (ValueError, IndexError) as exc:
        raise fleet.Hold("The index is unreadable") from exc


def _git_folder_roots(contents: dict, object_format: str) -> list[tuple[str, str]]:
    """What the lane names through its Git folder: the reflog of HEAD, ORIG_HEAD, FETCH_HEAD, the index."""
    roots = []
    for rel, reader in (("logs/HEAD", _reflog_roots), ("ORIG_HEAD", _orig_head_roots),
                        ("FETCH_HEAD", _fetch_head_roots), ("index", _index_roots)):
        if rel in contents:
            roots += reader(contents[rel], object_format)
    return roots


class _ObjectReader:
    """Read objects through one `git cat-file --batch` of a repository."""

    def __init__(self, git_dir: Path):
        self.process = subprocess.Popen(["git", "--git-dir", str(git_dir), "cat-file", "--batch"],
                                        cwd=git_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()

    def read(self, oid: str) -> tuple[str, bytes] | None:
        self.process.stdin.write(oid.encode("ascii") + b"\n")
        self.process.stdin.flush()
        header = self.process.stdout.readline()
        if header == oid.encode("ascii") + b" missing\n":
            return None
        parts = header.split()
        if len(parts) != 3 or parts[0] != oid.encode("ascii") or not parts[2].isdigit():
            raise fleet.Hold(f"Git's object reader gave no answer for {oid}")
        size = int(parts[2])
        data = self.process.stdout.read(size)
        if len(data) != size or self.process.stdout.read(1) != b"\n":
            raise fleet.Hold(f"Git's object reader ended inside {oid}")
        return parts[1].decode("ascii"), data


def _missing_objects(common: Path, roots: list[tuple[str, str]]) -> list[tuple[str, str]]:
    if not roots:
        return []
    answer = _archive_git(common, "cat-file", "--batch-check",
                          stdin="".join(oid + "\n" for oid, _ in roots).encode("ascii"), git_dir=common)
    lines = _lines(answer.stdout)
    if len(lines) != len(roots):
        raise fleet.Hold("Git's object check gave no answer for each object")
    return [root for root, line in zip(roots, lines) if line.endswith(b" missing")]


def lane_archive_content(lane: dict, base: dict, *, reason: str, made_at: str) -> dict:
    """The first reading: what an archive of the lane holds.

    The lane's folder and its Git folder with their refused-content checks,
    HEAD, and the objects that the lane names through HEAD, the reflog of
    HEAD, ORIG_HEAD, FETCH_HEAD and the index (Git's rev-list with
    --indexed-objects), with all that these reach, less D. The contents
    stored are those of the lane's files that D does not hold, and every file
    of the Git folder. The command's writer and proof use what this returns;
    nothing here writes.
    """
    object_format = lane["object_format"]
    lane_entries, _ = _scan_folder(lane["path"], role="lane", object_format=object_format)
    git_entries, git_contents = _scan_folder(lane["git_folder"], role="git-folder",
                                             object_format=object_format, keep_contents=True)
    head = _lane_head(lane)
    roots = [(head["commit"], "HEAD")] + _git_folder_roots(
        {rel: data for rel, data in git_contents.items() if rel != "index"}, object_format)
    missing = _missing_objects(lane["common"], roots)
    if missing:
        raise LaneArchiveRefused(f"Git lacks the object {missing[0][0]} that {missing[0][1]} names")
    seen = set()
    revisions = [oid for oid, _ in roots if not (oid in seen or seen.add(oid))]
    listing = _archive_git(lane["path"], "rev-list", "--objects", "--no-object-names", "--single-worktree",
                           "--indexed-objects", "--stdin",
                           stdin="".join(r + "\n" for r in [*revisions, "^" + base["commit"]]).encode("ascii"),
                           allowed=None)
    if listing.returncode:
        index_roots = _index_roots(git_contents["index"], object_format) if "index" in git_contents else []
        missing = _missing_objects(lane["common"], index_roots)
        if missing:
            raise LaneArchiveRefused(f"Git lacks the object {missing[0][0]} that {missing[0][1]} names")
        raise LaneArchiveRefused("Git lacks an object that the lane's HEAD, reflog, ORIG_HEAD, FETCH_HEAD or "
                                 f"index reaches (rev-list exit {listing.returncode})")
    objects = sorted(set(listing.stdout.decode("ascii").split()) - base["objects"])
    stored = {}
    for rel, entry in sorted(lane_entries.items()):
        if entry["kind"] == "file" and entry["oid"] not in base["objects"]:
            stored.setdefault(entry["oid"], rel)
    git_stored = {entry["oid"]: git_contents[rel] for rel, entry in git_entries.items() if entry["kind"] == "file"}
    return dict(lane=lane["name"], reason=reason, made_at=made_at, object_format=object_format, head=head,
                base=dict(ref=LANE_ARCHIVE_BASE_REF, commit=base["commit"]),
                lane_entries=lane_entries, git_entries=git_entries, git_contents=git_stored,
                objects=objects, stored=stored)


def _write_pack(common: Path, objects: list[str], path: Path) -> str:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        process = subprocess.run(["git", "--git-dir", str(common), "pack-objects", "--stdout", "-q"],
                                 cwd=common, input="".join(o + "\n" for o in objects).encode("ascii"),
                                 stdout=stream, stderr=subprocess.DEVNULL, timeout=600)
        if process.returncode:
            raise fleet.Hold(f"Git pack-objects failed (exit {process.returncode})")
        stream.flush()
        os.fsync(stream.fileno())
    return fleet.file_hash(path)


def write_lane_archive(folder: Path, content: dict, lane: dict) -> dict:
    """Write an archive into folder and flush it to disk.

    folder is the empty folder with a temporary name that the caller has
    made itself (_make_temporary). The stored contents are taken from the
    lane once more and must still have the blob id of the first reading.
    Returns the archive's name of its own and the sha256 of its lane list,
    which the proof compares.
    """
    object_format = content["object_format"]
    fleet.plain_directory(folder)
    if os.listdir(folder):
        raise fleet.Hold(f"The temporary folder {_shown(folder.name)} is not empty")
    store = folder / LANE_CONTENTS
    fleet.new_directory(store)
    for oid, rel in sorted(content["stored"].items()):
        data = _read_regular(lane["path"] / rel)
        if _blob_id(data, object_format) != oid:
            raise fleet.Hold(f"The entry {_shown(rel)} changed after the lane was read")
        fleet.write_new(store / oid, data)
    git_store = folder / GIT_FOLDER_CONTENTS
    fleet.new_directory(git_store)
    for oid, data in sorted(content["git_contents"].items()):
        fleet.write_new(git_store / oid, data)
    pack_sha256 = _write_pack(lane["common"], content["objects"], folder / LANE_PACK)
    git_list = fleet.encoded(dict(schema_version=LANE_ARCHIVE_SCHEMA, kind="rcx-lane-git-folder-list",
                                  entries=content["git_entries"]))
    fleet.write_new(folder / GIT_FOLDER_LIST, git_list)
    lane_list = fleet.encoded(dict(
        schema_version=LANE_ARCHIVE_SCHEMA, kind="rcx-lane-archive", owner=OWNER, lane=content["lane"],
        lane_path=str(lane["path"]), git_folder=str(lane["git_folder"]), common_dir=str(lane["common"]),
        reason=content["reason"], made_at=content["made_at"], object_format=object_format,
        head=content["head"], base=content["base"], entries=content["lane_entries"],
        git_folder_list_sha256=fleet.digest(git_list), pack_sha256=pack_sha256, limit=LANE_ARCHIVE_LIMIT))
    fleet.write_new(folder / LANE_LIST, lane_list)
    fleet.sync_directory(folder)
    lane_list_sha256 = fleet.digest(lane_list)
    return dict(name=f"{content['lane']}+{content['made_at']}+{lane_list_sha256}",
                lane_list_sha256=lane_list_sha256)


def _check_entries(entries: object, object_format: str, what: str) -> None:
    """A list's entries must have a shape that a rebuild can follow and that stays inside its folder."""
    if type(entries) is not dict or type(entries.get(".")) is not dict or entries["."].get("kind") != "folder":
        raise fleet.Hold(f"{what} has no top folder")
    for rel, entry in entries.items():
        parts = rel.split("/") if isinstance(rel, str) else [""]
        if rel != "." and (any(p in ("", ".", "..") for p in parts) or "\0" in rel
                           or entries.get("/".join(parts[:-1]) or ".", {}).get("kind") != "folder"):
            raise fleet.Hold(f"{what} has the entry {_shown(rel)}, which a rebuild cannot follow")
        kind = entry.get("kind") if type(entry) is dict else None
        keys = {"folder": {"kind", "mode"}, "link": {"kind", "mode", "target"},
                "file": {"kind", "mode", "size", "sha256", "oid", "mtime_ns"}}.get(kind)
        if (keys is None or set(entry) != keys or type(entry["mode"]) is not int or not 0 <= entry["mode"] <= 0o7777
                or (kind == "link" and not isinstance(entry["target"], str))
                or (kind == "file" and (type(entry["size"]) is not int or entry["size"] < 0
                                        or type(entry["mtime_ns"]) is not int
                                        or not _is_object_id(entry["oid"], object_format)
                                        or not _is_object_id(entry["sha256"], "sha256")))):
            raise fleet.Hold(f"{what} has the entry {_shown(rel)} in a form that this command cannot read")


def read_lane_archive_lists(folder: Path, lane_list_sha256: str) -> dict:
    """The first check of the proof: the two lists and the pack against their hashes.

    The lane list must have the sha256 that names it; the lane list names the
    sha256 of the Git folder's list and of the pack.
    """
    fleet.plain_directory(folder)
    unexpected = sorted({p.name for p in folder.iterdir()}
                        - {LANE_LIST, GIT_FOLDER_LIST, LANE_PACK, LANE_CONTENTS, GIT_FOLDER_CONTENTS})
    if unexpected:
        raise fleet.Hold("The archive holds an entry of no archive part: " + _shown(unexpected[0]))
    raw = fleet.read_plain(folder / LANE_LIST)
    if fleet.digest(raw) != lane_list_sha256:
        raise fleet.Hold("The lane list does not have the hash that names it")
    lane = json.loads(raw)
    if (type(lane) is not dict or lane.get("schema_version") != LANE_ARCHIVE_SCHEMA
            or lane.get("kind") != "rcx-lane-archive" or lane.get("object_format") not in _OBJECT_ID_LENGTH
            or type(lane.get("head")) is not dict or type(lane.get("base")) is not dict):
        raise fleet.Hold("The lane list is no lane archive list that this command can read")
    git_raw = fleet.read_plain(folder / GIT_FOLDER_LIST)
    if fleet.digest(git_raw) != lane.get("git_folder_list_sha256"):
        raise fleet.Hold("The list of the Git folder does not have the hash that the lane list names")
    git_list = json.loads(git_raw)
    if type(git_list) is not dict or git_list.get("kind") != "rcx-lane-git-folder-list":
        raise fleet.Hold("The list of the Git folder is no list that this command can read")
    if fleet.file_hash(folder / LANE_PACK) != lane.get("pack_sha256"):
        raise fleet.Hold("The pack does not have the hash that the lane list names")
    _check_entries(lane.get("entries"), lane["object_format"], "The lane list")
    _check_entries(git_list.get("entries"), lane["object_format"], "The list of the Git folder")
    if not _is_object_id(lane["head"].get("commit"), lane["object_format"]) \
            or not _is_object_id(lane["base"].get("commit"), lane["object_format"]):
        raise fleet.Hold("The lane list names no HEAD commit or no origin/dev commit")
    return dict(lane=lane, git=git_list, lane_raw=raw, git_raw=git_raw)


def _store_names(folder: Path, object_format: str) -> set[str]:
    fleet.plain_directory(folder)
    names = set()
    for entry in os.scandir(folder):
        if not _is_object_id(entry.name, object_format) or not entry.is_file(follow_symlinks=False):
            raise fleet.Hold(f"The archive store {folder.name} holds an entry that is no content: {_shown(entry.name)}")
        names.add(entry.name)
    return names


def _materialize(root: Path, entries: dict, content, rename: dict) -> None:
    """Create a folder's entries; parents before children, folder modes last."""
    order = sorted(entries, key=lambda rel: (-1 if rel == "." else rel.count("/"), rel))
    os.mkdir(root, 0o700)
    for rel in order[1:]:
        entry, path = entries[rel], root / rename.get(rel, rel)
        if entry["kind"] == "folder":
            os.mkdir(path, 0o700)
        elif entry["kind"] == "link":
            os.symlink(entry["target"], path)
            if os.chmod in os.supports_follow_symlinks:
                os.chmod(path, entry["mode"], follow_symlinks=False)
        else:
            data = content(rel, entry)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            os.chmod(path, entry["mode"])
            os.utime(path, ns=(entry["mtime_ns"], entry["mtime_ns"]))
    for rel in reversed(order):
        if entries[rel]["kind"] == "folder":
            os.chmod(root / rename.get(rel, rel) if rel != "." else root, entries[rel]["mode"])


def rebuild_lane(archive: Path, lists: dict, target: Path, base: dict, *, common: Path,
                 git_file: str = ".git") -> dict:
    """Rebuild an archive into an existing empty folder; the proof and RESTORE share it.

    target receives the lane's files (lane/), its Git folder (git-folder/),
    the pack and the two lists. A file's content comes from the archive or,
    when D holds it, from Git, and from nowhere else; the Git folder's files
    come from the archive only. A stored content that D holds, or that no
    entry of the lane's list has, is in excess. The lane's .git file is
    written as git_file. Then the copies of the lists and the pack are
    compared with their hashes and the rebuilt folders with the lists; they
    pass the checks for refused content as the lane has passed them, because
    an entry can get an access list, an extended attribute or a flag from the
    folder in which it is made, and the lists do not show that.
    """
    lane, git_list = lists["lane"], lists["git"]
    object_format = lane["object_format"]
    history = base["objects"]
    lane_entries, git_entries = lane["entries"], git_list["entries"]
    lane_oids = {e["oid"] for e in lane_entries.values() if e["kind"] == "file"}
    git_oids = {e["oid"] for e in git_entries.values() if e["kind"] == "file"}
    for oid in sorted(_store_names(archive / LANE_CONTENTS, object_format)):
        if oid in history:
            raise fleet.Hold(f"The archive stores the content {oid} in excess: the history of origin/dev holds it")
        if oid not in lane_oids:
            raise fleet.Hold(f"The archive stores the content {oid} in excess: no entry of the lane's list has it")
    for oid in sorted(_store_names(archive / GIT_FOLDER_CONTENTS, object_format)):
        if oid not in git_oids:
            raise fleet.Hold(f"The archive stores the content {oid} in excess: no entry of the Git folder's list has it")
    fleet.write_new(target / LANE_LIST, lists["lane_raw"])
    fleet.write_new(target / GIT_FOLDER_LIST, lists["git_raw"])
    with (archive / LANE_PACK).open("rb") as source, (target / LANE_PACK).open("xb") as copy:
        shutil.copyfileobj(source, copy)
    if (fleet.digest(fleet.read_plain(target / LANE_LIST)) != fleet.digest(lists["lane_raw"])
            or fleet.digest(fleet.read_plain(target / GIT_FOLDER_LIST)) != lane["git_folder_list_sha256"]
            or fleet.file_hash(target / LANE_PACK) != lane["pack_sha256"]):
        raise fleet.Hold("A copy of a list or of the pack does not have its hash")

    def fitting(rel: str, entry: dict, data: bytes | None, what: str) -> bytes:
        if (data is None or len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]
                or _blob_id(data, object_format) != entry["oid"]):
            raise fleet.Hold(f"The entry {_shown(rel)} of {what} does not fit its list: its content is "
                             + ("missing" if data is None else "another one"))
        return data

    with ExitStack() as stack:
        reader = None

        def lane_content(rel: str, entry: dict) -> bytes:
            nonlocal reader
            if entry["oid"] in history:
                if reader is None:
                    reader = stack.enter_context(_ObjectReader(common))
                found = reader.read(entry["oid"])
                return fitting(rel, entry, found[1] if found and found[0] == "blob" else None, "the lane")
            path = archive / LANE_CONTENTS / entry["oid"]
            if not os.path.lexists(path):
                raise fleet.Hold(f"The content of the entry {_shown(rel)} is missing: neither the archive nor "
                                 "the history of origin/dev holds it")
            return fitting(rel, entry, _read_regular(path), "the lane")

        def git_content(rel: str, entry: dict) -> bytes:
            path = archive / GIT_FOLDER_CONTENTS / entry["oid"]
            if not os.path.lexists(path):
                raise fleet.Hold(f"The content of the entry {_shown(rel)} of the Git folder is missing from the archive")
            return fitting(rel, entry, _read_regular(path), "the Git folder")

        rename = {".git": git_file} if ".git" in lane_entries else {}
        _materialize(target / RESTORED_LANE, lane_entries, lane_content, rename)
        _materialize(target / RESTORED_GIT_FOLDER, git_entries, git_content, {})
    lane_seen, _ = _scan_folder(target / RESTORED_LANE, role="lane", object_format=object_format, copy=True)
    _compare_entries({rename.get(rel, rel): e for rel, e in lane_entries.items()}, lane_seen,
                     what="The rebuilt lane does not fit the lane's list", left="the list", right="the rebuilt copy")
    git_seen, git_contents = _scan_folder(target / RESTORED_GIT_FOLDER, role="git-folder",
                                          object_format=object_format, keep_contents=True, copy=True)
    _compare_entries(git_entries, git_seen, what="The rebuilt Git folder does not fit its list",
                     left="the list", right="the rebuilt copy")
    return dict(lane=lane_seen, git_folder=git_seen, git_contents=git_contents)


def _object_links(kind: str, data: bytes, object_format: str) -> list[str]:
    """The objects that one object names, as Git's reachability follows them."""
    size = _OBJECT_ID_LENGTH[object_format] // 2
    links = []
    if kind == "blob":
        return links
    if kind == "tree":
        position = 0
        while position < len(data):
            space = data.index(b" ", position)
            end = data.index(b"\0", space)
            oid = data[end + 1:end + 1 + size]
            if len(oid) != size:
                raise fleet.Hold("A tree in the pack is unreadable")
            if data[position:space] != b"160000":
                links.append(oid.hex())
            position = end + 1 + size
        return links
    if kind not in ("commit", "tag"):
        raise fleet.Hold("An object in the pack has the unknown type " + _shown(kind))
    for line in data.split(b"\n\n", 1)[0].split(b"\n"):
        key, _, value = line.partition(b" ")
        if key in ((b"tree", b"parent") if kind == "commit" else (b"object",)):
            value = value.decode("ascii")
            if not _is_object_id(value, object_format):
                raise fleet.Hold(f"A {kind} in the pack names no object id")
            links.append(value)
    return links


def verify_lane_objects(folder: Path, lists: dict, base: dict, rebuilt: dict) -> dict:
    """The third part of the proof, shared with RESTORE.

    Git takes the pack into an empty repository with no other source of
    objects and checks every object in it. The walk starts from each object
    that the lane names, read from the rebuilt Git folder and from the list
    (HEAD), goes on to all that it reaches and stops at each object of D. An
    object met that is neither in the pack nor in D is missing; an object of
    the pack that is never met, or that D holds, is in excess.
    """
    lane = lists["lane"]
    object_format = lane["object_format"]
    history = base["objects"]
    check, made = folder / ".objects-check.git", []
    try:
        _make_temporary(check, made)
        _archive_git(folder, "init", "--bare", "-q", "--object-format=" + object_format, str(check))
        with (folder / LANE_PACK).open("rb") as pack:
            process = subprocess.run(["git", "--git-dir", str(check), "index-pack", "--stdin", "--fsck-objects"],
                                     cwd=check, stdin=pack, capture_output=True, timeout=600)
        if process.returncode:
            raise fleet.Hold(f"Git does not take the pack: an object in it is damaged or lacks its base "
                             f"(index-pack exit {process.returncode})")
        listed = _archive_git(check, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)",
                              git_dir=check).stdout.decode("ascii").split()
        in_pack = set(listed)
        for oid in sorted(in_pack & history):
            raise fleet.Hold(f"The pack holds the object {oid} in excess: the history of origin/dev holds it")
        roots = [(lane["head"]["commit"], "HEAD")] + _git_folder_roots(rebuilt["git_contents"], object_format)
        met = set()
        with _ObjectReader(check) as reader:
            pending = list(reversed(roots))
            while pending:
                oid, origin = pending.pop()
                if oid in history or oid in met:
                    continue
                if oid not in in_pack:
                    raise fleet.Hold(f"The object {oid}, which {origin} names, is missing: neither the pack nor "
                                     "the history of origin/dev holds it")
                met.add(oid)
                found = reader.read(oid)
                if found is None:
                    raise fleet.Hold(f"Git cannot read the object {oid} of the pack")
                kind, data = found
                pending += [(link, f"the {kind} {oid}") for link in reversed(_object_links(kind, data, object_format))]
        for oid in sorted(in_pack - met):
            raise fleet.Hold(f"The pack holds the object {oid} in excess: nothing that the lane names reaches it")
        return dict(pack_objects=len(in_pack))
    finally:
        if made:
            shutil.rmtree(check)


def prove_lane_archive(folder: Path, written: dict, lane: dict, base: dict, rebuild: Path) -> dict:
    """Prove a written archive before it gets its name of its own.

    First, what the archive gives back: its lists and pack against their
    hashes, then a rebuild into the empty folder rebuild, compared with the
    lists. Second, whether this is the whole lane: the lane's folder and its
    Git folder are read once more from their tops, with the refused-content
    checks and without the lists, and compared with the rebuilt folders; and
    Git is asked once more for HEAD's branch and commit. Third, the objects:
    verify_lane_objects. Any misfit raises an error that names it.
    """
    lists = read_lane_archive_lists(folder, written["lane_list_sha256"])
    rebuilt = rebuild_lane(folder, lists, rebuild, base, common=lane["common"])
    object_format = lane["object_format"]
    lane_now, _ = _scan_folder(lane["path"], role="lane", object_format=object_format)
    _compare_entries(rebuilt["lane"], lane_now, what="The lane does not fit its archive",
                     left="the rebuilt copy", right="the lane")
    git_now, _ = _scan_folder(lane["git_folder"], role="git-folder", object_format=object_format)
    _compare_entries(rebuilt["git_folder"], git_now, what="The lane's Git folder does not fit its archive",
                     left="the rebuilt copy", right="the lane's Git folder")
    head = _lane_head(lane)
    if head != lists["lane"]["head"]:
        raise fleet.Hold(f"HEAD does not fit the archive: Git says branch {_shown(head['branch'])} at "
                         f"{head['commit']}, the lane list says branch {_shown(lists['lane']['head'].get('branch'))} "
                         f"at {lists['lane']['head'].get('commit')}")
    return verify_lane_objects(rebuild, lists, base, rebuilt)


def rename_no_replace(source: Path, target: Path) -> None:
    """Give source the name target, never replacing anything that stands there.

    An ordinary rename replaces an empty folder; this one raises
    FileExistsError for anything at target, an empty folder and a link to
    nothing included (RENAME_EXCL on macOS, RENAME_NOREPLACE on Linux).
    """
    import ctypes
    libc = _libc()
    if sys.platform == "darwin":
        call = libc.renamex_np
        call.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        call.restype = ctypes.c_int
        result = call(os.fsencode(source), os.fsencode(target), 0x00000004)  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        call = libc.renameat2
        call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        call.restype = ctypes.c_int
        result = call(-100, os.fsencode(source), -100, os.fsencode(target), 0x00000001)  # RENAME_NOREPLACE
    else:
        raise fleet.Hold("A rename that never replaces anything is unavailable on this platform")
    if result != 0:
        number = ctypes.get_errno()
        if number in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError(number, os.strerror(number), str(target))
        raise OSError(number, os.strerror(number), str(source))


def _make_temporary(path: Path, made: list) -> None:
    """Make a temporary folder of this call and add it to made, the folders that the call may take away.

    A call takes away only what it has made itself: when anything has the
    name already, the call ends with an error, and that thing stays as it is.
    As fleet.new_directory does, it makes the folder only in a plain folder
    and flushes that folder to disk, once the new folder is in made.
    """
    fleet.plain_directory(path.parent)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        raise fleet.Hold(f"Something that this call has not made has the temporary name {_shown(path.name)}; "
                         "it stays as it is") from None
    made.append(path)
    fleet.sync_directory(path.parent)


def _remove_temporaries(paths) -> list[str]:
    """Take away temporary folders that the call has made; name each entry that the system does not let go.

    shutil.rmtree reports through onexc from Python 3.12 on. Python 3.10
    and 3.11, which pyproject.toml allows, know only onerror, which hands
    the exception over inside a tuple; it is used where onexc is unknown.
    """
    import inspect
    try:
        argument = "onexc" if "onexc" in inspect.signature(shutil.rmtree).parameters else "onerror"
    except (TypeError, ValueError):
        argument = "onerror"
    left = []
    for path in paths:
        if not os.path.lexists(path):
            continue
        failures = []

        def note(_function, name, error, failures=failures):
            exception = error if isinstance(error, BaseException) else error[1]
            failures.append(f"{name}: {exception.__class__.__name__}")

        shutil.rmtree(path, **{argument: note})
        if os.path.lexists(path) and not failures:
            failures.append(str(path))
        left += failures
    return left


def _archive_stamp(ns: int) -> str:
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime(ns // 10 ** 9)) + ".%06dZ" % (ns // 1000 % 10 ** 6)


def _archive_summary(content: dict) -> dict:
    entries = content["lane_entries"]
    return dict(lane=content["lane"], reason=content["reason"], head=content["head"], base=content["base"],
                lane_entries=len(entries), git_folder_entries=len(content["git_entries"]),
                stored_contents=len(content["stored"]),
                stored_bytes=sum(entries[rel]["size"] for rel in content["stored"].values()),
                pack_objects=len(content["objects"]))


def archive_lane(repo: Path, name: str, *, reason: str, dry_run: bool = False) -> dict:
    """Make a proven archive of the lane .scratch/worktrees/<name>; only read the lane.

    The archive is written into rcx_lane_archives under the common Git folder
    with a temporary name and gets its name of its own (lane, time and the
    sha256 of its lane list) only after prove_lane_archive, by a rename that
    never replaces anything, as the last step. A refusal writes nothing; an
    error takes away the temporary folders that the call has made, and a
    temporary name that something else has already ends the call with an
    error. A dry run makes every check of the first reading, returns what
    the archive would hold and changes nothing; the rebuild, the second
    reading and the check of the objects belong to a real call only.
    """
    stamp = _archive_stamp(time.time_ns())
    with fleet.safe_git_environment():
        try:
            if not isinstance(reason, str) or not reason.strip():
                raise LaneArchiveRefused("An archive keeps the reason in words; none was given")
            lane = _locate_lane(repo, name)
            base = _whole_history(lane["common"], lane["object_format"])
            content = lane_archive_content(lane, base, reason=reason, made_at=stamp)
        except LaneArchiveRefused:
            raise
        except _ARCHIVE_ERRORS as exc:
            raise LaneArchiveRefused(str(exc)) from exc
        summary = _archive_summary(content)
        if dry_run:
            return dict(state="DRY_RUN", owner=OWNER, archive=None, stored_files=sorted(
                rel for rel, e in content["lane_entries"].items()
                if e["kind"] == "file" and e["oid"] in content["stored"]),
                objects=content["objects"], limit=LANE_ARCHIVE_LIMIT,
                note=("A dry run has made every check of the first reading and changed nothing; the rebuild, "
                      "the second reading and the check of the objects belong to a real call only."), **summary)
        archives = lane["common"] / LANE_ARCHIVES
        created, made = None, []
        try:
            if not os.path.lexists(archives):
                try:
                    fleet.new_directory(archives)
                    created = archives
                except FileExistsError:
                    pass
            fleet.plain_directory(archives)
            token = secrets.token_hex(8)
            temporary = archives / f".tmp-{name}+{stamp}-{token}"
            rebuild = archives / f".rebuild-{name}+{stamp}-{token}"
            _make_temporary(temporary, made)
            written = write_lane_archive(temporary, content, lane)
            _make_temporary(rebuild, made)
            proven = prove_lane_archive(temporary, written, lane, base, rebuild)
            if _remove_temporaries([rebuild]):
                raise fleet.Hold("The rebuilt copy of the proof could not be taken away")
            # Gone now: whatever takes this name later is not this call's to take away.
            made.remove(rebuild)
            final = archives / written["name"]
            try:
                rename_no_replace(temporary, final)
            except FileExistsError:
                raise fleet.Hold(f"An archive named {_shown(written['name'])} exists already; "
                                 "it stays as it is") from None
        except Exception as exc:
            leftovers = _remove_temporaries(made)
            if created is not None:
                try:
                    os.rmdir(created)
                except OSError:
                    pass
            raise LaneArchiveFailed(str(exc), leftovers=leftovers) from exc
        return dict(state="ARCHIVED", owner=OWNER, archive=str(final), proven_pack_objects=proven["pack_objects"],
                    limit=LANE_ARCHIVE_LIMIT, next_action=LANE_ARCHIVE_REMOVES_NOTHING, **summary)


def _restored_git_file_name(entries: dict) -> str:
    taken = {rel.casefold() for rel in entries if "/" not in rel and rel != "."}
    number = 1
    while True:
        name = ".git.archived" if number == 1 else f".git.archived-{number}"
        if name.casefold() not in taken:
            return name
        number += 1


def _no_repository_above(folder: Path) -> None:
    """Refuse when Git, asked in folder, finds a repository of any kind there or above."""
    process = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=folder, capture_output=True,
                             stdin=subprocess.DEVNULL, timeout=60,
                             env={**os.environ, "LC_ALL": "C", "LANGUAGE": ""})
    if process.returncode == 128 and b"not a git repository" in process.stderr:
        return
    raise LaneArchiveRefused(f"Git, asked in {_shown(str(folder))}, finds a repository there or above it, "
                             "or cannot tell; a Git command in the restored files would act on it")


def restore_lane_archive(repo: Path, archive_name: str, into: Path) -> dict:
    """Rebuild the lane of an archive into the new folder into; register nothing, change no ref.

    The new folder holds the lane's files (lane/), with its .git file under
    another name that is free there, its Git folder (git-folder/), the pack
    with the objects that the history of origin/dev lacks and the two lists.
    It gets its name only after the first and third parts of the proof, the
    checks for refused content of the rebuilt folders among them, and after
    Git, asked in it, in lane/ and in git-folder/, has found no repository,
    by a rename that never replaces anything, as the last step; until then
    it stands beside its place under a temporary name that begins with its
    own. An error takes away the temporary folder that the call has made; a
    temporary name that something else has already ends the call with an
    error, and that thing stays as it is.
    """
    with fleet.safe_git_environment():
        try:
            match = _ARCHIVE_NAME.fullmatch(archive_name) if isinstance(archive_name, str) else None
            if match is None:
                raise LaneArchiveRefused("An archive is given by its name of its own in rcx_lane_archives: "
                                         + _shown(archive_name))
            common = _common_dir(repo)
            archive = common / LANE_ARCHIVES / archive_name
            if not os.path.lexists(archive):
                raise LaneArchiveRefused(f"There is no archive {_shown(archive_name)} in {_shown(str(archive.parent))}")
            lists = read_lane_archive_lists(archive, match[3])
            if lists["lane"].get("lane") != match[1] or lists["lane"].get("made_at") != match[2]:
                raise LaneArchiveRefused("The archive's name and its lane list name another lane or time")
            base = _whole_history(common, lists["lane"]["object_format"], commit=lists["lane"]["base"]["commit"])
            into = Path(into)
            if into.name in ("", ".", ".."):
                raise LaneArchiveRefused(f"{_shown(str(into))} names no new folder")
            parent = into.absolute().parent
            if not parent.is_dir():
                raise LaneArchiveRefused(f"The folder {_shown(str(parent))} that is to hold the lane does not exist")
            target = parent.resolve(strict=True) / into.name
            if os.path.lexists(target):
                raise LaneArchiveRefused(f"Something stands at {_shown(str(target))} already")
            _no_repository_above(target.parent)
        except LaneArchiveRefused:
            raise
        except _ARCHIVE_ERRORS as exc:
            raise LaneArchiveRefused(str(exc)) from exc
        made = []
        try:
            temporary = target.parent / f"{target.name}.tmp-{secrets.token_hex(8)}"
            _make_temporary(temporary, made)
            git_file = _restored_git_file_name(lists["lane"]["entries"])
            rebuilt = rebuild_lane(archive, lists, temporary, base, common=common, git_file=git_file)
            verify_lane_objects(temporary, lists, base, rebuilt)
            # The copy of the Git folder names the folder that holds the new
            # one as its common folder (../..): where that folder has objects
            # and refs, Git would take the copy for a repository.
            for folder in (temporary, temporary / RESTORED_LANE, temporary / RESTORED_GIT_FOLDER):
                _no_repository_above(folder)
            try:
                rename_no_replace(temporary, target)
            except FileExistsError:
                raise fleet.Hold(f"Something stands at {_shown(str(target))} by now; it stays as it is") from None
        except Exception as exc:
            raise LaneArchiveFailed(str(exc), leftovers=_remove_temporaries(made)) from exc
        lane = lists["lane"]
        return dict(state="RESTORED", owner=OWNER, folder=str(target), lane_folder=str(target / RESTORED_LANE),
                    git_folder=str(target / RESTORED_GIT_FOLDER), git_file_name=git_file,
                    lane=lane["lane"], reason=lane["reason"], made_at=lane["made_at"], head=lane["head"],
                    base=lane["base"],
                    note=("The pack holds only the objects that the history of the named origin/dev commit lacks; "
                          "the others are read from the repository. No worktree was registered and no ref changed."))


def _lane_archive_main(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    others = (args.record, args.authority_commit, args.merge_sha, args.request_id, args.request, args.request_sha256)
    if (any(value is not None for value in others) or args.complete or args.recover_sync
            or args.plan_closeout_recovery or args.recover_closeout
            or (args.archive_lane is None) == (args.restore_archive is None)):
        parser.error("Select one of --archive-lane and --restore-archive, without completion or recovery options")
    if args.archive_lane is not None:
        if args.into is not None or args.reason is None:
            parser.error("--archive-lane requires --reason and excludes --into")
    elif args.reason is not None or args.dry_run or args.into is None:
        parser.error("--restore-archive requires --into and excludes --reason and --dry-run")
    try:
        if args.archive_lane is not None:
            value = archive_lane(Path.cwd(), args.archive_lane, reason=args.reason, dry_run=args.dry_run)
        else:
            value = restore_lane_archive(Path.cwd(), args.restore_archive, args.into)
    except LaneArchiveFailed as exc:
        value = dict(state="FAILED", owner=OWNER, reason=str(exc), leftovers=exc.leftovers)
    except LaneArchiveRefused as exc:
        value = dict(state="REFUSED", owner=OWNER, reason=str(exc))
    print(json.dumps(value, sort_keys=True))
    return 0 if value["state"] in {"ARCHIVED", "DRY_RUN", "RESTORED"} else 3


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", type=Path)
    parser.add_argument("--complete", action="store_true")
    parser.add_argument("--recover-sync", action="store_true")
    parser.add_argument("--authority-commit")
    parser.add_argument("--plan-closeout-recovery", action="store_true")
    parser.add_argument("--recover-closeout", action="store_true")
    parser.add_argument("--merge-sha")
    parser.add_argument("--request-id")
    parser.add_argument("--request", type=Path)
    parser.add_argument("--request-sha256")
    parser.add_argument("--archive-lane", metavar="NAME",
                        help="make a proven archive of the lane .scratch/worktrees/NAME; the lane stays")
    parser.add_argument("--reason", help="why the archive is made, kept in its lane list")
    parser.add_argument("--dry-run", action="store_true",
                        help="with --archive-lane: make the checks, show what the archive would hold, write nothing")
    parser.add_argument("--restore-archive", metavar="ARCHIVE",
                        help="rebuild the lane of the archive ARCHIVE of rcx_lane_archives")
    parser.add_argument("--into", type=Path, help="with --restore-archive: the new folder to rebuild into")
    args = parser.parse_args(argv)
    if args.archive_lane is not None or args.restore_archive is not None:
        return _lane_archive_main(parser, args)
    if args.reason is not None or args.dry_run or args.into is not None:
        parser.error("--reason, --dry-run and --into belong to --archive-lane or --restore-archive")
    if args.record is None:
        parser.error("the following arguments are required: --record")
    if args.plan_closeout_recovery or args.recover_closeout:
        if (args.complete or args.recover_sync or not args.authority_commit
                or args.plan_closeout_recovery == args.recover_closeout):
            parser.error("Select one closeout recovery operation with --authority-commit")
        try:
            if args.plan_closeout_recovery:
                if not args.merge_sha or not args.request_id:
                    parser.error("--plan-closeout-recovery requires --merge-sha and --request-id")
                value = plan_closeout_recovery(args.record, authority_commit=args.authority_commit,
                                               merge_sha=args.merge_sha, request_id=args.request_id)
                print(json.dumps(value, sort_keys=True))
                return 0
            if not args.request or not args.request_sha256:
                parser.error("--recover-closeout requires --request and --request-sha256")
            value = recover_closeout(args.record, request_path=args.request,
                request_sha256=args.request_sha256, authority_commit=args.authority_commit)
        except (fleet.Hold, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            value = dict(state="HOLD", owner=OWNER, reason=str(exc), record=str(args.record))
    elif args.recover_sync:
        if args.complete or not args.authority_commit:
            parser.error("--recover-sync requires --authority-commit and excludes --complete")
        value = recover_pending_sync(args.record, authority_commit=args.authority_commit)
    elif not (args.record / "terminal.json").exists():
        value = dict(state="PENDING_TERMINAL_OBSERVATION", owner=OWNER,
            registration=json.loads(fleet.read_plain(args.record / "registration.json")),
            next_action="Native owner must reconcile the surviving terminal receipt before requesting completion; registration alone cannot authorize retirement.")
    elif args.complete:
        value = complete_pending(args.record)
    else:
        name = "completion.json" if (args.record / "completion.json").exists() else "terminal.json"
        value = json.loads(fleet.read_plain(args.record / name))
    print(json.dumps(value, sort_keys=True))
    return 0 if value.get("state") in {"COMPLETE", "RECOVERED"} else 3


if __name__ == "__main__":
    raise SystemExit(main())
