"""Shared test configuration keeps Git fixture repositories free of automatic maintenance.

Without it, every ``git commit`` a test runs starts a detached ``git maintenance
run --auto``. That run briefly holds ``.git/objects/maintenance.lock`` and can
repack, so an exact ``.git`` byte snapshot of a fixture repository could pass or
fail on timing alone. The repo-root conftest appends
``'maintenance.auto'='false' 'gc.auto'='0'`` to ``GIT_CONFIG_PARAMETERS`` for
every process that inherits the test environment, after any value the variable
already holds. Processes that do not receive the variable are outside it: the
``receive-pack`` Git starts for a push to a local repository path, and Git run
by helpers that build an environment without ``GIT_`` variables.

These regressions observe Git rather than timing. A command's trace2 event
stream records each child process the command starts before the command exits,
so once a commit returns, its maintenance child is either recorded or ruled out.

Every process these regressions start receives no ``GIT_`` variable of the
environment it inherits except the Git configuration entries under test
(``GIT_CONFIG_PARAMETERS``, and ``GIT_CONFIG_COUNT`` with its key and value
pairs), and its Git reads no user or system configuration. So a caller that
exports its repository and index, as Git does for its hooks, keeps them
unchanged, and neither the operator's configuration nor a variable such as
``GIT_TEMPLATE_DIR`` can make a fixture command fail. Fixture commits do not
sign, so a signing requirement among the inherited entries cannot fail them
either. The only exceptions are the controls that show what Git does with a
caller's own variables or configuration, and the regression running such a
control creates those variables and that configuration itself.

One regression starts pytest sessions of its own. Each names its worker count
on its command line, which wins over a count that its environment or the
repository configuration names, and receives none of the variables pytest
reads options and plugins from (``PYTEST_ADDOPTS``, ``PYTEST_PLUGINS`` and
``PYTEST_DISABLE_PLUGIN_AUTOLOAD``) of the environment it inherits. So the
caller's pytest options and plugins change neither the processes a session
starts nor the tests it runs, and a ``--basetemp`` of the caller, which a
session with workers would empty, never reaches it.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DISABLING_ENTRIES = "'maintenance.auto'='false' 'gc.auto'='0'"
_ENVIRONMENT_CONFIG_KEYS = frozenset({"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"})
# The names Git reads the pairs that GIT_CONFIG_COUNT counts from, each with
# the pair's index in decimal: GIT_CONFIG_KEY_0, GIT_CONFIG_VALUE_0, and so on.
_ENVIRONMENT_CONFIG_PAIR = re.compile(r"GIT_CONFIG_(?:KEY|VALUE)_(?:0|[1-9][0-9]*)")

# Carrier -> (Git configuration the environment holds before the shared
# configuration applies, GIT_CONFIG_PARAMETERS once it has applied).
_INHERITED_PROBE_ENTRY = {
    "parameters-quoted-pair": (
        {"GIT_CONFIG_PARAMETERS": "'rcx.inheritedProbe'='kept value'"},
        "'rcx.inheritedProbe'='kept value' 'maintenance.auto'='false' 'gc.auto'='0'",
    ),
    "parameters-legacy-pair": (
        {"GIT_CONFIG_PARAMETERS": "'rcx.inheritedProbe=kept value'"},
        "'rcx.inheritedProbe=kept value' 'maintenance.auto'='false' 'gc.auto'='0'",
    ),
    "count-pair": (
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "rcx.inheritedProbe",
            "GIT_CONFIG_VALUE_0": "kept value",
        },
        "'maintenance.auto'='false' 'gc.auto'='0'",
    ),
}
_INHERITED_ENABLING_ENTRIES = {
    "parameters": (
        {"GIT_CONFIG_PARAMETERS": "'maintenance.auto'='true' 'gc.auto'='50'"},
        "'maintenance.auto'='true' 'gc.auto'='50' 'maintenance.auto'='false' 'gc.auto'='0'",
    ),
    "count-pairs": (
        {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "maintenance.auto",
            "GIT_CONFIG_VALUE_0": "true",
            "GIT_CONFIG_KEY_1": "gc.auto",
            "GIT_CONFIG_VALUE_1": "50",
        },
        "'maintenance.auto'='false' 'gc.auto'='0'",
    ),
}
# A name whose subsection holds a byte that is not UTF-8, as Python reads it
# from the environment.
_NON_UTF8_NAME = os.fsdecode(b"rcx.first\xffsecond.probe")
# Case -> (inherited Git configuration entry, the name and value Git lists it
# under). Git lists each as given, and reading that listing as text, line by
# line, gets each wrong: the value holds a newline, or the subsection of the
# name holds a carriage return, which Python also reads as a line break, or a
# byte that is not UTF-8.
_UNUSUAL_INHERITED_ENTRIES = {
    "count-pair-multiline-value": (
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "rcx.inheritedProbe",
            "GIT_CONFIG_VALUE_0": "first line\nsecond line",
        },
        "rcx.inheritedprobe",
        "first line\nsecond line",
    ),
    "parameters-multiline-value": (
        {"GIT_CONFIG_PARAMETERS": "'rcx.inheritedProbe'='first line\nsecond line'"},
        "rcx.inheritedprobe",
        "first line\nsecond line",
    ),
    "count-pair-carriage-return-name": (
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "rcx.first\rsecond.probe",
            "GIT_CONFIG_VALUE_0": "kept value",
        },
        "rcx.first\rsecond.probe",
        "kept value",
    ),
    "count-pair-non-utf8-name": (
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": _NON_UTF8_NAME,
            "GIT_CONFIG_VALUE_0": "kept value",
        },
        _NON_UTF8_NAME,
        "kept value",
    ),
}

# A path below the null device names no file on any system, so a signing key
# there is unavailable by construction.
_UNAVAILABLE_SIGNING_KEY = f"{os.devnull}/rcx-unavailable-signing-key"
# Git configuration that requires every commit to be signed with that key.
_SIGNING_REQUIREMENT = (
    ("commit.gpgSign", "true"),
    ("gpg.format", "ssh"),
    ("user.signingKey", _UNAVAILABLE_SIGNING_KEY),
)
# A hook that names itself on stderr and refuses.
_REFUSAL_MARKER = "rcx-fixture-refusing-hook"
_REFUSING_HOOK = f"#!/bin/sh\necho {_REFUSAL_MARKER} >&2\nexit 1\n"
# Carrier -> (configuration file below tmp_path, variables a caller exports to
# point Git at that file with their values below tmp_path, scope Git reports).
_CALLER_CONFIGURATION_CARRIERS = {
    "home-file": ("home/.gitconfig", {}, "global"),
    "xdg-file": ("xdg/git/config", {"XDG_CONFIG_HOME": "xdg"}, "global"),
    "global-variable": ("global.gitconfig", {"GIT_CONFIG_GLOBAL": "global.gitconfig"}, "global"),
    "system-variable": ("system.gitconfig", {"GIT_CONFIG_SYSTEM": "system.gitconfig"}, "system"),
}

# A small module with no conftest of its own, so a nested pytest loads only the
# repo-root conftest (the provider isolation probes use the same module).
_HOOK_PROBE_TARGET = "rcx_pi/worlds/test_worlds_godel_liar.py"
# The variables pytest reads options and plugins from.
_PYTEST_CONFIGURATION_VARIABLES = frozenset(
    {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"}
)
# Records, per process, GIT_CONFIG_PARAMETERS when the plugin is imported (before
# any conftest configures), at session start, and after the other unconfigure hooks.
_HOOK_PROBE_PLUGIN = '''
import json
import os
from pathlib import Path

import pytest

OUTPUT = Path(os.environ["RCX_GIT_ISOLATION_PROBE_OUTPUT"])


def value():
    return [
        "GIT_CONFIG_PARAMETERS" in os.environ,
        os.environ.get("GIT_CONFIG_PARAMETERS", ""),
    ]


BEFORE = value()
ACTIVE = None


def role(config):
    worker_input = getattr(config, "workerinput", None)
    return "controller" if worker_input is None else worker_input["workerid"]


def pytest_sessionstart(session):
    global ACTIVE
    ACTIVE = value()


@pytest.hookimpl(hookwrapper=True)
def pytest_unconfigure(config):
    yield
    record = {"before": BEFORE, "active": ACTIVE, "after": value()}
    (OUTPUT / f"{role(config)}.json").write_text(json.dumps(record), encoding="utf-8")
'''


def _root_conftest(pytestconfig):
    """Return the repo-root conftest module that pytest loaded for this session."""
    expected = (_REPO_ROOT / "conftest.py").resolve()
    direct = pytestconfig.pluginmanager.get_plugin(str(expected))
    if direct is not None:
        return direct
    for plugin in pytestconfig.pluginmanager.get_plugins():
        plugin_file = getattr(plugin, "__file__", None)
        if plugin_file and Path(plugin_file).resolve() == expected:
            return plugin
    raise AssertionError(f"root conftest plugin not loaded from {expected}")


def _is_environment_config(name: str) -> bool:
    """Tell whether Git can read configuration entries from a variable of this name.

    Git reads ``GIT_CONFIG_PARAMETERS``, ``GIT_CONFIG_COUNT`` and, for each index
    below that count, ``GIT_CONFIG_KEY_<index>`` and ``GIT_CONFIG_VALUE_<index>``
    with the index in decimal. A name such as ``GIT_CONFIG_VALUE_BACKUP`` or
    ``GIT_CONFIG_KEY_01`` carries no entry for any count.
    """
    return name in _ENVIRONMENT_CONFIG_KEYS or _ENVIRONMENT_CONFIG_PAIR.fullmatch(name) is not None


def _without_environment_config(environment: Mapping[str, str]) -> dict[str, str]:
    """Copy an environment without the Git configuration it carries itself."""
    return {
        key: value for key, value in environment.items() if not _is_environment_config(key)
    }


def _without_caller_git_variables(environment: Mapping[str, str]) -> dict[str, str]:
    """Copy an environment without any ``GIT_`` variable but the Git configuration entries.

    From a linked worktree, Git gives a pre-commit hook absolute ``GIT_DIR`` and
    ``GIT_INDEX_FILE`` paths, so a test that such a hook starts would otherwise
    run its fixture Git in the caller's repository and index. A caller can
    export any other ``GIT_`` variable too, such as ``GIT_TEMPLATE_DIR`` or a
    configuration file location, so none of them stays. The Git configuration
    entries under test do.
    """
    return {
        key: value
        for key, value in environment.items()
        if not key.startswith("GIT_") or _is_environment_config(key)
    }


def _isolated(environment: Mapping[str, str]) -> dict[str, str]:
    """Copy an environment so that Git reads no user or system configuration."""
    return {**environment, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def _fixture_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Return the environment that every fixture process this module starts receives.

    It keeps the Git configuration entries under test and no other ``GIT_``
    variable of ``environment``, and Git reads no user or system configuration
    with it, so the operator's signing requirement or hooks cannot reach it.
    """
    return _isolated(_without_caller_git_variables(environment))


