"""Native completion in real disposable repositories, with surviving owners."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from copy import deepcopy
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import py_compile
import select
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time

import pytest

from mu.tools.executors import worktree_lifecycle as lifecycle
from mu.tools.executors import workingrcx_fleet_apply as fleet
from tests.repo_root import REPO_ROOT
from mu.tests.tools.test_workingrcx_fleet_apply import (
    fleet as retirement_fleet, retirement_fixture,
    apply as retirement_apply, fixture_lsof, require_system_lsof,
    answer_probe, PROCESS_PROBE, EMULATED_PROBE_PID, record_real_probe, rendered_observation, observed_rows,
    holder_end_report)


def fixture_identity(lane, kind):
    """Keep process-visible identities stable within, and unique across, repos."""
    suffix = hashlib.sha256(os.fsencode(lane.parent.resolve())).hexdigest()[:16]
    return f"native-{kind}-{suffix}"


def test_completed_move_can_follow_fresh_registration_retirement_without_replaying_owner(retirement_fleet):
    f = retirement_fleet
    lane = f.targets[0]
    record = register_from_exited_owner(lane, f.env | {"PYTHONPATH": str(REPO_ROOT)})
    moved = lifecycle.complete_pending(record, delay=0)
    assert moved["state"] == "COMPLETE", moved
    completion = (record / "completion.json").read_bytes()
    claims = {p: p.read_bytes() for p in record.glob("attempt-*/claim.json")}
    old_destination = Path(moved["destination"])
    assert str(old_destination) in retirement_apply.registration_paths(f.repo)
    plan, kwargs = retirement_fixture(f)
    entry = next(e for e in plan["entries"] if e["path"] == str(old_destination))
    assert entry["action"] == "RETIRE_ARCHIVE"
    result = retirement_apply.apply_residual_plan(f.repo, plan, **kwargs)
    assert result["outcome_counts"] == {"RETIRED": 4}, result
    inspected = lifecycle.complete_pending(record, delay=0)
    assert inspected["registration_state"] == "RETIRED"
    assert inspected["retirement"]["registration_retired"] is True
    assert (record / "completion.json").read_bytes() == completion
    assert {p: p.read_bytes() for p in claims} == claims
    assert not lane.exists() and not old_destination.exists()
    assert retirement_apply.verify_residual_plan(f.repo, plan, **kwargs)["batch_complete"]


@pytest.fixture(scope="module")
def native_base(tmp_path_factory):
    # The serial recovery gate exercises every lifecycle case. Build only the
    # common initial history once; each case still gets independent Git files,
    # a private remote and a newly registered worktree/process identity.
    with pytest.MonkeyPatch.context() as monkeypatch:
        primary, _, _ = make_native_base(tmp_path_factory.mktemp("native-base"), monkeypatch)
    return primary


@pytest.fixture
def native_lane(tmp_path, monkeypatch, native_base):
    return make_native_lane(tmp_path, monkeypatch, base=native_base)


def native_git(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    root.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Native fixture", GIT_AUTHOR_EMAIL="native@example.invalid",
        GIT_COMMITTER_NAME="Native fixture", GIT_COMMITTER_EMAIL="native@example.invalid",
        PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(REPO_ROOT))
    real_git = shutil.which("git", path=env["PATH"])
    assert real_git
    bindir = root / "git-bin"
    bindir.mkdir()
    wrapper = bindir / "git"
    # Census deliberately drops inherited GIT_* overrides. Isolate runner
    # system/global config at exec, leaving local/worktree filters observable.
    wrapper.write_text(f'#!/bin/sh\nGIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL={shlex.quote(os.devnull)} '
                       f'exec {shlex.quote(real_git)} "$@"\n')
    wrapper.chmod(0o700)
    lsof = fixture_lsof(bindir, root)
    env["RCX_TEST_LSOF_RESPONSE"] = str(lsof.response)
    env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    def git(path, *args):
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
            "-C", str(path), *args], check=True, capture_output=True, env=env).stdout.decode().strip()

    return git, env


def disable_automatic_maintenance(git, repository):
    """Keep Git's automatic maintenance and gc out of a fixture repository.

    The fixture environment drops the caller's GIT_ variables and sets its
    own, so the shared test setting does not reach its Git processes. Without
    these keys every commit, and every push into the bare repository, starts a
    detached ``git maintenance run --auto`` that can hold or repack ``.git``
    while a test inspects it. Before Git 2.45, receive-pack instead starts
    ``git gc --auto --quiet`` after a push, whatever ``maintenance.auto``
    says; ``receive.autogc`` false keeps receive-pack from starting either
    child. Copies and linked worktrees read the same configuration.
    """
    git(repository, "config", "maintenance.auto", "false")
    git(repository, "config", "gc.auto", "0")
    git(repository, "config", "receive.autogc", "false")


def make_native_base(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    git, env = native_git(root, monkeypatch)
    primary, remote = root / "WorkingRCX", root / "origin.git"
    primary.mkdir()
    git(primary, "init", "-b", "dev")
    disable_automatic_maintenance(git, primary)
    git(primary, "init", "--bare", str(remote))
    disable_automatic_maintenance(git, remote)
    (primary / "tracked").write_bytes(b"native code\n")
    (primary / ".gitignore").write_text(".agent_bus*/\n.scratch/\n")
    git(primary, "add", ".")
    git(primary, "commit", "-m", "base")
    git(primary, "remote", "add", "origin", str(remote))
    git(primary, "push", "origin", "dev")
    return primary, git, env


def make_native_lane(tmp_path, monkeypatch, *, base=None):
    root = tmp_path.resolve()
    if base is None:
        primary, git, env = make_native_base(root, monkeypatch)
    else:
        git, env = native_git(root, monkeypatch)
        primary, remote = root / "WorkingRCX", root / "origin.git"
        # Copy objects too: hard links or alternates would let a fixture's
        # corruption/permission changes affect the template or another case.
        shutil.copytree(base, primary)
        shutil.copytree(base.parent / "origin.git", remote)
        git(primary, "remote", "set-url", "origin", str(remote))
    lane = root / "WorkingRCX-native"
    git(primary, "worktree", "add", "-b", fixture_identity(lane, "branch"), str(lane))
    bus = lane / ".agent_bus"
    bus.mkdir()
    (bus / "receipt.json").write_bytes(b'{"native":"retained"}\n')
    return primary, lane, git, env


def test_native_base_copies_keep_history_index_remote_and_environment_independent(
        tmp_path, monkeypatch, native_base):
    template = {p: p.read_bytes() for root in (native_base, native_base.parent / "origin.git")
                for p in root.rglob("*") if p.is_file()}
    before_path = os.environ["PATH"]
    with monkeypatch.context() as isolated:
        primary, lane, git, env = make_native_lane(tmp_path / "first", isolated, base=native_base)
        peer_primary, peer_lane, peer_git, peer_env = make_native_lane(
            tmp_path / "second", isolated, base=native_base)
        head = git(primary, "rev-parse", "HEAD")
        peer_index = Path(peer_git(peer_lane, "rev-parse", "--absolute-git-dir")) / "index"
        peer_index_before = peer_index.read_bytes()
        assert fixture_identity(lane, "branch") != fixture_identity(peer_lane, "branch")
        assert fixture_identity(lane, "wave") != fixture_identity(peer_lane, "wave")
        assert env["PATH"] != peer_env["PATH"]
        for owner in (primary, peer_primary):
            assert git(owner, "remote", "get-url", "origin") == str(owner.parent / "origin.git")
            assert git(owner, "worktree", "list", "--porcelain").count("worktree ") == 2
            assert not (owner / ".git/objects/info/alternates").exists()
            for source in (native_base / ".git/objects").glob("*/*"):
                if source.is_file():
                    copied = owner / source.relative_to(native_base)
                    assert not os.path.samefile(source, copied)

        (lane / "tracked").write_bytes(b"private committed implementation\n")
        git(lane, "add", "tracked")
        git(lane, "commit", "-m", "only first fixture")
        git(lane, "push", "origin", "HEAD:dev")
        git(peer_primary, "fetch", "origin", "dev")
        assert git(primary, "rev-parse", "origin/dev") != head
        assert peer_git(peer_primary, "rev-parse", "origin/dev") == head
        assert peer_git(peer_lane, "rev-parse", "HEAD") == head
        assert (peer_lane / "tracked").read_bytes() == b"native code\n"
        assert peer_index.read_bytes() == peer_index_before
        assert {p: p.read_bytes() for p in template} == template
    assert os.environ["PATH"] == before_path


def complete_trace2_events(trace):
    """Return the complete JSON event lines of a trace2 event file.

    A detached child may still be appending, so a final partial line is left out.
    """
    complete = trace.read_bytes().rpartition(b"\n")[0]
    return [json.loads(line) for line in complete.split(b"\n") if line]


def test_native_fixture_commit_and_push_start_no_automatic_maintenance_or_gc(native_lane, tmp_path):
    # The parent Git process writes a trace2 child_start event for each child
    # before it exits, and receive-pack in the bare repository writes its own
    # events to the same file, so neither check depends on timing.
    primary, lane, _, env = native_lane
    remote = primary.parent / "origin.git"
    regression_env = {k: v for k, v in env.items() if k != "PYTEST_ADDOPTS"}

    def git(path, *args, trace=None):
        run_env = regression_env if trace is None else {**regression_env, "GIT_TRACE2_EVENT": str(trace)}
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
            "-C", str(path), *args], check=True, capture_output=True, env=run_env).stdout

    (lane / "tracked").write_bytes(b"history without automatic maintenance\n")
    git(lane, "add", "tracked")
    commit_trace, push_trace = tmp_path / "commit-trace2.json", tmp_path / "push-trace2.json"
    git(lane, "commit", "-qm", "maintenance-free history", trace=commit_trace)
    git(lane, "push", "-q", "origin", "HEAD:refs/heads/maintenance-free", trace=push_trace)
    for trace, command in ((commit_trace, "commit"), (push_trace, "receive-pack")):
        events = complete_trace2_events(trace)
        assert [e["name"] for e in events if e["event"] == "cmd_name"].count(command) == 1, events
        children = [e["argv"] for e in events if e["event"] == "child_start"]
        assert [argv for argv in children if argv[1:2] in (["maintenance"], ["gc"])] == [], children
    # The keys sit in the configuration the copies and the linked worktree read.
    # Where receive-pack honours maintenance.auto, the child check above passes
    # without receive.autogc, so only this check keeps that key in place there.
    for repository in (primary, lane, remote):
        assert git(repository, "config", "--local", "--get", "maintenance.auto") == b"false\n"
        assert git(repository, "config", "--local", "--get", "gc.auto") == b"0\n"
        assert git(repository, "config", "--local", "--get", "receive.autogc") == b"false\n"


def register_from_exited_owner(lane, env, *, status="stopped", result=None,
                               role="native", closeout=False, bus_dir=".agent_bus"):
    program = (
        "import json,sys; from pathlib import Path; "
        "from mu.tools.executors import worktree_lifecycle as w; "
        "p=Path(sys.argv[1]); r=json.loads(sys.argv[3]); "
        "d=w.register_lane(p,sys.argv[6],role=sys.argv[4],bus_dir=sys.argv[7]); "
        "v=w.request_completion(d,status=sys.argv[2],result=r); "
        "w.publish_closeout(Path(v['record']),repo=p, "
        "handoff={'pre_commit_receipt_path':'.agent_bus/receipt.json'},result=r) "
        "if json.loads(sys.argv[5]) else None; print(v['record'])"
    )
    result = subprocess.run([sys.executable, "-c", program, str(lane), status,
        json.dumps(result), role, json.dumps(closeout), fixture_identity(lane, "wave"), bus_dir],
        check=False, capture_output=True, text=True, env=env)
    if result.returncode:
        pytest.fail(f"Native lifecycle registration exited {result.returncode}:\n"
                    f"{result.stdout}{result.stderr}", pytrace=False)
    return Path(result.stdout.strip())


def await_reader_ready(reader):
    """Wait for a real tail reader's first line while it runs; one that misses it fails with how it ended."""
    assert select.select([reader.stdout], [], [], 10)[0], holder_end_report(reader)
    assert reader.stdout.readline().strip() == "reader ready", holder_end_report(reader)
    assert reader.poll() is None, holder_end_report(reader)


