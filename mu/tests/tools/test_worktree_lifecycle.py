"""Native completion in real disposable repositories, with surviving owners."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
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