def _without_pytest_configuration(environment: Mapping[str, str]) -> dict[str, str]:
    """Copy an environment without the variables pytest reads options and plugins from.

    A pytest session started with the caller's ``PYTEST_ADDOPTS`` runs with the
    caller's options: another worker count, a selection, or a ``--basetemp``
    that a session with workers empties before it starts them. With the
    caller's ``PYTEST_DISABLE_PLUGIN_AUTOLOAD`` it lacks the worker option, and
    with the caller's ``PYTEST_PLUGINS`` it loads the caller's plugins.
    """
    return {
        key: value
        for key, value in environment.items()
        if key not in _PYTEST_CONFIGURATION_VARIABLES
    }


def _git(
    repo: Path,
    environment: Mapping[str, str],
    *args: str,
    check: bool = True,
    trace: Path | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    fixture_environment = _fixture_environment(environment)
    if trace is not None:
        # Added after the filter, which removes any trace target of the caller.
        fixture_environment["GIT_TRACE2_EVENT"] = str(trace)
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=fixture_environment,
        check=check,
        capture_output=True,
        text=text,
        timeout=60,
    )


def _fresh_repo(path: Path, environment: Mapping[str, str]) -> Path:
    path.mkdir()
    _git(path, environment, "init", "-q")
    _git(path, environment, "config", "user.name", "fixture")
    _git(path, environment, "config", "user.email", "fixture@example.invalid")
    return path