@contextmanager
def live_log_tail(log, primary, env):
    """Wait for a real tail to open the exact literal filename, then reap it."""
    log.write_text("reader ready\n")
    reader = subprocess.Popen(["tail", "-f", str(log)], cwd=primary, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        await_reader_ready(reader)
        yield reader
    finally:
        reader.terminate()
        reader.communicate(timeout=10)


def observed_process_identity(pid):
    """Independent OS evidence for public completion and persisted adoption."""
    observation = subprocess.run(
        ["ps", "-ww", "-p", str(pid), "-o", "pid=,ppid=,lstart=,command="],
        check=True, capture_output=True, text=True, env=os.environ | {"LC_ALL": "C"})
    assert observation.stderr == ""
    fields = observation.stdout.rstrip("\n").split(None, 7)
    assert len(fields) == 8 and int(fields[0]) == pid
    return dict(pid=pid, ppid=int(fields[1]), started=" ".join(fields[2:7]), command=fields[7])


@pytest.mark.parametrize("filename", ["neighbor's.log", "neighbor live.log", "neighbor's live.log"])
def test_unrelated_literal_log_filename_does_not_hold_discovery_or_completion(native_lane, tmp_path, filename):
    primary, lane, _, env = native_lane
    log = tmp_path / filename
    with live_log_tail(log, primary, env) as reader:
        observed = observed_process_identity(reader.pid)
        assert observed["command"].endswith("-f " + str(log))
        assert observed["ppid"] == os.getpid()
        assert not log.is_relative_to(lane)

        directory = register_from_exited_owner(lane, env, status="success")
        authority = {p: p.read_bytes() for p in directory.glob("*.json")}
        result = lifecycle.complete_pending(directory, delay=0)
        assert result["state"] == "COMPLETE", result
        assert len(list(directory.glob("attempt-*/claim.json"))) == 1
        release = json.loads((directory / "reader-release.json").read_text())
        assert release["state"] == "RELEASED"
        assert release["watcher_adoptions"] == []
        assert not lane.exists()
        assert reader.poll() is None
        assert observed_process_identity(reader.pid) == observed
        assert log.read_text() == "reader ready\n"
        assert all(p.read_bytes() == raw for p, raw in authority.items())
        receipts = {p: p.read_bytes() for p in directory.rglob("*.json")}
        assert lifecycle.complete_pending(directory, delay=0) == result
        assert {p: p.read_bytes() for p in directory.rglob("*.json")} == receipts


@pytest.mark.parametrize("filename", ["owner's.log", "owner live.log", "owner's live.log"])
def test_related_literal_log_filename_retains_hold_and_claim_evidence(native_lane, filename):
    primary, lane, _, env = native_lane
    log = lane / ".agent_bus" / filename
    with live_log_tail(log, primary, env) as reader:
        observed = observed_process_identity(reader.pid)
        assert observed["command"].endswith("-f " + str(log))
        assert observed["ppid"] == os.getpid()
        assert log.is_relative_to(lane)
        directory = register_from_exited_owner(lane, env, status="success")
        authority = {p: p.read_bytes() for p in directory.glob("*.json")}
        result = lifecycle.complete_pending(directory, delay=0)
        assert result["state"] == "ESCALATED", result
        assert lane.exists() and reader.poll() is None
        assert observed_process_identity(reader.pid) == observed
        assert log.read_text() == "reader ready\n"
        assert all(p.read_bytes() == raw for p, raw in authority.items())
        if " " in filename:
            assert "Owned log reader arguments are ambiguous" in result["reason"]
            assert not list(directory.glob("attempt-*"))
            assert not (directory / "reader-release.json").exists()
        else:
            assert "Active process references target identity" in result["reason"]
            assert result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS
            assert len(list(directory.glob("attempt-*/claim.json"))) == lifecycle.MAX_ATTEMPTS
            release = json.loads((directory / "reader-release.json").read_text())
            assert release["state"] == "RELEASED"
            assert release["watcher_adoptions"] == []
        receipts = {p: p.read_bytes() for p in directory.rglob("*.json")}
    # Removing the reader does not reopen a sealed escalation or reset claims.
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert {p: p.read_bytes() for p in directory.rglob("*.json")} == receipts
    assert lane.exists()


@contextmanager
def owned_stale_live_watcher(tmp_path, primary, lane, env, monkeypatch):
    """Lifecycle consumers share the same real parent/reaper as monitor health."""
    from mu.tests.tools.test_pipeline_monitor_autofollow import stale_live_watcher
    with stale_live_watcher(tmp_path, primary, lane, env, monkeypatch) as watcher:
        yield watcher


def test_real_defunct_watcher_with_paused_reaper_holds_before_claim(native_lane, tmp_path, monkeypatch):
    primary, lane, _, env = native_lane
    with owned_stale_live_watcher(tmp_path, primary, lane, env, monkeypatch) as (run, pane, old, tails, _):
        controller = int(run("display-message", "-p", "-t", pane, "#{pid}"))
        original = observed_process_identity(old.pid)
        assert original["ppid"] == controller
        real_kill = os.kill

        def pause_reaper_at_signal(pid, signum):
            if pid == old.pid and signum == signal.SIGTERM:
                real_kill(controller, signal.SIGSTOP)
            return real_kill(pid, signum)

        directory = register_from_exited_owner(lane, env, status="success")
        authority = {p: p.read_bytes() for p in directory.glob("*.json")}
        try:
            with pytest.MonkeyPatch.context() as fault:
                fault.setattr(os, "kill", pause_reaper_at_signal)
                result = lifecycle.complete_pending(directory, delay=0)
            zombie = observed_process_identity(old.pid)
            assert zombie["ppid"] == controller and zombie["started"] == original["started"]
            assert "defunct" in zombie["command"]
            os.kill(old.pid, 0)  # A zombie is still present, never release proof.
            assert result["state"] == "ESCALATED", result
            assert "Old log watcher exit not acknowledged" in result["reason"]
            assert not list(directory.glob("attempt-*"))
            assert not (directory / "reader-release.json").exists()
            assert lane.exists()
            assert all(p.read_bytes() == raw for p, raw in authority.items())
            receipts = {p: p.read_bytes() for p in directory.rglob("*.json")}
        finally:
            real_kill(controller, signal.SIGCONT)
        deadline = time.monotonic() + 5
        for pid in [old.pid, *tails]:
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
            else:
                pytest.fail(f"Fixture controller did not reap {pid} after resuming")
        assert lifecycle.complete_pending(directory, delay=0) == result
        assert {p: p.read_bytes() for p in directory.rglob("*.json")} == receipts


@pytest.mark.parametrize("folder", ["watcher's", "watcher folder", "watcher's folder"])
def test_literal_watcher_path_requires_unambiguous_live_owner(native_lane, tmp_path, monkeypatch, folder):
    from mu.tests.tools.test_pipeline_monitor_autofollow import _watcher_tails
    primary, lane, _, env = native_lane
    watcher_root = tmp_path / folder
    watcher_root.mkdir()
    with owned_stale_live_watcher(watcher_root, primary, lane, env, monkeypatch) as (_, _, old, tails, log):
        observed = observed_process_identity(old.pid)
        assert observed["command"].endswith(str(watcher_root / "rcx_log_watcher.sh"))
        assert lifecycle.monitor_reader_protocol("reader-test") is False
        directory = register_from_exited_owner(lane, env, status="success")
        authority = {p: p.read_bytes() for p in directory.glob("*.json")}
        result = lifecycle.complete_pending(directory, delay=0)
        assert result["state"] == ("ESCALATED" if " " in folder else "COMPLETE"), result.get("reason", result)
        release = json.loads((directory / "reader-release.json").read_text())
        if " " in folder:
            assert result["state"] == "ESCALATED", result
            assert "Active process references target identity" in result["reason"]
            assert result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS
            assert len(list(directory.glob("attempt-*/claim.json"))) == lifecycle.MAX_ATTEMPTS
            assert release["watcher_adoptions"] == []
            assert lane.exists() and _watcher_tails(old, log) == tails
            assert observed_process_identity(old.pid) == observed
            assert lifecycle.monitor_reader_protocol("reader-test") is False
        else:
            assert result["state"] == "COMPLETE", result
            assert len(list(directory.glob("attempt-*/claim.json"))) == 1
            assert len(release["watcher_adoptions"]) == 1
            assert release["watcher_adoptions"][0]["previous"] == observed
            assert release["watcher_adoptions"][0]["current"]["pid"] != old.pid
            assert lifecycle.monitor_reader_protocol("reader-test") is True
            assert not lane.exists()
            assert (Path(result["destination"]) / log.relative_to(lane)).read_text() == "retained live log\n"
            for pid in [old.pid, *tails]:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
        assert all(p.read_bytes() == raw for p, raw in authority.items())
        receipts = {p: p.read_bytes() for p in directory.rglob("*.json")}
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert {p: p.read_bytes() for p in directory.rglob("*.json")} == receipts


@pytest.mark.parametrize("obstruction", [None, "writer", "unknown-reader"],
                         ids=["reader-retires", "writer-holds", "unknown-reader-holds"])
def test_finished_generated_reader_releases_within_native_completion_budget(native_lane, tmp_path, obstruction):
    from mu.tests.tools.test_pipeline_monitor_autofollow import (
        generated_log_watcher, slow_autofollow, _wait_for, _watcher_tails)
    primary, lane, _, env = native_lane
    require_system_lsof(lane, Path(env["RCX_TEST_LSOF_RESPONSE"]))
    log = lane / ".scratch/commit_executor_live.log"
    log.parent.mkdir()
    log.write_text("last completed output\n")
    process = None
    if obstruction:
        process = subprocess.Popen([sys.executable, "-c",
            "import os,sys; f=open(os.environ['RCX_TEST_WRITER_PATH'],os.environ['RCX_TEST_OPEN_MODE']); "
            "print('ready',flush=True); sys.stdin.readline()"], cwd=primary,
            env=env | {"RCX_TEST_WRITER_PATH": str(log),
                       "RCX_TEST_OPEN_MODE": "a" if obstruction == "writer" else "r"}, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True)
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "ready"
    try:
        with slow_autofollow(tmp_path, lane) as (bus, monitor_env, pause, entered), \
                generated_log_watcher(tmp_path, primary, env, monitor_env=monitor_env) as (watcher, output):
            _wait_for(lambda: _watcher_tails(watcher, log))
            pause.touch()
            _wait_for(entered.exists)
            assert _watcher_tails(watcher, log)
            directory = register_from_exited_owner(lane, env, status="success", bus_dir=bus)
            terminal = (directory / "terminal.json").read_bytes()
            result = lifecycle.complete_pending(directory)
            assert pause.exists()  # Root/bus refresh still has not returned.
            if not obstruction:
                assert result["state"] == "COMPLETE", result
            _wait_for(lambda: not _watcher_tails(watcher, log))
            assert watcher.poll() is None
            assert (directory / "terminal.json").read_bytes() == terminal
            if obstruction:
                assert result["state"] == "ESCALATED", result
                assert result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS
                assert "Open target files/processes" in result["reason"], result
                assert lane.exists() and process.poll() is None
            else:
                assert result["state"] == "COMPLETE", result
                assert len(list(directory.glob("attempt-*/claim.json"))) == 1
                release = json.loads((directory / "reader-release.json").read_text())
                assert release["terminal_sha256"] == fleet.digest(terminal)
                assert release["state"] == "RELEASED"
                assert not lane.exists()
                assert (Path(result["destination"]) / ".scratch/commit_executor_live.log").read_text() == "last completed output\n"
            receipts = {p: p.read_bytes() for p in directory.rglob("*.json")}
    finally:
        if process is not None:
            process.communicate(input="exit\n", timeout=10)
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert all(p.read_bytes() == data for p, data in receipts.items())


@pytest.mark.parametrize("obstruction", [None, "writer", "unknown-reader"])
@pytest.mark.parametrize("pause_reaper", [False, True], ids=["normal-reaper", "delayed-reaper"])
def test_pre_update_live_raw_tail_adopts_before_native_claim(
        native_lane, tmp_path, monkeypatch, obstruction, pause_reaper):
    from mu.tests.tools.test_pipeline_monitor_autofollow import _wait_for
    primary, lane, _, env = native_lane
    blocker = None
    with owned_stale_live_watcher(tmp_path, primary, lane, env, monkeypatch) as (_, _, old, tails, log):
        original = observed_process_identity(old.pid)
        controller = original["ppid"]
        real_kill = os.kill
        notifications = []
        try:
            if obstruction:
                blocker = subprocess.Popen([sys.executable, "-c",
                    "import json,os,sys; f=open(os.environ['READER_TEST_PATH'],os.environ['READER_TEST_MODE']); "
                    "s=os.fstat(f.fileno()); "
                    "print(json.dumps(dict(pid=os.getpid(),fd=f.fileno(),device=s.st_dev,inode=s.st_ino)),flush=True); "
                    "sys.stdin.readline()"], cwd=primary,
                    env=env | {"READER_TEST_PATH": str(log),
                               "READER_TEST_MODE": "a" if obstruction == "writer" else "r"},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                assert select.select([blocker.stdout], [], [], 10)[0]
                descriptor = json.loads(blocker.stdout.readline())
                assert descriptor["pid"] == blocker.pid
                # PR1328 isolates lsof evidence in every disposable native lane.
                # Bind this response to the real blocker descriptor instead of
                # letting the fixture's default empty response conceal that owner.
                access = "w" if obstruction == "writer" else "r"
                Path(env["RCX_TEST_LSOF_RESPONSE"]).write_text(json.dumps(dict(
                    returncode=0, stderr="", stdout=(
                        f"p{blocker.pid}\ncPython\nf{descriptor['fd']}\na{access}\ntREG\n"
                        f"D{descriptor['device']:x}\ni{descriptor['inode']}\nn{log}\n"))))
            directory = register_from_exited_owner(lane, env, status="success")
            authority = {p: p.read_bytes() for p in directory.glob("*.json")}

            def delay_reaping_until_notified(pid, signum):
                if pid == old.pid and signum == signal.SIGTERM:
                    real_kill(controller, signal.SIGSTOP)
                    _wait_for(lambda: subprocess.run(
                        ["ps", "-p", str(controller), "-o", "stat="], check=True,
                        capture_output=True, text=True, timeout=10).stdout.strip().startswith("T"))
                if pid == controller and signum == signal.SIGCHLD and not notifications:
                    # Hold the actual parent until the fixture observes its
                    # unreaped child. No retirement claim may precede reaping.
                    state = subprocess.run(["ps", "-p", str(old.pid), "-o", "stat="],
                        check=True, capture_output=True, text=True, timeout=10).stdout.strip()
                    assert state.startswith("Z"), state
                    assert not list(directory.glob("attempt-*"))
                    assert not (directory / "reader-release.json").exists()
                    assert all(p.read_bytes() == raw for p, raw in authority.items())
                    notifications.append(pid)
                    real_kill(pid, signum)
                    return real_kill(controller, signal.SIGCONT)
                return real_kill(pid, signum)

            with monkeypatch.context() as fault:
                if pause_reaper:
                    fault.setattr(os, "kill", delay_reaping_until_notified)
                result = lifecycle.complete_pending(directory, delay=0)
            if pause_reaper:
                assert notifications == [controller], result
            if obstruction is None:
                references = []
                if result["state"] != "COMPLETE":
                    ps = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,ppid=,command="],
                                        capture_output=True, text=True, check=True)
                    references = [line for line in ps.stdout.splitlines() if str(lane) in line]
                assert result["state"] == "COMPLETE", f"{result.get('reason', result)}\nTarget references: {references}"
            if obstruction:
                assert result["state"] == "ESCALATED", result
                assert result.get("attempts_exhausted") == 3, result.get("reason", result)
                assert len(list(directory.glob("attempt-*/claim.json"))) == lifecycle.MAX_ATTEMPTS
                assert "Open target files/processes or uncertain lsof evidence" in result["reason"], result
                assert lane.exists() and blocker.poll() is None
            else:
                assert result["state"] == "COMPLETE", result
                assert len(list(directory.glob("attempt-*/claim.json"))) == 1
                assert not lane.exists()
                assert (Path(result["destination"]) / ".scratch/commit_executor_live.log").read_text() == "retained live log\n"
            release = json.loads((directory / "reader-release.json").read_text())
            assert release["state"] == "RELEASED", release
            assert len(release["watcher_adoptions"]) == 1, release
            adoption = release["watcher_adoptions"][0]
            assert adoption["previous"]["pid"] == old.pid, adoption
            assert adoption["previous"] == original, adoption
            assert adoption["current"]["pid"] != old.pid, adoption
            for pid in [old.pid, *tails]:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
            receipts = {p: p.read_bytes() for p in directory.rglob("*.json")}
        finally:
            try:
                if pause_reaper:
                    real_kill(controller, signal.SIGCONT)
            finally:
                if blocker is not None:
                    try:
                        blocker.communicate(input="done\n", timeout=10)
                    finally:
                        try:
                            if blocker.poll() is None:
                                blocker.kill()
                            blocker.wait(timeout=5)
                        finally:
                            blocker.stdin.close()
                            blocker.stdout.close()
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert all(p.read_bytes() == raw for p, raw in receipts.items())


def test_stale_watcher_blocker_setup_failure_reaps_child_and_closes_pipes(
        native_lane, tmp_path, monkeypatch):
    real_popen = subprocess.Popen
    children = []

    def early_blocker_exit(args, **kwargs):
        if "READER_TEST_MODE" in kwargs.get("env", {}):
            child = real_popen([sys.executable, "-c", "raise SystemExit(0)"], **kwargs)
            children.append(child)
            return child
        return real_popen(args, **kwargs)

    with monkeypatch.context() as startup:
        startup.setattr(subprocess, "Popen", early_blocker_exit)
        with pytest.raises(json.JSONDecodeError):
            test_pre_update_live_raw_tail_adopts_before_native_claim(
                native_lane, tmp_path, monkeypatch, "writer", False)
    assert len(children) == 1
    assert children[0].poll() is not None
    assert children[0].stdin.closed and children[0].stdout.closed
    cleanup = json.loads((tmp_path / "controller-cleanup.json").read_text())
    assert cleanup["all_absent"] and cleanup["observer_stopped"]
    for pid in [cleanup["controller"]["pid"], *cleanup["children"]]:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.mark.parametrize("unobservable", ["ps-present", "still-present", "permission-denied"])
def test_reader_adoption_requires_pid_absence_before_respawn(tmp_path, monkeypatch, unobservable):
    """A disappearing ps row alone cannot authorize a public monitor respawn."""
    script = tmp_path.resolve() / "rcx_log_watcher.sh"
    original = "legacy watcher bytes\n"
    script.write_text(original)
    command = "bash " + shlex.quote(str(script))
    pid, started = 123, "Sun Oct 4 00:00:00 2026"
    pane_row = f"%1\t{pid}\tPANE 1 · LIVE PIPELINE LOG\t{command}\t\n"
    signals, commands = [], []

    def kill(observed_pid, signum):
        signals.append((observed_pid, signum))
        if signum == 0 and unobservable == "permission-denied":
            raise PermissionError("PID still cannot be proven absent")

    def run(argv, **kwargs):
        commands.append(argv)
        if argv[:2] == ["tmux", "list-panes"]:
            return subprocess.CompletedProcess(argv, 0, pane_row, "")
        if argv[:2] == ["ps", "-ww"]:
            missing = bool(signals) and unobservable != "ps-present"
            return subprocess.CompletedProcess(argv, 1 if missing else 0,
                "" if missing else f"{pid} 100 {started} {command}\n", "")
        assert argv == ["tmux", "set-option", "-p", "-t", "%1", "remain-on-exit", "on"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(lifecycle.tempfile, "gettempdir", lambda: str(script.parent))
    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(subprocess, "run", run)
    ticks = iter((0.0, 0.0, lifecycle.READER_RELEASE_SECONDS))
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(time, "sleep", lambda _: None)

    with pytest.raises(fleet.Hold, match="Old log watcher exit not acknowledged") as held:
        lifecycle.monitor_reader_protocol("reader-test", adopt=True)
    expected = dict(pid=pid, ppid=100, started=started, command=command)
    assert json.loads(str(held.value).split("; evidence=", 1)[1]) == dict(
        expected=expected, last_process=expected if unobservable == "ps-present" else None,
        pid_absent=None if unobservable == "ps-present" else False)
    assert signals == ([(pid, signal.SIGTERM)] if unobservable == "ps-present"
                       else [(pid, signal.SIGTERM), (pid, 0), (pid, 0)])
    mutations = [c for c in commands if c[:2] == ["tmux", "set-option"] or "respawn-pane" in c]
    assert mutations == [["tmux", "set-option", "-p", "-t", "%1", "remain-on-exit", "on"]]
    assert script.read_text() == original


@pytest.mark.parametrize("fault", ["missing-pane", "changed-start", "changed-ppid", "changed-command"])
def test_stale_reader_adoption_refuses_unknown_or_changed_owner_before_claim(native_lane, tmp_path, monkeypatch, fault):
    from mu.tests.tools.test_pipeline_monitor_autofollow import stale_live_watcher, _watcher_tails
    primary, lane, _, env = native_lane
    with stale_live_watcher(tmp_path, primary, lane, env, monkeypatch) as (run, pane, old, tails, log):
        observations = 0
        if fault == "missing-pane":
            run("select-pane", "-t", pane, "-T", "unowned live reader")
        else:
            # Change the OS observation through the public subprocess seam;
            # keep the real lifecycle parser and identity comparison active.
            original = subprocess.run
            def changed_start(command, *args, **kwargs):
                nonlocal observations
                result = original(command, *args, **kwargs)
                if command == ["ps", "-ww", "-p", str(old.pid), "-o", "pid=,ppid=,lstart=,command="]:
                    assert result.returncode == 0 and not result.stderr
                    observations += 1
                    if observations > 1:
                        fields = result.stdout.strip().split(None, 7)
                        assert len(fields) == 8
                        if fault == "changed-start":
                            fields[6] = str(int(fields[6]) + 1)
                        elif fault == "changed-ppid":
                            fields[1] = str(int(fields[1]) + 1)
                        else:
                            fields[7] += " --foreign"
                        return subprocess.CompletedProcess(result.args, result.returncode,
                            " ".join(fields) + "\n", result.stderr)
                return result
            monkeypatch.setattr(subprocess, "run", changed_start)
        directory = register_from_exited_owner(lane, env, status="success")
        result = lifecycle.complete_pending(directory, delay=0)
        assert result["state"] == "ESCALATED", result
        if fault != "missing-pane":
            assert observations >= 2
            assert "Old log watcher identity changed or is unknown" in result["reason"]
        assert not list(directory.glob("attempt-*"))
        assert not (directory / "reader-release.json").exists()
        assert _watcher_tails(old, log) == tails
        assert lane.exists()
        receipts = {p: p.read_bytes() for p in directory.rglob("*.json")}
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert all(p.read_bytes() == raw for p, raw in receipts.items())


def test_unacknowledged_owned_reader_consumes_no_claim_and_cannot_replay(native_lane):
    primary, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    program = (
        "import fcntl,sys; from pathlib import Path; "
        "from mu.tools.executors import worktree_lifecycle as w; "
        "f=w.log_reader_lock(w.lane_identity(Path(sys.argv[1])),'.agent_bus'); "
        "fcntl.flock(f,fcntl.LOCK_SH); print('held',flush=True); sys.stdin.readline()")
    reader = subprocess.Popen([sys.executable, "-c", program, str(lane)], cwd=primary,
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert select.select([reader.stdout], [], [], 10)[0]
        assert reader.stdout.readline().strip() == "held"
        result = lifecycle.complete_pending(directory)
        assert result["state"] == "ESCALATED"
        assert "release not acknowledged" in result["reason"]
        assert not list(directory.glob("attempt-*"))
        assert not (directory / "reader-release.json").exists()
        assert lane.exists() and reader.poll() is None
        receipts = {p: p.read_bytes() for p in directory.rglob("*.json")}
    finally:
        reader.communicate(input="released\n", timeout=10)
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert not list(directory.glob("attempt-*"))
    assert all(p.read_bytes() == raw for p, raw in receipts.items())


@pytest.mark.parametrize("hold", ["divergent", "live-owner"])
def test_landed_sync_reports_checked_out_base_hold_separately_from_primary(native_lane, hold):
    from mu.tools.executors import commit_executor
    primary, lane, git, env = native_lane
    old = git(primary, "rev-parse", "HEAD")
    git(primary, "checkout", "-b", fixture_identity(lane, "founder"))
    local_dev = primary.parent / "WorkingRCX-local-dev"
    git(primary, "worktree", "add", str(local_dev), "dev")
    for rel in fleet.SYNC_RECOVERY_DEPENDENCIES:
        path = lane / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((REPO_ROOT / rel).read_bytes())
    git(lane, "add", ".")
    git(lane, "commit", "-m", "landed native coordination")
    git(lane, "push", "origin", "HEAD:dev")
    authority = git(lane, "rev-parse", "HEAD")
    git(primary, "fetch", "origin", "dev")
    if hold == "divergent":
        git(local_dev, "commit", "--allow-empty", "-m", "unlanded local history")
    else:
        status = local_dev / ".agent_bus/executors/recovery_status.json"
        status.parent.mkdir(parents=True)
        status.write_text(json.dumps(dict(state="working", active=True, owner_pid=os.getpid())))
        status_before = status.read_bytes()
    held_head = git(local_dev, "rev-parse", "HEAD")
    (local_dev / "tracked").write_bytes(b"held base WIP\n")
    (local_dev / "untracked-report").write_bytes(b"retained evidence\n")
    result = commit_executor.sync_primary_worktree_to_base(primary, "dev", log=lambda _: None,
                                                           source_authority_commit=authority)
    assert result["synced"] is True, result
    assert git(primary, "rev-parse", "HEAD") == authority
    assert result["all_owners_current"] is False, result
    base = result["base_worktree_sync"]
    assert base["state"] == "HOLD" and base["behind_count"] == 1, base
    assert base["primary"] == str(local_dev)
    assert git(local_dev, "rev-parse", "HEAD") == held_head
    assert (local_dev / "tracked").read_bytes() == b"held base WIP\n"
    assert (local_dev / "untracked-report").read_bytes() == b"retained evidence\n"
    assert git(primary, "stash", "list") == ""
    if hold == "live-owner":
        assert held_head == old and status.read_bytes() == status_before
        assert "live" in base["reason"].lower()
    else:
        assert "divergent" in base["reason"].lower()


@pytest.mark.parametrize("late_drift", [False, True], ids=["recovered-wip", "later-drift-holds"])
def test_landed_sync_admits_recovered_wip_and_rechecks_later_drift(native_lane, monkeypatch, late_drift):
    from mu.tools.executors import commit_executor
    primary, lane, git, _ = native_lane
    old = git(primary, "rev-parse", "HEAD")
    git(primary, "checkout", "-b", fixture_identity(lane, "founder"))
    local_dev = primary.parent / "WorkingRCX-local-dev"
    git(primary, "worktree", "add", str(local_dev), "dev")
    (lane / "landed").write_bytes(b"independent landed implementation\n")
    git(lane, "add", "landed")
    git(lane, "commit", "-m", "land disjoint change")
    git(lane, "push", "origin", "HEAD:dev")
    authority = git(lane, "rev-parse", "HEAD")
    git(primary, "fetch", "origin", "dev")
    (local_dev / "tracked").write_bytes(b"original staged implementation\n")
    git(local_dev, "add", "tracked")
    staged = git(local_dev, "rev-parse", ":tracked")
    private = b"original private implementation\n"
    (local_dev / "tracked").write_bytes(private)
    (local_dev / "tracked").chmod(0o600)

    class InterruptedStash(BaseException):
        pass

    def interrupt(stage, _manifest):
        if stage == "after_stash_before_publish":
            raise InterruptedStash()

    binding = commit_executor.bind_terminal_target_identity(local_dev, base_branch="dev")
    with pytest.raises(InterruptedStash):
        commit_executor.sync_primary_worktree_to_base(primary, "dev", target_identity=binding,
            checkpoint=interrupt, log=lambda _: None)
    journal = next((primary / ".git/rcx_primary_worktree_sync_transactions").glob("*/manifest.json"))
    pending = json.loads(journal.read_bytes())
    assert pending["state"] == "PREPARED" and pending["stash_oid"] is None
    assert git(local_dev, "rev-parse", ":tracked") != staged
    assert (local_dev / "tracked").read_bytes() == b"native code\n"
    assert git(primary, "stash", "list")

    edits = []
    if late_drift:
        transaction_state = fleet.transaction_state

        def admitted_then_exited_writer(target):
            admitted = transaction_state(target)
            if target == local_dev and not edits:
                assert admitted["index"]["tracked"][1] == staged
                assert (target / "tracked").read_bytes() == private
                (target / "tracked").write_bytes(b"later private implementation\n")
                edits.append(target)
            return admitted

        monkeypatch.setattr(fleet, "transaction_state", admitted_then_exited_writer)

    result = lifecycle.sync_landed_checkout_owners(primary, "dev")
    assert result["current"] and git(primary, "rev-parse", "HEAD") == authority, result
    base = result["base_worktree_sync"]
    recovered = base["recovered_transactions"]
    assert len(recovered) == 1 and recovered[0]["manifest_path"] == str(journal), base
    assert recovered[0]["state"] == "RECOVERED"
    assert recovered[0]["tracked_restored_paths"] == ["tracked"]
    assert json.loads(journal.read_bytes())["state"] == "RECOVERED"
    assert not base["recovery_hold"]
    assert git(local_dev, "rev-parse", ":tracked") == staged
    assert (local_dev / "tracked").stat().st_mode & 0o777 == 0o600
    assert git(primary, "stash", "list") == ""
    if late_drift:
        assert edits == [local_dev]
        assert base["state"] == "HOLD" and not base["synced"] and not result["all_owners_current"], base
        assert "automatic-base-sync-prepared" in base["reason"], base
        assert git(local_dev, "rev-parse", "HEAD") == old
        assert (local_dev / "tracked").read_bytes() == b"later private implementation\n"
    else:
        assert base["state"] == "CURRENT" and base["synced"] and result["all_owners_current"], base
        assert git(local_dev, "rev-parse", "HEAD") == authority
        assert (local_dev / "tracked").read_bytes() == private
        assert (local_dev / "landed").read_bytes() == b"independent landed implementation\n"


@pytest.mark.parametrize("shared_branch", [True, False], ids=["shared-holds", "isolated-completes"])
def test_parallel_fixture_process_identity_controls(native_lane, tmp_path, monkeypatch, shared_branch):
    """A real peer holds a shared branch, but cannot own another fixture's lane."""
    primary, lane, git, env = native_lane
    # Keep each process's probe bound to its own fixture root.
    with monkeypatch.context() as isolated:
        peer_primary, peer_lane, peer_git, peer_env = make_native_lane(tmp_path / "peer", isolated)
    branch = git(lane, "branch", "--show-current")
    peer_branch = peer_git(peer_lane, "branch", "--show-current")
    wave = fixture_identity(lane, "wave")
    peer_wave = fixture_identity(peer_lane, "wave")
    assert branch != peer_branch and wave != peer_wave
    if shared_branch:
        # Recreate the old cross-repository identity collision deliberately.
        peer_git(peer_lane, "branch", "-m", branch)
        peer_branch = branch
    directory = register_from_exited_owner(lane, env)
    identity = json.loads((directory / "terminal.json").read_bytes())["identity"]
    before = fleet.tree_manifest(lane)
    index = Path(git(lane, "rev-parse", "--absolute-git-dir")) / "index"
    index_before = index.read_bytes()
    program = (
        "import json,os,sys; from pathlib import Path; "
        "from mu.tools.executors import worktree_lifecycle as w; "
        "d=w.register_lane(Path(sys.argv[1]),sys.argv[3]); "
        "print(json.dumps(dict(pid=os.getpid(),record=str(d))),flush=True); "
        "sys.stdin.readline()"
    )
    peer = subprocess.Popen([sys.executable, "-c", program, str(peer_lane), peer_branch, peer_wave],
        cwd=peer_primary, env=peer_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True)
    evidence_path = tmp_path / "parallel-process-evidence.json"
    try:
        assert select.select([peer.stdout], [], [], 10)[0], "Peer registration timed out"
        ready = peer.stdout.readline()
        assert ready, "Peer exited before publishing its registration"
        owner = json.loads(ready)
        assert owner["pid"] == peer.pid and peer.poll() is None
        observed = subprocess.run(["ps", "-ww", "-p", str(peer.pid), "-o", "pid=,command="],
            capture_output=True, text=True, timeout=10, check=True)
        command = observed.stdout.strip()
        evidence = dict(shared_branch=shared_branch, identity=identity, peer=owner,
            peer_branch=peer_branch, peer_wave=peer_wave, process_command=command)
        evidence_path.write_text(json.dumps(evidence, indent=2) + "\n")
        assert str(lane) not in command and identity["git_dir"] not in command, evidence
        assert (branch in command) == shared_branch, evidence

        result = lifecycle.complete_pending(directory, delay=0)
        evidence["completion"] = result
        evidence_path.write_text(json.dumps(evidence, indent=2) + "\n")
        assert peer.poll() is None, evidence
        if shared_branch:
            assert result["state"] == "ESCALATED", evidence
            assert result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS
            attempts = sorted(directory.glob("attempt-*"))
            assert len(attempts) == lifecycle.MAX_ATTEMPTS
            for attempt in attempts:
                held = json.loads((attempt / "result.json").read_bytes())
                assert held["state"] == "PENDING", held
                assert held["reason"] == "Active process references target identity", held
            assert lane.is_dir() and fleet.tree_manifest(lane) == before
            assert index.read_bytes() == index_before
        else:
            assert result["state"] == "COMPLETE", evidence
            assert not lane.exists()
            destination = Path(result["destination"])
            assert (destination / "tracked").read_bytes() == b"native code\n"
            assert (destination / ".agent_bus/receipt.json").read_bytes() == b'{"native":"retained"}\n'
            assert [p.name for p in directory.glob("attempt-*")] == ["attempt-1"]
        assert git(primary, "rev-parse", branch) == identity["HEAD"]
        assert lifecycle.complete_pending(directory, delay=0) == result

        # The peer still owns its own lane with the isolated fixture identity.
        peer_record = Path(owner["record"])
        lifecycle.request_completion(peer_record, status="stopped")
        peer_before = fleet.tree_manifest(peer_lane)
        peer_result = lifecycle.complete_pending(peer_record, delay=0)
        evidence["live_owner_completion"] = peer_result
        evidence_path.write_text(json.dumps(evidence, indent=2) + "\n")
        assert peer_result["state"] == "ESCALATED", evidence
        assert peer_result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS
        assert "owner remains live" in peer_result["reason"]
        assert peer_lane.is_dir() and fleet.tree_manifest(peer_lane) == peer_before
        assert peer.poll() is None
    finally:
        if peer.poll() is None:
            peer.terminate()
        try:
            peer.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            peer.kill()
            peer.communicate(timeout=10)
    if shared_branch:
        # Releasing the sole colliding process restores idleness, but does not
        # reset the sealed completion or its consumed finite attempt budget.
        assert fleet.process_idle(identity)["probe"] == "lsof"
        saved = {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*.json")}
        assert lifecycle.complete_pending(directory, delay=0) == result
        assert {p: (directory / p).read_bytes() for p in saved} == saved


@pytest.mark.parametrize("config_source", ["system", "global"])
@pytest.mark.parametrize("operation", ["clean", "process"])
@pytest.mark.parametrize("same_head", [False, True])
def test_native_fixture_isolates_ambient_filters(
        tmp_path, monkeypatch, request, config_source, operation, same_head):
    real_git = shutil.which("git")
    assert real_git
    ambient = tmp_path / "runner config"
    ambient.mkdir()
    marker = ambient / "filter-executed"
    command = "touch " + shlex.quote(str(marker))
    config = ambient / "gitconfig"
    config.write_text(f'[filter "ambient-native"]\n\t{operation} = {json.dumps(command)}\n')
    wrapper = ambient / "git"
    if config_source == "system":
        inject = f"export GIT_CONFIG_SYSTEM={shlex.quote(str(config))}\n"
    else:
        # Model the default global config that Git reads only in the absence
        # of an explicit override, without changing the operator's HOME.
        inject = ('if [ "${GIT_CONFIG_GLOBAL+x}" != x ]; then\n'
                  f"  export GIT_CONFIG_GLOBAL={shlex.quote(str(config))}\nfi\n")
    wrapper.write_text(f'#!/bin/sh\n{inject}exec {shlex.quote(real_git)} "$@"\n')
    wrapper.chmod(0o700)
    ambient_path = str(ambient) + os.pathsep + os.environ["PATH"]
    monkeypatch.setenv("PATH", ambient_path)
    ambient_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    observed = subprocess.run(["git", "config", "--get", f"filter.ambient-native.{operation}"],
        env=ambient_env, capture_output=True, text=True, check=True)
    assert observed.stdout.strip() == command

    primary, lane, git, env = request.getfixturevalue("native_lane")
    head = git(primary, "rev-parse", "HEAD")
    # Reproduce the census failure with the runner's Git, then restore the
    # fixture wrapper. Inherited GIT_* isolation alone cannot protect this probe.
    with monkeypatch.context() as exposed:
        exposed.setenv("PATH", ambient_path)
        inventory = lifecycle.useful_work(str(lane), head)
        assert inventory["status"] == "UNKNOWN", inventory
        assert any("configured clean/process filters" in error.get("message", "")
                   for error in inventory["errors"])
        assert lane.is_dir() and not marker.exists()
    inventory = lifecycle.useful_work(str(lane), head)
    assert inventory["status"] == "COVERED", inventory
    assert inventory["errors"] == []
    if same_head:
        (lane / "tracked").write_bytes(b"retained native implementation\n")
        git(lane, "add", "tracked")
        git(lane, "commit", "-m", "retained implementation")
        head = git(lane, "rev-parse", "HEAD")
        stopped = register_from_exited_owner(lane, env)
        first = lifecycle.complete_pending(stopped, delay=0)
        assert first["state"] == "ESCALATED" and lane.is_dir(), first
        inventory = json.loads(Path(first["landing_owner"]["evidence"]).read_bytes())
        assert inventory["status"] == "NEEDS_LANDING" and inventory["errors"] == [], inventory
        original = {p.relative_to(stopped): p.read_bytes()
                    for p in stopped.rglob("*") if p.is_file()}
        git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
        git(primary, "push", "origin", "dev")
        assert git(lane, "rev-parse", "HEAD") == head
    directory = register_from_exited_owner(lane, env, role="commit", closeout=True,
        status="success", result=dict(status="success", merge_sha=head))
    if same_head:
        assert directory != stopped
        assert json.loads((directory / "predecessor.json").read_bytes())["attempts_used"] == 1
    closeout = (directory / "closeout.json").read_bytes()
    # Exercise the standalone worker too: its fresh imports and Git probes
    # must inherit fixture isolation, including same-HEAD continuation.
    worker = subprocess.run([sys.executable, str(Path(lifecycle.__file__)),
        "--record", str(directory), "--complete"], cwd=primary, env=env,
        capture_output=True, text=True, timeout=60)
    assert worker.returncode == 0, worker.stderr + worker.stdout
    completed = json.loads(worker.stdout)
    assert completed["state"] == "COMPLETE", completed
    assert not lane.exists() and not marker.exists()
    assert (directory / "closeout.json").read_bytes() == closeout
    assert lifecycle.complete_pending(directory, delay=0) == completed
    if same_head:
        assert [p.name for p in directory.glob("attempt-*")] == ["attempt-2"]
        assert {p: (stopped / p).read_bytes() for p in original} == original
        assert lifecycle.complete_pending(stopped, delay=0) == first


@pytest.mark.parametrize("operation", ["clean", "process"])
def test_worktree_filters_retain_unknown_inventory_and_closeout(native_lane, operation):
    primary, lane, git, env = native_lane
    marker = primary.parent / "filter-executed"
    git(primary, "config", "extensions.worktreeConfig", "true")
    git(lane, "config", "--worktree", f"filter.native-retained.{operation}",
        "touch " + shlex.quote(str(marker)))
    (primary / ".git/info/attributes").write_text("tracked filter=native-retained\n")
    directory = register_from_exited_owner(lane, env, role="commit", closeout=True,
        status="success", result=dict(status="success", merge_sha=git(lane, "rev-parse", "HEAD")))
    closeout = (directory / "closeout.json").read_bytes()
    terminal = (directory / "terminal.json").read_bytes()
    before = fleet.tree_manifest(lane)
    index = Path(git(lane, "rev-parse", "--absolute-git-dir")) / "index"
    index_before = index.read_bytes()

    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED", result
    inventory = json.loads(Path(result["landing_owner"]["evidence"]).read_bytes())
    assert inventory["status"] == "UNKNOWN"
    assert any("configured clean/process filters" in error.get("message", "") for error in inventory["errors"])
    assert lane.is_dir() and not marker.exists()
    assert fleet.tree_manifest(lane) == before and index.read_bytes() == index_before
    assert (directory / "closeout.json").read_bytes() == closeout
    assert (directory / "terminal.json").read_bytes() == terminal
    assert not any((directory / "attempt-1" / name).exists() for name in (
        "before.tar", "gitdir-before.tar", "preparation.json", "move-started.json", "worktree"))
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert [p.name for p in directory.glob("attempt-*")] == ["attempt-1"]


@pytest.mark.parametrize("status", ["success", "stopped", "failed", "superseded"])
def test_terminal_completion_preserves_lane_history_and_survives_source_absence(native_lane, status):
    primary, lane, git, env = native_lane
    original = git(lane, "rev-parse", "HEAD")
    directory = register_from_exited_owner(lane, env, status=status)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "COMPLETE", result
    destination = Path(result["destination"])
    assert not lane.exists() and destination.is_dir()
    assert (destination / "tracked").read_bytes() == b"native code\n"
    assert (destination / ".agent_bus/receipt.json").read_bytes() == b'{"native":"retained"}\n'
    assert git(primary, "rev-parse", fixture_identity(lane, "branch")) == original
    assert str(destination) in git(primary, "worktree", "list", "--porcelain")
    recorded = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert {p.name: p.read_bytes() for p in directory.glob("*.json")} == recorded
    assert not lane.exists()


def captured_orphan_status(lane, source_index, owner_pid):
    capture = REPO_ROOT / (
        "reports/control_plane/workingrcx-fleet-orphan-owner-retirement-r1-2026-09-23_orphan_owner_evidence.json")
    row = next(row for row in json.loads(capture.read_bytes())["rows"]
               if row["old_source_index"] == source_index)
    value = json.loads(row["records"][0]["raw"])
    value["owner_pid"] = owner_pid
    if value["child_pid"]:
        value["child_pid"] = owner_pid
    status = lane / row["records"][0]["path"]
    status.parent.mkdir(parents=True)
    status.write_bytes(fleet.encoded(value))
    return status


@pytest.mark.parametrize("source_index", [32, 45, 54])
@pytest.mark.parametrize("useful_work", [False, True])
def test_native_completion_uses_shared_orphan_admission_and_keeps_landing_ownership(
        native_lane, source_index, useful_work):
    primary, lane, git, env = native_lane
    owner = subprocess.Popen([sys.executable, "-c", "pass"], env=env)
    owner.wait(timeout=10)
    status = captured_orphan_status(lane, source_index, owner.pid)
    original = status.read_bytes()
    if useful_work:
        (lane / "tracked").write_bytes(b"original unlanded staged work\n")
        git(lane, "add", "tracked")
    directory = register_from_exited_owner(lane, env)
    terminal = (directory / "terminal.json").read_bytes()
    before = fleet.tree_manifest(lane)
    result = lifecycle.complete_pending(directory, delay=0)
    if useful_work:
        assert result["state"] == "ESCALATED", result
        assert result["landing_owner"]["source"] == str(lane)
        assert fleet.tree_manifest(lane) == before
        assert not (directory / "attempt-1" / "before.tar").exists()
    else:
        assert result["state"] == "COMPLETE", result
        destination = Path(result["destination"])
        assert not lane.exists()
        assert (destination / status.relative_to(lane)).read_bytes() == original
        assert result["outcome"]["process_checks"][0]["native_ownership"]["orphaned_recovery"]
    assert (directory / "terminal.json").read_bytes() == terminal
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert [p.name for p in directory.glob("attempt-*")] == ["attempt-1"]


def test_live_recovery_owner_exhaustion_cannot_be_reset_after_owner_exits(native_lane):
    primary, lane, git, env = native_lane
    owner = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                             stdin=subprocess.PIPE, env=env)
    try:
        status = captured_orphan_status(lane, 32, owner.pid)
        directory = register_from_exited_owner(lane, env)
        before = fleet.tree_manifest(lane)
        result = lifecycle.complete_pending(directory, delay=0)
        assert result["state"] == "ESCALATED", result
        assert len(list(directory.glob("attempt-*"))) == 3
        assert fleet.tree_manifest(lane) == before
        evidence = fleet.tree_manifest(directory)
    finally:
        owner.communicate(timeout=10)
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert fleet.tree_manifest(directory) == evidence
    assert fleet.tree_manifest(lane) == before
    assert json.loads(status.read_bytes())["active"] is True


def test_stopped_useful_candidate_retains_exact_landing_owner(native_lane):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"unlanded staged implementation\n")
    git(lane, "add", "tracked")
    directory = register_from_exited_owner(lane, env)
    before = fleet.tree_manifest(lane)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED"
    assert result["landing_owner"]["branch"] == "refs/heads/" + fixture_identity(lane, "branch")
    assert fleet.tree_manifest(lane) == before
    evidence = json.loads(Path(result["landing_owner"]["evidence"]).read_text())
    assert evidence["status"] == "NEEDS_LANDING"
    assert evidence["changes"][0]["path"] == "tracked"
    inspected = subprocess.run(shlex.split(result["next_action"]), env=env,
                               capture_output=True, text=True, check=False)
    assert inspected.returncode == 3
    assert json.loads(inspected.stdout) == result
    assert Path(result["evidence"]).is_dir()
    assert "land or prove dev coverage" in result["required_resolution"]


@pytest.mark.parametrize("status", ["success", "stopped", "failed"])
@pytest.mark.parametrize("work", ["covered", "unlanded"])
def test_detached_completion_inventories_exact_landing_owner_without_retirement(native_lane, status, work):
    primary, lane, git, env = native_lane
    base = git(primary, "rev-parse", "HEAD")
    git(lane, "checkout", "--detach")
    if work == "unlanded":
        (lane / "committed").write_bytes(b"detached-only implementation\n")
        git(lane, "add", "committed")
        git(lane, "commit", "-m", "detached work to land")
        (lane / "tracked").write_bytes(b"staged implementation\n")
        git(lane, "add", "tracked")
        (lane / "tracked").write_bytes(b"unstaged implementation\n")
        (lane / "untracked").write_bytes(b"new implementation\n")
    head = git(lane, "rev-parse", "HEAD")
    directory = register_from_exited_owner(lane, env, status=status)
    index = Path(git(lane, "rev-parse", "--absolute-git-dir")) / "index"
    index_before = index.read_bytes()
    before = fleet.tree_manifest(lane)
    terminal_before = (directory / "terminal.json").read_bytes()

    result = lifecycle.complete_pending(directory, delay=0)

    assert result["state"] == "ESCALATED", result
    assert "Detached" in result["reason"]
    assert result["landing_owner"] == dict(wave_id=fixture_identity(lane, "wave"), branch="",
        head=head, source=str(lane), evidence=str(directory / "attempt-1/useful-work.json"))
    inventory = json.loads(Path(result["landing_owner"]["evidence"]).read_bytes())
    assert inventory["comparison_commit"] == base
    assert inventory["errors"] == [] and inventory["local_refs"] == []
    assert inventory["status"] == ("NEEDS_LANDING" if work == "unlanded" else "COVERED")
    if work == "unlanded":
        assert inventory["local_commits"] == [head]
        assert inventory["local_commit_changes"][0]["paths"] == ["committed"]
        assert [change["path"] for change in inventory["changes"]] == ["tracked", "untracked"]
        tracked = inventory["changes"][0]
        assert tracked["index"][1] == git(lane, "rev-parse", ":tracked")
        assert tracked["worktree"][1] == git(lane, "hash-object", "tracked")
        assert tracked["index"] != tracked["worktree"]
        assert inventory["staged_patch_sha256"] == fleet.digest(fleet.git(lane,
            "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames", "--cached"))
        assert inventory["unstaged_patch_sha256"] == fleet.digest(fleet.git(lane,
            "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames"))
    else:
        assert inventory["local_commits"] == [] and inventory["changes"] == []
    assert fleet.tree_manifest(lane) == before and index.read_bytes() == index_before
    assert git(lane, "rev-parse", "HEAD") == head
    assert git(primary, "rev-parse", fixture_identity(lane, "branch")) == base
    assert (directory / "terminal.json").read_bytes() == terminal_before
    assert [p.name for p in directory.glob("attempt-*")] == ["attempt-1"]
    assert not any((directory / "attempt-1" / name).exists() for name in (
        "before.tar", "gitdir-before.tar", "preparation.json", "move-started.json", "worktree"))
    receipts = {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*.json")}
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*.json")} == receipts
    assert lane.is_dir() and index.read_bytes() == index_before


@pytest.mark.parametrize("drift", ["head", "branch"])
def test_detached_completion_rejects_changed_terminal_identity(native_lane, drift):
    _, lane, git, env = native_lane
    git(lane, "checkout", "--detach")
    directory = register_from_exited_owner(lane, env)
    terminal = (directory / "terminal.json").read_bytes()
    if drift == "head":
        git(lane, "commit", "--allow-empty", "-m", "later detached identity")
    else:
        git(lane, "checkout", fixture_identity(lane, "branch"))
    before = fleet.tree_manifest(lane)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == 3
    assert result["reason"] == "Detached native completion identity drift"
    assert "landing_owner" not in result
    assert not list(directory.glob("attempt-*/useful-work.json"))
    assert fleet.tree_manifest(lane) == before
    assert (directory / "terminal.json").read_bytes() == terminal


def test_stopped_pr_retains_its_surviving_disposition_owner(native_lane):
    primary, lane, git, env = native_lane
    from mu.tools.executors import pr_disposition_executor
    owner = dict(task_id="[FLEET-NATIVE-LIFECYCLE-PREVENTION]", wave_id=fixture_identity(lane, "wave"),
                 packet=f"reports/control_plane/{fixture_identity(lane, 'wave')}.md")
    observed = pr_disposition_executor.record_native_pr_lifecycle(primary / ".git", number=123,
        head=git(lane, "rev-parse", "HEAD"), branch=fixture_identity(lane, "branch"), owner=owner,
        state="STOPPED", detail="retained native PR")
    before = Path(observed["path"]).read_bytes()
    directory = register_from_exited_owner(lane, env, result={
        "pr_number": 123, "pr_lifecycle": {"path": observed["path"], "owner": owner, "state": "STOPPED"}})
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED"
    assert result["pr_owner"]["owner"] == owner and result["pr_number"] == 123
    assert lane.exists() and Path(observed["path"]).read_bytes() == before


@pytest.mark.parametrize("status", ["success", "stopped"])
@pytest.mark.parametrize("edit", ["staged", "unstaged", "index_only", "untracked"])
def test_completion_rechecks_inventory_before_preservation_admission(native_lane, monkeypatch, status, edit):
    primary, lane, git, env = native_lane
    directory = register_from_exited_owner(lane, env, status=status)
    terminal = (directory / "terminal.json").read_bytes()
    original = (lane / "tracked").read_bytes()
    index = Path(git(lane, "rev-parse", "--absolute-git-dir")) / "index"
    inventory = lifecycle.useful_work
    changed = {}

    def inventory_then_exited_writer(path, base):
        observed = inventory(path, base)
        if not changed:
            assert observed["status"] == "COVERED"
            name = "new-code" if edit == "untracked" else "tracked"
            (lane / name).write_bytes(b"valuable implementation after coverage observation\n")
            if edit in {"staged", "index_only"}:
                git(lane, "add", name)
            if edit == "index_only":
                (lane / name).write_bytes(original)
            changed.update(manifest=fleet.tree_manifest(lane), index=index.read_bytes(),
                           head=git(lane, "rev-parse", "HEAD"), path=name)
            assert inventory(path, base)["status"] == "NEEDS_LANDING"
        return observed

    # Only inject the completed edit; real ownership, inventory, preservation
    # and Git transaction checks still run against the disposable repositories.
    monkeypatch.setattr(lifecycle, "useful_work", inventory_then_exited_writer)
    result = lifecycle.complete_pending(directory, delay=0)

    assert result["state"] == "ESCALATED", result
    assert lane.is_dir()
    assert fleet.tree_manifest(lane) == changed["manifest"]
    assert index.read_bytes() == changed["index"]
    assert git(primary, "rev-parse", fixture_identity(lane, "branch")) == changed["head"]
    assert (directory / "terminal.json").read_bytes() == terminal
    first = json.loads((directory / "attempt-1/result.json").read_text())
    assert first["state"] == "PENDING" and first["outcome"]["status"] == "HOLD"
    assert "useful-work/index identity changed" in first["reason"]
    old_inventory = (directory / "attempt-1/useful-work.json").read_bytes()
    assert json.loads(old_inventory)["status"] == "COVERED"
    owner = result["landing_owner"]
    assert owner["source"] == str(lane) and owner["head"] == changed["head"]
    assert owner["evidence"] == str(directory / "attempt-2/useful-work.json")
    evidence = json.loads(Path(owner["evidence"]).read_text())
    assert evidence["status"] == "NEEDS_LANDING"
    assert [row["path"] for row in evidence["changes"]] == [changed["path"]]
    assert sorted(p.name for p in directory.glob("attempt-*")) == ["attempt-1", "attempt-2"]
    for attempt in directory.glob("attempt-*"):
        assert not any((attempt / name).exists() for name in (
            "before.tar", "gitdir-before.tar", "preparation.json", "move-started.json", "worktree"))
    assert lifecycle.complete_pending(directory, delay=0) == result
    assert (directory / "attempt-1/useful-work.json").read_bytes() == old_inventory
    assert lane.is_dir() and not (directory / "attempt-3").exists()


def test_live_registered_owner_cannot_be_retired(native_lane):
    _, lane, _, _ = native_lane
    directory = lifecycle.register_lane(lane, fixture_identity(lane, "wave"))
    lifecycle.request_completion(directory, status="stopped")
    before = fleet.tree_manifest(lane)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == 3
    assert "owner remains live" in result["reason"]
    assert fleet.tree_manifest(lane) == before
    assert len(list(directory.glob("attempt-*"))) == 3


def test_native_completion_late_index_drift_keeps_explicit_landing_owner(native_lane, monkeypatch):
    primary, lane, git, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    preserve = fleet.preserve_archive

    def archive_then_change_index(root, output, manifest):
        preserve(root, output, manifest)
        if root == lane and output.name == "before.tar":
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=lane,
                input=b"late index-only implementation\n", env=env, check=True, capture_output=True).stdout.decode().strip()
            git(lane, "update-index", "--cacheinfo", "100644," + blob + ",tracked")

    monkeypatch.setattr(fleet, "preserve_archive", archive_then_change_index)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED", result
    assert lane.exists()
    assert result["landing_owner"]
    assert git(lane, "show", ":tracked") == "late index-only implementation"
    assert (lane / "tracked").read_bytes() == b"native code\n"
    first = json.loads((directory / "attempt-1/result.json").read_bytes())
    assert first["landing_owner"]["status"] == "UNRESOLVED_TRANSACTION_DRIFT"


def test_completed_native_receipt_detects_retired_index_only_drift(native_lane):
    _, lane, git, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "COMPLETE", result
    destination = Path(result["destination"])
    terminal = (directory / "completion.json").read_bytes()
    git(destination, "update-index", "--chmod=+x", "tracked")
    with pytest.raises(fleet.Hold, match="transaction drift"):
        lifecycle.complete_pending(directory, delay=0)
    assert not lane.exists()
    assert (directory / "completion.json").read_bytes() == terminal


@pytest.mark.parametrize("fault", [None, "dependency", "interrupted"])
def test_supported_committed_recovery_retains_original_0600_owner_without_fleet_replay(native_lane, fault):
    from mu.tools.executors import commit_executor
    primary, lane, git, env = native_lane
    dependencies = list(fleet.SYNC_RECOVERY_DEPENDENCIES)
    for name in dependencies:
        destination = primary / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((REPO_ROOT / name).read_bytes())
    git(primary, "add", ".")
    git(primary, "commit", "-m", "committed native repair")
    git(primary, "push", "origin", "dev")
    authority = git(primary, "rev-parse", "HEAD")
    (lane / "tracked").write_text("original staged owner\n")
    git(lane, "add", "tracked")
    (lane / "tracked").write_text("original private bytes\n")
    (lane / "tracked").chmod(0o600)
    class PendingStash(BaseException):
        pass
    def checkpoint(stage, manifest):
        if stage == "after_stash_before_publish":
            raise PendingStash()
    binding = commit_executor.bind_terminal_target_identity(lane, base_branch="dev")
    with pytest.raises(PendingStash):
        commit_executor.sync_primary_worktree_to_base(primary, "dev", target_identity=binding,
            checkpoint=checkpoint, log=lambda _: None)
    journal = next((primary / ".git/rcx_primary_worktree_sync_transactions").glob("*/manifest.json"))
    pending = json.loads(journal.read_bytes())
    assert pending["stash_oid"] is None and pending["state"] == "PREPARED"
    assert pending["tracked_snapshots"]["tracked"]["worktree"]["mode"] == 0o600
    pending.update(state="HOLD", hold_reason="transaction worktree identity mismatch")
    journal.write_text(json.dumps(pending))
    original_journal = journal.read_bytes()
    stashes = git(primary, "stash", "list", "--format=%H")
    recovery = journal.parent
    if fault == "dependency":
        (primary / dependencies[0]).write_text("uncommitted recovery code\n")
        git(primary, "add", dependencies[0])
    elif fault == "interrupted":
        recovery.mkdir(parents=True, exist_ok=True)
        (recovery / "fleet-recovery-claim.json").write_text("{}")
    if fault:
        with pytest.raises(fleet.Hold):
            lifecycle.recover_pending_sync(journal, authority_commit=authority)
        assert journal.read_bytes() == original_journal
        assert git(primary, "stash", "list", "--format=%H") == stashes
    else:
        assert lifecycle.main(["--record", str(journal), "--recover-sync", "--authority-commit", authority]) == 0
        assert lane.exists() and git(lane, "rev-parse", "HEAD") == authority
        assert (lane / "tracked").read_text() == "original private bytes\n"
        assert (lane / "tracked").stat().st_mode & 0o777 == 0o600
        saved = {p.name: p.read_bytes() for p in recovery.glob("*.json")}
        assert lifecycle.main(["--record", str(journal), "--recover-sync", "--authority-commit", authority]) == 0
        assert saved == {p.name: p.read_bytes() for p in recovery.glob("*.json")}


def test_interrupted_claim_never_repeats_ambiguous_mutation(native_lane):
    _, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env)
    (directory / "attempt-1").mkdir()
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED"
    assert "no replay" in result["reason"]
    assert not (directory / "attempt-2").exists()
    assert lane.exists()


def test_new_native_commit_gets_fresh_completion_without_replaying_stopped_owner(native_lane):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"useful implementation to land\n")
    git(lane, "add", "tracked")
    stopped = register_from_exited_owner(lane, env)
    first = lifecycle.complete_pending(stopped, delay=0)
    assert first["state"] == "ESCALATED"
    old = {name: (stopped / name).read_bytes() for name in ("terminal.json", "completion.json")}
    git(lane, "commit", "-m", "native landing of retained work")
    git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
    git(primary, "push", "origin", "dev")
    successor = register_from_exited_owner(lane, env, status="success")
    assert successor != stopped
    result = lifecycle.complete_pending(successor, delay=0)
    assert result["state"] == "COMPLETE", result
    assert not lane.exists()
    assert {name: (stopped / name).read_bytes() for name in old} == old
    assert lifecycle.complete_pending(stopped, delay=0) == first
    assert len(list(stopped.glob("attempt-*"))) == 1