def _scoped_config(repo: Path, environment: Mapping[str, str], *args: str) -> str:
    return _git(repo, environment, "config", "--show-scope", *args).stdout


def _scoped_names(repo: Path, environment: Mapping[str, str]) -> list[tuple[str, str]]:
    """Return the scope and name of each configuration entry Git reads in ``repo``, in order.

    Git lists names and scopes only, each ended by a NUL byte, which neither
    can hold. A listing read line by line can split an entry, because a value
    can hold a newline and a name a carriage return. The bytes are decoded as
    Python decodes the environment, so each name reads as Git wrote it: text
    mode would turn a carriage return into a newline and fail on bytes that
    are not UTF-8.
    """
    listed = _git(
        repo, environment, "config", "-z", "--show-scope", "--name-only", "--list", text=False
    )
    *fields, rest = os.fsdecode(listed.stdout).split("\0")
    assert rest == "" and len(fields) % 2 == 0, listed
    return list(zip(fields[0::2], fields[1::2]))


def _commit_children(
    repo: Path, environment: Mapping[str, str], trace: Path
) -> list[list[str]]:
    """Commit once in ``repo`` and return the argv of every child the commit started.

    The commit does not sign, so a signing requirement among the inherited Git
    configuration entries cannot fail it. Git appends each trace2 event as one
    JSON line. A detached child can still append after the commit returns, so
    only newline-terminated lines are read, and only the commit's own events
    (its session id) are kept. The commit writes all of those, each child start
    included, before it exits.
    """
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repo, environment, "add", "seed.txt")
    _git(repo, environment, "commit", "--no-gpg-sign", "-q", "-m", "seed", trace=trace)
    complete, _newline, _unterminated = trace.read_text(encoding="utf-8").rpartition("\n")
    events = [json.loads(line) for line in complete.split("\n") if line]
    commits = [
        event
        for event in events
        if event["event"] == "cmd_name" and event["name"] == "commit"
    ]
    assert len(commits) == 1, events
    own = [event for event in events if event["sid"] == commits[0]["sid"]]
    assert {event["code"] for event in own if event["event"] == "exit"} == {0}, own
    return [event["argv"] for event in own if event["event"] == "child_start"]


def _housekeeping(children: list[list[str]]) -> list[list[str]]:
    return [argv for argv in children if argv[1:2] in (["maintenance"], ["gc"])]


def _file_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _write_refusing_hook(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_REFUSING_HOOK, encoding="utf-8")
    path.chmod(0o755)


def _inherited_signing_entries(carrier: str) -> dict[str, str]:
    """Return Git configuration entries, in ``carrier``, that require unavailable signing."""
    if carrier == "parameters":
        pairs = " ".join(f"'{key}'='{value}'" for key, value in _SIGNING_REQUIREMENT)
        return {"GIT_CONFIG_PARAMETERS": pairs}
    entries = {"GIT_CONFIG_COUNT": str(len(_SIGNING_REQUIREMENT))}
    for index, (key, value) in enumerate(_SIGNING_REQUIREMENT):
        entries[f"GIT_CONFIG_KEY_{index}"] = key
        entries[f"GIT_CONFIG_VALUE_{index}"] = value
    return entries


def _control_environment(created: Mapping[str, str]) -> dict[str, str]:
    """Return a control's environment, with no ``GIT_`` variable of the test process.

    Not even a configuration entry stays, so what the control's Git reads is set
    by ``created``: the variables its regression created, including those that
    keep the operator's user or system configuration out. The disabling entries
    keep it from starting maintenance.
    """
    return {
        **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        "GIT_CONFIG_PARAMETERS": _DISABLING_ENTRIES,
        **created,
    }