@pytest.mark.parametrize("status", ["merged", "success"])
def test_same_head_merge_completes_with_immutable_stopped_evidence(native_lane, status):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"committed implementation to land\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "retained native implementation")
    head = git(lane, "rev-parse", "HEAD")
    stopped = register_from_exited_owner(lane, env)
    first = lifecycle.complete_pending(stopped, delay=0)
    assert first["state"] == "ESCALATED" and first.get("landing_owner", {}).get("head") == head, first
    assert [p.name for p in stopped.glob("attempt-*")] == ["attempt-1"]
    old = {p.relative_to(stopped): p.read_bytes() for p in stopped.rglob("*") if p.is_file()}
    git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
    git(primary, "push", "origin", "dev")
    assert git(lane, "rev-parse", "HEAD") == head
    assert lifecycle.useful_work(str(lane), head)["status"] == "COVERED"

    successor = register_from_exited_owner(lane, env, status=status, result={"merge_sha": head})
    assert successor != stopped
    terminal = json.loads((successor / "terminal.json").read_text())
    assert terminal["status"] == status and terminal["merge_sha"] == head
    assert lifecycle.request_completion(stopped, status=status, result={"merge_sha": head})["record"] == str(successor)
    completed = lifecycle.complete_pending(successor, delay=0)
    assert completed["state"] == "COMPLETE", completed
    assert not lane.exists()
    assert (Path(completed["destination"]) / "tracked").read_bytes() == b"committed implementation to land\n"
    assert {p: (stopped / p).read_bytes() for p in old} == old
    assert lifecycle.complete_pending(stopped, delay=0) == first
    assert lifecycle.complete_pending(successor, delay=0) == completed
    assert lifecycle.request_completion(stopped, status="success")["record"] == str(successor)
    assert len(list(stopped.glob("attempt-*"))) == 1
    assert [p.name for p in successor.glob("attempt-*")] == ["attempt-2"]