def _caller_git(
    repo: Path, environment: Mapping[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    """Run Git for a control, with ``environment`` exactly as given.

    The environment comes from ``_control_environment``, so nothing the real
    caller exports reaches this Git either.
    """
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=dict(environment),
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _caller_repo(path: Path, environment: Mapping[str, str]) -> Path:
    """Create a control repository with ``seed.txt`` staged, as ``_caller_git`` runs Git."""
    path.mkdir()
    (path / "seed.txt").write_text("seed\n", encoding="utf-8")
    for step in (
        ("init", "-q"),
        ("config", "user.name", "fixture"),
        ("config", "user.email", "fixture@example.invalid"),
        ("add", "seed.txt"),
    ):
        result = _caller_git(path, environment, *step)
        assert result.returncode == 0, result
    return path


def test_inherited_environment_commit_starts_no_maintenance_or_gc_child(tmp_path):
    repo = _fresh_repo(tmp_path / "repo", os.environ)

    children = _commit_children(repo, os.environ, tmp_path / "commit.trace.json")

    assert _housekeeping(children) == [], children


@pytest.mark.parametrize(
    "selectors",
    [("GIT_INDEX_FILE",), ("GIT_DIR", "GIT_INDEX_FILE")],
    ids=["index", "repository-and-index"],
)
def test_fixture_commit_leaves_caller_repository_and_index_byte_identical(
    tmp_path, monkeypatch, selectors
):
    """A caller's index, and its repository, named in the environment keep their bytes.

    The inherited environment names a disposable caller's index by absolute
    path, alone or with its repository, as a pre-commit hook started from a
    linked worktree receives them. The caller's index is empty: a leaked
    selector then makes no Git command fail, so only the caller's bytes show it.
    """
    caller = _fresh_repo(tmp_path / "caller", os.environ)
    _git(caller, os.environ, "read-tree", "--empty")
    caller_git = caller / ".git"
    before = _file_bytes(caller_git)
    assert "index" in before
    exported = {"GIT_DIR": caller_git, "GIT_INDEX_FILE": caller_git / "index"}
    for name in selectors:
        monkeypatch.setenv(name, str(exported[name]))

    repo = _fresh_repo(tmp_path / "repo", os.environ)
    children = _commit_children(repo, os.environ, tmp_path / "commit.trace.json")

    assert _file_bytes(caller_git) == before
    assert _housekeeping(children) == [], children
    assert _git(repo, os.environ, "ls-tree", "--name-only", "HEAD").stdout == "seed.txt\n"


@pytest.mark.parametrize("carrier", sorted(_CALLER_CONFIGURATION_CARRIERS))
def test_fixture_commit_ignores_caller_signing_requirement_and_refusing_hook(
    tmp_path, monkeypatch, carrier
):
    """The operator's own Git configuration cannot fail a fixture commit.

    The configuration requires signing with an unavailable key and names a hooks
    directory whose pre-commit hook exits nonzero, and the caller's environment
    points Git at it as user or system configuration. Git that reads it refuses
    the commit through the hook and, with the hook out of the way, through
    signing. Fixture Git reads no user or system configuration, so its commit
    succeeds and starts no maintenance or gc child.
    """
    location, exported_below_tmp, scope = _CALLER_CONFIGURATION_CARRIERS[carrier]
    hooks = tmp_path / "hooks"
    _write_refusing_hook(hooks / "pre-commit")
    configuration = tmp_path / location
    configuration.parent.mkdir(parents=True, exist_ok=True)
    for key, value in (*_SIGNING_REQUIREMENT, ("core.hooksPath", str(hooks))):
        _git(tmp_path, os.environ, "config", "--file", str(configuration), key, value)
    (tmp_path / "home").mkdir(exist_ok=True)
    exported = {
        "HOME": str(tmp_path / "home"),
        **{name: str(tmp_path / value) for name, value in exported_below_tmp.items()},
    }
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    for name, value in exported.items():
        monkeypatch.setenv(name, value)
    # The control reads that one configuration file, the disabling entries and
    # its own repository, and none of the operator's configuration.
    confined = (
        {"GIT_CONFIG_NOSYSTEM": "1"} if scope == "global" else {"GIT_CONFIG_GLOBAL": os.devnull}
    )
    caller = _control_environment({**exported, **confined})
    control = _caller_repo(tmp_path / "control", caller)
    for key, value in (("commit.gpgsign", "true"), ("core.hookspath", str(hooks))):
        shown = _caller_git(control, caller, "config", "--show-scope", "--get", key)
        assert shown.stdout == f"{scope}\t{value}\n", shown
    hooked = _caller_git(control, caller, "commit", "-q", "-m", "seed")
    assert hooked.returncode != 0 and _REFUSAL_MARKER in hooked.stderr, hooked
    no_hooks = tmp_path / "no-hooks"
    no_hooks.mkdir()
    signing = _caller_git(
        control, caller, "-c", f"core.hooksPath={no_hooks}", "commit", "-q", "-m", "seed"
    )
    assert signing.returncode != 0 and _REFUSAL_MARKER not in signing.stderr, signing

    repo = _fresh_repo(tmp_path / "repo", os.environ)
    children = _commit_children(repo, os.environ, tmp_path / "commit.trace.json")

    assert _housekeeping(children) == [], children
    entries = _scoped_names(repo, os.environ)
    assert {entry[0] for entry in entries} <= {"command", "local"}, entries


@pytest.mark.parametrize("case", sorted(_UNUSUAL_INHERITED_ENTRIES))
def test_fixture_scope_check_reads_unusual_inherited_entry_as_one_entry(
    pytestconfig, tmp_path, case
):
    """An inherited entry that a line-by-line text reading gets wrong is one entry.

    Inherited Git configuration entries reach fixture Git, which lists this one
    as given: a value that holds a newline, or a name that holds a carriage
    return or a byte that is not UTF-8. The scope check reads names and scopes
    only, each ended by a NUL byte, and decodes them as Python decodes the
    environment. It finds the entry once, at command scope before the
    disabling entries, and no scope but command and local. The fixture commit
    starts no maintenance or gc child.
    """
    root_conftest = _root_conftest(pytestconfig)
    inherited, name, value = _UNUSUAL_INHERITED_ENTRIES[case]
    environment = {**_without_environment_config(os.environ), **inherited}
    root_conftest.install_git_isolation(environment)
    repo = _fresh_repo(tmp_path / "repo", environment)

    children = _commit_children(repo, environment, tmp_path / "commit.trace.json")

    assert _housekeeping(children) == [], children
    listed = _git(repo, environment, "config", "-z", "--show-scope", "--list", text=False)
    assert os.fsencode(f"command\0{name}\n{value}\0") in listed.stdout, listed
    entries = _scoped_names(repo, environment)
    assert {entry[0] for entry in entries} == {"command", "local"}, entries
    assert [entry for entry in entries if entry[0] == "command"] == [
        ("command", name),
        ("command", "maintenance.auto"),
        ("command", "gc.auto"),
    ], entries


def test_fixture_commit_ignores_caller_template_directory(tmp_path, monkeypatch):
    """A caller ``GIT_`` variable outside the repository selectors cannot fail a fixture commit.

    ``GIT_TEMPLATE_DIR`` names no repository, index or object store, so it is not
    one of the selectors ``git rev-parse --local-env-vars`` lists. Here it names a
    template whose pre-commit hook exits nonzero: Git that receives it installs
    that hook in each repository it creates, and refuses the commit there.
    """
    template = tmp_path / "template"
    _write_refusing_hook(template / "hooks" / "pre-commit")
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(template))
    caller = _isolated(_control_environment({"GIT_TEMPLATE_DIR": str(template)}))
    control = _caller_repo(tmp_path / "control", caller)
    refused = _caller_git(control, caller, "commit", "-q", "-m", "seed")
    assert refused.returncode != 0 and _REFUSAL_MARKER in refused.stderr, refused

    repo = _fresh_repo(tmp_path / "repo", os.environ)
    children = _commit_children(repo, os.environ, tmp_path / "commit.trace.json")

    assert _housekeeping(children) == [], children


def test_fixture_environment_keeps_only_variables_git_reads_entries_from(tmp_path):
    """A caller variable named like a configuration pair stays out unless Git can read a pair from it.

    Git reads the pairs that ``GIT_CONFIG_COUNT`` counts from
    ``GIT_CONFIG_KEY_<index>`` and ``GIT_CONFIG_VALUE_<index>``, the index in
    decimal, so ``GIT_CONFIG_VALUE_BACKUP`` or ``GIT_CONFIG_KEY_01`` carries no
    entry. Fixture Git receives none of them, and still reads every entry that
    Git reads from the caller's environment.
    """
    pairs = {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "rcx.countProbe",
        "GIT_CONFIG_VALUE_0": "first",
        "GIT_CONFIG_KEY_1": "rcx.countProbe",
        "GIT_CONFIG_VALUE_1": "second",
    }
    unread = {
        "GIT_CONFIG_KEY_BACKUP": "rcx.unreadProbe",
        "GIT_CONFIG_VALUE_BACKUP": "unread",
        "GIT_CONFIG_KEY_01": "rcx.unreadProbe",
        "GIT_CONFIG_VALUE_01": "unread",
    }
    caller = _isolated(_control_environment({**pairs, **unread}))

    fixture = _fixture_environment(caller)

    assert sorted(name for name in fixture if name.startswith("GIT_")) == sorted(
        ["GIT_CONFIG_PARAMETERS", *pairs, "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL"]
    )
    repo = _fresh_repo(tmp_path / "repo", caller)
    listing = ("config", "-z", "--show-scope", "--list")
    unfiltered = _caller_git(repo, caller, *listing)
    assert unfiltered.returncode == 0, unfiltered
    assert _git(repo, caller, *listing).stdout == unfiltered.stdout
    assert [entry for entry in _scoped_names(repo, caller) if entry[0] == "command"] == [
        ("command", "rcx.countprobe"),
        ("command", "rcx.countprobe"),
        ("command", "maintenance.auto"),
        ("command", "gc.auto"),
    ]


@pytest.mark.parametrize("carrier", ["count-pairs", "parameters"])
def test_fixture_commit_ignores_inherited_signing_entries(pytestconfig, tmp_path, carrier):
    """Inherited entries that require signing reach fixture Git, whose commit does not sign.

    The entries require signing with an unavailable key. They take the place of
    the entries the test process inherited, and the shared configuration then
    applies to them as it does to a session. Like every inherited Git
    configuration entry they stay in the environment fixture Git receives, so a
    commit that signs is refused there. The fixture commit does not sign, so it
    succeeds and starts no maintenance or gc child.
    """
    root_conftest = _root_conftest(pytestconfig)
    environment = {
        **_without_environment_config(os.environ),
        **_inherited_signing_entries(carrier),
    }
    root_conftest.install_git_isolation(environment)
    repo = _fresh_repo(tmp_path / "repo", environment)
    assert _scoped_config(repo, environment, "--get", "commit.gpgsign") == "command\ttrue\n"
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repo, environment, "add", "seed.txt")
    signed = _git(repo, environment, "commit", "-q", "-m", "seed", check=False)
    assert signed.returncode != 0, signed

    children = _commit_children(repo, environment, tmp_path / "commit.trace.json")

    assert _housekeeping(children) == [], children


def test_commit_without_disabling_entries_starts_maintenance_child(tmp_path):
    """Negative control: the same commit, without the entries, starts maintenance."""
    environment = _isolated(_without_environment_config(os.environ))
    repo = _fresh_repo(tmp_path / "repo", environment)
    unset = _git(repo, environment, "config", "--get", "maintenance.auto", check=False)
    assert (unset.returncode, unset.stdout) == (1, ""), unset

    children = _commit_children(repo, environment, tmp_path / "commit.trace.json")

    housekeeping = _housekeeping(children)
    assert ["maintenance", "run", "--auto"] in [argv[1:4] for argv in housekeeping], children


def test_inherited_environment_git_config_reports_maintenance_and_gc_disabled(tmp_path):
    assert os.environ["GIT_CONFIG_PARAMETERS"].endswith(_DISABLING_ENTRIES)
    repo = _fresh_repo(tmp_path / "repo", os.environ)

    assert _scoped_config(repo, os.environ, "--get", "maintenance.auto") == "command\tfalse\n"
    assert _scoped_config(repo, os.environ, "--get", "gc.auto") == "command\t0\n"


@pytest.mark.parametrize("carrier", sorted(_INHERITED_PROBE_ENTRY))
def test_inherited_entry_stays_in_effect_with_disabling_entries(
    pytestconfig, tmp_path, carrier
):
    root_conftest = _root_conftest(pytestconfig)
    inherited, expected_parameters = _INHERITED_PROBE_ENTRY[carrier]
    environment = {**_isolated(_without_environment_config(os.environ)), **inherited}
    before = dict(environment)
    repo = _fresh_repo(tmp_path / "repo", before)
    assert _scoped_config(repo, before, "--get", "rcx.inheritedProbe") == "command\tkept value\n"

    state = root_conftest.install_git_isolation(environment)

    assert environment == {**before, "GIT_CONFIG_PARAMETERS": expected_parameters}
    assert _scoped_config(repo, environment, "--get", "rcx.inheritedProbe") == (
        "command\tkept value\n"
    )
    assert _scoped_config(repo, environment, "--get", "maintenance.auto") == "command\tfalse\n"
    assert _scoped_config(repo, environment, "--get", "gc.auto") == "command\t0\n"

    root_conftest.restore_git_isolation(state)
    assert environment == before