def test_same_head_merge_keeps_consumed_attempt_budget(native_lane, monkeypatch):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"retained committed work\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "retained work")
    head = git(lane, "rev-parse", "HEAD")
    stopped = register_from_exited_owner(lane, env)
    first = lifecycle.complete_pending(stopped, delay=0)
    assert first["state"] == "ESCALATED" and first.get("landing_owner", {}).get("head") == head, first
    assert [p.name for p in stopped.glob("attempt-*")] == ["attempt-1"]
    git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
    git(primary, "push", "origin", "dev")
    successor = register_from_exited_owner(lane, env, status="merged", result={"merge_sha": head})
    assert successor != stopped
    assert json.loads((successor / "predecessor.json").read_bytes())["attempts_used"] == 1
    monkeypatch.setattr(fleet, "_absent_pid", lambda _pid: False)
    result = lifecycle.complete_pending(successor, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == 3
    assert sorted(p.name for p in successor.glob("attempt-*")) == ["attempt-2", "attempt-3"]
    again = lifecycle.request_completion(stopped, status="success", result={"merge_sha": head})
    assert again["record"] == str(successor)
    assert lifecycle.complete_pending(Path(again["record"]), delay=0) == result
    assert lane.exists()


@pytest.mark.parametrize("authority", ["unlanded", "unrelated"])
def test_same_head_successor_requires_verified_merge_authority(native_lane, authority):
    primary, lane, git, env = native_lane
    base = git(primary, "rev-parse", "HEAD")
    (lane / "tracked").write_bytes(b"still unlanded work\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "unlanded work")
    head = git(lane, "rev-parse", "HEAD")
    stopped = register_from_exited_owner(lane, env)
    first = lifecycle.complete_pending(stopped, delay=0)
    assert first["state"] == "ESCALATED" and first.get("landing_owner", {}).get("head") == head, first
    before = fleet.tree_manifest(lane)
    with pytest.raises(fleet.Hold, match="merge authority"):
        lifecycle.request_completion(stopped, status="merged",
            result={"merge_sha": head if authority == "unlanded" else base})
    assert not list(stopped.glob("successor-*.json"))
    assert lifecycle.complete_pending(stopped, delay=0) == first
    assert fleet.tree_manifest(lane) == before


@pytest.mark.parametrize("stdout,stderr", [
    ("", "lsof: WARNING: can't stat() smbfs file system /unavailable-mount\n"),
    ("p123\ncunknown\n", ""),
])
def test_same_head_process_hold_cannot_become_verified_escalation(native_lane, stdout, stderr):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"retained implementation\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "retained implementation")
    head = git(lane, "rev-parse", "HEAD")
    response = Path(env["RCX_TEST_LSOF_RESPONSE"])
    response.write_text(json.dumps(dict(returncode=1, stdout=stdout, stderr=stderr)))
    stopped = register_from_exited_owner(lane, env)
    first = lifecycle.complete_pending(stopped, delay=0)
    assert first["state"] == "ESCALATED" and first["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, first
    assert "uncertain lsof evidence" in first["reason"] and not first.get("landing_owner"), first
    attempts = sorted(stopped.glob("attempt-*"))
    assert [p.name for p in attempts] == [f"attempt-{n}" for n in range(1, lifecycle.MAX_ATTEMPTS + 1)]
    assert all(json.loads((p / "result.json").read_bytes())["state"] == "PENDING" for p in attempts)
    saved = {p: p.read_bytes() for p in stopped.rglob("*") if p.is_file()}
    git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
    git(primary, "push", "origin", "dev")
    # Later clear evidence and a landed HEAD cannot reset consumed claims or
    # turn an OS hold into the required useful-work/failed-closeout evidence.
    response.write_text(json.dumps(dict(returncode=1, stdout="", stderr="")))
    before = fleet.tree_manifest(lane)
    with pytest.raises(fleet.Hold, match="verified pre-mutation escalation"):
        lifecycle.request_completion(stopped, status="merged", result={"merge_sha": head})
    assert not (stopped / "merged-successor.json").exists()
    assert {p: p.read_bytes() for p in saved} == saved
    assert lifecycle.complete_pending(stopped, delay=0) == first
    assert sorted(stopped.glob("attempt-*")) == attempts
    assert fleet.tree_manifest(lane) == before


def test_same_head_merge_cannot_replay_an_interrupted_attempt(native_lane):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"retained committed work\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "retained work")
    head = git(lane, "rev-parse", "HEAD")
    stopped = register_from_exited_owner(lane, env)
    attempt = stopped / "attempt-1"
    attempt.mkdir()
    (attempt / "move-started.json").write_text('{"state":"OUTCOME_UNKNOWN"}\n')
    first = lifecycle.complete_pending(stopped, delay=0)
    assert "no replay" in first["reason"]
    old = {p.relative_to(stopped): p.read_bytes() for p in stopped.rglob("*") if p.is_file()}
    git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
    git(primary, "push", "origin", "dev")
    with pytest.raises(fleet.Hold, match="pre-mutation"):
        lifecycle.request_completion(stopped, status="merged", result={"merge_sha": head})
    assert not list(stopped.glob("successor-*.json"))
    assert {p: (stopped / p).read_bytes() for p in old} == old
    assert not (stopped / "attempt-2").exists() and lane.exists()


def test_same_head_successor_rechecks_immutable_predecessor_before_completion(native_lane):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"retained committed work\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "retained work")
    head = git(lane, "rev-parse", "HEAD")
    stopped = register_from_exited_owner(lane, env)
    first = lifecycle.complete_pending(stopped, delay=0)
    assert first["state"] == "ESCALATED" and first.get("landing_owner", {}).get("head") == head, first
    git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
    git(primary, "push", "origin", "dev")
    successor = register_from_exited_owner(lane, env, status="merged", result={"merge_sha": head})
    assert successor != stopped
    evidence = stopped / "attempt-1/primary-sync.json"
    evidence.write_bytes(evidence.read_bytes() + b"\n")
    with pytest.raises(fleet.Hold, match="predecessor evidence changed"):
        lifecycle.complete_pending(successor, delay=0)
    assert not list(successor.glob("attempt-*")) and lane.exists()


@pytest.mark.parametrize("already_merged,consumed", [(False, 0), (True, 0), (True, 1)])
def test_live_dispatcher_failed_then_successful_commit_children_complete_after_exit(
        native_lane, already_merged, consumed):
    """Exercise the real owner processes, durable APIs and retirement transaction."""
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"live parent implementation\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "implementation retained across commit retry")
    head = git(lane, "rev-parse", "HEAD")
    if already_merged:
        git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
        git(primary, "push", "origin", "dev")
    # The real dispatcher and commit lifecycle boundaries run in separate
    # processes. The fixture supplies the mechanical commit body, recovery
    # decision and lsof observations; owner, closeout and worker code stays real.
    child_program = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from mu.tools.executors import commit_executor as commit
lane = Path(sys.argv[1])
result = json.loads(sys.argv[2])
handoff = dict(wave_id=sys.argv[4], pre_commit_receipt_path='.agent_bus/receipt.json')
def mechanical_body(*args, **kwargs):
    if result.get('merge_sha'):
        cleanup = commit._post_merge_cleanup(cleanup_root=lane, repo_root=lane,
            target_branch=sys.argv[3], base_branch='dev', wave_id=sys.argv[4],
            log=lambda _: None, terminal_result=result)
        assert cleanup['completion_state'] == 'PENDING', cleanup
    return result
with patch.object(commit, '_run_commit_pipeline_impl', side_effect=mechanical_body), \
     patch.object(commit, '_commit_lifecycle_pager_enabled', return_value=False):
    outcome = commit.run_commit_pipeline(handoff, repo_root=lane)
pending = outcome['worktree_completion']
print(json.dumps(dict(record=pending['record'], pending=pending, pid=os.getpid(),
                      parent=os.getppid(), status=outcome['status'])))
raise SystemExit(0 if outcome['status'] == 'success' else 1)
"""
    parent_program = """
import contextlib, io, json, os, subprocess, sys
from pathlib import Path
from unittest.mock import patch
from mu.tools.executors import executor_dispatch as dispatch
lane = Path(sys.argv[1])
results = [json.loads(sys.argv[3]), json.loads(sys.argv[4])]
handoff = lane / '.agent_bus/executors/phase_b_handoff.json'
handoff.parent.mkdir(parents=True, exist_ok=True)
handoff.write_text(json.dumps(dict(wave_id=sys.argv[6])))
args = dispatch.build_surface_parser().parse_args(['commit', '--handoff', str(handoff)])
children = []
output = sys.stdout
def executor(command, **kwargs):
    assert len(children) < 2, 'dispatcher replayed a consumed child'
    run = subprocess.run([sys.executable, '-c', sys.argv[2], str(lane),
                          json.dumps(results[len(children)]), sys.argv[5], sys.argv[6]],
                         capture_output=True, text=True)
    if not run.stdout:
        raise AssertionError(run.stderr)
    value = json.loads(run.stdout)
    assert value['parent'] == os.getpid()
    assert 'worker_pid' not in value['pending'], value
    children.append(value)
    print(run.stdout.strip(), file=output, flush=True)
    if len(children) == 2:
        assert sys.stdin.readline().strip() == 'complete'
    return run
def recovery(*args, **kwargs):
    assert len(children) == 1
    assert sys.stdin.readline().strip() == 'retry'
    return dict(recovered=True)
with contextlib.redirect_stdout(io.StringIO()) as captured, \
     patch.object(dispatch, '_run_executor_in_group', side_effect=executor), \
     patch.object(dispatch, 'attempt_recovery', side_effect=recovery):
    status = dispatch.run_recoverable_surface_command(args, repo_root=lane, config={})
assert status == 0, captured.getvalue()
assert len(children) == 2
print(json.dumps(dict(dispatch_exit=status, children=len(children))), flush=True)
"""
    failed = dict(status="error", step="post_merge" if already_merged else "wait_ci",
                  errors=["first commit child failed"])
    if already_merged:
        failed["merge_sha"] = head
    success = dict(status="success", merge_sha=head)
    earlier = None
    if consumed:
        earlier = register_from_exited_owner(lane, env, role="commit", closeout=True,
            status="merged", result=failed)
        previous = lifecycle.complete_pending(earlier, delay=0)
        assert previous["reason"] == lifecycle.FAILED_CLOSEOUT_REASON
        earlier_bytes = {p.relative_to(earlier): p.read_bytes()
                         for p in earlier.rglob("*") if p.is_file()}
    parent = subprocess.Popen([sys.executable, "-c", parent_program, str(lane), child_program,
        json.dumps(failed), json.dumps(success), fixture_identity(lane, "branch"),
        fixture_identity(lane, "wave")], cwd=primary, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def child_result():
        line = parent.stdout.readline()
        if not line:
            output, errors = parent.communicate(timeout=10)
            pytest.fail(errors + output, pytrace=False)
        value = json.loads(line)
        assert parent.poll() is None
        assert value["parent"] == parent.pid
        assert value["pending"]["continuation"] == "dispatcher terminal finally owns the bounded child"
        assert value["pending"]["state"] == "PENDING"
        return Path(value["record"]), value["pid"]

    try:
        stopped, failed_pid = child_result()
        assert not (stopped / "completion.json").exists()
        assert not list(stopped.glob("attempt-*"))
        old = {p.relative_to(stopped): p.read_bytes() for p in stopped.rglob("*") if p.is_file()}
        assert json.loads(old[Path("closeout.json")])["result"] == failed
        if not already_merged:
            git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
            git(primary, "push", "origin", "dev")
        assert git(lane, "rev-parse", "HEAD") == head
        receipt = lane / ".agent_bus/receipt.json"
        receipt.write_bytes(b'{"native":"fresh successful child receipt"}\n')
        parent.stdin.write("retry\n")
        parent.stdin.flush()
        successor, success_pid = child_result()
        assert successor != stopped and success_pid != failed_pid
        assert lane.exists() and not (successor / "completion.json").exists()
        assert not list(successor.glob("attempt-*"))
        predecessor = json.loads((successor / "predecessor.json").read_bytes())
        assert predecessor["attempts_used"] == consumed
        assert predecessor["evidence_sha256"]["closeout.json"] == fleet.digest(old[Path("closeout.json")])
        closeout = json.loads((successor / "closeout.json").read_bytes())
        assert closeout["result"] == success
        assert bytes.fromhex(closeout["artifacts"][str(receipt)]["bytes_hex"]) == receipt.read_bytes()
        assert {p: (stopped / p).read_bytes() for p in old} == old
        output, errors = parent.communicate("complete\n", timeout=20)
        assert parent.returncode == 0, errors
        assert json.loads(output) == dict(dispatch_exit=0, children=2)
        final = successor / "completion.json"
        deadline = time.monotonic() + 60
        while not final.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert final.exists(), (successor / "worker.log").read_text()
        completed = json.loads(final.read_bytes())
        assert completed["state"] == "COMPLETE", completed
        assert not lane.exists()
        destination = Path(completed["destination"])
        assert (destination / "tracked").read_bytes() == b"live parent implementation\n"
        assert (destination / ".agent_bus/receipt.json").read_bytes() == b'{"native":"fresh successful child receipt"}\n'
        assert git(primary, "rev-parse", fixture_identity(lane, "branch")) == head
        assert {p: (stopped / p).read_bytes() for p in old} == old
        assert not list(stopped.glob("attempt-*"))
        attempts = sorted(successor.glob("attempt-*"))
        assert 1 <= len(attempts) <= lifecycle.MAX_ATTEMPTS - consumed
        assert [p.name for p in attempts] == [f"attempt-{n}" for n in range(consumed + 1, consumed + len(attempts) + 1)]
        assert lifecycle.complete_pending(successor, delay=0) == completed
        assert lifecycle.complete_pending(stopped, delay=0) == completed
        assert not list(stopped.glob("attempt-*"))
        if earlier is not None:
            assert {p: (earlier / p).read_bytes() for p in earlier_bytes} == earlier_bytes
            assert lifecycle.complete_pending(earlier, delay=0) == previous
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.communicate(timeout=10)


@pytest.mark.parametrize("already_merged", [False, True])
@pytest.mark.parametrize("closeout_status", ["success", "error", "absent"])
@pytest.mark.parametrize("deferred", [False, True])
def test_failed_commit_closeout_gets_bounded_same_head_continuation(
        native_lane, already_merged, closeout_status, deferred):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"native committed implementation\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "implementation")
    head = git(lane, "rev-parse", "HEAD")
    if already_merged:
        git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
        git(primary, "push", "origin", "dev")
    failed_result = dict(status="error", step="refresh_post_merge_package" if already_merged else "wait_ci",
                         errors=["Native closeout needs correction"])
    if already_merged:
        failed_result["merge_sha"] = head
    stopped = register_from_exited_owner(lane, env, role="commit", closeout=True,
        status="merged" if already_merged else "error", result=failed_result)
    if not deferred:
        first = lifecycle.complete_pending(stopped, delay=0)
        assert first["state"] == "ESCALATED" and "closeout failed" in first["reason"]
        assert "landing_owner" not in first and lane.is_dir()
    old = {p.relative_to(stopped): p.read_bytes() for p in stopped.rglob("*") if p.is_file()}
    if not already_merged:
        git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
        git(primary, "push", "origin", "dev")
    assert git(lane, "rev-parse", "HEAD") == head
    receipt = lane / ".agent_bus/receipt.json"
    receipt.write_bytes(b'{"native":"fresh continuation receipt"}\n')
    result = dict(status=closeout_status, merge_sha=head)
    successor = register_from_exited_owner(lane, env, role="commit", status="success", result=result,
                                          closeout=closeout_status != "absent")
    assert successor != stopped
    predecessor = json.loads((successor / "predecessor.json").read_bytes())
    assert predecessor["attempts_used"] == (0 if deferred else 1)
    assert predecessor["evidence_sha256"]["closeout.json"] == fleet.digest(old[Path("closeout.json")])
    if closeout_status != "absent":
        closeout = json.loads((successor / "closeout.json").read_bytes())
        assert closeout["result"] == result
        assert bytes.fromhex(closeout["artifacts"][str(receipt)]["bytes_hex"]) == receipt.read_bytes()
    completed = lifecycle.complete_pending(successor, delay=0)
    if closeout_status == "success":
        assert completed["state"] == "COMPLETE", completed
        assert not lane.exists()
        destination = Path(completed["destination"])
        assert (destination / "tracked").read_bytes() == b"native committed implementation\n"
        assert (destination / ".agent_bus/receipt.json").read_bytes() == b'{"native":"fresh continuation receipt"}\n'
        assert git(primary, "rev-parse", fixture_identity(lane, "branch")) == head
    else:
        assert completed["state"] == "ESCALATED" and lane.is_dir()
        reason = "not durably published" if closeout_status == "absent" else "closeout failed"
        assert reason in completed["reason"]
    start = 1 if deferred else 2
    end = 3 if closeout_status == "absent" else start
    expected_attempts = [f"attempt-{n}" for n in range(start, end + 1)]
    assert sorted(p.name for p in successor.glob("attempt-*")) == expected_attempts
    assert {p: (stopped / p).read_bytes() for p in old} == old
    assert lifecycle.complete_pending(stopped, delay=0) == (completed if deferred else first)
    assert lifecycle.complete_pending(successor, delay=0) == completed
    assert lifecycle.request_completion(stopped, status="success")["record"] == str(successor)
    assert [p.name for p in stopped.glob("attempt-*")] == ([] if deferred else ["attempt-1"])


@pytest.mark.parametrize("final_status", ["success", "error"])
def test_repeated_failed_closeout_continuations_keep_original_attempt_budget(native_lane, final_status):
    primary, lane, git, env = native_lane
    head = git(primary, "rev-parse", "HEAD")
    records = []
    snapshots = []
    for number, status in enumerate(("error", "error", final_status), 1):
        directory = register_from_exited_owner(lane, env, role="commit", closeout=True,
            status="merged", result=dict(status=status, merge_sha=head))
        assert directory not in records
        outcome = lifecycle.complete_pending(directory, delay=0)
        assert outcome["state"] == ("COMPLETE" if status == "success" else "ESCALATED"), outcome
        assert [p.name for p in directory.glob("attempt-*")] == [f"attempt-{number}"]
        records.append(directory)
        snapshots.append({p.relative_to(directory): p.read_bytes()
                          for p in directory.rglob("*") if p.is_file()})
    if final_status == "error":
        successor = register_from_exited_owner(lane, env, role="commit", closeout=True,
            status="success", result=dict(status="success", merge_sha=head))
        outcome = lifecycle.complete_pending(successor, delay=0)
        assert outcome["state"] == "ESCALATED" and outcome["attempts_exhausted"] == 3
        assert not list(successor.glob("attempt-*")) and lane.is_dir()
        assert lifecycle.request_completion(records[0], status="success", result={"merge_sha": head})["record"] == str(successor)
        assert lifecycle.complete_pending(successor, delay=0) == outcome
    else:
        assert not lane.exists()
    for directory, snapshot in zip(records, snapshots):
        assert {p: (directory / p).read_bytes() for p in snapshot} == snapshot


@pytest.mark.parametrize("fault", ["move-started.json", "preparation.json", "unfinished", "claim", "unlanded"])
@pytest.mark.parametrize("deferred", [False, True])
def test_failed_closeout_successor_rejects_unverified_or_interrupted_evidence(native_lane, fault, deferred):
    primary, lane, git, env = native_lane
    (lane / "tracked").write_bytes(b"native implementation\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "implementation")
    head = git(lane, "rev-parse", "HEAD")
    stopped = register_from_exited_owner(lane, env, role="commit", closeout=True,
        status="error", result=dict(status="error"))
    if not deferred:
        assert lifecycle.complete_pending(stopped, delay=0)["state"] == "ESCALATED"
    elif fault != "unlanded":
        (stopped / "attempt-1").mkdir()
    if fault in {"move-started.json", "preparation.json"}:
        (stopped / "attempt-1" / fault).write_text('{"state":"OUTCOME_UNKNOWN"}\n')
    elif fault == "unfinished":
        if not deferred:
            (stopped / "attempt-1/result.json").unlink()
    elif fault == "claim":
        (stopped / "attempt-1/claim.json").write_text('{"number":0}\n')
    if fault != "unlanded":
        git(primary, "merge", "--ff-only", fixture_identity(lane, "branch"))
        git(primary, "push", "origin", "dev")
    old = {p.relative_to(stopped): p.read_bytes() for p in stopped.rglob("*") if p.is_file()}
    before = fleet.tree_manifest(lane)
    with pytest.raises(fleet.Hold, match="merge authority" if fault == "unlanded" else "pre-mutation"):
        lifecycle.request_completion(stopped, status="success", result=dict(status="success", merge_sha=head))
    assert not (stopped / "merged-successor.json").exists()
    assert {p: (stopped / p).read_bytes() for p in old} == old
    assert fleet.tree_manifest(lane) == before and not (stopped / "attempt-2").exists()


@pytest.mark.parametrize("deferred", [False, True])
def test_failed_closeout_successor_rechecks_preserved_closeout_bytes(native_lane, deferred):
    primary, lane, git, env = native_lane
    head = git(primary, "rev-parse", "HEAD")
    stopped = register_from_exited_owner(lane, env, role="commit", closeout=True,
        status="error", result=dict(status="error"))
    if not deferred:
        assert lifecycle.complete_pending(stopped, delay=0)["state"] == "ESCALATED"
    successor = register_from_exited_owner(lane, env, role="commit", closeout=True,
        status="success", result=dict(status="success", merge_sha=head))
    evidence = stopped / "closeout.json"
    evidence.write_bytes(evidence.read_bytes() + b"\n")
    with pytest.raises(fleet.Hold, match="predecessor evidence changed"):
        lifecycle.complete_pending(successor, delay=0)
    assert not list(successor.glob("attempt-*")) and lane.is_dir()
    with pytest.raises(fleet.Hold, match="predecessor evidence changed"):
        lifecycle.request_completion(stopped, status="success", result=dict(merge_sha=head))


def test_atomic_commit_publication_fences_successor_claims(native_lane, monkeypatch):
    primary, lane, git, env = native_lane
    head = git(primary, "rev-parse", "HEAD")
    stopped = register_from_exited_owner(lane, env, role="commit", closeout=True,
        status="error", result=dict(status="error"))
    assert lifecycle.complete_pending(stopped, delay=0)["state"] == "ESCALATED"
    before = {p: p.read_bytes() for p in stopped.rglob("*") if p.is_file()}
    original = lifecycle.publish_closeout
    observed = []

    def publish(record, **kwargs):
        assert record != stopped
        contender = subprocess.run([sys.executable, str(Path(lifecycle.__file__)),
            "--record", str(record), "--complete"], cwd=primary, env=env,
            capture_output=True, text=True, timeout=20)
        assert contender.returncode != 0
        assert "BlockingIOError" in contender.stderr
        assert not list(record.glob("attempt-*"))
        assert not (stopped / "merged-successor.json").exists()
        observed.append(record)
        return original(record, **kwargs)

    monkeypatch.setattr(lifecycle, "publish_closeout", publish)
    result = dict(status="success", merge_sha=head)
    terminal = lifecycle.request_completion(stopped, status="success", result=result,
        closeout=dict(repo=lane, handoff={"pre_commit_receipt_path": ".agent_bus/receipt.json"}))
    successor = Path(terminal["record"])
    assert observed == [successor]
    assert json.loads((successor / "closeout.json").read_bytes())["result"] == result
    assert {p: p.read_bytes() for p in before} == before
    completed = lifecycle.complete_pending(successor, delay=0)
    assert completed["state"] == "COMPLETE", completed
    assert not lane.exists()
    assert {p: p.read_bytes() for p in before} == before


@pytest.fixture
def sealed_recovery_case(native_lane, tmp_path):
    """Run the public command from independently committed disposable PRIMARY."""
    from types import SimpleNamespace
    primary, lane, git, env = native_lane
    (lane / "tracked").write_text("landed implementation\n")
    git(lane, "add", "tracked")
    git(lane, "commit", "-m", "target implementation")
    head = git(lane, "rev-parse", "HEAD")
    git(primary, "merge", "--no-ff", fixture_identity(lane, "branch"), "-m", "target merge")
    merge = git(primary, "rev-parse", "HEAD")
    for rel in (*fleet.SYNC_RECOVERY_DEPENDENCIES, Path("mu/tools/executors/executor_config.json")):
        path = primary / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((REPO_ROOT / rel).read_bytes())
    git(primary, "add", ".")
    git(primary, "commit", "-m", "landed closeout recovery authority")
    git(primary, "push", "origin", "dev")
    authority = git(primary, "rev-parse", "HEAD")
    response = tmp_path / "remote.json"
    repo_owner, repo_name = tmp_path.name, "origin"
    response.write_text(json.dumps({"data": {"repository": {"pullRequest": dict(
        number=1322, url=f"https://github.com/{repo_owner}/{repo_name}/pull/1322",
        state="MERGED", headRefOid=head, headRefName=fixture_identity(lane, "branch"),
        baseRefName="dev", mergeCommit={"oid": merge})}}}))
    gh = tmp_path / "git-bin/gh"
    gh.write_text("#!/bin/sh\ncat " + shlex.quote(str(response)) + "\n")
    gh.chmod(0o700)
    (lane / ".agent_bus/private.bin").write_bytes(b"\x00original retained config and receipt\xff")
    original_result = dict(status="error", merge_sha=merge, pr_number="1322", step="post_merge_cleanup")
    directory = register_from_exited_owner(lane, env, role="commit", closeout=True,
                                           status="error", result=original_result)
    first = lifecycle.complete_pending(directory, delay=0)
    assert first["state"] == "ESCALATED" and first["reason"] == lifecycle.FAILED_CLOSEOUT_REASON

    def command(record, *args):
        # -I excludes runner imports; only the committed PRIMARY module path
        # is supplied. No production authority/dependency check is mocked.
        program = ("import sys;sys.path.insert(0,sys.argv[1]);"
                   "import worktree_lifecycle as w;raise SystemExit(w.main(sys.argv[2:]))")
        run = subprocess.run([sys.executable, "-I", "-B", "-c", program,
            str(primary / "mu/tools/executors"), "--record", str(record),
            "--authority-commit", authority, *args], cwd=primary, env=env,
            capture_output=True, text=True, timeout=60)
        assert run.stdout.strip(), run.stderr
        return run, json.loads(run.stdout)

    def plan(record=directory, request_id="a" * 32):
        run, value = command(record, "--plan-closeout-recovery", "--merge-sha", merge,
                             "--request-id", request_id)
        if run.returncode:
            return run, value, None
        request = tmp_path / ("request-" + request_id + ".json")
        request.write_text(run.stdout)
        return run, value, request

    def apply(request, record=directory):
        return command(record, "--recover-closeout", "--request", str(request),
                       "--request-sha256", fleet.file_hash(request))

    return SimpleNamespace(primary=primary, lane=lane, git=git, env=env, head=head,
        merge=merge, authority=authority, directory=directory, response=response,
        command=command, plan=plan, apply=apply, original_result=original_result)


@pytest.mark.parametrize("missing_successor", [False, True])
def test_public_sealed_recovery_preserves_failed_records_and_consumed_budget(sealed_recovery_case, missing_successor):
    f = sealed_recovery_case
    record = f.directory
    if missing_successor:
        record = register_from_exited_owner(f.lane, f.env, role="commit", status="merged",
            result=dict(status="error", merge_sha=f.merge, pr_number="1322"))
        exhausted = lifecycle.complete_pending(record, delay=0)
        assert exhausted["state"] == "ESCALATED" and exhausted["attempts_exhausted"] == 3
        assert "not durably published" in exhausted["reason"]
        assert sorted(p.name for p in record.glob("attempt-*")) == ["attempt-2", "attempt-3"]
    old = {p: p.read_bytes() for root in (f.directory, record) for p in root.rglob("*") if p.is_file()}
    source = fleet.transaction_state(f.lane)
    run, request, path = f.plan(record)
    assert run.returncode == 0, request
    assert request["max_attempts"] == 1
    assert request["observed"]["source_state"] == source
    result, value = f.apply(path, record)
    assert result.returncode == 0, value
    assert value["state"] == "RECOVERED"
    assert value["outcome"]["status"] == "MOVED"
    assert not f.lane.exists()
    destination = Path(value["outcome"]["destination"])
    assert (destination / "tracked").read_text() == "landed implementation\n"
    assert (destination / ".agent_bus/private.bin").read_bytes() == b"\x00original retained config and receipt\xff"
    assert f.git(f.primary, "rev-parse", fixture_identity(f.lane, "branch")) == f.authority
    assert f.git(destination, "merge-base", "--is-ancestor", f.head, "HEAD") == ""
    assert {p: p.read_bytes() for p in old} == old
    recovery = record / "landed-recovery"
    preserved = value["outcome"]["preservation_sha256"]
    assert {"history.bundle", "before.tar", "gitdir-before.tar", "index-blobs.tar"} <= set(preserved)
    assert all(fleet.file_hash(recovery / "attempt-1" / name) == digest for name, digest in preserved.items())
    saved = {p: p.read_bytes() for p in recovery.rglob("*.json")}
    repeated, held = f.apply(path, record)
    assert repeated.returncode == 3 and held["state"] == "HOLD"
    assert "consumed" in held["reason"]
    assert {p: p.read_bytes() for p in saved} == saved
    assert not (recovery / "attempt-2").exists()


@pytest.mark.parametrize("fault", [
    "source", "index", "config", "receipt", "head", "foreign_remote", "open_remote",
    "unfinished", "interrupted", "consumed", "live_owner", "reader", "concurrent", "unknown_process",
    "pending_sync", "git_config",
])
def test_public_closeout_recovery_holds_drift_and_unowned_claims(sealed_recovery_case, fault):
    f = sealed_recovery_case
    run, request, path = f.plan()
    assert run.returncode == 0, request
    record = f.directory
    original_claim = (record / "attempt-1/claim.json").read_bytes()
    release = None
    if fault == "source":
        (f.lane / ".agent_bus/receipt.json").write_bytes(b"changed source\n")
    elif fault == "index":
        f.git(f.lane, "update-index", "--chmod=+x", "tracked")
    elif fault == "config":
        (f.primary / "mu/tools/executors/executor_config.json").write_text("{}\n")
    elif fault == "receipt":
        p = record / "closeout.json"
        p.write_bytes(p.read_bytes() + b"\n")
    elif fault == "head":
        (f.lane / "new").write_text("unlanded")
        f.git(f.lane, "add", "new")
        f.git(f.lane, "commit", "-m", "unlanded drift")
    elif fault in {"foreign_remote", "open_remote"}:
        data = json.loads(f.response.read_bytes())
        remote = data["data"]["repository"]["pullRequest"]
        remote["url" if fault == "foreign_remote" else "state"] = (
            "https://github.com/foreign/repo/pull/1322" if fault == "foreign_remote" else "OPEN")
        f.response.write_text(json.dumps(data))
    elif fault == "unfinished":
        (record / "completion.json").unlink()
    elif fault == "interrupted":
        (record / "attempt-1/preparation.json").write_text('{"state":"OUTCOME_UNKNOWN"}')
    elif fault == "consumed":
        (record / "landed-recovery").mkdir()
    elif fault == "pending_sync":
        journal = f.primary / ".git/rcx_primary_worktree_sync_transactions" / ("d" * 32)
        journal.mkdir(parents=True)
        (journal / "manifest.json").write_text(json.dumps(dict(
            state="PREPARED", worktree_identity={"path": str(f.lane)})))
    elif fault == "git_config":
        f.git(f.primary, "config", "rcx.testDrift", "changed")
    elif fault == "live_owner":
        lifecycle.register_lane(f.lane, fixture_identity(f.lane, "wave"), role="commit")
    elif fault == "reader":
        release = lifecycle.log_reader_lock(lifecycle.lane_identity(f.lane), ".agent_bus")
        import fcntl
        fcntl.flock(release, fcntl.LOCK_SH | fcntl.LOCK_NB)
    elif fault == "concurrent":
        release = lifecycle.completion_lock(record)
        release.__enter__()
    elif fault == "unknown_process":
        Path(f.env["RCX_TEST_LSOF_RESPONSE"]).write_text(json.dumps(dict(
            returncode=1, stdout="", stderr="lsof: incomplete filesystem observation\n")))
    before = fleet.transaction_state(f.lane)
    receipts = {p: p.read_bytes() for p in record.rglob("*.json")}
    journals = {p: p.read_bytes() for p in (f.primary / ".git/rcx_primary_worktree_sync_transactions").rglob("*")
                if p.is_file()}
    try:
        run, value = f.apply(path)
    finally:
        if fault == "reader":
            release.close()
        elif fault == "concurrent":
            release.__exit__(None, None, None)
    assert run.returncode == 3 and value["state"] == "HOLD", value
    assert f.lane.exists() and fleet.transaction_state(f.lane) == before
    assert (record / "attempt-1/claim.json").read_bytes() == original_claim
    assert {p: p.read_bytes() for p in receipts} == receipts
    assert {p: p.read_bytes() for p in journals} == journals
    assert not (record / "landed-recovery/claim.json").exists()
    assert not (record / "attempt-2").exists()


def test_public_recovery_interrupted_fresh_intent_rejects_a_new_request_id(sealed_recovery_case):
    f = sealed_recovery_case
    run, value, path = f.plan()
    assert run.returncode == 0, value
    recovery = f.directory / "landed-recovery"
    recovery.mkdir()  # Crash at the exclusive mkdir boundary, before claim.
    before = {p: p.read_bytes() for p in f.directory.rglob("*.json")}
    first, first_value = f.apply(path)
    second, second_value, new_request = f.plan(request_id="b" * 32)
    assert first.returncode == second.returncode == 3
    assert "consumed or interrupted" in first_value["reason"]
    assert "consumed or interrupted" in second_value["reason"]
    assert new_request is None and list(recovery.iterdir()) == []
    assert {p: p.read_bytes() for p in before} == before
    assert f.lane.exists()


def test_public_recovery_rejects_uncovered_staged_and_unstaged_wip(sealed_recovery_case):
    f = sealed_recovery_case
    (f.lane / "tracked").write_text("unlanded staged implementation\n")
    f.git(f.lane, "add", "tracked")
    (f.lane / "tracked").write_text("private unstaged implementation\n")
    before = fleet.transaction_state(f.lane)
    run, value, request = f.plan()
    assert run.returncode == 3 and value["state"] == "HOLD"
    assert "coverage" in value["reason"]
    assert request is None and fleet.transaction_state(f.lane) == before
    assert not (f.directory / "landed-recovery").exists()


def test_native_worker_is_bounded_and_keeps_output_in_surviving_root(native_lane):
    _, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env)
    result = subprocess.run([sys.executable, str(Path(lifecycle.__file__)),
        "--record", str(directory), "--complete"], capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, result.stderr + result.stdout
    assert json.loads(result.stdout)["source_absent"] is True
    assert not lane.exists()


@pytest.mark.parametrize("closeout_status", ["success", "error", "absent"])
def test_commit_closeout_and_bridge_config_are_durable_before_retirement(native_lane, closeout_status):
    primary, lane, git, env = native_lane
    bus = lane / ".agent_bus"
    config = bus / "bridge_config.json"
    config.write_bytes(b'{"roles":"retained native config"}\n')
    package = bus / "meta/post_merge_package.json"
    package.parent.mkdir()
    package.write_bytes(b'{"owner":"original transactionR2"}\n')
    receipt = bus / "receipt.json"
    receipt_before = receipt.read_bytes()
    program = (
        "import json,sys; from pathlib import Path; "
        "from mu.tools.executors import worktree_lifecycle as w; "
        "p=Path(sys.argv[1]); d=w.register_lane(p,sys.argv[4],role='commit'); "
        "w.request_completion(d,status='merged',result={'merge_sha':sys.argv[3]}); "
        "w.publish_closeout(d,repo=p,handoff={'pre_commit_receipt_path':'.agent_bus/receipt.json'}, "
        "result={'status':sys.argv[2],'post_merge_package_path':'.agent_bus/meta/post_merge_package.json'}) "
        "if sys.argv[2]!='absent' else None; print(d)"
    )
    observed = subprocess.run([sys.executable, "-c", program, str(lane), closeout_status,
                               git(primary, "rev-parse", "HEAD"), fixture_identity(lane, "wave")],
        env=env, capture_output=True, text=True, check=True)
    directory = Path(observed.stdout.strip())
    value = lifecycle.complete_pending(directory, delay=0)
    if closeout_status == "absent":
        assert value["state"] == "ESCALATED" and "not durably published" in value["reason"]
        assert lane.exists() and config.exists() and receipt.read_bytes() == receipt_before
        return
    archived = json.loads((directory / "closeout.json").read_text())
    assert archived["authority"] == "historical_closeout_not_replay_authority"
    assert bytes.fromhex(archived["artifacts"][str(config)]["bytes_hex"]) == b'{"roles":"retained native config"}\n'
    assert bytes.fromhex(archived["artifacts"][str(receipt)]["bytes_hex"]) == receipt_before
    assert str(package) in archived["artifacts"]
    saved = (directory / "closeout.json").read_bytes()
    if closeout_status == "error":
        assert value["state"] == "ESCALATED" and "closeout failed" in value["reason"]
        assert lane.exists() and config.exists()
    else:
        assert value["state"] == "COMPLETE", value
        assert not lane.exists()
        assert (Path(value["destination"]) / ".agent_bus/receipt.json").read_bytes() == receipt_before
    assert lifecycle.complete_pending(directory, delay=0) == value
    assert (directory / "closeout.json").read_bytes() == saved


def hold_summary_size(summary):
    """The plan's measure: JSON with "," and ":" separators, every non-ASCII character escaped."""
    return len(json.dumps(summary, separators=(",", ":"), ensure_ascii=True).encode("ascii"))


def persisted_summaries(value):
    """Every hold summary a persisted record holds, wherever it is in it, in document order.

    In these records only a hold summary has an omitted count.
    """
    if type(value) is dict:
        if "omitted" in value:
            return [value]
        return [summary for child in value.values() for summary in persisted_summaries(child)]
    if type(value) is list:
        return [summary for child in value for summary in persisted_summaries(child)]
    return []


def held_records(directory):
    """Each attempt's result file, then the completion record, as persisted.

    Every record holds at most one hold summary, so all it persists of a
    hold's diagnostic is within the byte cap.
    """
    attempts = sorted(directory.glob("attempt-*"))
    assert [p.name for p in attempts] == [f"attempt-{n}" for n in range(1, lifecycle.MAX_ATTEMPTS + 1)]
    records = [json.loads((p / "result.json").read_bytes()) for p in attempts] + [
        json.loads((directory / "completion.json").read_bytes())]
    for record in records:
        summaries = persisted_summaries(record)
        assert len(summaries) <= 1 and sum(map(hold_summary_size, summaries)) <= 4096, record
    return records


def files_naming(directory, *texts):
    """Every file the completion wrote under its record holding any text, raw or JSON-escaped."""
    forms = {form for text in texts for form in (text.encode(), json.dumps(text)[1:-1].encode())}
    return sorted(str(p) for p in directory.rglob("*")
                  if p.is_file() and any(form in p.read_bytes() for form in forms))


def test_command_line_hold_persists_each_holders_identity_but_no_command_line(native_lane):
    primary, lane, _, env = native_lane
    log = lane / ".agent_bus" / "hold-summary-holder.log"
    with live_log_tail(log, primary, env) as reader:
        observed = observed_process_identity(reader.pid)
        assert observed["command"] == "tail -f " + str(log) and observed["ppid"] == os.getpid()
        directory = register_from_exited_owner(lane, env, status="success")
        result = lifecycle.complete_pending(directory, delay=0)
        assert reader.poll() is None
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    assert result["reason"] == "Active process references target identity", result
    # The real holder, as the deciding observation identified it; never the caller.
    expected = dict(probe="ps", omitted=0, holders=[dict(
        pid=reader.pid, ppid=os.getpid(), started=observed["started"], matched=dict(path=str(lane)))])
    for record in held_records(directory):
        assert record["state"] in {"PENDING", "ESCALATED"} and record["hold_summary"] == expected, record
        assert hold_summary_size(record["hold_summary"]) <= 4096
    assert result["hold_summary"] == expected
    # No file the completion wrote holds the holder's command line or its argument.
    assert files_naming(directory, observed["command"], log.name) == []


def test_lsof_hold_persists_return_code_and_observed_pairs_but_no_raw_output(native_lane):
    primary, lane, _, env = native_lane
    marker = "raw-lsof-field-marker"
    stdout = (f"p4242\nctail\nf3\nar\ntREG\nD0x1000004\ni42\nn{lane}/{marker}-read.log\n"
              f"p4343\ncvim\nf5\naw\ntREG\nD0x1000004\ni43\nn{lane}/{marker}-write.log\n")
    Path(env["RCX_TEST_LSOF_RESPONSE"]).write_text(json.dumps(dict(returncode=1, stdout=stdout, stderr="")))
    directory = register_from_exited_owner(lane, env, status="success")
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    assert result["reason"] == "Open target files/processes or uncertain lsof evidence", result
    expected = dict(probe="lsof", returncode=1, omitted=0,
                    observed=[dict(pid=4242, command_name="tail"), dict(pid=4343, command_name="vim")])
    for record in held_records(directory):
        assert record["hold_summary"] == expected, record
        assert hold_summary_size(record["hold_summary"]) <= 4096
    assert result["hold_summary"] == expected
    # Descriptor, access, type, device, inode and name fields never reach a file.
    assert files_naming(directory, stdout, marker, "D0x1000004") == []


@pytest.mark.parametrize("probe", ["timeout-partial", "unavailable", "warning-only"])
def test_inconclusive_lsof_hold_persists_only_what_it_observed(native_lane, monkeypatch, probe):
    primary, lane, _, env = native_lane
    marker = "raw-inconclusive-lsof-marker"
    directory = register_from_exited_owner(lane, env, status="success")
    if probe == "warning-only":
        # A return code, but no pid observed.
        stderr = f"lsof: WARNING: can't stat() smbfs file system /{marker}\n"
        Path(env["RCX_TEST_LSOF_RESPONSE"]).write_text(json.dumps(dict(returncode=1, stdout="", stderr=stderr)))
        raw = [stderr]
        expected = dict(probe="lsof", returncode=1, observed=[], omitted=0)
    else:
        # No return code: the probe timed out with partial output, or never started.
        partial = f"p4242\nctail\nf3\nar\nn{lane}/{marker}"
        real_run = subprocess.run

        def run(command, *args, **kwargs):
            if command[:1] != ["lsof"]:
                return real_run(command, *args, **kwargs)
            if probe == "unavailable":
                raise FileNotFoundError(f"lsof unavailable: {marker}")
            raise subprocess.TimeoutExpired(command, 30, output=partial.encode(), stderr=marker.encode())

        monkeypatch.setattr(subprocess, "run", run)
        raw = [partial, "-FpcfatDin", "timed out"]
        expected = dict(probe="lsof", returncode=None, omitted=0, observed=[])
        if probe == "timeout-partial":
            # The partial output ends inside holder 4242's file-name field, after its pid and
            # command-name fields ended: that unfinished record yields neither field, and the
            # lsof evidence is marked incomplete.
            expected["incomplete"] = True
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    assert result["reason"] == "Open target files/processes or uncertain lsof evidence", result
    for record in held_records(directory):
        assert record["hold_summary"] == expected, record
    assert result["hold_summary"] == expected
    # Raw output, stderr, the probe's error and its own argv never reach a file.
    assert files_naming(directory, marker, *raw) == []


def deliver_lsof_capture(monkeypatch, tmp_path, env, how, captured):
    """Make every lsof probe capture exactly `captured`, ended as `how` says; returns the return code it reports.

    "timeout": the probe times out, and subprocess.run reports the output so far.
    "killed": a real probe writes the output, then is killed by SIGKILL.
    "exited": the probe writes the output, then exits by itself with status 1.
    "succeeded": the probe writes the output, then exits by itself with status 0.
    "failed": the probe writes the output, then exits by itself with status 2,
    a status process_idle never accepts from lsof.
    The killed probe's program and output live beside the lane, never in it.
    """
    if how == "timeout":
        real_run = subprocess.run

        def run(command, *args, **kwargs):
            if command[:1] != ["lsof"]:
                return real_run(command, *args, **kwargs)
            raise subprocess.TimeoutExpired(command, 30, output=captured.encode(), stderr=b"")

        monkeypatch.setattr(subprocess, "run", run)
        return None
    response = Path(env["RCX_TEST_LSOF_RESPONSE"])
    status = {"succeeded": 0, "exited": 1, "failed": 2}.get(how)
    if status is not None:
        response.write_text(json.dumps(dict(returncode=status, stdout=captured, stderr="")))
        return status
    output, program = tmp_path / "cut-lsof-output", tmp_path / "cut-lsof"
    output.write_bytes(captured.encode())
    program.write_text(f"#!/bin/sh\ncat {shlex.quote(str(output))}\nkill -KILL $$\n")
    program.chmod(0o700)
    response.write_text(json.dumps(dict(executable=str(program))))
    return -int(signal.SIGKILL)


def lsof_holder_record(lane, marker, pid, command_name):
    """One complete lsof -F holder record: its pid and command-name fields, then one read descriptor in the lane."""
    return f"p{pid}\nc{command_name}\nf3\nar\ntREG\nD0x1000004\ni{pid}\nn{lane}/{marker}.log\n"


def lsof_record_cut_inside_file_name(lane, marker, pid, command_name):
    """lsof_holder_record as a capture cut inside its file-name field, after the marker: every other field ended."""
    record = lsof_holder_record(lane, marker, pid, command_name)
    return record[:record.rindex(marker) + len(marker)]


@pytest.mark.parametrize("how", ["timeout", "killed", "exited", "failed"])
@pytest.mark.parametrize("case", ["inside-pid", "inside-command-name", "inside-file-name",
                                  "complete-then-inside-pid", "complete-then-inside-command-name",
                                  "complete-then-inside-file-name"])
def test_lsof_capture_cut_inside_a_holder_field_persists_neither_field_of_that_record(
        native_lane, monkeypatch, tmp_path, case, how):
    primary, lane, _, env = native_lane
    marker = "raw-cut-lsof-marker"
    complete = lsof_holder_record(lane, marker, 4242, "tail")
    cut_file_name = lsof_record_cut_inside_file_name(lane, marker, 5187, "worker")
    # Each capture ends inside a field of holder 5187, whose command name is worker:
    # after p51 of its pid field, after cwo of its command-name field, or inside the
    # file-name field of its open file, once its pid and command-name fields ended.
    # Output that ends inside a field is cut even when the probe exits by itself.
    captured, listed = {
        "inside-pid": ("p51", []),
        "inside-command-name": ("p5187\ncwo", []),
        "inside-file-name": (cut_file_name, []),
        "complete-then-inside-pid": (complete + "p51", [dict(pid=4242, command_name="tail")]),
        "complete-then-inside-command-name": (complete + "p5187\ncwo", [dict(pid=4242, command_name="tail")]),
        "complete-then-inside-file-name": (complete + cut_file_name, [dict(pid=4242, command_name="tail")]),
    }[case]
    directory = register_from_exited_owner(lane, env, status="success")
    returncode = deliver_lsof_capture(monkeypatch, tmp_path, env, how, captured)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    assert result["reason"] == "Open target files/processes or uncertain lsof evidence", result
    # The complete record before the cut keeps its pair, within the byte cap. The
    # unfinished record yields neither its pid nor its command name, whole or partial,
    # is no holder the cap omitted, and marks the lsof evidence incomplete.
    expected = dict(probe="lsof", returncode=returncode, observed=listed, omitted=0, incomplete=True)
    for record in held_records(directory):
        assert record["hold_summary"] == expected, record
        assert hold_summary_size(record["hold_summary"]) <= lifecycle.HOLD_SUMMARY_LIMIT
    assert result["hold_summary"] == expected
    assert files_naming(directory, marker, "D0x1000004") == []


@pytest.mark.parametrize("how", ["timeout", "killed", "exited", "succeeded", "failed"])
@pytest.mark.parametrize("case", ["after-pid", "after-command-name", "after-descriptor", "after-file-name"])
def test_lsof_capture_ended_between_fields_lists_each_holder_record_it_completed(
        native_lane, monkeypatch, tmp_path, case, how):
    primary, lane, _, env = native_lane
    marker = "raw-ended-lsof-marker"
    # Each capture ends right after a newline in holder 5187's record: after its pid
    # field, after its command-name field too, after the descriptor field that begins
    # its one open file, or after the file-name field that ends that file.
    captured = lsof_holder_record(lane, marker, 4242, "tail") + {
        "after-pid": "p5187\n", "after-command-name": "p5187\ncworker\n",
        "after-descriptor": "p5187\ncworker\nf3\n",
        "after-file-name": lsof_holder_record(lane, marker, 5187, "worker")}[case]
    directory = register_from_exited_owner(lane, env, status="success")
    returncode = deliver_lsof_capture(monkeypatch, tmp_path, env, how, captured)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    assert result["reason"] == "Open target files/processes or uncertain lsof evidence", result
    # Holder 5187's record began, so holder 4242's record before it is complete and keeps its pair.
    listed = [dict(pid=4242, command_name="tail")]
    expected = dict(probe="lsof", returncode=returncode, observed=listed, omitted=0)
    if how in ("exited", "succeeded") and case == "after-file-name":
        # lsof exited by itself with 1 or 0, the return codes process_idle accepts from it,
        # right after the name field that ends a file: it finished its output there, and
        # so holder 5187's record, which keeps its pair.
        listed.append(dict(pid=5187, command_name="worker"))
    else:
        # lsof never finishes its output after a pid, command-name or descriptor field,
        # and a probe that was stopped, or exited with any other status, never showed
        # that it finished: more of holder 5187's fields could have followed. That record
        # yields neither field, however many of them ended, and the lsof evidence is
        # marked incomplete.
        expected["incomplete"] = True
    for record in held_records(directory):
        assert record["hold_summary"] == expected, record
    assert result["hold_summary"] == expected
    assert files_naming(directory, marker, "D0x1000004") == []


@pytest.mark.parametrize("how", ["timeout", "killed", "exited", "failed"])
@pytest.mark.parametrize("cut", ["after-pid", "inside-command-name", "inside-file-name"])
def test_lsof_pairs_before_an_unfinished_record_fill_the_byte_cap_and_count_only_complete_records(
        native_lane, monkeypatch, tmp_path, cut, how):
    primary, lane, _, env = native_lane
    marker = "raw-near-limit-cut-lsof-marker"
    # The last record ends right after its pid field, where lsof never finishes its
    # output, or is cut inside its command-name field, or inside its file-name field
    # once its pid and command-name fields ended.
    unfinished = {"after-pid": "p5187\n", "inside-command-name": "p5187\ncwo",
                  "inside-file-name": lsof_record_cut_inside_file_name(lane, marker, 5187, "worker")}[cut]
    captured = "".join(lsof_holder_record(lane, marker, 10000 + n, "tail") for n in range(400)) + unfinished
    entries = [dict(pid=10000 + n, command_name="tail") for n in range(400)]
    directory = register_from_exited_owner(lane, env, status="success")
    returncode = deliver_lsof_capture(monkeypatch, tmp_path, env, how, captured)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    summary = result["hold_summary"]
    listed = summary["observed"]
    assert {key: value for key, value in summary.items() if key not in {"observed", "omitted"}} == dict(
        probe="lsof", returncode=returncode, incomplete=True)
    assert lifecycle.HOLD_SUMMARY_LIMIT == 4096
    # Listing every complete record would exceed 4096 bytes, so the cap is reached.
    assert hold_summary_size({**summary, "observed": entries, "omitted": 0}) > 4096
    assert hold_summary_size(summary) <= 4096
    # The listed pairs are the first complete records, in observation order. The count
    # covers only complete records left out: the unfinished record is not one of them.
    assert listed and listed == entries[:len(listed)]
    assert summary["omitted"] == len(entries) - len(listed) > 0
    # Nothing left out would still have fitted beside the mark.
    for entry in entries[len(listed):]:
        assert hold_summary_size({**summary, "observed": [*listed, entry], "omitted": summary["omitted"] - 1}) > 4096
    assert all(record["hold_summary"] == summary for record in held_records(directory))
    assert files_naming(directory, marker) == []


def emulated_observation(lane, holders):
    """process_idle's ps observation: launchd, this caller naming the lane, the holders, then the probe.

    Holders are entries as rendered_observation takes them.
    """
    stdout = rendered_observation([(1, 0, "Sun Nov 15 00:01:46 2026", "/sbin/launchd"),
                                   (os.getpid(), 1, "Sat Nov 28 01:59:00 2026", f"python3 -m pytest {lane}"),
                                   *holders,
                                   (EMULATED_PROBE_PID, os.getpid(), "Sat Nov 28 02:00:00 2026",
                                    " ".join(PROCESS_PROBE))])
    return lambda: (0, stdout, b"")


def record_ps_observations(monkeypatch):
    """Every ps argv started from now on, each started as it would be.

    subprocess.run starts its process through subprocess.Popen too, so one
    wrapper sees every start. Install it after any subclassing Popen patch.
    """
    calls, previous = [], subprocess.Popen

    def popen(args, *positional, **kwargs):
        if type(args) in (list, tuple) and list(args[:1]) == ["ps"]:
            calls.append(list(args))
        return previous(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return calls


def ps_selecting(calls, pids):
    """The recorded ps observations that select any of pids: an observation of a holder after its hold."""
    pids = {str(pid) for pid in pids}
    return [argv for argv in calls
            if any(flag == "-p" and set(value.split(",")) & pids for flag, value in zip(argv, argv[1:]))]


@pytest.mark.parametrize("case", ["many-holders", "long-matched-value", "many-lsof-pairs"])
def test_hold_summary_stays_within_its_byte_cap_and_counts_omitted_holders(native_lane, monkeypatch, case):
    primary, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    started = "Sat Nov 28 02:00:01 2026"
    # Real identity values are far shorter than the cap; this one is longer.
    long_value = "b" * 5000
    rows = []
    if case == "many-holders":
        rows = [(5000 + n, 4000 + n, started, f"/usr/bin/tail -n 0 -f {lane}/.agent_bus/holder-{n:03d}.log")
                for n in range(60)]
        entries = [dict(pid=5000 + n, ppid=4000 + n, started=started, matched=dict(path=str(lane)))
                   for n in range(60)]
        raw = ["/usr/bin/tail -n 0 -f", "holder-000.log"]
    elif case == "long-matched-value":
        rows = [(5001, 4001, started, f"git fetch origin {long_value}"),
                (5002, 4002, started, f"/usr/bin/tail -n 0 -f {lane}/.agent_bus/holder.log"),
                (5003, 4003, started, f"git log {long_value} -- {lane}")]
        entries = [dict(pid=5001, ppid=4001, started=started, matched=dict(branch=long_value)),
                   dict(pid=5002, ppid=4002, started=started, matched=dict(path=str(lane))),
                   dict(pid=5003, ppid=4003, started=started, matched=dict(path=str(lane), branch=long_value))]
        raw = [long_value, "git fetch origin", "holder.log"]
    else:
        marker = "raw-lsof-pair-marker"
        Path(env["RCX_TEST_LSOF_RESPONSE"]).write_text(json.dumps(dict(returncode=1, stderr="", stdout="".join(
            f"p{10000 + n}\nctail\nf3\nar\nn{lane}/{marker}\n" for n in range(400)))))
        entries = [dict(pid=10000 + n, command_name="tail") for n in range(400)]
        raw = [marker]
    real_idle, raised = fleet.process_idle, []

    def recorded(ident, **kwargs):
        # The long case runs the real check against an identity naming the long value.
        if case == "long-matched-value":
            ident = dict(ident, branch="refs/heads/" + long_value)
        try:
            return real_idle(ident, **kwargs)
        except fleet.Hold as exc:
            raised.append((exc.diagnostic, deepcopy(exc.diagnostic)))
            raise

    monkeypatch.setattr(fleet, "process_idle", recorded)
    if case != "many-lsof-pairs":
        answer_probe(monkeypatch, emulated_observation(lane, rows))
    ps_calls = record_ps_observations(monkeypatch)
    result = lifecycle.complete_pending(directory, delay=0)
    # Each summary names its holders from the observation that decided the hold; none is observed again.
    assert ps_selecting(ps_calls, [row[0] for row in rows]) == []
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    summary = result["hold_summary"]
    key = "observed" if case == "many-lsof-pairs" else "holders"
    listed = summary[key]
    assert lifecycle.HOLD_SUMMARY_LIMIT == 4096
    # Listing every entry would exceed 4096 bytes, so the cap is reached.
    assert hold_summary_size({**summary, key: entries, "omitted": 0}) > 4096
    assert hold_summary_size(summary) <= 4096
    # Listed entries are exact and keep observation order; the count covers every other one.
    assert listed and listed == [entry for entry in entries if entry in listed]
    assert summary["omitted"] == len(entries) - len(listed) > 0
    # Nothing left out would still have fitted.
    for entry in entries:
        if entry not in listed:
            assert hold_summary_size({**summary, key: [*listed, entry], "omitted": summary["omitted"] - 1}) > 4096
    if case == "long-matched-value":
        assert listed == [entries[1]] and summary["omitted"] == 2
    else:
        assert listed == entries[:len(listed)]
    if case != "many-lsof-pairs":
        # This caller's own row names the lane, and stays excluded.
        assert os.getpid() not in {holder["pid"] for holder in listed}
    assert all(record["hold_summary"] == summary for record in held_records(directory))
    # The in-memory diagnostic keeps every full command line or raw output, unchanged.
    assert len(raised) == lifecycle.MAX_ATTEMPTS and all(value == saved for value, saved in raised)
    if case == "many-lsof-pairs":
        assert all(marker in value["stdout"] for value, _ in raised)
    else:
        assert all([p["pid"] for p in value["processes"]] == [row[0] for row in rows] and
                   [p["command"] for p in value["processes"]] == [row[3] for row in rows] for value, _ in raised)
    assert files_naming(directory, *raw) == []


@pytest.mark.parametrize("case", ["spaced-path", "spaced-relative-path", "relative-path", "dot-relative-path",
                                  "name", "label", "argument-in-argv0s-place", "trailing-slash", "long"])
def test_persisted_command_line_holder_carries_no_program_name_or_command_text(native_lane, monkeypatch, tmp_path,
                                                                               case):
    primary, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    started = "Sat Nov 28 02:00:01 2026"
    programs = tmp_path / "programs"
    arguments = f"-f {lane}/.agent_bus/rcx-holder-argument.log"
    # ps joins argv with spaces, so a command's first word may be a path holding
    # spaces, a relative path, a bare name, a label or, for an empty argv[0] on
    # macOS, an argument: none of them reliably names the holder's program.
    argv0 = {
        "spaced-path": f"{programs}/Mac HD/bin/rcx-holder-program",
        "spaced-relative-path": "Mac HD/bin/rcx-holder-program",
        "relative-path": "bin/rcx-holder-program",
        "dot-relative-path": "./rcx-holder-program",
        "name": "rcx-holder-program",
        "label": "rcx holder label",
        # For an empty argv[0], macOS ps shows the arguments after it, then the
        # first environment entry.
        "argument-in-argv0s-place": "",
        "trailing-slash": f"{programs}/rcx-holder-program/",
        "long": "/" + "x" * 4096 + "/rcx-holder-program",
    }[case]
    command = f"{argv0} {arguments}" if argv0 else f"{arguments} RCX_SECRET_MARKER=value"
    answer_probe(monkeypatch, emulated_observation(lane, [(4242, 4141, started, command)]))
    ps_calls = record_ps_observations(monkeypatch)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    assert result["reason"] == "Active process references target identity", result
    # The holder persists by its pid, parent pid, start time and matched value only.
    expected = dict(probe="ps", omitted=0, holders=[dict(
        pid=4242, ppid=4141, started=started, matched=dict(path=str(lane)))])
    for record in held_records(directory):
        assert record["hold_summary"] == expected, record
    assert result["hold_summary"] == expected
    # The deciding observation names the holder; nothing observes it again.
    assert ps_selecting(ps_calls, [4242]) == []
    # No file the completion wrote holds the command, its arguments, a program
    # name or directory it shows, or the environment entry ps showed.
    assert files_naming(directory, command, arguments, "rcx-holder-program", "rcx holder label", "Mac HD",
                        "rcx-holder-argument.log", "RCX_SECRET_MARKER", str(programs)) == []


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"], ids=["line-separator", "paragraph-separator"])
def test_unrelated_text_after_a_line_separator_does_not_hold_an_idle_lane(native_lane, monkeypatch, separator):
    primary, lane, _, env = native_lane
    # ps shows these separators in an argument as they are, and the decision has
    # always read the text after one as a row: here digits, then a word that
    # names nothing of the lane. The process check passes as it always did.
    unrelated = (4242, 4141, "Sat Nov 28 02:00:01 2026", f"python3 notes{separator}2026 review")
    answer_probe(monkeypatch, emulated_observation(lane, [unrelated]))
    directory = register_from_exited_owner(lane, env, status="success")
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "COMPLETE", result
    assert len(list(directory.glob("attempt-*/claim.json"))) == 1
    assert not lane.exists() and "hold_summary" not in result


def test_holder_named_only_after_a_line_separator_is_summarized_as_the_observed_process(native_lane, monkeypatch):
    primary, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    started = "Sat Nov 28 02:00:01 2026"
    # The holder's own argument, after a line separator, reads as launchd's row
    # naming the lane. That text is the holder's: ps observed no other process.
    command = (f"cat - rcx-separator-marker\u2028    1     0 Sun Nov 15 00:01:46 2026 "
               f"tail -f {lane}/.agent_bus/separator-holder.log")
    answer_probe(monkeypatch, emulated_observation(lane, [(4242, 4141, started, command)]))
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    assert result["reason"] == "Active process references target identity", result
    # The summary names the observed holder, never launchd, whose row its text imitates.
    expected = dict(probe="ps", omitted=0, holders=[dict(
        pid=4242, ppid=4141, started=started, matched=dict(path=str(lane)))])
    for record in held_records(directory):
        assert record["hold_summary"] == expected, record
    assert files_naming(directory, command, "rcx-separator-marker", "separator-holder.log") == []


def test_real_holder_whose_argv0_holds_a_space_persists_no_program_name(native_lane, tmp_path):
    primary, lane, _, env = native_lane
    tail = shutil.which("tail")
    assert tail and os.path.isabs(tail)
    program = tmp_path / "odd dir" / "rcx-spaced-tail"
    program.parent.mkdir()
    program.symlink_to(tail)
    log = lane / ".agent_bus" / "spaced-holder.log"
    log.write_text("reader ready\n")
    # argv[0] names the link, yet the holder runs from tail's own path: Ubuntu's
    # uutils coreutils is one multi-call binary that refuses to run a utility
    # through a link named otherwise. ps shows argv[0] whichever path ran.
    reader = subprocess.Popen([str(program), "-f", str(log)], executable=tail, cwd=primary, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        await_reader_ready(reader)
        observed = observed_process_identity(reader.pid)
        # ps joins argv with spaces, so argv[0]'s own space looks like a separator.
        assert observed["command"] == f"{program} -f {log}" and " " in str(program)
        directory = register_from_exited_owner(lane, env, status="success")
        result = lifecycle.complete_pending(directory, delay=0)
        assert reader.poll() is None
    finally:
        reader.terminate()
        reader.communicate(timeout=10)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    # The holder persists by its pid, parent pid, start time and matched value only.
    expected = dict(probe="ps", omitted=0, holders=[dict(
        pid=reader.pid, ppid=os.getpid(), started=observed["started"], matched=dict(path=str(lane)))])
    for record in held_records(directory):
        assert record["hold_summary"] == expected, record
    # No file holds its command line, its program's name or directory, or its argument.
    assert files_naming(directory, observed["command"], program.name, "odd dir", log.name) == []


class ExitingHolder:
    """A real holder that exits normally right after the process check it holds.

    cat copies its input, then a file beside the lane whose path names the
    lane, and exits 0 once its input closes, as a short-lived reader does.
    It starts from cwd when one is given. Each start is observed
    independently while the holder runs.
    """

    def __init__(self, lane, program, cwd=None):
        self.file = lane.parent / (lane.name + "-exiting-holder.log")
        self.file.write_text("holder\n")
        self.program, self.cwd, self.process, self.observed, self.exits = str(program), cwd, None, [], []

    def start(self):
        assert self.process is None
        self.process = subprocess.Popen([self.program, "-", str(self.file)], cwd=self.cwd, stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.observed.append(observed_process_identity(self.process.pid))

    def finish(self):
        # Closing its input lets the holder finish by itself; communicate reaps it.
        if self.process is not None:
            _, stderr = self.process.communicate(timeout=10)
            self.exits.append((self.process.returncode, stderr))
            self.process = None


@pytest.mark.parametrize("where", ["attempt-check", "preservation-admission"])
@pytest.mark.parametrize("launch", ["path", "spaced-path", "relative-path", "spaced-relative-path"])
def test_holder_that_exits_normally_keeps_the_identity_its_deciding_observation_gave(
        native_lane, monkeypatch, tmp_path, where, launch):
    primary, lane, _, env = native_lane
    cat = shutil.which("cat")
    assert cat and os.path.isabs(cat)
    program, cwd, unnamed = cat, None, [cat]
    if launch in {"spaced-path", "spaced-relative-path"}:
        # ps joins argv with spaces, so argv[0]'s own space looks like a separator.
        spaced = tmp_path / "odd dir" / "cat"
        spaced.parent.mkdir()
        spaced.symlink_to(cat)
        program, unnamed = spaced, [str(spaced.parent)]
        if launch == "spaced-relative-path":
            # Run as "odd dir/cat" from tmp_path, which no process observation records.
            program, cwd, unnamed = "odd dir/cat", tmp_path, ["odd dir"]
    elif launch == "relative-path":
        # Run as ./cat from its own directory, which no process observation records.
        program, cwd, unnamed = "./cat", os.path.dirname(cat), ["./cat"]
    holder = ExitingHolder(lane, program, cwd=cwd)
    directory = register_from_exited_owner(lane, env, status="success")
    real_apply, real_idle, state = fleet.apply_target, fleet.process_idle, dict(inside=False, checks=0)

    def apply_target(*args, **kwargs):
        state.update(inside=True, checks=0)
        try:
            return real_apply(*args, **kwargs)
        finally:
            state["inside"] = False

    def process_idle(ident, **kwargs):
        # The holder runs for one check per attempt: the attempt's own, or preservation's first.
        if state["inside"]:
            state["checks"] += 1
        holds = state["inside"] and state["checks"] == 1 if where == "preservation-admission" else not state["inside"]
        if not holds:
            return real_idle(ident, **kwargs)
        try:
            holder.start()
            return real_idle(ident, **kwargs)
        finally:
            # The holder exits by itself before its hold reaches the attempt's summary.
            holder.finish()

    monkeypatch.setattr(fleet, "apply_target", apply_target)
    monkeypatch.setattr(fleet, "process_idle", process_idle)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    # Every holder exited normally, and was reaped, before its hold was summarized.
    assert holder.exits == [(0, b"")] * lifecycle.MAX_ATTEMPTS
    attempts = sorted(directory.glob("attempt-*"))
    assert len(attempts) == len(holder.observed) == lifecycle.MAX_ATTEMPTS
    for attempt, observed in zip(attempts, holder.observed):
        assert observed["command"] == f"{program} - {holder.file}" and observed["ppid"] == os.getpid()
        expected = dict(probe="ps", omitted=0, holders=[dict(
            pid=observed["pid"], ppid=os.getpid(), started=observed["started"], matched=dict(path=str(lane)))])
        record = json.loads((attempt / "result.json").read_bytes())
        assert record["reason"] == "Active process references target identity", record
        # Each record holds the hold's one summary: in hold_summary for the
        # attempt's own check, in the outcome its result carries for preservation's.
        assert persisted_summaries(record) == [expected], record
        if where == "preservation-admission":
            outcome = json.loads((attempt / "outcome.json").read_bytes())
            assert outcome["status"] == "HOLD" and outcome["process_checks"] == [expected], outcome
            assert record["outcome"] == outcome and "hold_summary" not in record, record
        else:
            assert record["hold_summary"] == expected, record
    final = json.loads((directory / "completion.json").read_bytes())
    assert final == result and persisted_summaries(final) == [expected], final
    assert ("hold_summary" in final) == (where == "attempt-check"), final
    # No file holds a holder's command line, the file it read, or its path argv[0] in full.
    assert files_naming(directory, *(o["command"] for o in holder.observed), holder.file.name, *unnamed) == []


def test_probe_that_decides_a_hold_is_summarized_after_it_exits(native_lane, monkeypatch):
    primary, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    real_idle, observations = fleet.process_idle, []

    def process_idle(ident, **kwargs):
        # A branch named after the probe's own columns: the probe's own row decides the hold.
        return real_idle(dict(ident, branch="refs/heads/pid=,command="), **kwargs)

    monkeypatch.setattr(fleet, "process_idle", process_idle)
    record_real_probe(monkeypatch, observations)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    assert len(observations) == lifecycle.MAX_ATTEMPTS
    for attempt, observation in zip(sorted(directory.glob("attempt-*")), observations):
        # The probe's own row in its observation; the probe has exited by the time its hold is summarized.
        own = observed_rows(observation["stdout"])[observation["pid"]]
        assert own["command"] == " ".join(PROCESS_PROBE), own
        record = json.loads((attempt / "result.json").read_bytes())
        assert record["reason"] == "Active process references target identity", record
        assert dict(pid=observation["pid"], ppid=os.getpid(), started=own["started"],
                    matched=dict(branch="pid=,command=")) in record["hold_summary"]["holders"], record


class PreservationHolder:
    """Real tails, one at a time, whose argv names the lane through a file beside it.

    The file is outside the lane, so lane content and descriptors stay as
    preservation admitted them.
    """

    def __init__(self, lane, primary, env):
        self.log = lane.parent / (lane.name + "-preservation-holder.log")
        self.log.write_text("reader ready\n")
        self.primary, self.env, self.reader, self.observed = primary, env, None, []

    def start(self):
        assert self.reader is None
        self.reader = subprocess.Popen(["tail", "-f", str(self.log)], cwd=self.primary, env=self.env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        await_reader_ready(self.reader)
        self.observed.append(observed_process_identity(self.reader.pid))

    def stop(self):
        if self.reader is not None:
            self.reader.terminate()
            self.reader.communicate(timeout=10)
            self.reader = None


def hold_at_preservation_check(monkeypatch, check, start, stop):
    """Make only the check-th process check of each preservation see start()'s evidence.

    Each attempt checks processes itself before preservation; every check
    outside fleet.apply_target first runs stop(). Returns each hold's
    in-memory diagnostic with a copy taken when it was raised.
    """
    real_apply, real_idle = fleet.apply_target, fleet.process_idle
    state, raised = dict(inside=False, count=0), []

    def apply_target(*args, **kwargs):
        state.update(inside=True, count=0)
        try:
            return real_apply(*args, **kwargs)
        finally:
            state["inside"] = False

    def process_idle(ident, **kwargs):
        if not state["inside"]:
            stop()
        else:
            state["count"] += 1
            if state["count"] == check:
                start()
        try:
            return real_idle(ident, **kwargs)
        except fleet.Hold as exc:
            raised.append((exc.diagnostic, deepcopy(exc.diagnostic)))
            raise

    monkeypatch.setattr(fleet, "apply_target", apply_target)
    monkeypatch.setattr(fleet, "process_idle", process_idle)
    return raised


@pytest.mark.parametrize("check", [1, 3, 4], ids=["admission", "after-checkout-sync", "terminal-move-callback"])
def test_command_line_hold_during_preservation_persists_only_its_summary(native_lane, monkeypatch, check):
    primary, lane, _, env = native_lane
    holder = PreservationHolder(lane, primary, env)
    directory = register_from_exited_owner(lane, env, status="success")
    raised = hold_at_preservation_check(monkeypatch, check, holder.start, holder.stop)
    try:
        result = lifecycle.complete_pending(directory, delay=0)
        assert holder.reader is not None and holder.reader.poll() is None
    finally:
        holder.stop()
    # A hold after checkout synchronization has started preparation: one escalated attempt.
    incomplete = check == 3
    attempts = sorted(directory.glob("attempt-*"))
    assert len(attempts) == len(holder.observed) == (1 if incomplete else lifecycle.MAX_ATTEMPTS), result
    for attempt, observed in zip(attempts, holder.observed):
        assert observed["command"] == "tail -f " + str(holder.log) and observed["ppid"] == os.getpid()
        expected = dict(probe="ps", omitted=0, holders=[dict(
            pid=observed["pid"], ppid=os.getpid(), started=observed["started"], matched=dict(path=str(lane)))])
        outcome = json.loads((attempt / "outcome.json").read_bytes())
        record = json.loads((attempt / "result.json").read_bytes())
        assert outcome["status"] == ("INCOMPLETE" if incomplete else "HOLD"), outcome
        assert record["state"] == ("ESCALATED" if incomplete else "PENDING") and record["outcome"] == outcome
        # Each earlier check passed and is recorded as before; the hold records only its summary.
        assert [c["probe"] for c in outcome["process_checks"]] == ["lsof"] * (check - 1) + ["ps"]
        assert outcome["process_checks"][-1] == expected and hold_summary_size(expected) <= 4096
        # The outcome file and the result that carries it each hold that one summary.
        assert persisted_summaries(outcome) == persisted_summaries(record) == [expected], record
        assert "hold_summary" not in record, record
        if check == 4:
            # The terminal boundary caught the hold in its callback and kept only its message.
            assert outcome["boundary"]["action_error"] == "Hold: Active process references target identity"
            assert record["reason"] == "terminal action callback failed under lock", record
        else:
            assert record["reason"] == "Active process references target identity", record
    final = json.loads((directory / "completion.json").read_bytes())
    assert result == final and final["state"] == "ESCALATED" and persisted_summaries(final) == [expected], final
    assert "hold_summary" not in final, final
    # In memory, each hold still lists its holder's whole command line, unchanged.
    assert [[p["command"] for p in value["processes"]] for value, _ in raised] == [
        [observed["command"]] for observed in holder.observed]
    assert all(value == saved for value, saved in raised)
    # No file under the record holds a holder's command line or its argument.
    assert files_naming(directory, *(o["command"] for o in holder.observed), "-preservation-holder.log") == []
    assert lane.exists()


@pytest.mark.parametrize("check", [1, 2], ids=["admission", "after-history-bundle"])
def test_lsof_hold_during_preservation_persists_only_its_summary(native_lane, monkeypatch, check):
    primary, lane, _, env = native_lane
    marker = "raw-preservation-lsof-marker"
    response = Path(env["RCX_TEST_LSOF_RESPONSE"])
    stdout = f"p4242\nctail\nf3\nar\ntREG\nD0x1000004\ni42\nn{lane}/{marker}.log\n"
    directory = register_from_exited_owner(lane, env, status="success")
    raised = hold_at_preservation_check(
        monkeypatch, check, lambda: response.write_text(json.dumps(dict(returncode=1, stdout=stdout, stderr=""))),
        lambda: response.write_text(json.dumps(dict(returncode=1, stdout="", stderr=""))))
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    expected = dict(probe="lsof", returncode=1, omitted=0, observed=[dict(pid=4242, command_name="tail")])
    for attempt in sorted(directory.glob("attempt-*")):
        outcome = json.loads((attempt / "outcome.json").read_bytes())
        record = json.loads((attempt / "result.json").read_bytes())
        assert outcome["status"] == "HOLD" and record["outcome"] == outcome, outcome
        assert record["reason"] == "Open target files/processes or uncertain lsof evidence", record
        # An earlier clear check is recorded as before; the hold records only its summary.
        assert [(c["stdout"], c["stderr"], c["returncode"]) for c in outcome["process_checks"][:-1]] == [
            ("", "", 1)] * (check - 1)
        assert outcome["process_checks"][-1] == expected
        # The outcome file and the result that carries it each hold that one summary.
        assert persisted_summaries(outcome) == persisted_summaries(record) == [expected], record
    for record in held_records(directory):
        assert persisted_summaries(record) == [expected] and "hold_summary" not in record, record
    # In memory, each hold keeps its raw output.
    assert len(raised) == lifecycle.MAX_ATTEMPTS and all(
        value == saved and value["stdout"] == stdout for value, saved in raised)
    assert files_naming(directory, marker, "D0x1000004") == []


@pytest.mark.parametrize("case,check", [("many-lsof-pairs", 1), ("many-holders", 1), ("many-holders", 4)],
                         ids=["many-lsof-pairs-admission", "many-holders-admission",
                              "many-holders-terminal-move-callback"])
def test_near_limit_hold_during_preservation_persists_one_summary_per_record(native_lane, monkeypatch, case, check):
    primary, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    if case == "many-lsof-pairs":
        marker = "raw-near-limit-lsof-marker"
        response = Path(env["RCX_TEST_LSOF_RESPONSE"])
        stdout = "".join(f"p{10000 + n}\nctail\nf3\nar\nn{lane}/{marker}\n" for n in range(400))

        def start():
            response.write_text(json.dumps(dict(returncode=1, stdout=stdout, stderr="")))

        def stop():
            response.write_text(json.dumps(dict(returncode=1, stdout="", stderr="")))

        key, raw, reason = "observed", [marker], "Open target files/processes or uncertain lsof evidence"
        entries = [dict(pid=10000 + n, command_name="tail") for n in range(400)]
    else:
        started = "Sat Nov 28 02:00:01 2026"
        rows = [(5000 + n, 4000 + n, started, f"/usr/bin/tail -n 0 -f {lane}/.agent_bus/holder-{n:03d}.log")
                for n in range(60)]
        # Every ps observation is emulated: no holder until start(), then all of them.
        idle, holding = emulated_observation(lane, []), emulated_observation(lane, rows)
        observation = dict(answer=idle)
        answer_probe(monkeypatch, lambda: observation["answer"]())

        def start():
            observation["answer"] = holding

        def stop():
            observation["answer"] = idle

        key, raw = "holders", ["/usr/bin/tail -n 0 -f", "holder-000.log"]
        reason = "Active process references target identity"
        entries = [dict(pid=5000 + n, ppid=4000 + n, started=started, matched=dict(path=str(lane)))
                   for n in range(60)]
    raised = hold_at_preservation_check(monkeypatch, check, start, stop)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    records = []
    for attempt in sorted(directory.glob("attempt-*")):
        outcome = json.loads((attempt / "outcome.json").read_bytes())
        record = json.loads((attempt / "result.json").read_bytes())
        # The standalone outcome file keeps the hold's summary as its last process check;
        # the result carries that outcome unchanged and adds no other copy of it.
        assert outcome["status"] == "HOLD" and record["outcome"] == outcome, outcome
        assert "hold_summary" not in record, record
        if check == 4:
            # The terminal boundary caught the hold in its callback and kept only its message.
            assert outcome["boundary"]["action_error"] == "Hold: " + reason, outcome
            assert record["reason"] == "terminal action callback failed under lock", record
        else:
            assert record["reason"] == reason, record
        records += [outcome, record]
    final = json.loads((directory / "completion.json").read_bytes())
    assert final == result and "hold_summary" not in final, final
    records.append(final)
    assert len(records) == 2 * lifecycle.MAX_ATTEMPTS + 1
    summary = records[0]["process_checks"][-1]
    listed = summary[key]
    assert lifecycle.HOLD_SUMMARY_LIMIT == 4096
    # Listing every entry would exceed 4096 bytes, so the cap is reached.
    assert hold_summary_size({**summary, key: entries, "omitted": 0}) > 4096
    # Listed entries are exact and keep observation order; the count covers every other one.
    assert listed and listed == entries[:len(listed)]
    assert summary["omitted"] == len(entries) - len(listed) > 0
    # The summary is as near the cap as it can be: nothing left out would still have fitted.
    for entry in entries[len(listed):]:
        assert hold_summary_size({**summary, key: [*listed, entry], "omitted": summary["omitted"] - 1}) > 4096
    for record in records:
        # Each outcome file, result file and the completion record holds that one summary
        # and nothing else of the hold's diagnostic. That summary measures within 4096
        # bytes as the cap measures it, in JSON with "," and ":" separators; the file's
        # own indented encoding of it takes more bytes.
        summaries = persisted_summaries(record)
        assert summaries == [summary], record
        assert sum(map(hold_summary_size, summaries)) <= 4096
    # In memory, each hold keeps its whole diagnostic, unchanged.
    assert len(raised) == lifecycle.MAX_ATTEMPTS and all(value == saved for value, saved in raised)
    if case == "many-lsof-pairs":
        assert all(value["stdout"] == stdout for value, _ in raised)
    else:
        assert all([p["command"] for p in value["processes"]] == [row[3] for row in rows] for value, _ in raised)
    assert files_naming(directory, *raw) == []
    assert lane.exists()


@pytest.mark.parametrize("diagnostic", [None, dict(kind="transaction_drift", phase="admission", scope=["tracked"])],
                         ids=["no-diagnostic", "other-diagnostic"])
def test_hold_during_preservation_without_a_process_diagnostic_persists_todays_record(native_lane, monkeypatch,
                                                                                       diagnostic):
    primary, lane, _, env = native_lane
    directory = register_from_exited_owner(lane, env, status="success")
    real_apply, real_idle, inside = fleet.apply_target, fleet.process_idle, []

    def apply_target(*args, **kwargs):
        inside.append(True)
        try:
            return real_apply(*args, **kwargs)
        finally:
            inside.pop()

    def process_idle(ident, **kwargs):
        # Completion's own check passes; preservation's first check holds.
        if inside:
            raise fleet.Hold("Active process references target identity", diagnostic=diagnostic)
        return real_idle(ident, **kwargs)

    monkeypatch.setattr(fleet, "apply_target", apply_target)
    monkeypatch.setattr(fleet, "process_idle", process_idle)
    result = lifecycle.complete_pending(directory, delay=0)
    assert result["state"] == "ESCALATED" and result["attempts_exhausted"] == lifecycle.MAX_ATTEMPTS, result
    for attempt in sorted(directory.glob("attempt-*")):
        outcome = json.loads((attempt / "outcome.json").read_bytes())
        record = json.loads((attempt / "result.json").read_bytes())
        # The checks record that hold exactly as before, and the attempt adds no summary.
        assert outcome["status"] == "HOLD" and outcome["process_checks"] == ([] if diagnostic is None else [diagnostic])
        assert record["outcome"] == outcome and record["reason"] == "Active process references target identity"
    assert all("hold_summary" not in record and persisted_summaries(record) == []
               for record in held_records(directory))


@pytest.mark.parametrize("probe", ["ps", "lsof", "other"])
def test_preservation_checks_without_a_hold_record_persist_no_command_line(native_lane, monkeypatch, probe):
    primary, lane, _, env = native_lane
    marker = "raw-default-check-marker"
    holder = f"tail -f {lane}/.agent_bus/{marker}.log"
    if probe == "ps":
        answer_probe(monkeypatch, emulated_observation(lane, [(4242, 4141, "Sat Nov 28 02:00:01 2026", holder)]))
    elif probe == "lsof":
        Path(env["RCX_TEST_LSOF_RESPONSE"]).write_text(json.dumps(dict(
            returncode=1, stderr="", stdout=f"p4242\nctail\nf3\nar\nn{lane}/{marker}.log\n")))
    else:
        other = dict(kind="transaction_drift", phase="admission", scope=["tracked"])

        def held(ident, **kwargs):
            raise fleet.Hold("Active process references target identity", diagnostic=other)

        monkeypatch.setattr(fleet, "process_idle", held)
    checks = []
    with fleet.safe_git_environment():
        ident = lifecycle.lane_identity(lane)
        with pytest.raises(fleet.Hold) as raised:
            fleet.inspect_target(primary, ident, residual=True, process_checks=checks)
    diagnostic = raised.value.diagnostic
    if probe == "ps":
        # Fleet callers that give no hold_record keep whole command lines in memory only.
        assert str(raised.value) == "Active process references target identity"
        assert [p["command"] for p in diagnostic["processes"]] == [holder]
        assert checks == []
    elif probe == "lsof":
        # Every other hold's diagnostic is recorded exactly as before.
        assert str(raised.value) == "Open target files/processes or uncertain lsof evidence"
        assert checks == [diagnostic] and marker in diagnostic["stdout"]
    else:
        assert checks == [diagnostic] and diagnostic is other


@pytest.mark.parametrize("hold", ["live-owner", "process-hold-without-diagnostic", "other-diagnostic"])
def test_hold_without_a_process_diagnostic_persists_exactly_todays_result(native_lane, monkeypatch, hold):
    primary, lane, _, env = native_lane
    if hold == "live-owner":
        directory = lifecycle.register_lane(lane, fixture_identity(lane, "wave"))
        lifecycle.request_completion(directory, status="stopped")
        reason = "Registered native owner remains live or uncertain"
    else:
        directory = register_from_exited_owner(lane, env)
        reason = "Active process references target identity"
        diagnostic = (dict(kind="transaction_drift", phase="admission", scope=["tracked"])
                      if hold == "other-diagnostic" else None)

        def held(ident, **kwargs):
            raise fleet.Hold(reason, diagnostic=diagnostic)

        monkeypatch.setattr(fleet, "process_idle", held)
    result = lifecycle.complete_pending(directory, delay=0)
    inspection = shlex.join([sys.executable, str(Path(lifecycle.__file__).resolve()), "--record", str(directory)])

    def attempt_result(number):
        return dict(state="PENDING", owner=lifecycle.OWNER, reason=reason,
                    evidence=str(directory / f"attempt-{number}"), next_action=inspection,
                    required_resolution=("Resolve only this exact owner/identity/preservation hold; "
                                         "request fresh bounded authority if the budget is consumed."))

    for number in range(1, lifecycle.MAX_ATTEMPTS + 1):
        assert (directory / f"attempt-{number}/result.json").read_bytes() == fleet.encoded(attempt_result(number))
    completion = dict(attempt_result(lifecycle.MAX_ATTEMPTS), state="ESCALATED",
                      attempts_exhausted=lifecycle.MAX_ATTEMPTS)
    assert (directory / "completion.json").read_bytes() == fleet.encoded(completion)
    assert result == completion


# ---------------------------------------------------------------------------
# Lane archive: ARCHIVE and RESTORE of one lane, cases (a) to (q), and the
# repairs of the second try: file flags on Linux, the rmtree of Python 3.10
# and 3.11, temporary names that something else has, and the dry run.
#
# The regressions build real Git repositories from the module's small native
# repository. The Git and Python processes that they start run without the
# caller's repository selectors (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE) and
# without PYTEST_ADDOPTS; the shared Git maintenance settings in
# GIT_CONFIG_PARAMETERS stay in their environment. The commands under test
# run in this process, so archive_caller_env takes the same names out of
# os.environ for each case.

ARCHIVE_SELECTORS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "PYTEST_ADDOPTS")
ARCHIVE_IDENTITY = dict(GIT_AUTHOR_NAME="Archive fixture", GIT_AUTHOR_EMAIL="archive@example.invalid",
                        GIT_COMMITTER_NAME="Archive fixture", GIT_COMMITTER_EMAIL="archive@example.invalid")
ARCHIVE_TOOL = REPO_ROOT / "mu" / "tools" / "executors" / "worktree_lifecycle.py"
ODD_NAME = "name with space\nand line " + chr(0xE9) + ".txt"


class Interruption(BaseException):
    """Stands for a signal that ends a command between two of its steps."""


def archive_environment(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ARCHIVE_SELECTORS}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_EDITOR="true",
               PYTHONDONTWRITEBYTECODE="1", **ARCHIVE_IDENTITY, **extra)
    return env


def agit(cwd, *args, check=True, input=None, **extra):
    process = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false", *args],
                             cwd=cwd, env=archive_environment(**extra), capture_output=True, input=input)
    if check and process.returncode:
        pytest.fail(f"git {' '.join(args)} exited {process.returncode}: "
                    f"{process.stderr.decode(errors='replace')}", pytrace=False)
    return process


def gout(cwd, *args):
    return agit(cwd, *args).stdout.decode().strip()


def blob_of(repo, data):
    return agit(repo, "hash-object", "--stdin", input=data).stdout.decode().strip()


@pytest.fixture
def archive_caller_env(monkeypatch):
    for key in ARCHIVE_SELECTORS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(scope="module")
def archive_base(tmp_path_factory):
    # The module's small native repository with a dev history of four commits:
    # folders, an executable file, and a file whose first content only an
    # older commit holds. Each case copies it.
    with pytest.MonkeyPatch.context() as monkeypatch:
        for key in ARCHIVE_SELECTORS:
            monkeypatch.delenv(key, raising=False)
        primary, _, _ = make_native_base(tmp_path_factory.mktemp("archive-base"), monkeypatch)
        (primary / "sub" / "deep").mkdir(parents=True)
        (primary / "sub" / "a.txt").write_bytes(b"a\n")
        (primary / "sub" / "deep" / "old.txt").write_bytes(b"first dev content\n")
        (primary / "tool.sh").write_bytes(b"#!/bin/sh\necho tool\n")
        (primary / "tool.sh").chmod(0o755)
        agit(primary, "add", "-A")
        agit(primary, "commit", "-qm", "archive base: folders")
        (primary / "sub" / "deep" / "old.txt").write_bytes(b"second dev content\n")
        (primary / "tracked").write_bytes(b"native code, second version\n")
        agit(primary, "commit", "-qam", "archive base: second contents")
        (primary / "third.txt").write_bytes(b"third\n")
        agit(primary, "add", "third.txt")
        agit(primary, "commit", "-qm", "archive base: third")
        agit(primary, "push", "-q", "origin", "dev")
    return primary


@pytest.fixture
def archive_repo(tmp_path, archive_caller_env, archive_base):
    """A copy of the archive base with its own remote, in a folder that no repository holds."""
    root = tmp_path.resolve()
    primary, remote = root / "WorkingRCX", root / "origin.git"
    shutil.copytree(archive_base, primary, symlinks=True)
    shutil.copytree(archive_base.parent / "origin.git", remote, symlinks=True)
    agit(primary, "remote", "set-url", "origin", str(remote))
    if agit(root, "rev-parse", "--git-dir", check=False).returncode != 128:
        pytest.fail(f"{root} lies inside a Git repository, where RESTORE refuses to write", pytrace=False)
    return primary


def add_lane(primary, name, *, branch=None, start="dev"):
    lane = primary / ".scratch" / "worktrees" / name
    agit(primary, "worktree", "add", "-q", "-b", branch or name, str(lane), start)
    return lane


def git_folder(lane):
    return Path(gout(lane, "rev-parse", "--absolute-git-dir"))


def archives_of(repo):
    folder = Path(repo) / ".git" / lifecycle.LANE_ARCHIVES
    return sorted(os.listdir(folder)) if os.path.lexists(folder) else None


def archive(repo, name, *, reason="kept for the regression", dry_run=False):
    return lifecycle.archive_lane(repo, name, reason=reason, dry_run=dry_run)


def archive_cli(cwd, *args):
    process = subprocess.run([sys.executable, "-B", str(ARCHIVE_TOOL), *args], cwd=cwd,
                             env=archive_environment(), capture_output=True, text=True, timeout=300)
    return process.returncode, (json.loads(process.stdout) if process.stdout.strip() else None), process.stderr


def tree_state(root, *, skip=()):
    """Each entry from root down: its kind and permission bits, a file's bytes
    and modification time, a link's target. The bytes of a file that its
    owner cannot read stay out."""
    root, skip = Path(root), {Path(p) for p in skip}
    state, pending = {}, [root]
    while pending:
        path = pending.pop()
        info = path.lstat()
        rel = path.relative_to(root).as_posix()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            state[rel] = ("link", mode, os.readlink(path))
        elif stat.S_ISDIR(info.st_mode):
            state[rel] = ("folder", mode)
            pending += [child for child in path.iterdir() if child not in skip]
        elif stat.S_ISREG(info.st_mode):
            state[rel] = ("file", mode, path.read_bytes() if mode & 0o400 else None, info.st_mtime_ns)
        else:
            state[rel] = ("other", stat.S_IFMT(info.st_mode), mode)
    return state


def restored_state(folder, git_file_name):
    """The restored lane's entries, its .git file under its own name again."""
    state = tree_state(Path(folder) / lifecycle.RESTORED_LANE)
    return {(".git" if rel == git_file_name else rel): value for rel, value in state.items()}


def flip_byte(path):
    data = bytearray(Path(path).read_bytes())
    data[len(data) // 2] ^= 0x01
    Path(path).write_bytes(bytes(data))


def pack_object_ids(pack, scratch):
    check = Path(scratch) / ("pack-check-" + os.urandom(6).hex() + ".git")
    agit(scratch, "init", "-q", "--bare", str(check))
    agit(check, "index-pack", "--stdin", input=Path(pack).read_bytes())
    ids = set(gout(check, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split())
    shutil.rmtree(check)
    return ids


def history_objects(repo, commit="origin/dev"):
    return set(gout(repo, "rev-list", "--objects", "--no-object-names", commit).split())


def objects_check_repo(primary, pack, scratch):
    """A bare repository with the objects of pack and, through alternates, those of primary."""
    check = Path(scratch) / "objects-check.git"
    agit(scratch, "init", "-q", "--bare", str(check))
    (check / "objects" / "info" / "alternates").write_text(str(primary / ".git" / "objects") + "\n")
    agit(check, "index-pack", "--stdin", input=Path(pack).read_bytes())
    return check


def loose_commit(repo, parent, message, files=()):
    """A commit of parent's tree with top-level files set, made without any ref, reflog or index."""
    tree, blobs = gout(repo, "rev-parse", parent + "^{tree}"), {}
    for name, data in files:
        blobs[name] = agit(repo, "hash-object", "-w", "--stdin", input=data).stdout.decode().strip()
        listed = [entry for entry in agit(repo, "ls-tree", "-z", tree).stdout.split(b"\0")
                  if entry and entry.split(b"\t", 1)[1] != name.encode()]
        listed.append(b"100644 blob " + blobs[name].encode() + b"\t" + name.encode())
        tree = agit(repo, "mktree", "-z", input=b"\0".join(listed) + b"\0").stdout.decode().strip()
    return gout(repo, "commit-tree", tree, "-p", parent, "-m", message), blobs


def fetch_only_commit(lane, origin, parent, branch):
    """A commit of parent's tree that the lane's FETCH_HEAD names and no ref reaches.

    The commit goes to the branch of origin and comes back by a fetch from
    origin's URL, which writes FETCH_HEAD and no ref. A push to the remote's
    name sets the remote-tracking branch as well, in every Git version; from
    Git 2.56 on, so does a push to a URL that exactly one configured remote
    pushes to, as origin does here. So the push names the remote, and the
    remote-tracking branch is deleted again.
    """
    commit, _ = loose_commit(lane, parent, "fetch only")
    agit(lane, "push", "-q", "origin", f"{commit}:refs/heads/{branch}")
    agit(lane, "update-ref", "-d", f"refs/remotes/origin/{branch}", commit)
    agit(lane, "fetch", "-q", str(origin), f"refs/heads/{branch}")
    assert gout(lane, "for-each-ref", "--contains", commit) == "", f"a ref reaches the fetch-only commit {commit}"
    return commit


def set_extended_attribute(path, name=None):
    """Give path an extended attribute and return its name; skip where none can be set."""
    if hasattr(os, "setxattr"):
        name = name or "user.rcx-test"
        try:
            os.setxattr(path, name, b"1", follow_symlinks=False)
        except OSError as exc:
            pytest.skip(f"this file system keeps no extended attribute {name}: {exc}")
        return name
    if sys.platform == "darwin" and os.path.exists("/usr/bin/xattr"):
        name = name or "org.example.rcx-test"
        subprocess.run(["/usr/bin/xattr", "-w", name, "1", str(path)], check=True, capture_output=True)
        return name
    pytest.skip("no extended attribute can be set here")


# File flags. The owner of a file may give it the no-dump flag on both
# systems: UF_NODUMP on macOS, FS_NODUMP_FL (chattr +d) on Linux. Linux reads
# and sets flags with the calls of lsattr and chattr, FS_IOC_GETFLAGS and
# FS_IOC_SETFLAGS: _IOR('f', 1, long) and _IOW('f', 2, long) in the generic
# layout of Linux ioctl numbers. A file system sets four flags by itself for
# its own storage: a hashed folder index, a huge file, extents, inline data.
LONG_SIZE = struct.calcsize("l")
FS_IOC_GETFLAGS = 0x80006601 | (LONG_SIZE << 16)
FS_IOC_SETFLAGS = 0x40006602 | (LONG_SIZE << 16)
FS_NODUMP_FL = 0x00000040
FS_STORAGE_FLAGS = 0x00001000 | 0x00040000 | 0x00080000 | 0x10000000


def set_no_dump(path):
    """Give a file or a folder the no-dump flag; return that flag's value as the system shows it."""
    if sys.platform == "darwin":
        os.chflags(path, os.lstat(path).st_flags | stat.UF_NODUMP)
        return stat.UF_NODUMP
    if not sys.platform.startswith("linux"):
        pytest.skip("file flags are set here only on macOS and Linux")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | (os.O_DIRECTORY if Path(path).is_dir() else 0))
    try:
        flags = int.from_bytes(fcntl.ioctl(fd, FS_IOC_GETFLAGS, bytes(LONG_SIZE))[:4], sys.byteorder)
        fcntl.ioctl(fd, FS_IOC_SETFLAGS, (flags | FS_NODUMP_FL).to_bytes(4, sys.byteorder) + bytes(LONG_SIZE - 4))
        now = int.from_bytes(fcntl.ioctl(fd, FS_IOC_GETFLAGS, bytes(LONG_SIZE))[:4], sys.byteorder)
    finally:
        os.close(fd)
    assert now & FS_NODUMP_FL, f"the no-dump flag did not stick on {path}: {now:#x}"
    return FS_NODUMP_FL


def answering(paths, result, others=0):
    """An answer for flags_call: result for the entries at paths, others for every other one.

    An exception as result or others is the error of the call.
    """
    inodes = {os.lstat(path).st_ino for path in paths}

    def answer(info):
        value = result if info.st_ino in inodes else others
        if isinstance(value, BaseException):
            raise value
        return value
    return answer


@contextmanager
def flags_call(answer):
    """Let the command read file flags the Linux way, through a stand-in for FS_IOC_GETFLAGS.

    The command asks on each opened file and folder; answer(info), given
    os.fstat of the opened entry, returns its flags or raises the error of the
    call. Yields the os.fstat results of the entries asked, in order. On Linux
    only the stand-in is new; on macOS it lets the same code run.
    """
    asked = []

    def ioctl(fd, request, arg=0, mutate_flag=True):
        assert request == FS_IOC_GETFLAGS, f"the command made another call: {request:#x}"
        info = os.fstat(fd)
        asked.append(info)
        return answer(info).to_bytes(4, sys.byteorder) + bytes(len(arg) - 4)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lifecycle, "_FLAGS_BY_CALL", True)
        patch.setattr(fcntl, "ioctl", ioctl)
        yield asked


def full_lane(primary, name, variant):
    """The lane of case (a): each kind of content that an archive keeps."""
    lane = add_lane(primary, name)
    admin = git_folder(lane)
    origin = primary.parent / "origin.git"
    # A commit of its own that another branch names as well.
    (lane / "own.txt").write_bytes(b"a commit of the lane's own\n")
    agit(lane, "add", "own.txt")
    agit(lane, "commit", "-qm", "own")
    own = gout(lane, "rev-parse", "HEAD")
    agit(lane, "branch", name + "-also", own)
    # A commit that only the reflog of HEAD names.
    agit(lane, "checkout", "-q", "--detach")
    (lane / "reflog-only.txt").write_bytes(b"named by the reflog of HEAD only\n")
    agit(lane, "add", "reflog-only.txt")
    agit(lane, "commit", "-qm", "reflog only")
    reflog_only = gout(lane, "rev-parse", "HEAD")
    agit(lane, "checkout", "-q", *(["--detach", own] if variant == "detached" else [name]))
    # A settled conflict of which only the index still names the other side.
    (lane / "conflict.txt").write_bytes(b"our side\n")
    agit(lane, "add", "conflict.txt")
    agit(lane, "commit", "-qm", "ours")
    ours = gout(lane, "rev-parse", "HEAD")
    theirs, blobs = loose_commit(lane, own, "theirs", [("conflict.txt", b"their side\n")])
    agit(lane, "branch", name + "-theirs", theirs)
    assert agit(lane, "merge", "-q", "--no-edit", name + "-theirs", check=False).returncode == 1
    (lane / "conflict.txt").write_bytes(b"settled\n")
    agit(lane, "add", "conflict.txt")
    agit(lane, "merge", "--quit")
    # A commit that only ORIG_HEAD names and one that only FETCH_HEAD names.
    orig_only, _ = loose_commit(lane, ours, "orig only")
    agit(lane, "update-ref", "--no-deref", "ORIG_HEAD", orig_only)
    fetch_only = fetch_only_commit(lane, origin, ours, name + "-fetched")
    # A changed file, a file staged and then changed again, untracked and
    # ignored files, an empty folder, a link to nothing, an executable and a
    # read-only file, a name with a space, a line break and an accented letter.
    (lane / "tracked").write_bytes(b"changed in the lane\n")
    (lane / "sub" / "a.txt").write_bytes(b"staged content\n")
    agit(lane, "add", "sub/a.txt")
    staged = gout(lane, "rev-parse", ":sub/a.txt")
    (lane / "sub" / "a.txt").write_bytes(b"changed after staging\n")
    (lane / "notes.txt").write_bytes(b"untracked\n")
    (lane / ".agent_bus-archive").mkdir()
    (lane / ".agent_bus-archive" / "state.json").write_bytes(b'{"ignored": true}\n')
    (lane / "empty").mkdir()
    os.symlink("no/such/target", lane / "dangling")
    (lane / "run.sh").write_bytes(b"#!/bin/sh\necho run\n")
    (lane / "run.sh").chmod(0o755)
    (lane / "readonly.txt").write_bytes(b"read only\n")
    (lane / "readonly.txt").chmod(0o444)
    (lane / ODD_NAME).write_bytes(b"odd name\n")
    assert blobs["conflict.txt"] in gout(lane, "ls-files", "--resolve-undo")
    assert gout(lane, "rev-parse", "--verify", "ORIG_HEAD") == orig_only
    assert (admin / "FETCH_HEAD").read_text().startswith(fetch_only + "\t")
    assert reflog_only in (admin / "logs" / "HEAD").read_text()
    if variant == "no-reflog":
        (admin / "logs" / "HEAD").unlink()
    if variant == "locked":
        agit(primary, "worktree", "lock", "--reason", "kept for the archive regression", str(lane))
    lane.chmod(0o751)
    admin.chmod(0o711)
    commits = [own, ours, orig_only, fetch_only] + ([] if variant == "no-reflog" else [reflog_only])
    return dict(lane=lane, admin=admin, commits=commits, staged=staged, theirs_blob=blobs["conflict.txt"],
                settled=gout(lane, "rev-parse", ":conflict.txt"),
                branches=[name, name + "-also", name + "-theirs"])


@pytest.mark.parametrize("variant", ["plain", "no-reflog", "detached", "locked"])
def test_restore_gives_back_every_kind_of_lane_content_after_lane_branches_and_objects_are_gone(
        archive_repo, variant):
    # Case (a). The plain variant runs both commands through their command line.
    primary = archive_repo
    built = full_lane(primary, "lane-a", variant)
    lane, admin = built["lane"], built["admin"]
    lane_before, admin_before = tree_state(lane), tree_state(admin)
    head = dict(branch=None if variant == "detached" else "refs/heads/lane-a", commit=gout(lane, "rev-parse", "HEAD"))
    reason = "case (a), " + variant
    if variant == "plain":
        code, made, _ = archive_cli(primary, "--archive-lane", "lane-a", "--reason", reason)
        assert code == 0, made
    else:
        made = archive(primary, "lane-a", reason=reason)
    assert (made["state"], made["head"], made["reason"]) == ("ARCHIVED", head, reason), made
    assert made["limit"] == lifecycle.LANE_ARCHIVE_LIMIT
    assert made["next_action"] == lifecycle.LANE_ARCHIVE_REMOVES_NOTHING
    assert tree_state(lane) == lane_before and tree_state(admin) == admin_before
    agit(primary, "worktree", "remove", *(["--force"] * (2 if variant == "locked" else 1)), str(lane))
    agit(primary, "branch", "-D", *built["branches"])
    agit(primary, "worktree", "prune")
    agit(primary, "reflog", "expire", "--expire=now", "--expire-unreachable=now", "--all")
    agit(primary, "prune", "--expire=now")
    gone = built["commits"] + [built["staged"], built["theirs_blob"], built["settled"]]
    assert [oid for oid in gone if agit(primary, "cat-file", "-e", oid, check=False).returncode == 0] == []
    target = primary.parent / "restored"
    name = Path(made["archive"]).name
    if variant == "plain":
        code, restored, _ = archive_cli(primary, "--restore-archive", name, "--into", str(target))
        assert code == 0, restored
    else:
        restored = lifecycle.restore_lane_archive(primary, name, target)
    assert (restored["state"], restored["git_file_name"], restored["head"]) == ("RESTORED", ".git.archived", head)
    assert restored_state(target, ".git.archived") == lane_before
    assert tree_state(target / lifecycle.RESTORED_GIT_FOLDER) == admin_before
    assert lane_before["."] == ("folder", 0o751) and admin_before["."] == ("folder", 0o711)
    listed = json.loads((target / lifecycle.LANE_LIST).read_bytes())
    assert (listed["head"], listed["reason"], listed["limit"]) == (head, reason, lifecycle.LANE_ARCHIVE_LIMIT)
    check = objects_check_repo(primary, target / lifecycle.LANE_PACK, primary.parent)
    agit(check, "rev-list", "--objects", *built["commits"])
    for oid, data in ((built["staged"], b"staged content\n"), (built["theirs_blob"], b"their side\n"),
                      (built["settled"], b"settled\n")):
        assert agit(check, "cat-file", "blob", oid).stdout == data


def staged_elsewhere(primary, lane):
    """Another lane with a staged content that nothing else names; returns that content's blob id.

    Git's rev-list --indexed-objects reads the index of every worktree unless
    it is told --single-worktree; the control shows that, asked in lane, it
    reaches this blob.
    """
    other = add_lane(primary, "staging-elsewhere")
    (other / "staged-elsewhere.txt").write_bytes(b"staged in another lane, named by nothing else\n")
    agit(other, "add", "staged-elsewhere.txt")
    blob = gout(other, "rev-parse", ":staged-elsewhere.txt")
    assert blob not in gout(primary, "rev-list", "--objects", "--no-object-names", "--all").split()
    assert blob in gout(lane, "rev-list", "--objects", "--no-object-names", "--indexed-objects").split()
    return blob


def test_archive_of_an_unchanged_lane_holds_no_object_and_no_content_of_dev_history(archive_repo):
    # Case (b), first part, while another lane has a staged content that nothing else names.
    primary = archive_repo
    lane = add_lane(primary, "lane-b")
    elsewhere = staged_elsewhere(primary, lane)
    made = archive(primary, "lane-b")
    folder = Path(made["archive"])
    assert (made["pack_objects"], made["proven_pack_objects"]) == (0, 0)
    assert pack_object_ids(folder / lifecycle.LANE_PACK, primary.parent) == set()
    stored = set(os.listdir(folder / lifecycle.LANE_CONTENTS))
    assert stored == {blob_of(primary, (lane / ".git").read_bytes())}
    assert not stored & history_objects(primary) and elsewhere not in stored


def test_archive_pack_holds_only_the_lane_commit_and_its_new_trees(archive_repo):
    # Case (b), second part: the lane's commit gives a file back the content
    # that an older dev commit holds; another lane has a staged content that
    # nothing else names.
    primary = archive_repo
    lane = add_lane(primary, "lane-b2")
    first = gout(primary, "rev-parse", "origin/dev~2:sub/deep/old.txt")
    (lane / "sub" / "deep" / "old.txt").write_bytes(b"first dev content\n")
    agit(lane, "commit", "-qam", "back to the first content")
    commit = gout(lane, "rev-parse", "HEAD")
    assert gout(lane, "rev-parse", "HEAD:sub/deep/old.txt") == first
    elsewhere = staged_elsewhere(primary, lane)
    history = history_objects(primary)
    trees = {gout(lane, "rev-parse", commit + "^{tree}")} | {
        line.split()[2] for line in gout(lane, "ls-tree", "-r", "-t", commit).splitlines() if line.split()[1] == "tree"}
    expected = {commit} | (trees - history)
    made = archive(primary, "lane-b2")
    folder = Path(made["archive"])
    assert pack_object_ids(folder / lifecycle.LANE_PACK, primary.parent) == expected
    assert first in history and len(expected) >= 2 and elsewhere not in expected
    assert set(os.listdir(folder / lifecycle.LANE_CONTENTS)) == {blob_of(primary, (lane / ".git").read_bytes())}


@pytest.mark.parametrize("outcome", ["archived", "refused", "failed proof"])
def test_archive_changes_nothing_but_the_folder_of_the_archives(archive_repo, monkeypatch, outcome):
    # Case (c): with an earlier archive, another worktree, a stash and a
    # lifecycle record in place.
    primary = archive_repo
    neighbour = add_lane(primary, "neighbour")
    (neighbour / "work.txt").write_bytes(b"neighbour work\n")
    archive(primary, "neighbour")
    lane = add_lane(primary, "lane-c")
    (lane / "tracked").write_bytes(b"lane change\n")
    (lane / "untracked.txt").write_bytes(b"untracked\n")
    (lane / ".agent_bus").mkdir()
    assert lifecycle.register_lane(lane, "archive-regression", bus_dir=".agent_bus") is not None
    (primary / "tracked").write_bytes(b"a stashed change\n")
    agit(primary, "stash", "push", "-q", "-m", "kept stash")
    if outcome == "refused":
        os.mkfifo(lane / "pipe")
    if outcome == "failed proof":
        writer = lifecycle.write_lane_archive

        def damaging(folder, content, lane_info):
            written = writer(folder, content, lane_info)
            flip_byte(folder / lifecycle.LANE_CONTENTS / blob_of(primary, b"untracked\n"))
            return written

        monkeypatch.setattr(lifecycle, "write_lane_archive", damaging)
    archives = primary / ".git" / lifecycle.LANE_ARCHIVES
    earlier = {name: tree_state(archives / name) for name in os.listdir(archives)}
    before = tree_state(primary.parent, skip=[archives])
    if outcome == "archived":
        made = archive(primary, "lane-c")
        assert archives_of(primary) == sorted([*earlier, Path(made["archive"]).name])
    else:
        expected = lifecycle.LaneArchiveRefused if outcome == "refused" else lifecycle.LaneArchiveFailed
        with pytest.raises(expected) as raised:
            archive(primary, "lane-c")
        assert archives_of(primary) == sorted(earlier)
        assert getattr(raised.value, "leftovers", []) == []
    assert {name: tree_state(archives / name) for name in earlier} == earlier
    assert tree_state(primary.parent, skip=[archives]) == before


def fault_lane(primary):
    """The lane of case (d) and the objects and contents that its faults name."""
    holder = add_lane(primary, "holder")
    (holder / "kept.txt").write_bytes(b"kept by another branch only\n")
    agit(holder, "add", "kept.txt")
    agit(holder, "commit", "-qm", "another lane's commit")
    lane = add_lane(primary, "lane-d")
    (lane / "own.txt").write_bytes(b"own\n")
    agit(lane, "add", "own.txt")
    agit(lane, "commit", "-qm", "own")
    head = gout(lane, "rev-parse", "HEAD")
    orig_only, _ = loose_commit(lane, head, "orig only")
    agit(lane, "update-ref", "--no-deref", "ORIG_HEAD", orig_only)
    fetch_only = fetch_only_commit(lane, primary.parent / "origin.git", head, "lane-d-fetched")
    (lane / "sub" / "a.txt").write_bytes(b"staged only\n")
    (lane / "sub" / "deep" / "cached.txt").write_bytes(b"only the index caches the trees above it\n")
    agit(lane, "add", "sub/a.txt", "sub/deep/cached.txt")
    cached_tree = gout(lane, "write-tree")
    (lane / "kept.txt").write_bytes(b"kept by another branch only\n")
    (lane / "empty").mkdir()
    os.symlink("tracked", lane / "link")
    return dict(lane=lane, orig_only=orig_only, fetch_only=fetch_only, cached_tree=cached_tree,
                staged=gout(lane, "rev-parse", ":sub/a.txt"), other_commit=gout(holder, "rev-parse", "HEAD"),
                dev_parent=gout(primary, "rev-parse", "origin/dev~1"),
                kept=gout(holder, "rev-parse", "HEAD:kept.txt"), third=gout(primary, "rev-parse", "origin/dev:third.txt"))


def drop_lane_entry(rel):
    def change(content, facts):
        del content["lane_entries"][rel]
    return change


def drop_git_folder_file(rel):
    def change(content, facts):
        entry = content["git_entries"].pop(rel)
        if all(other.get("oid") != entry["oid"] for other in content["git_entries"].values()):
            del content["git_contents"][entry["oid"]]
    return change


def link_target_elsewhere(content, facts):
    content["lane_entries"]["link"] = dict(content["lane_entries"]["link"], target="elsewhere")


def head_names_another_branch(content, facts):
    content["head"] = dict(content["head"], branch="refs/heads/elsewhere")


def head_names_a_dev_commit(content, facts):
    content["head"] = dict(content["head"], commit=facts["dev_parent"])


def pack_without(key):
    def change(content, facts):
        content["objects"].remove(facts[key])
    return change


def pack_with(key):
    def change(content, facts):
        content["objects"].append(facts[key])
    return change


def kept_content_not_stored(content, facts):
    del content["stored"][facts["kept"]]


def dev_content_stored(content, facts):
    content["stored"][facts["third"]] = "third.txt"


FITTING_FAULTS = {
    "lane list lacks a file of dev history": (
        drop_lane_entry("third.txt"), lambda f: 'the entry "third.txt" is only in the lane'),
    "lane list lacks an empty folder": (
        drop_lane_entry("empty"), lambda f: 'the entry "empty" is only in the lane'),
    "git folder list lacks a file": (
        drop_git_folder_file("gitdir"), lambda f: "the entry \"gitdir\" is only in the lane's Git folder"),
    "lane list names another target for a link": (
        link_target_elsewhere, lambda f: 'The lane does not fit its archive: the entry "link" is not equal (target)'),
    "HEAD names another branch": (head_names_another_branch, lambda f: "HEAD does not fit the archive"),
    "HEAD names a commit of dev history": (head_names_a_dev_commit, lambda f: "HEAD does not fit the archive"),
    "pack lacks an object only the index names": (
        pack_without("staged"), lambda f: f'The object {f["staged"]}, which the index entry "sub/a.txt" names, is missing'),
    "pack lacks an object only ORIG_HEAD names": (
        pack_without("orig_only"), lambda f: f"The object {f['orig_only']}, which ORIG_HEAD names, is missing"),
    "pack lacks an object only FETCH_HEAD names": (
        pack_without("fetch_only"), lambda f: f"The object {f['fetch_only']}, which line 1 of FETCH_HEAD names, is missing"),
    "pack lacks a tree only the index caches": (
        pack_without("cached_tree"),
        lambda f: f"The object {f['cached_tree']}, which a tree that the index caches names, is missing"),
    "pack holds a commit of dev history": (
        pack_with("dev_parent"),
        lambda f: f"The pack holds the object {f['dev_parent']} in excess: the history of origin/dev holds it"),
    "pack holds a commit of another lane": (
        pack_with("other_commit"),
        lambda f: f"The pack holds the object {f['other_commit']} in excess: nothing that the lane names reaches it"),
    "untracked content that another branch holds is not stored": (
        kept_content_not_stored,
        lambda f: 'The content of the entry "kept.txt" is missing: neither the archive nor the history of origin/dev holds it'),
    "content of dev history is stored": (
        dev_content_stored,
        lambda f: f"The archive stores the content {f['third']} in excess: the history of origin/dev holds it"),
}


@pytest.mark.parametrize("fault", list(FITTING_FAULTS))
def test_archive_with_one_fault_and_fitting_hashes_gets_no_name(archive_repo, monkeypatch, fault):
    # Case (d), second part: written from faulty content, the lists and the
    # pack have hashes that fit them, so only the checks behind the hashes see it.
    primary = archive_repo
    facts = fault_lane(primary)
    change, expected = FITTING_FAULTS[fault]
    first_reading = lifecycle.lane_archive_content

    def faulty(*args, **kwargs):
        content = first_reading(*args, **kwargs)
        change(content, facts)
        return content

    monkeypatch.setattr(lifecycle, "lane_archive_content", faulty)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        archive(primary, "lane-d")
    assert expected(facts) in str(failed.value), str(failed.value)
    assert failed.value.leftovers == [] and archives_of(primary) is None


@pytest.mark.parametrize("damage", ["stored file byte", "link target in the list", "lane content in excess",
                                    "Git folder content in excess", "entry of no archive part"])
def test_archive_damaged_between_writing_and_proof_gets_no_name(archive_repo, monkeypatch, damage):
    # Case (d), first part, and contents or entries that the writing did not make.
    primary = archive_repo
    lane = add_lane(primary, "lane-d2")
    (lane / "untracked.txt").write_bytes(b"untracked content\n")
    os.symlink("tracked", lane / "link")
    stored, extra = blob_of(primary, b"untracked content\n"), blob_of(primary, b"in excess\n")
    writer = lifecycle.write_lane_archive

    def damaging(folder, content, lane_info):
        written = writer(folder, content, lane_info)
        if damage == "stored file byte":
            flip_byte(folder / lifecycle.LANE_CONTENTS / stored)
        elif damage == "link target in the list":
            listed = json.loads((folder / lifecycle.LANE_LIST).read_bytes())
            listed["entries"]["link"]["target"] = "elsewhere"
            (folder / lifecycle.LANE_LIST).write_bytes(fleet.encoded(listed))
        elif damage == "lane content in excess":
            (folder / lifecycle.LANE_CONTENTS / extra).write_bytes(b"in excess\n")
        elif damage == "Git folder content in excess":
            (folder / lifecycle.GIT_FOLDER_CONTENTS / extra).write_bytes(b"in excess\n")
        else:
            (folder / "extra.txt").write_bytes(b"in excess\n")
        return written

    monkeypatch.setattr(lifecycle, "write_lane_archive", damaging)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        archive(primary, "lane-d2")
    expected = {
        "stored file byte": 'The entry "untracked.txt" of the lane does not fit its list: its content is another one',
        "link target in the list": "The lane list does not have the hash that names it",
        "lane content in excess": f"The archive stores the content {extra} in excess: no entry of the lane's list has it",
        "Git folder content in excess": (f"The archive stores the content {extra} in excess: no entry of the Git "
                                         "folder's list has it"),
        "entry of no archive part": 'The archive holds an entry of no archive part: "extra.txt"'}[damage]
    assert expected in str(failed.value), str(failed.value)
    assert failed.value.leftovers == [] and archives_of(primary) is None


@pytest.mark.parametrize("fault", ["pack lacks an object only the index names", "pack holds a commit of another lane",
                                   "untracked content that another branch holds is not stored"])
def test_restore_proves_what_it_rebuilds_even_from_an_archive_that_no_proof_named(archive_repo, monkeypatch, fault):
    # RESTORE's own first and third parts of the proof, for an archive that got its name without one.
    primary = archive_repo
    facts = fault_lane(primary)
    change, expected = FITTING_FAULTS[fault]
    first_reading = lifecycle.lane_archive_content

    def faulty(*args, **kwargs):
        content = first_reading(*args, **kwargs)
        change(content, facts)
        return content

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "lane_archive_content", faulty)
        patch.setattr(lifecycle, "prove_lane_archive", lambda *args: dict(pack_objects=None))
        made = archive(primary, "lane-d")
    assert made["state"] == "ARCHIVED"
    target = primary.parent / "restored"
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        lifecycle.restore_lane_archive(primary, Path(made["archive"]).name, target)
    assert expected(facts) in str(failed.value), str(failed.value)
    assert failed.value.leftovers == [] and not os.path.lexists(target)
    assert not [n for n in os.listdir(primary.parent) if n.startswith("restored.tmp-")]


class MountedStat:
    """An os.lstat result with another device, as the top of a mounted file system has."""

    def __init__(self, info):
        self.info = info
        self.st_dev = info.st_dev + 1

    def __getattr__(self, name):
        return getattr(self.info, name)


@contextmanager
def mounted(folder):
    """Let folder look, to os.lstat, like the top of another file system."""
    real = os.lstat

    def lstat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        return MountedStat(info) if os.fspath(path) == os.fspath(folder) else info

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "lstat", lstat)
        yield


REFUSALS = [
    "no such lane", "a path", "a path through the lanes", "a folder that is no registered worktree",
    "a copy of a lane", "a Git folder that names another place", "a shallow repository",
    "a repository without an old commit of dev", "a named pipe", "a folder on another file system",
    "an extended attribute", "a resource fork", "an immutable file", "a file with the no-dump flag",
    "a folder with the no-dump flag", "a no-dump flag beside the storage flags", "file flags that cannot be read",
    "a file system without the call for file flags", "an access list",
    "a file its owner cannot read", "a folder its owner cannot write", "a .git folder below the top",
    "a .Git file below the top", "a bare repository below the top", "a HEAD that stands for no commit",
    "an object of ORIG_HEAD that Git lacks", "an object of the index that Git lacks",
    "a rebase stopped halfway with saved changes",
]


def refused_case(primary, case, request):
    """Set up one reason of case (e): the repository and name to give, the words of the reason."""
    root, lanes = primary.parent, primary / ".scratch" / "worktrees"
    setup = dict(repo=primary, name="lane-e", during=nullcontext())
    if case == "no such lane":
        return dict(setup, name="nothing-here", expected='There is no lane folder "nothing-here"')
    if case == "a shallow repository":
        shallow = root / "shallow" / "WorkingRCX"
        agit(root, "clone", "-q", "--depth", "1", "--branch", "dev", (root / "origin.git").as_uri(), str(shallow))
        add_lane(shallow, "lane-e")
        return dict(setup, repo=shallow, expected="The repository is shallow")
    if case == "a folder that is no registered worktree":
        (lanes / "plain").mkdir(parents=True)
        (lanes / "plain" / "file.txt").write_bytes(b"plain\n")
        return dict(setup, name="plain", expected='The folder "plain" is no registered worktree of this repository')
    lane = add_lane(primary, "lane-e")
    admin = git_folder(lane)
    if case == "a path":
        return dict(setup, name=str(lane), expected="not by a path")
    if case == "a path through the lanes":
        return dict(setup, name="../worktrees/lane-e", expected="not by a path")
    if case == "a copy of a lane":
        shutil.copytree(lane, lanes / "copy", symlinks=True)
        return dict(setup, name="copy", expected='The Git folder of the lane "copy" names another place')
    if case == "a Git folder that names another place":
        (admin / "gitdir").write_text(str(root / "elsewhere" / ".git") + "\n")
        return dict(setup, expected='The Git folder of the lane "lane-e" names another place')
    if case == "a repository without an old commit of dev":
        oid = gout(primary, "rev-parse", "origin/dev~3")
        loose = primary / ".git" / "objects" / oid[:2] / oid[2:]
        assert loose.is_file(), loose
        loose.unlink()
        return dict(setup, expected="is not whole in this repository")
    if case == "a named pipe":
        os.mkfifo(lane / "pipe")
        return dict(setup, expected='The entry "pipe" of the lane is no file, folder or link')
    if case == "a folder on another file system":
        (lane / "mounted").mkdir()
        (lane / "mounted" / "file.txt").write_bytes(b"on another file system\n")
        return dict(setup, during=mounted(lane / "mounted"),
                    expected='The entry "mounted" of the lane lies on another file system')
    if case == "an extended attribute":
        name = set_extended_attribute(lane / "tracked")
        return dict(setup, expected=f'The entry "tracked" of the lane has the extended attribute "{name}"')
    if case == "a resource fork":
        if sys.platform != "darwin":
            pytest.skip("a resource fork is an extended attribute of macOS")
        set_extended_attribute(lane / "tracked", "com.apple.ResourceFork")
        return dict(setup, expected='The entry "tracked" of the lane has the extended attribute "com.apple.ResourceFork"')
    if case == "an immutable file":
        if not hasattr(os, "chflags"):
            pytest.skip("only BSD and macOS let the owner of a file make it immutable; Linux asks a capability "
                        "for it, and the no-dump cases prove the flags on Linux")
        frozen = lane / "frozen.txt"
        frozen.write_bytes(b"frozen\n")
        os.chflags(frozen, stat.UF_IMMUTABLE)
        request.addfinalizer(lambda: os.chflags(frozen, 0))
        return dict(setup, expected='The entry "frozen.txt" of the lane has file flags')
    if case in ("a file with the no-dump flag", "a folder with the no-dump flag"):
        flagged = lane / "flagged"
        if case == "a file with the no-dump flag":
            flagged.write_bytes(b"not for dumps\n")
        else:
            flagged.mkdir()
        shown = set_no_dump(flagged)
        return dict(setup, expected=f'The entry "flagged" of the lane has file flags ({shown:#x})')
    if case == "a no-dump flag beside the storage flags":
        (lane / "flagged.txt").write_bytes(b"not for dumps\n")
        answer = answering([lane / "flagged.txt"], FS_STORAGE_FLAGS | FS_NODUMP_FL, FS_STORAGE_FLAGS)
        return dict(setup, during=flags_call(answer),
                    expected=f'The entry "flagged.txt" of the lane has file flags ({FS_NODUMP_FL:#x})')
    if case == "file flags that cannot be read":
        (lane / "unread.txt").write_bytes(b"its flags stay unknown\n")
        answer = answering([lane / "unread.txt"], OSError(errno.EIO, os.strerror(errno.EIO)))
        return dict(setup, during=flags_call(answer),
                    expected=f'The file flags of the entry "unread.txt" of the lane cannot be read ({os.strerror(errno.EIO)})')
    if case == "a file system without the call for file flags":
        answer = answering([], 0, OSError(errno.ENOTTY, os.strerror(errno.ENOTTY)))
        return dict(setup, during=flags_call(answer),
                    expected=(f"The file flags of the entry {json.dumps(str(lane))} of the lane cannot be read "
                              f"({os.strerror(errno.ENOTTY)})"))
    if case == "an access list":
        shared = lane / "shared.txt"
        shared.write_bytes(b"shared\n")
        if sys.platform == "darwin":
            subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(shared)], check=True)
            return dict(setup, expected='The entry "shared.txt" of the lane has an access list')
        if shutil.which("setfacl") is None or subprocess.run(
                ["setfacl", "-m", "u:root:r", str(shared)], capture_output=True).returncode:
            pytest.skip("no access lists can be set here")
        return dict(setup, expected='The entry "shared.txt" of the lane has the extended attribute "system.posix_acl_access"')
    if case == "a file its owner cannot read":
        (lane / "secret.txt").write_bytes(b"secret\n")
        (lane / "secret.txt").chmod(0o200)
        return dict(setup, expected='The owner of the file "secret.txt" of the lane cannot read it')
    if case == "a folder its owner cannot write":
        (lane / "kept").mkdir()
        (lane / "kept").chmod(0o500)
        request.addfinalizer(lambda: (lane / "kept").chmod(0o700))
        return dict(setup, expected='The owner of the folder "kept" of the lane cannot read, write and enter it')
    if case == "a .git folder below the top":
        agit(lane, "init", "-q", str(lane / "vendor" / "nested"))
        return dict(setup, expected='The lane holds a repository of its own: the entry "vendor/nested/.git"')
    if case == "a .Git file below the top":
        (lane / "sub" / ".Git").write_bytes(b"gitdir: /nowhere\n")
        return dict(setup, expected='The lane holds a repository of its own: the entry "sub/.Git"')
    if case == "a bare repository below the top":
        agit(lane, "init", "-q", "--bare", str(lane / "deps" / "bare.git"))
        return dict(setup, expected=('The lane holds a repository of its own: the folder "deps/bare.git" '
                                     "has HEAD, objects and refs"))
    if case == "a HEAD that stands for no commit":
        agit(lane, "symbolic-ref", "HEAD", "refs/heads/unborn-lane")
        return dict(setup, expected='The HEAD of the lane "lane-e" stands for no commit')
    if case == "an object of ORIG_HEAD that Git lacks":
        missing = "ab" * (len(gout(lane, "rev-parse", "HEAD")) // 2)
        (admin / "ORIG_HEAD").write_text(missing + "\n")
        return dict(setup, expected=f"Git lacks the object {missing} that ORIG_HEAD names")
    if case == "an object of the index that Git lacks":
        (lane / "staged.txt").write_bytes(b"staged, then lost\n")
        agit(lane, "add", "staged.txt")
        oid = gout(lane, "rev-parse", ":staged.txt")
        (primary / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
        return dict(setup, expected=f'Git lacks the object {oid} that the index entry "staged.txt" names')
    assert case == "a rebase stopped halfway with saved changes"
    (lane / "clash.txt").write_bytes(b"lane side\n")
    agit(lane, "add", "clash.txt")
    agit(lane, "commit", "-qm", "lane side")
    upstream, _ = loose_commit(lane, "origin/dev", "upstream side", [("clash.txt", b"upstream side\n")])
    (lane / "tracked").write_bytes(b"a change that the rebase saves\n")
    assert agit(lane, "rebase", "--autostash", upstream, check=False).returncode != 0
    assert (admin / "rebase-merge" / "autostash").is_file()
    return dict(setup, expected="The Git folder holds")


@pytest.mark.parametrize("case", REFUSALS)
def test_archive_refuses_before_writing_and_a_dry_run_says_the_same(archive_repo, request, case):
    # Case (e).
    setup = refused_case(archive_repo, case, request)
    root = archive_repo.parent
    before = tree_state(root)
    with setup["during"]:
        with pytest.raises(lifecycle.LaneArchiveRefused) as refused:
            archive(setup["repo"], setup["name"])
        with pytest.raises(lifecycle.LaneArchiveRefused) as dry:
            archive(setup["repo"], setup["name"], dry_run=True)
    assert setup["expected"] in str(refused.value), str(refused.value)
    assert str(dry.value) == str(refused.value)
    assert tree_state(root) == before and archives_of(setup["repo"]) is None


def test_flags_a_file_system_sets_for_its_storage_do_not_count_and_no_link_is_asked(archive_repo):
    # File flags on Linux: the command asks for the flags of each file and each
    # folder whenever it reads a lane or a rebuilt copy of one, and never for a
    # link; extents, a hashed folder index, inline data and a huge file do not
    # count. The stand-in answers all four for every entry that it is asked for.
    primary = archive_repo
    lane = add_lane(primary, "lane-storage")
    (lane / "work.txt").write_bytes(b"work\n")
    (lane / "empty").mkdir()
    os.symlink("no/such/target", lane / "dangling")
    lane_state = tree_state(lane)
    with flags_call(lambda info: FS_STORAGE_FLAGS) as asked:
        made = archive(primary, "lane-storage")
        in_archive = len(asked)
        restored = lifecycle.restore_lane_archive(primary, Path(made["archive"]).name, primary.parent / "restored")
    folder = Path(made["archive"])
    entries = [*json.loads((folder / lifecycle.LANE_LIST).read_bytes())["entries"].values(),
               *json.loads((folder / lifecycle.GIT_FOLDER_LIST).read_bytes())["entries"].values()]
    once = sum(entry["kind"] != "link" for entry in entries)
    assert [entry["kind"] for entry in entries].count("link") == 1
    # ARCHIVE: the first reading, the rebuilt copy and the second reading; RESTORE: its rebuilt copy.
    assert (in_archive, len(asked)) == (3 * once, 4 * once)
    assert all(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode) for info in asked)
    lane_inodes = {os.lstat(lane / rel).st_ino for rel, value in lane_state.items() if value[0] != "link"}
    assert lane_inodes <= {info.st_ino for info in asked[:in_archive]}
    assert restored_state(restored["folder"], restored["git_file_name"]) == lane_state


def test_new_archive_of_a_lane_with_an_earlier_lanes_name_gets_its_own_name_and_the_old_stays(archive_repo):
    # Case (f).
    primary = archive_repo
    lane = add_lane(primary, "lane-f")
    (lane / "first.txt").write_bytes(b"the first lane of this name\n")
    old = Path(archive(primary, "lane-f")["archive"])
    old_state = tree_state(old)
    agit(primary, "worktree", "remove", "--force", str(lane))
    agit(primary, "branch", "-D", "lane-f")
    lane = add_lane(primary, "lane-f", branch="lane-f-again")
    (lane / "second.txt").write_bytes(b"the second lane of this name\n")
    new = Path(archive(primary, "lane-f")["archive"])
    assert new.name != old.name and new.name.startswith("lane-f+") and old.name.startswith("lane-f+")
    assert archives_of(primary) == sorted([old.name, new.name])
    assert tree_state(old) == old_state


def test_archive_never_replaces_what_has_its_name_by_now(archive_repo, monkeypatch):
    # Case (f): an archive with the very same name appears right before the last step.
    primary = archive_repo
    add_lane(primary, "lane-f2")
    real = lifecycle.rename_no_replace

    def racing(source, target):
        target.mkdir()
        (target / "earlier").write_bytes(b"an earlier archive\n")
        real(source, target)

    monkeypatch.setattr(lifecycle, "rename_no_replace", racing)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        archive(primary, "lane-f2")
    assert "exists already; it stays as it is" in str(failed.value) and failed.value.leftovers == []
    (name,) = archives_of(primary)
    assert tree_state(primary / ".git" / lifecycle.LANE_ARCHIVES / name)["earlier"][2] == b"an earlier archive\n"


@pytest.mark.parametrize("taken", [".tmp-", ".rebuild-"])
def test_archive_takes_away_only_what_it_has_made_where_something_else_has_its_temporary_name(
        archive_repo, monkeypatch, taken):
    # A call takes away only the temporary folders that it has made itself:
    # with the time and the random part fixed, something else already has the
    # name of the archive's temporary folder or of the proof's rebuilt copy.
    primary = archive_repo
    lane = add_lane(primary, "lane-t")
    (lane / "work.txt").write_bytes(b"work\n")
    stamp, token = "20261226T120000.000000Z", "0123456789abcdef"
    monkeypatch.setattr(lifecycle, "_archive_stamp", lambda ns: stamp)
    monkeypatch.setattr(lifecycle.secrets, "token_hex", lambda size: token)
    archives = primary / ".git" / lifecycle.LANE_ARCHIVES
    foreign = archives / f"{taken}lane-t+{stamp}-{token}"
    foreign.mkdir(parents=True)
    (foreign / "not-this-call.txt").write_bytes(b"made by something else\n")
    before = tree_state(primary.parent)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        archive(primary, "lane-t")
    assert f'has the temporary name "{foreign.name}"; it stays as it is' in str(failed.value), str(failed.value)
    assert failed.value.leftovers == [] and tree_state(primary.parent) == before
    assert archives_of(primary) == [foreign.name]


def test_archive_leaves_what_takes_the_name_of_the_rebuilt_copy_after_the_proof(archive_repo, monkeypatch):
    # Once the proof has taken the rebuilt copy away, its name is no longer
    # this call's: something else takes it, and then the last step ends with
    # an error because an archive with the same name appears; both stay.
    primary = archive_repo
    lane = add_lane(primary, "lane-late")
    (lane / "work.txt").write_bytes(b"work\n")
    real = lifecycle.rename_no_replace
    names = []

    def racing(source, target):
        rebuild = source.with_name(".rebuild-" + source.name[len(".tmp-"):])
        assert source.name.startswith(".tmp-") and not os.path.lexists(rebuild), rebuild
        rebuild.mkdir()
        (rebuild / "not-this-call.txt").write_bytes(b"made by something else\n")
        target.mkdir()
        names.extend([rebuild.name, target.name])
        real(source, target)

    monkeypatch.setattr(lifecycle, "rename_no_replace", racing)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        archive(primary, "lane-late")
    assert "exists already; it stays as it is" in str(failed.value) and failed.value.leftovers == []
    rebuild, final = names
    archives = primary / ".git" / lifecycle.LANE_ARCHIVES
    assert archives_of(primary) == sorted(names) and os.listdir(archives / final) == []
    kept = tree_state(archives / rebuild)
    assert kept["not-this-call.txt"][2] == b"made by something else\n", kept


@pytest.mark.parametrize("via", ["command line", "in process"])
def test_dry_run_prints_what_the_archive_would_hold_and_changes_nothing(archive_repo, via):
    # Case (g), through the command line and through the call itself.
    primary = archive_repo
    lane = add_lane(primary, "lane-g")
    (lane / "own.txt").write_bytes(b"own\n")
    agit(lane, "add", "own.txt")
    agit(lane, "commit", "-qm", "own")
    (lane / "untracked.txt").write_bytes(b"would be stored\n")
    expected = set(gout(lane, "rev-list", "--objects", "--no-object-names", "HEAD", "^origin/dev").split())
    registration = agit(primary, "worktree", "list", "--porcelain", "-z").stdout
    before = tree_state(primary.parent)
    if via == "command line":
        code, shown, _ = archive_cli(primary, "--archive-lane", "lane-g", "--reason", "a dry run", "--dry-run")
        assert code == 0, shown
    else:
        shown = archive(primary, "lane-g", reason="a dry run", dry_run=True)
    assert (shown["state"], shown["archive"], shown["reason"]) == ("DRY_RUN", None, "a dry run"), shown
    assert shown["stored_files"] == [".git", "own.txt", "untracked.txt"]
    assert set(shown["objects"]) == expected and shown["pack_objects"] == len(expected)
    assert shown["limit"] == lifecycle.LANE_ARCHIVE_LIMIT
    assert shown["note"].endswith("the rebuild, the second reading and the check of the objects belong to a "
                                  "real call only."), shown["note"]
    assert tree_state(primary.parent) == before and archives_of(primary) is None
    assert agit(primary, "worktree", "list", "--porcelain", "-z").stdout == registration


# The published dry run, as the session script lists it; the guide gives the
# same command and says that a dry run writes nothing.
PUBLISHED_ARCHIVE_COMMAND = ("python3 mu/tools/executors/worktree_lifecycle.py --archive-lane <lane folder name> "
                             "--reason <words> [--dry-run]")
# Each of these would keep the regression below from seeing a bytecode write:
# the validation harness exports PYTHONDONTWRITEBYTECODE=1, a cache prefix
# moves bytecode out of the copy, PYTHONSAFEPATH takes the script's folder off
# sys.path, PYTHONPATH could load a module from elsewhere than the copy, and
# PYTHONOPTIMIZE makes Python look for bytecode under other names.
BYTECODE_HIDERS = ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONSAFEPATH", "PYTHONPATH",
                   "PYTHONOPTIMIZE")