@pytest.mark.parametrize("carrier", sorted(_INHERITED_ENABLING_ENTRIES))
def test_disabling_entries_override_inherited_enabling_entries(
    pytestconfig, tmp_path, carrier
):
    root_conftest = _root_conftest(pytestconfig)
    inherited, expected_parameters = _INHERITED_ENABLING_ENTRIES[carrier]
    environment = {**_isolated(_without_environment_config(os.environ)), **inherited}
    before = dict(environment)
    repo = _fresh_repo(tmp_path / "repo", before)
    assert _scoped_config(repo, before, "--get", "maintenance.auto") == "command\ttrue\n"
    assert _scoped_config(repo, before, "--get", "gc.auto") == "command\t50\n"

    state = root_conftest.install_git_isolation(environment)

    assert environment == {**before, "GIT_CONFIG_PARAMETERS": expected_parameters}
    assert _scoped_config(repo, environment, "--get", "maintenance.auto") == "command\tfalse\n"
    assert _scoped_config(repo, environment, "--get", "gc.auto") == "command\t0\n"
    assert _scoped_config(repo, environment, "--get-all", "maintenance.auto") == (
        "command\ttrue\ncommand\tfalse\n"
    )
    assert _scoped_config(repo, environment, "--get-all", "gc.auto") == (
        "command\t50\ncommand\t0\n"
    )
    children = _commit_children(repo, environment, tmp_path / "commit.trace.json")
    assert _housekeeping(children) == [], children

    root_conftest.restore_git_isolation(state)
    assert environment == before


@pytest.mark.parametrize(
    ("inherited", "expected_parameters"),
    [
        (None, "'maintenance.auto'='false' 'gc.auto'='0'"),
        ("", "'maintenance.auto'='false' 'gc.auto'='0'"),
        (
            "'user.name'='inherited'",
            "'user.name'='inherited' 'maintenance.auto'='false' 'gc.auto'='0'",
        ),
    ],
    ids=["unset", "empty", "populated"],
)
def test_git_isolation_restores_exact_inherited_environment(
    pytestconfig, tmp_path, inherited, expected_parameters
):
    root_conftest = _root_conftest(pytestconfig)
    environment = _isolated(_without_environment_config(os.environ))
    if inherited is not None:
        environment["GIT_CONFIG_PARAMETERS"] = inherited
    before = dict(environment)

    state = root_conftest.install_git_isolation(environment)

    assert environment == {**before, "GIT_CONFIG_PARAMETERS": expected_parameters}
    # Git accepts the result: an empty inherited value gets no leading separator.
    repo = _fresh_repo(tmp_path / "repo", environment)
    assert _scoped_config(repo, environment, "--get", "gc.auto") == "command\t0\n"
    root_conftest.restore_git_isolation(state)
    assert state.restored is True
    assert environment == before
    root_conftest.restore_git_isolation(state)
    assert environment == before


@pytest.mark.parametrize(
    ("worker_args", "roles"),
    [(["-n", "0"], {"controller"}), (["-n", "2"], {"controller", "gw0", "gw1"})],
    ids=["single-process", "two-workers"],
)
def test_pytest_session_applies_and_restores_git_isolation_around_inherited_entry(
    tmp_path, monkeypatch, worker_args, roles
):
    """A real pytest session applies the entries after an inherited one and restores it.

    The session's processes are the ones its command line names. Its own
    environment names one worker, as a ``PYTEST_ADDOPTS`` it inherits can, and
    the worker count on its command line wins. The caller's variables that
    pytest reads options and plugins from hold settings the session must not
    take: a ``--basetemp``, which a session with workers empties, a selection
    that matches no test, a plugin that does not exist, and disabled plugin
    autoloading, which leaves no worker option. The session receives none of
    them, and the caller's directory keeps its bytes.
    """
    probe_dir = tmp_path / "probe"
    output = tmp_path / "output"
    caller_basetemp = tmp_path / "caller-basetemp"
    probe_dir.mkdir()
    output.mkdir()
    caller_basetemp.mkdir()
    (caller_basetemp / "kept.txt").write_text("kept\n", encoding="utf-8")
    caller_files = _file_bytes(caller_basetemp)
    monkeypatch.setenv(
        "PYTEST_ADDOPTS", f"--basetemp={shlex.quote(str(caller_basetemp))} -k rcx_no_such_test"
    )
    monkeypatch.setenv("PYTEST_PLUGINS", "rcx_no_such_plugin")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (probe_dir / "rcx_git_isolation_probe.py").write_text(_HOOK_PROBE_PLUGIN, encoding="utf-8")
    inherited = "'rcx.inheritedProbe'='kept value'"
    pythonpath = os.pathsep.join(
        part
        for part in (str(probe_dir), str(_REPO_ROOT), os.environ.get("PYTHONPATH", ""))
        if part
    )
    environment = {
        **_without_pytest_configuration(_isolated(_without_environment_config(os.environ))),
        "GIT_CONFIG_PARAMETERS": inherited,
        "PYTEST_ADDOPTS": "-n 1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONPATH": pythonpath,
        "RCX_GIT_ISOLATION_PROBE_OUTPUT": str(output),
    }

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "rcx_git_isolation_probe",
            *worker_args,
            _HOOK_PROBE_TARGET,
        ],
        cwd=_REPO_ROOT,
        env=_fixture_environment(environment),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert _file_bytes(caller_basetemp) == caller_files
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    records = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in output.glob("*.json")
    }
    assert set(records) == roles
    controller = records["controller"]
    assert controller["before"] == [True, inherited]
    for role, record in records.items():
        # Each process appends the entries to the value it inherited and then
        # restores exactly that value; workers inherit the controller's session.
        inherited_by_role = controller["before"] if role == "controller" else controller["active"]
        assert record["before"] == inherited_by_role, role
        assert record["active"] == [True, f"{record['before'][1]} {_DISABLING_ENTRIES}"], role
        assert record["after"] == record["before"], role
        session_environment = {**environment, "GIT_CONFIG_PARAMETERS": record["active"][1]}
        repo = _fresh_repo(tmp_path / f"repo-{role}", session_environment)
        assert _scoped_config(repo, session_environment, "--get", "rcx.inheritedProbe") == (
            "command\tkept value\n"
        ), role
        assert _scoped_config(repo, session_environment, "--get", "maintenance.auto") == (
            "command\tfalse\n"
        ), role
        assert _scoped_config(repo, session_environment, "--get", "gc.auto") == (
            "command\t0\n"
        ), role