def test_published_dry_run_command_leaves_stale_bytecode_of_its_modules_as_it_is(archive_repo):
    # Case (g) for the command as published: python3 without -B, in an
    # environment in which Python writes bytecode. A copy of the executors in
    # the fixture's main checkout keeps the repository's layout; each of its
    # modules has bytecode that no longer fits its source, in a __pycache__
    # that Python may write. Importing such a module rewrites its bytecode
    # unless writing bytecode is switched off.
    primary = archive_repo
    lane = add_lane(primary, "lane-g")
    (lane / "untracked.txt").write_bytes(b"would be stored\n")
    script = (REPO_ROOT / "mu" / "tools" / "session" / "rcx_session_protocol.sh").read_text(encoding="utf-8")
    guide = (REPO_ROOT / "mu" / "docs" / "agents" / "WorktreeLifecycle.v0.md").read_text(encoding="utf-8")
    assert f'echo "    - {PUBLISHED_ARCHIVE_COMMAND}"' in script
    assert ("`worktree_lifecycle.py --archive-lane <lane folder name> --reason <words>` makes a proven archive of "
            "one lane. With `--dry-run` it makes the checks of the first reading, prints what the archive would "
            "hold and writes nothing; the rebuild, the second reading and the check of the objects belong to a "
            "real call only.") in " ".join(guide.split())
    assert "it makes the same checks" not in " ".join(guide.split())
    command = shlex.split(PUBLISHED_ARCHIVE_COMMAND.replace("<lane folder name>", "lane-g").replace(
        "<words>", shlex.quote("the published dry run")).replace("[--dry-run]", "--dry-run"))
    assert command[:2] == ["python3", "mu/tools/executors/worktree_lifecycle.py"]
    copy, tag = primary / "mu" / "tools" / "executors", sys.implementation.cache_tag
    assert tag, "this Python keeps no bytecode"
    copy.mkdir(parents=True)
    stale = {}
    for source in sorted(ARCHIVE_TOOL.parent.glob("*.py")):
        module, compiled = copy / source.name, copy / "__pycache__" / f"{source.stem}.{tag}.pyc"
        shutil.copyfile(source, module)
        earlier = time.time() - 3600
        os.utime(module, (earlier, earlier))
        py_compile.compile(str(module), cfile=str(compiled), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        with module.open("ab") as handle:
            handle.write(b"\n# changed after its bytecode was written\n")
        stale[compiled] = compiled.read_bytes()
    env = {k: v for k, v in archive_environment().items() if k not in BYTECODE_HIDERS}
    before = tree_state(primary.parent)
    run = subprocess.run([sys.executable, *command[1:]], cwd=primary, env=env, capture_output=True, text=True,
                         timeout=300)
    assert run.returncode == 0, run.stderr
    shown = json.loads(run.stdout)
    assert (shown["state"], shown["archive"], shown["reason"]) == ("DRY_RUN", None, "the published dry run"), shown
    after = tree_state(primary.parent)
    assert sorted(rel for rel in before.keys() | after.keys() if before.get(rel) != after.get(rel)) == []
    assert sorted(os.listdir(copy / "__pycache__")) == sorted(path.name for path in stale)
    # Control: in the same copy and environment, importing the module as a
    # library refreshes the stale bytecode of the module and of both of its
    # siblings, so Python writes bytecode here; and the import leaves the
    # importer's setting as it is.
    program = "import sys, worktree_lifecycle; print(sys.dont_write_bytecode)"
    control = subprocess.run([sys.executable, "-c", program], cwd=copy, env=env, capture_output=True, text=True,
                             timeout=300)
    assert (control.returncode, control.stdout) == (0, "False\n"), control.stderr
    refreshed = {path.name for path, data in stale.items() if path.read_bytes() != data}
    assert {f"{name}.{tag}.pyc" for name in ("worktree_lifecycle", "workingrcx_fleet_apply",
                                             "workingrcx_fleet_census")} <= refreshed, refreshed


@pytest.mark.parametrize("change", ["content", "modification time", "extended attribute", "added", "removed",
                                    "branch", "content before the writing"])
def test_lane_changed_between_its_readings_gets_no_archive(archive_repo, monkeypatch, tmp_path, change):
    # Case (h): the change comes after the first reading and the writing, before the proof reads again.
    primary = archive_repo
    lane = add_lane(primary, "lane-h")
    (lane / "work.txt").write_bytes(b"work\n")
    if change == "extended attribute":
        probe = tmp_path / "attribute-probe"
        probe.write_bytes(b"")
        set_extended_attribute(probe)
    writer = lifecycle.write_lane_archive

    def changing(folder, content, lane_info):
        written = writer(folder, content, lane_info)
        work = lane / "work.txt"
        if change == "content":
            work.write_bytes(b"other work\n")
        elif change == "modification time":
            info = work.stat()
            os.utime(work, ns=(info.st_atime_ns, info.st_mtime_ns + 10 ** 9))
        elif change == "extended attribute":
            set_extended_attribute(work)
        elif change == "added":
            (lane / "added.txt").write_bytes(b"added\n")
        elif change == "removed":
            work.unlink()
        else:
            agit(primary, "update-ref", "refs/heads/lane-h", gout(primary, "rev-parse", "origin/dev~1"))
        return written

    reader = lifecycle.lane_archive_content

    def changing_early(*args, **kwargs):
        content = reader(*args, **kwargs)
        (lane / "work.txt").write_bytes(b"other work\n")
        return content

    expected = {"content before the writing": 'The entry "work.txt" changed after the lane was read',
                "content": 'the entry "work.txt" is not equal',
                "modification time": 'the entry "work.txt" is not equal (mtime_ns)',
                "extended attribute": 'The entry "work.txt" of the lane has the extended attribute',
                "added": 'the entry "added.txt" is only in the lane',
                "removed": 'the entry "work.txt" is only in the rebuilt copy',
                "branch": "HEAD does not fit the archive"}[change]
    with monkeypatch.context() as patch:
        if change == "content before the writing":
            patch.setattr(lifecycle, "lane_archive_content", changing_early)
        else:
            patch.setattr(lifecycle, "write_lane_archive", changing)
        with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
            archive(primary, "lane-h")
    assert expected in str(failed.value), str(failed.value)
    assert failed.value.leftovers == [] and archives_of(primary) is None
    if change == "extended attribute":
        with pytest.raises(lifecycle.LaneArchiveRefused) as refused:
            archive(primary, "lane-h")
        assert expected in str(refused.value)
    else:
        assert archive(primary, "lane-h")["state"] == "ARCHIVED"


def test_archive_interrupted_before_its_name_leaves_none_and_can_be_made_again(archive_repo, monkeypatch):
    # Case (i), before the rename.
    primary = archive_repo
    lane = add_lane(primary, "lane-i")
    (lane / "work.txt").write_bytes(b"work\n")

    def interrupted(source, target):
        raise Interruption()

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "rename_no_replace", interrupted)
        with pytest.raises(Interruption):
            archive(primary, "lane-i")
    (left,) = archives_of(primary)
    assert left.startswith(".tmp-lane-i+")
    made = archive(primary, "lane-i")
    assert archives_of(primary) == sorted([left, Path(made["archive"]).name])


def test_archive_interrupted_after_its_name_is_a_proven_archive(archive_repo, monkeypatch):
    # Case (i), after the rename.
    primary = archive_repo
    lane = add_lane(primary, "lane-i2")
    (lane / "work.txt").write_bytes(b"work\n")
    lane_state = tree_state(lane)
    real = lifecycle.rename_no_replace

    def interrupted(source, target):
        real(source, target)
        raise Interruption()

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "rename_no_replace", interrupted)
        with pytest.raises(Interruption):
            archive(primary, "lane-i2")
    (name,) = archives_of(primary)
    restored = lifecycle.restore_lane_archive(primary, name, primary.parent / "restored")
    assert restored_state(restored["folder"], restored["git_file_name"]) == lane_state
    again = archive(primary, "lane-i2")
    assert archives_of(primary) == sorted([name, Path(again["archive"]).name])


@pytest.fixture
def restorable(archive_repo):
    """An archive of a lane with a commit of its own, a changed and an untracked file and a link."""
    from types import SimpleNamespace
    primary = archive_repo
    lane = add_lane(primary, "lane-r")
    (lane / "own.txt").write_bytes(b"own commit\n")
    agit(lane, "add", "own.txt")
    agit(lane, "commit", "-qm", "own")
    (lane / "tracked").write_bytes(b"changed in the lane\n")
    (lane / "untracked.txt").write_bytes(b"untracked\n")
    os.symlink("tracked", lane / "link")
    folder = Path(archive(primary, "lane-r")["archive"])
    return SimpleNamespace(primary=primary, lane=lane, root=primary.parent, archive=folder, name=folder.name,
                           state=tree_state(lane), listed=json.loads((folder / lifecycle.LANE_LIST).read_bytes()))


RESTORE_REFUSALS = [
    "into a folder that exists", "into a folder inside another lane", "into a folder inside another repository",
    "into a folder inside a bare repository", "another link target in the lane list",
    "a wrong byte in the list of the Git folder", "a wrong byte in the pack", "an origin/dev commit that Git lacks",
    "an archive renamed to another lane's name",
]


@pytest.mark.parametrize("case", RESTORE_REFUSALS)
def test_restore_refuses_before_writing(restorable, case):
    # Case (j).
    r = restorable
    repo, into, name = r.primary, r.root / "restored", r.name
    beside = "finds a repository there or above it"
    if case == "into a folder that exists":
        into.mkdir()
        expected = "Something stands at"
    elif case == "into a folder inside another lane":
        into, expected = add_lane(r.primary, "other-lane") / "restored", beside
    elif case == "into a folder inside another repository":
        agit(r.root, "init", "-q", str(r.root / "other-repo"))
        into, expected = r.root / "other-repo" / "restored", beside
    elif case == "into a folder inside a bare repository":
        agit(r.root, "init", "-q", "--bare", str(r.root / "bare.git"))
        into, expected = r.root / "bare.git" / "restored", beside
    elif case == "another link target in the lane list":
        entries = dict(r.listed["entries"], link=dict(r.listed["entries"]["link"], target="elsewhere"))
        (r.archive / lifecycle.LANE_LIST).write_bytes(fleet.encoded(dict(r.listed, entries=entries)))
        expected = "The lane list does not have the hash that names it"
    elif case == "a wrong byte in the list of the Git folder":
        flip_byte(r.archive / lifecycle.GIT_FOLDER_LIST)
        expected = "The list of the Git folder does not have the hash that the lane list names"
    elif case == "a wrong byte in the pack":
        flip_byte(r.archive / lifecycle.LANE_PACK)
        expected = "The pack does not have the hash that the lane list names"
    elif case == "an archive renamed to another lane's name":
        name = "lane-other+" + r.name.split("+", 1)[1]
        r.archive.rename(r.archive.parent / name)
        expected = "The archive's name and its lane list name another lane or time"
    else:
        repo = r.root / "unrelated"
        agit(r.root, "init", "-q", "-b", "dev", str(repo))
        (repo / "file.txt").write_bytes(b"an unrelated history\n")
        agit(repo, "add", "file.txt")
        agit(repo, "commit", "-qm", "unrelated")
        shutil.copytree(r.archive, repo / ".git" / lifecycle.LANE_ARCHIVES / r.name)
        expected = f"Git does not have the origin/dev commit {r.listed['base']['commit']}"
    before = tree_state(r.root)
    with pytest.raises(lifecycle.LaneArchiveRefused) as refused:
        lifecycle.restore_lane_archive(repo, name, into)
    assert expected in str(refused.value), str(refused.value)
    assert tree_state(r.root) == before


def test_restore_of_an_archive_with_a_damaged_stored_file_names_it_and_leaves_nothing(restorable):
    # Case (k).
    r = restorable
    flip_byte(r.archive / lifecycle.LANE_CONTENTS / blob_of(r.primary, b"untracked\n"))
    before = sorted(os.listdir(r.root))
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        lifecycle.restore_lane_archive(r.primary, r.name, r.root / "restored")
    assert 'The entry "untracked.txt" of the lane does not fit its list: its content is another one' in str(failed.value)
    assert failed.value.leftovers == [] and sorted(os.listdir(r.root)) == before


@pytest.mark.parametrize("first_name_taken", [False, True])
def test_restore_beside_a_successor_lane_registers_nothing_and_changes_no_repository(archive_repo, first_name_taken):
    # Case (l): another lane has the old path and name, and so the registration
    # that the restored .git file names.
    primary = archive_repo
    lane = add_lane(primary, "lane-l")
    (lane / "work.txt").write_bytes(b"work\n")
    if first_name_taken:
        (lane / ".git.archived").write_bytes(b"a file of the lane with the first name for .git\n")
    lane_state = tree_state(lane)
    made = archive(primary, "lane-l")
    agit(primary, "worktree", "remove", "--force", str(lane))
    agit(primary, "branch", "-D", "lane-l")
    successor = add_lane(primary, "lane-l", branch="lane-l-successor")
    (successor / "tracked").write_bytes(b"the successor's work\n")
    agit(successor, "add", "tracked")
    assert (successor / ".git").read_bytes() == lane_state[".git"][2]
    worktrees = agit(primary, "worktree", "list", "--porcelain", "-z").stdout
    refs = agit(primary, "for-each-ref", "--format=%(refname)%00%(objectname)").stdout
    before = tree_state(primary)
    target = primary.parent / "restored"
    restored = lifecycle.restore_lane_archive(primary, Path(made["archive"]).name, target)
    name = ".git.archived-2" if first_name_taken else ".git.archived"
    assert restored["git_file_name"] == name
    assert restored_state(target, name) == lane_state
    for where in (target, target / lifecycle.RESTORED_LANE, target / lifecycle.RESTORED_GIT_FOLDER):
        for args in (("status",), ("log", "-1"), ("add", "--all")):
            process = agit(where, *args, check=False, LC_ALL="C")
            assert process.returncode == 128 and b"not a git repository" in process.stderr, (where, args)
    assert tree_state(primary) == before
    assert agit(primary, "worktree", "list", "--porcelain", "-z").stdout == worktrees
    assert agit(primary, "for-each-ref", "--format=%(refname)%00%(objectname)").stdout == refs


def test_restore_ends_with_an_error_where_git_would_take_the_restored_git_folder_for_a_repository(restorable):
    # Case (l)'s promise where the folder that is to hold the new one has objects
    # and refs folders but is no repository: the copy of the Git folder names it
    # as its common folder (../..), so Git would take that copy for a repository.
    r = restorable
    holder = r.root / "holder"
    (holder / "objects").mkdir(parents=True)
    (holder / "refs").mkdir()
    assert agit(holder, "rev-parse", "--git-dir", check=False).returncode == 128
    before = tree_state(r.root)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        lifecycle.restore_lane_archive(r.primary, r.name, holder / "restored")
    message = str(failed.value)
    assert "finds a repository there or above it" in message, message
    assert "/" + lifecycle.RESTORED_GIT_FOLDER + '"' in message, message
    assert failed.value.leftovers == [] and tree_state(r.root) == before


def test_restore_interrupted_before_its_rename_leaves_nothing_at_the_new_place(restorable, monkeypatch):
    # Case (m), before the rename.
    r = restorable
    target = r.root / "restored"

    def interrupted(source, destination):
        raise Interruption()

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "rename_no_replace", interrupted)
        with pytest.raises(Interruption):
            lifecycle.restore_lane_archive(r.primary, r.name, target)
    assert not os.path.lexists(target)
    assert [n for n in os.listdir(r.root) if n.startswith("restored.tmp-")]
    restored = lifecycle.restore_lane_archive(r.primary, r.name, target)
    assert restored_state(target, restored["git_file_name"]) == r.state


def test_restore_interrupted_after_its_rename_leaves_a_complete_folder(restorable, monkeypatch):
    # Case (m), after the rename.
    r = restorable
    target = r.root / "restored"
    real = lifecycle.rename_no_replace

    def interrupted(source, destination):
        real(source, destination)
        raise Interruption()

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "rename_no_replace", interrupted)
        with pytest.raises(Interruption):
            lifecycle.restore_lane_archive(r.primary, r.name, target)
    assert restored_state(target, ".git.archived") == r.state
    before = tree_state(r.root)
    with pytest.raises(lifecycle.LaneArchiveRefused) as refused:
        lifecycle.restore_lane_archive(r.primary, r.name, target)
    assert "Something stands at" in str(refused.value) and tree_state(r.root) == before


@pytest.mark.parametrize("appears", ["empty folder", "folder with a file", "link to nothing"])
def test_restore_never_replaces_what_appears_at_the_new_place(restorable, monkeypatch, appears):
    # Case (n).
    r = restorable
    target = r.root / "restored"
    real = lifecycle.rename_no_replace
    seen = {}

    def racing(source, destination):
        if appears == "link to nothing":
            os.symlink("nothing/here", destination)
        else:
            destination.mkdir()
            if appears == "folder with a file":
                (destination / "file").write_bytes(b"appeared\n")
        seen.update(tree_state(destination))
        real(source, destination)

    monkeypatch.setattr(lifecycle, "rename_no_replace", racing)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        lifecycle.restore_lane_archive(r.primary, r.name, target)
    assert "Something stands at" in str(failed.value) and "it stays as it is" in str(failed.value)
    assert failed.value.leftovers == [] and seen and tree_state(target) == seen
    assert not [n for n in os.listdir(r.root) if n.startswith("restored.tmp-")]


@pytest.mark.parametrize("foreign_kind", ["folder with a file", "link to nothing"])
def test_restore_takes_away_only_what_it_has_made_where_something_else_has_its_temporary_name(
        restorable, monkeypatch, foreign_kind):
    # A call takes away only the temporary folders that it has made itself:
    # with the random part fixed, something else already has the name of
    # RESTORE's temporary folder beside the new folder's place.
    r = restorable
    token = "0123456789abcdef"
    monkeypatch.setattr(lifecycle.secrets, "token_hex", lambda size: token)
    foreign = r.root / f"restored.tmp-{token}"
    if foreign_kind == "link to nothing":
        os.symlink("nothing/here", foreign)
    else:
        foreign.mkdir()
        (foreign / "not-this-call.txt").write_bytes(b"made by something else\n")
    before = tree_state(r.root)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        lifecycle.restore_lane_archive(r.primary, r.name, r.root / "restored")
    assert f'has the temporary name "{foreign.name}"; it stays as it is' in str(failed.value), str(failed.value)
    assert failed.value.leftovers == [] and tree_state(r.root) == before
    assert not os.path.lexists(r.root / "restored")


@pytest.mark.parametrize("gap", ["shallow", "old version of a file", "old folder", "old commit"])
def test_restore_refuses_a_repository_whose_dev_history_is_not_whole(restorable, gap):
    # Case (o).
    r = restorable
    repo = r.primary
    if gap == "shallow":
        repo = r.root / "shallow"
        agit(r.root, "clone", "-q", "--depth", "1", "--branch", "dev", (r.root / "origin.git").as_uri(), str(repo))
        assert gout(repo, "rev-parse", "origin/dev") == r.listed["base"]["commit"]
        shutil.copytree(r.archive, repo / ".git" / lifecycle.LANE_ARCHIVES / r.name)
        expected = "The repository is shallow"
    else:
        revision = {"old version of a file": "origin/dev~2:sub/deep/old.txt", "old folder": "origin/dev~3^{tree}",
                    "old commit": "origin/dev~3"}[gap]
        oid = gout(repo, "rev-parse", revision)
        loose = repo / ".git" / "objects" / oid[:2] / oid[2:]
        assert loose.is_file(), loose
        loose.unlink()
        expected = "is not whole in this repository"
    before = tree_state(r.root)
    with pytest.raises(lifecycle.LaneArchiveRefused) as refused:
        lifecycle.restore_lane_archive(repo, r.name, r.root / "restored")
    assert expected in str(refused.value), str(refused.value)
    assert tree_state(r.root) == before


def test_restore_into_a_folder_that_passes_its_access_list_on_names_an_entry_and_leaves_nothing(restorable):
    # Case (p): what RESTORE makes in such a folder gets an access list that
    # the lists do not show, so the checks for refused content of the rebuilt
    # copy end the call.
    r = restorable
    holder = r.root / "passing-on"
    holder.mkdir()
    if sys.platform == "darwin":
        subprocess.run(["/bin/chmod", "+a", "everyone allow read,file_inherit,directory_inherit", str(holder)],
                       check=True, capture_output=True)
        expected = "has an access list"
    elif shutil.which("setfacl") and not subprocess.run(["setfacl", "-d", "-m", "u:root:rx", str(holder)],
                                                         capture_output=True).returncode:
        expected = 'has the extended attribute "system.posix_acl_'
    else:
        pytest.skip("no folder here can pass an access list on to what is made in it")
    before = tree_state(r.root)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        lifecycle.restore_lane_archive(r.primary, r.name, holder / "restored")
    message = str(failed.value)
    assert message.startswith('The entry "') and " of the rebuilt lane " in message and expected in message, message
    assert failed.value.leftovers == [] and tree_state(r.root) == before and os.listdir(holder) == []


def test_restore_after_origin_dev_moved_forward_counts_on_the_commit_of_the_archive(archive_repo):
    # Case (q): by now the history of origin/dev holds the commit that was the
    # lane's own, which the pack holds as well. Counted from today's origin/dev,
    # that commit would be in excess.
    primary = archive_repo
    lane = add_lane(primary, "lane-q")
    (lane / "own.txt").write_bytes(b"the lane's own, on dev later\n")
    agit(lane, "add", "own.txt")
    agit(lane, "commit", "-qm", "own")
    own = gout(lane, "rev-parse", "HEAD")
    (lane / "untracked.txt").write_bytes(b"untracked\n")
    lane_state = tree_state(lane)
    base = gout(primary, "rev-parse", "origin/dev")
    made = archive(primary, "lane-q")
    folder = Path(made["archive"])
    assert own in pack_object_ids(folder / lifecycle.LANE_PACK, primary.parent)
    agit(lane, "push", "-q", "origin", f"{own}:refs/heads/dev")
    agit(primary, "fetch", "-q", "origin")
    agit(primary, "worktree", "remove", "--force", str(lane))
    agit(primary, "branch", "-D", "lane-q")
    assert gout(primary, "rev-parse", "origin/dev") == own and own in history_objects(primary)
    target = primary.parent / "restored"
    restored = lifecycle.restore_lane_archive(primary, folder.name, target)
    assert (restored["base"]["commit"], restored["head"]["commit"]) == (base, own)
    assert restored_state(target, restored["git_file_name"]) == lane_state
    assert json.loads((target / lifecycle.LANE_LIST).read_bytes())["base"]["commit"] == base


@pytest.mark.skipif(sys.platform != "darwin", reason="the two attributes that macOS sets by itself")
def test_archive_tolerates_the_two_attributes_that_macos_sets_and_does_not_keep_them(archive_repo):
    primary = archive_repo
    lane = add_lane(primary, "lane-x")
    marked = lane / "marked.txt"
    marked.write_bytes(b"marked\n")
    for name in ("com.apple.provenance", "com.apple.macl"):
        subprocess.run(["/usr/bin/xattr", "-w", name, "1", str(marked)], check=True, capture_output=True)
    made = archive(primary, "lane-x")
    restored = lifecycle.restore_lane_archive(primary, Path(made["archive"]).name, primary.parent / "restored")
    names = subprocess.run(["/usr/bin/xattr", str(Path(restored["lane_folder"]) / "marked.txt")],
                           check=True, capture_output=True, text=True).stdout.split()
    assert "com.apple.provenance" not in names and "com.apple.macl" not in names


def rmtree_of_python_310(real):
    """shutil.rmtree with the signature of Python 3.10: onerror and no onexc (3.11 adds only dir_fd).

    Each call notes whether it got onerror.
    """
    calls = []

    def rmtree(path, ignore_errors=False, onerror=None):
        calls.append(onerror is not None)
        return real(path, ignore_errors=ignore_errors, onerror=onerror)

    rmtree.calls = calls
    return rmtree


@pytest.mark.parametrize("python", ["3.13", "3.10"])
def test_both_commands_take_their_temporary_folders_away_with_the_rmtree_of_each_python(
        archive_repo, monkeypatch, python):
    # shutil.rmtree has onexc only since Python 3.12, and pyproject.toml allows
    # 3.10. With the rmtree of this Python and with one that refuses onexc, as
    # 3.10 and 3.11 do, both commands succeed and fail; an entry that the
    # system does not let go is named.
    primary = archive_repo
    old = rmtree_of_python_310(shutil.rmtree)
    if python == "3.10":
        with pytest.raises(TypeError, match="onexc"):
            old(primary.parent / "nothing-here", onexc=print)
        monkeypatch.setattr(shutil, "rmtree", old)
    lane = add_lane(primary, "lane-rmtree")
    (lane / "untracked.txt").write_bytes(b"untracked\n")
    lane_state = tree_state(lane)
    made = archive(primary, "lane-rmtree")
    name = Path(made["archive"]).name
    assert archives_of(primary) == [name]
    restored = lifecycle.restore_lane_archive(primary, name, primary.parent / "restored")
    assert restored_state(restored["folder"], restored["git_file_name"]) == lane_state
    flip_byte(Path(made["archive"]) / lifecycle.LANE_CONTENTS / blob_of(primary, b"untracked\n"))
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        lifecycle.restore_lane_archive(primary, name, primary.parent / "restored-again")
    assert failed.value.leftovers == [] and not [n for n in os.listdir(primary.parent) if n.startswith("restored-again")]
    writer = lifecycle.write_lane_archive

    def stuck(folder, content, lane_info):
        written = writer(folder, content, lane_info)
        (folder / "stuck").mkdir()
        (folder / "stuck" / "kept").write_bytes(b"the system does not let this go\n")
        (folder / "stuck").chmod(0o500)
        return written

    monkeypatch.setattr(lifecycle, "write_lane_archive", stuck)
    with pytest.raises(lifecycle.LaneArchiveFailed) as failed:
        archive(primary, "lane-rmtree")
    assert 'The archive holds an entry of no archive part: "stuck"' in str(failed.value), str(failed.value)
    others = [n for n in archives_of(primary) if n != name]
    if os.geteuid() == 0:  # root deletes in a folder without write permission
        assert others == [] and failed.value.leftovers == [], (others, failed.value.leftovers)
    else:
        (left,) = others
        kept = primary / ".git" / lifecycle.LANE_ARCHIVES / left / "stuck" / "kept"
        kept.parent.chmod(0o700)
        assert left.startswith(".tmp-lane-rmtree+") and f"{kept}: PermissionError" in failed.value.leftovers, \
            failed.value.leftovers
    if python == "3.10":
        # onerror from _remove_temporaries, none from the objects check's own removal
        assert True in old.calls and False in old.calls, old.calls


def test_command_line_reports_refusal_and_failure_with_exit_code_three(restorable):
    r = restorable
    code, refused, _ = archive_cli(r.primary, "--archive-lane", "no-such-lane", "--reason", "command line")
    assert code == 3 and refused["state"] == "REFUSED", refused
    assert 'There is no lane folder "no-such-lane"' in refused["reason"]
    assert archive_cli(r.primary, "--archive-lane", "no-such-lane", "--reason", "command line",
                       "--dry-run")[:2] == (3, refused)
    flip_byte(r.archive / lifecycle.LANE_CONTENTS / blob_of(r.primary, b"untracked\n"))
    code, failed, _ = archive_cli(r.primary, "--restore-archive", r.name, "--into", str(r.root / "restored"))
    assert code == 3 and failed["state"] == "FAILED" and failed["leftovers"] == [], failed
    assert 'The entry "untracked.txt" of the lane does not fit its list' in failed["reason"]
    assert not os.path.lexists(r.root / "restored")


def test_lifecycle_command_line_keeps_record_required_and_separates_the_archive_options(capsys):
    for argv, message in (
            ([], "the following arguments are required: --record"),
            (["--dry-run"], "--reason, --dry-run and --into belong to --archive-lane or --restore-archive"),
            (["--archive-lane", "x"], "--archive-lane requires --reason and excludes --into"),
            (["--archive-lane", "x", "--reason", "r", "--into", "y"], "--archive-lane requires --reason and excludes --into"),
            (["--restore-archive", "x"], "--restore-archive requires --into and excludes --reason and --dry-run"),
            (["--restore-archive", "x", "--into", "y", "--dry-run"], "--restore-archive requires --into"),
            (["--archive-lane", "x", "--reason", "r", "--record", "y"], "Select one of --archive-lane and --restore-archive"),
            (["--archive-lane", "x", "--restore-archive", "y", "--reason", "r"], "Select one of --archive-lane")):
        with pytest.raises(SystemExit) as stopped:
            lifecycle.main(argv)
        assert stopped.value.code == 2 and message in capsys.readouterr().err, argv


def test_session_protocol_lists_both_archive_commands_among_the_key_pipeline_commands():
    script = (REPO_ROOT / "mu" / "tools" / "session" / "rcx_session_protocol.sh").read_text(encoding="utf-8")
    section = script.split("# --- (c)", 1)[1].split("# --- (d)", 1)[0].splitlines()
    for line in ('echo "    - python3 mu/tools/executors/worktree_lifecycle.py --archive-lane <lane folder name> '
                 '--reason <words> [--dry-run]"',
                 'echo "    - python3 mu/tools/executors/worktree_lifecycle.py --restore-archive <archive name> '
                 '--into <new folder>"'):
        assert line in section
