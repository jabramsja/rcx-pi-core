"""Regressions: the commit executor's L4 indicator uses the configured comparison.

The indicator the commit executor collects and stages for a wave describes the
whole wave against the wave's configured comparison commit (the launch
authority spec's ``comparison_commit``). It records that commit, and the
collector selects every path the wave changes relative to it, committed or
staged, on the first pass and on a retry after the wave's own commit. The
collector reads that selection only to refuse to collect when it is empty, and
its metric probes do not read it, so collection proceeds whenever the wave
differs from that commit.

The spec may spell the commit in any form launch authority accepts. Launch
records the full commit id that spelling resolves to in the routing record's
launch-bound identity, and both collections use that full id. Each fixture
that configures a commit therefore writes the spec and that routing record.

The collector records no selected paths, so each fixture repository carries a
fixture collector at the collector path. It loads the real collector module,
replaces only its environment-dependent probes with fixed values, records every
selection it computes, with the selector it was given, in a file outside the
fixture repository, and runs the real ``main()``. Cases (a) to (g) follow the
wave packet's CASES work item. Case (a) takes dev's indicator content from
dev's own collector, read from Git at the commit this wave was built on and run
in the same fixture collector with the arguments dev's Step 5 passes; the
probes both fixture collectors replace keep dev's definitions. The retry
pipeline tests drive the public commit pipeline through candidate preparation,
which collects the indicator again after Step 5. Its launch declarations carry
their own selector in each spelling the collector accepts, or a token the
collector rejects. Both collections must select against the configured commit,
candidate preparation must pass every declared token to the collector, a
declaration the collector rejects must stop candidate preparation before
supervisor review, and the declaration run alone must keep its own selector.

Three more families pin the comparison query itself. A rename since the
configured commit selects both of its paths at Step 5, on the first pass and on
a retry; each such fixture turns Git's rename detection on, under which a query
that lets Git pair the rename names only its target. A file or directory named
after the configured commit's full id stops neither Step 5 nor the retry
pipeline; a query without ``--`` leaves Git to refuse that id as both a
revision and a path. A retry selects each committed and staged path by its
literal name: at Step 5 for non-ASCII names, names with a space at either end,
names Git quotes, carriage returns and bytes that are not UTF-8, and through
the retry pipeline for non-ASCII names. Each such fixture turns Git's quoting
of non-ASCII bytes on, under which Git's display listing quotes those names,
and read as text and trimmed it loses the spaces.

Case (g) pins the query against Git's configuration. A submodule whose
recorded commit changed since the configured commit is selected while the
repository's configuration tells a plain diff to ignore that submodule:
``diff.ignoreSubmodules``, the submodule's ``ignore`` setting in the
repository configuration, or the one in ``.gitmodules``. At Step 5 that change
is the whole wave, staged on the first pass or committed on a retry that
stages nothing more, or it is committed and the retry stages a fix. Under
that configuration the comparison without ``--ignore-submodules=none`` lists
none of it, so its selection would be empty in the first two shapes, which
the collector refuses, and would hold only the fix in the third. Candidate
preparation gives the collector the same comparison input as Step 5, which the
retry pipeline tests pin, so its collection runs the same query.
"""

from __future__ import annotations

import ast
import json
import shlex
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from mu.tests.tools.module_loader import load_module
from tests.repo_root import REPO_ROOT


COLLECTOR_PATH = REPO_ROOT / "mu" / "tools" / "metrics" / "collect_l4_wave_indicators.py"
commit_mod = load_module(
    "commit_executor_for_indicator_comparison_tests",
    REPO_ROOT / "mu" / "tools" / "executors" / "commit_executor.py",
)
candidate_authority_mod = load_module(
    "candidate_authority_for_indicator_comparison_tests",
    REPO_ROOT / "mu" / "tools" / "executors" / "candidate_authority.py",
)
collector_mod = load_module(
    "collect_l4_wave_indicators_for_indicator_comparison_tests",
    COLLECTOR_PATH,
)

WAVE = "indicator-comparison-fixture-2026-11-30"
BUS = ".agent_bus-indicator-comparison"
INDICATOR = f"reports/l4_wave_indicators/{WAVE}.json"
COLLECTOR_REL = "mu/tools/metrics/collect_l4_wave_indicators.py"
WAVE_PATHS = ["src/wave_a.py", "src/wave_b.py"]
FIX_PATH = "src/fix.py"
TYPED_ERROR = "IndicatorComparisonCommitError"
DEV_INDICATOR_KEYS = {
    "wave_id",
    "repeat_run_speedup_ratio",
    "parity_diff_count",
    "net_host_semantic_delta",
    "step_growth_slope",
    "repeat_run_raw_seconds",
    "step_growth_points",
    "parity_diff_source",
    "collection_timestamp_utc",
    "collector_version",
    "comparison_commit",
}
DECLARED_COMMAND = f"python3 {COLLECTOR_REL} --wave-id {WAVE} --output {INDICATOR}"
# The collector's comparison query, without the comparison commit and the "--"
# that follow it: every path at which the index differs from that commit, a
# rename as both of its paths and a submodule whose recorded commit changed
# whatever Git's configuration tells a plain diff to ignore, each by its
# literal name.
COMPARISON_QUERY = (
    "diff", "--cached", "--no-renames", "--ignore-submodules=none", "--name-only", "-z",
)
# Launch declarations whose collector command ends with its own selector, in
# each spelling the collector's parser accepts. For each: the selector tokens,
# the selector the selection function then receives when the declared command
# runs alone (as launch and Phase B run it), the git query it selects with, and
# the comparison_commit it records (None: none). "{wave_commit}" is the wave's
# first own commit, a commit other than C.
DECLARED_SELECTORS = {
    "no-selector": (
        (), (None, None), ("diff", "--cached", "--name-only"), "HEAD",
    ),
    "range": (
        ("--range", "HEAD^..HEAD"), ("HEAD^..HEAD", None),
        ("diff", "--name-only", "HEAD^..HEAD"), None,
    ),
    "range-equals-form": (
        ("--range=HEAD~2...HEAD",), ("HEAD~2...HEAD", None),
        ("diff", "--name-only", "HEAD~2...HEAD"), None,
    ),
    "range-abbreviated": (
        ("--ra", "HEAD^..HEAD"), ("HEAD^..HEAD", None),
        ("diff", "--name-only", "HEAD^..HEAD"), None,
    ),
    "other-comparison-commit": (
        ("--comparison-commit", "{wave_commit}"), (None, "{wave_commit}"),
        COMPARISON_QUERY + ("{wave_commit}", "--"),
        "{wave_commit}",
    ),
    "other-comparison-commit-abbreviated": (
        ("--comp", "{wave_commit}"), (None, "{wave_commit}"),
        COMPARISON_QUERY + ("{wave_commit}", "--"),
        "{wave_commit}",
    ),
}
# Launch declarations that candidate authority accepts and the collector's
# parser rejects with exit 2: the extra tokens and the collector's error.
REJECTED_DECLARATIONS = {
    "unknown-option-equals-form": (("--format=json",), "unrecognized arguments: --format=json"),
    "unknown-option": (("--format", "json"), "unrecognized arguments: --format json"),
    "stray-argument": (("extra",), "unrecognized arguments: extra"),
    "selector-without-value": (("--range",), "argument --range: expected one argument"),
}
# Case (f): spellings of C other than its full id that launch authority
# accepts and that still name C on the retry.
ACCEPTED_SPELLINGS = ["abbreviated", "uppercase", "branch", "peeled"]
# Dev as this wave found it, the wave's configured comparison commit. Case (a)
# runs dev's own collector from it as the reference for dev's indicator content.
DEV_BASE_COMMIT = "174f63fd9c365b68b2a52d539d583b03d7579659"
# The collector definitions both fixture collectors replace with fixed values,
# and the ones only those use.
REPLACED_PROBES = {
    "compute_ratchet_net_delta", "count_parity_diffs", "collect_repeat_run_raw",
    "timed_probe", "PROBE_CMD",
}
# A renaming wave moves this file of C unchanged, so Git's rename detection
# pairs its two paths, and adds a wave file: the paths it changes relative to C.
RENAME_SOURCE = "src/wave_a.py"
RENAME_TARGET = "src/wave_a_moved.py"
RENAMING_WAVE_PATHS = sorted([RENAME_SOURCE, RENAME_TARGET, "src/wave_b.py"])
# Retries whose own commit adds the first name and whose fix stages the second,
# each the literal bytes of a path. Git's display listing quotes non-ASCII bytes
# (when Git's quoting of them is on), control characters, double quotes and
# backslashes, and trimming that listing as text cuts the space that starts the
# first name of the selection and the one that ends the last.
LITERAL_NAMES = {
    # docs/cafe.md and docs/resume.md, each e with an acute accent.
    "non-ascii": (b"docs/caf\xc3\xa9.md", b"docs/r\xc3\xa9sum\xc3\xa9.md"),
    "whitespace-edges": (b" lead.md", b"zz-trail.md "),
    "git-quoted": (b"docs/new\nline.md", b'docs/tab\tquote"back\\slash.md'),
    "carriage-return": (b"docs/carriage\rreturn.md", b"docs/crlf\r\nname.md"),
    "not-utf-8": (b"docs/latin1-caf\xe9.md", b"docs/latin1-fix\xff.md"),
}
# Case (g): C records a submodule at SUBMODULE_PATH, declared in .gitmodules
# as SUBMODULE_NAME, at the first of two library commits, and the wave records
# the second. Each source of Git configuration that tells a plain diff to
# ignore that submodule: a repository configuration key set to "all", or
# "gitmodules" for "ignore = all" in the declaration C commits.
SUBMODULE_PATH = "deps/lib"
SUBMODULE_NAME = "lib"
SUBMODULE_IGNORE_SOURCES = [
    "diff.ignoreSubmodules", f"submodule.{SUBMODULE_NAME}.ignore", "gitmodules",
]
# The shapes of a case (g) wave at Step 5: see _submodule_lane.
SUBMODULE_WAVE_SHAPES = ["first-pass", "retry", "mixed-retry"]


def _accepted_spelling(kind: str, base: str) -> str:
    return {
        "abbreviated": base[:12],
        "uppercase": base.upper(),
        # The fixture's base branch, which stays at C.
        "branch": "dev",
        "peeled": f"{base[:12]}^{{commit}}",
    }[kind]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _literal(name: bytes) -> str:
    """A path's literal bytes as a name: UTF-8, with surrogate escapes."""
    return name.decode("utf-8", "surrogateescape")


def _listed_paths(repo: Path, *args: str) -> list[str]:
    """The paths a Git listing names: with ``-z`` each literally, else by line."""
    out = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout
    if "-z" in args:
        return [_literal(name) for name in out.split(b"\0") if name]
    return out.decode("utf-8").splitlines()


def _stage_literal_name(repo: Path, name: bytes) -> None:
    """Stage a new file whose path is the literal bytes ``name``.

    A name that is not UTF-8 goes into the index alone, since some file systems
    refuse it; any other name is written to the work tree and added.
    """
    try:
        rel = name.decode("utf-8")
    except UnicodeDecodeError:
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"literal\n",
            check=True, capture_output=True,
        ).stdout.strip()
        subprocess.run(
            [b"git", b"update-index", b"--add", b"--cacheinfo", b"100644," + blob + b"," + name],
            cwd=repo, check=True, capture_output=True,
        )
        return
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("literal\n", encoding="utf-8")
    _git(repo, "--literal-pathspecs", "add", "--", rel)


def _selector(git_range: str | None, comparison_commit: str | None) -> dict:
    """The arguments a recorded selection call received."""
    return {"git_range": git_range, "comparison_commit": comparison_commit}


def _write_selection_harness(path: Path, record: Path, collector: Path | None = None) -> Path:
    """Install the fixture collector that records each real selection and its selector.

    It runs the collector module at ``collector``, by default the candidate's.
    """
    collector = COLLECTOR_PATH if collector is None else collector
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join([
            '"""Fixture collector: the real collector main() with recorded selections."""',
            "import importlib.util",
            "import inspect",
            "import json",
            "import sys",
            "",
            "sys.dont_write_bytecode = True",
            "spec = importlib.util.spec_from_file_location(",
            f"    'collect_l4_wave_indicators_under_test', {str(collector)!r},",
            ")",
            "collector = importlib.util.module_from_spec(spec)",
            "spec.loader.exec_module(collector)",
            "# Fixed valid values replace only the environment-dependent probes.",
            "collector.compute_ratchet_net_delta = lambda: 0",
            "collector.count_parity_diffs = lambda: 3",
            "collector.collect_repeat_run_raw = lambda: [0.5, 0.25]",
            "real_select = collector.get_changed_files",
            "",
            "",
            "def recorded_select(*args, **kwargs):",
            "    call = inspect.signature(real_select).bind(*args, **kwargs)",
            "    call.apply_defaults()",
            "    selected = real_select(*args, **kwargs)",
            f"    with open({str(record)!r}, 'a', encoding='utf-8') as handle:",
            "        entry = {",
            "            'argv': sys.argv[1:],",
            "            'selector': dict(call.arguments),",
            "            'selected': selected,",
            "        }",
            "        handle.write(json.dumps(entry) + chr(10))",
            "    return selected",
            "",
            "",
            "collector.get_changed_files = recorded_select",
            "sys.exit(collector.main())",
            "",
        ]),
        encoding="utf-8",
    )
    return path


def _selections(record: Path) -> list[dict]:
    if not record.exists():
        return []
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


def _fixture_repo(tmp_path: Path, *, submodule_ignore: str | None = None) -> SimpleNamespace:
    """Base commit C: never-changed files, a wave file and the fixture collector.

    With ``submodule_ignore``, one of SUBMODULE_IGNORE_SOURCES, C also records
    the case (g) submodule, which that source tells a plain diff to ignore
    (see ``_record_submodule``); ``library`` holds the two library commits.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    record = tmp_path / "selection_record.jsonl"
    _git(repo, "init", "-q", "-b", "dev")
    for key, value in (
        ("user.name", "Fixture"),
        ("user.email", "fixture@example.invalid"),
        ("commit.gpgsign", "false"),
        ("core.hooksPath", str(tmp_path / "no-hooks")),
        ("gc.auto", "0"),
        ("maintenance.auto", "false"),
    ):
        _git(repo, "config", key, value)
    files = {
        ".gitignore": ".agent_bus*/\n.scratch/\n__pycache__/\n",
        "TASKS.md": "## Ra\n\n- Tracker sync note (seed): init\n\n---\n",
        "docs/keep_one.md": "never changed\n",
        "docs/keep_two.md": "never changed\n",
        "src/wave_a.py": "A = 0\n",
        # The committed fixture configuration keeps pipeline pager events off.
        "mu/tools/executors/executor_config.json": json.dumps(
            {"pipeline_agent_pager": {"enabled": False}},
        ) + "\n",
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _write_selection_harness(repo / COLLECTOR_REL, record)
    library = None if submodule_ignore is None else _record_submodule(repo, submodule_ignore)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", f"jabramsja/{WAVE}")
    return SimpleNamespace(repo=repo, record=record, base=base, library=library)


def _record_submodule(repo: Path, ignore_source: str) -> tuple[str, str]:
    """Record the case (g) submodule in the index and tell Git to ignore it.

    Comparing the index with a commit reads a submodule's recorded commit id,
    never that commit, so the two library commits are made with commit-tree in
    this repository. ``.gitmodules`` declares the submodule, written by Git as
    ``git submodule add`` writes it, and its work tree directory stays empty,
    as for a submodule that is not checked out. ``ignore_source`` then adds
    ``ignore = all`` to that declaration ("gitmodules") or sets its own
    repository configuration key to ``all``. The index records the first
    library commit; both are returned.
    """
    empty_tree = _git(repo, "hash-object", "-t", "tree", "-w", "/dev/null")
    first = _git(repo, "commit-tree", empty_tree, "-m", "library 1")
    second = _git(repo, "commit-tree", empty_tree, "-p", first, "-m", "library 2")
    gitmodules = ("config", "--file", ".gitmodules")
    declared = f"submodule.{SUBMODULE_NAME}"
    _git(repo, *gitmodules, f"{declared}.path", SUBMODULE_PATH)
    _git(repo, *gitmodules, f"{declared}.url", "../library")
    if ignore_source == "gitmodules":
        _git(repo, *gitmodules, f"{declared}.ignore", "all")
    else:
        _git(repo, "config", ignore_source, "all")
    (repo / SUBMODULE_PATH).mkdir(parents=True)
    _record_submodule_commit(repo, first)
    return first, second


def _record_submodule_commit(repo: Path, commit: str) -> None:
    """Stage ``commit`` as the case (g) submodule's recorded commit."""
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},{SUBMODULE_PATH}")


def _submodule_records(repo: Path, base: str) -> dict[str, str]:
    """The case (g) submodule's recorded commit in C (``base``), at HEAD and in the index."""
    records = {
        "C": _git(repo, "ls-tree", base, "--", SUBMODULE_PATH).split(),
        "HEAD": _git(repo, "ls-tree", "HEAD", "--", SUBMODULE_PATH).split(),
        "index": _git(repo, "ls-files", "--stage", "--", SUBMODULE_PATH).split(),
    }
    # ls-tree: mode, type, commit, path; ls-files: mode, commit, stage, path.
    assert records["C"][:2] == records["HEAD"][:2] == ["160000", "commit"], records
    assert records["index"][0] == "160000" and records["index"][2] == "0", records
    return {"C": records["C"][2], "HEAD": records["HEAD"][2], "index": records["index"][1]}


def _write_wave_files(repo: Path) -> None:
    (repo / "src" / "wave_a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "src" / "wave_b.py").write_text("B = 1\n", encoding="utf-8")


def _stage_renaming_wave(repo: Path) -> None:
    """Stage a wave that renames a file of C unchanged and adds a wave file.

    The fixture repository turns Git's rename detection on, whatever the
    global configuration says, so the index compared with C pairs the rename's
    two paths into one entry.
    """
    _git(repo, "config", "diff.renames", "true")
    _git(repo, "mv", "--", RENAME_SOURCE, RENAME_TARGET)
    (repo / "src" / "wave_b.py").write_text("B = 1\n", encoding="utf-8")
    _git(repo, "add", "--", "src/wave_b.py")


def _retry_repo(
    tmp_path: Path,
    *,
    noise: bool = True,
    rename: bool = False,
    committed: tuple[bytes, ...] = (),
    staged: tuple[bytes, ...] = (),
) -> SimpleNamespace:
    """C, the wave's own commit on top of C, and a retry fix staged on a new path.

    The wave's own commit edits and adds the wave files, or with ``rename`` it
    renames a file of C and adds a wave file (RENAMING_WAVE_PATHS). It also
    adds a file at each path whose literal bytes are in ``committed``, and the
    retry stages one at each path in ``staged`` beside its fix. With ``noise``
    the work tree also holds an unstaged edit to a never-changed file and an
    untracked file; no correct selection includes either.
    """
    lane = _fixture_repo(tmp_path)
    repo = lane.repo
    if rename:
        _stage_renaming_wave(repo)
    else:
        _write_wave_files(repo)
        _git(repo, "add", "--", *WAVE_PATHS)
    for name in committed:
        _stage_literal_name(repo, name)
    _git(repo, "commit", "-q", "-m", "wave's own commit")
    lane.wave_head = _git(repo, "rev-parse", "HEAD")
    (repo / FIX_PATH).write_text("FIX = True\n", encoding="utf-8")
    _git(repo, "add", "--", FIX_PATH)
    for name in staged:
        _stage_literal_name(repo, name)
    if noise:
        (repo / "docs" / "keep_one.md").write_text("unstaged edit\n", encoding="utf-8")
        (repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
    return lane


def _submodule_lane(tmp_path: Path, shape: str, ignore_source: str) -> SimpleNamespace:
    """A case (g) wave whose only change since C is the submodule's recorded commit.

    C records the first library commit and the wave records the second, which
    ``ignore_source`` tells a plain diff to ignore. With ``shape``
    "first-pass" that update is staged on C. With "retry" it is the wave's own
    commit and the retry stages nothing more; with "mixed-retry" the retry
    stages its fix. The work tree holds the noise of ``_retry_repo``.
    """
    lane = _fixture_repo(tmp_path, submodule_ignore=ignore_source)
    repo = lane.repo
    _record_submodule_commit(repo, lane.library[1])
    if shape != "first-pass":
        _git(repo, "commit", "-q", "-m", "wave's own commit")
    if shape == "mixed-retry":
        (repo / FIX_PATH).write_text("FIX = True\n", encoding="utf-8")
        _git(repo, "add", "--", FIX_PATH)
    (repo / "docs" / "keep_one.md").write_text("unstaged edit\n", encoding="utf-8")
    (repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
    lane.wave_head = _git(repo, "rev-parse", "HEAD")
    return lane


def _launch_spec(
    repo: Path, comparison_commit: str, allowlist: list[str], command: str = DECLARED_COMMAND,
):
    spec = candidate_authority_mod.CandidateAuthoritySpec.from_mapping({
        "wave_id": WAVE,
        "comparison_commit": comparison_commit,
        "candidate_allowlist": allowlist,
        "indicator_artifact_ref": INDICATOR,
        "indicator_collection_command": command,
    })
    spec_path = candidate_authority_mod.write_authority_spec(repo, spec, bus_dir=BUS)
    return spec, spec_path


def _write_launch_route(repo: Path, spec_path: Path, identity: dict) -> None:
    """Write the routing record that binds the spec's launch identity, as launch does."""
    route = {
        "decision": "ROUTE_PHASE_B",
        "summary": "indicator comparison fixture",
        "wave_name": WAVE,
        "candidate_authority_required": True,
        "candidate_authority": {
            "required": True,
            "precommit_inventory": True,
            "spec_path": str(spec_path),
            "spec_identity": identity,
        },
    }
    (repo / BUS / "meta" / "post_merge_routing.json").write_text(json.dumps(route))


def _configure_comparison(
    repo: Path, comparison_commit: str, *, launched: str | None = None, bound: bool = True,
) -> Path:
    """Give the wave a launch authority spec that configures the comparison commit.

    With ``bound`` the routing record holds the launch identity, whose
    comparison commit is the full id launch authority resolved the spelling to
    at launch: ``launched`` when given (a spelling that named another commit
    then), otherwise the configured one. Without it the spec has no
    launch-bound identity.
    """
    spec, spec_path = _launch_spec(repo, comparison_commit, [*WAVE_PATHS, FIX_PATH, INDICATOR])
    if bound:
        at_launch = candidate_authority_mod.CandidateAuthoritySpec.from_mapping({
            **spec.to_dict(), "comparison_commit": launched or comparison_commit,
        })
        _write_launch_route(repo, spec_path, candidate_authority_mod.authority_spec_identity(
            repo, at_launch, authority_required=True,
        ))
    return spec_path


def _side_commit(repo: Path, base: str) -> str:
    """A real commit on top of C that is not an ancestor of HEAD."""
    tree = _git(repo, "rev-parse", f"{base}^{{tree}}")
    return _git(repo, "commit-tree", tree, "-p", base, "-m", "side commit")


def _staged(repo: Path) -> list[str]:
    return _listed_paths(repo, "diff", "--cached", "--name-only", "-z")


def _staged_indicator(repo: Path) -> dict:
    return json.loads(_git(repo, "show", f":{INDICATOR}"))


def _run_collector(harness: Path, repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(harness), *args], cwd=repo, capture_output=True, text=True,
    )


def _definitions(source: str, names: set[str]) -> dict[str, str]:
    """The top-level definitions of ``names`` in ``source``, as AST dumps."""
    found = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef):
            defined = {node.name}
        elif isinstance(node, ast.Assign):
            defined = {target.id for target in node.targets if isinstance(target, ast.Name)}
        else:
            continue
        for name in defined & names:
            found[name] = ast.dump(node)
    return found


@pytest.fixture(scope="module")
def dev_collector(tmp_path_factory) -> Path:
    """Dev's collector, read from Git at DEV_BASE_COMMIT, never from the candidate."""
    source = subprocess.run(
        ["git", "show", f"{DEV_BASE_COMMIT}:{COLLECTOR_REL}"],
        cwd=REPO_ROOT, check=True, capture_output=True, text=True,
    ).stdout
    path = tmp_path_factory.mktemp("dev_collector") / "collect_l4_wave_indicators.py"
    path.write_text(source, encoding="utf-8")
    return path


def test_case_a_first_pass_indicator_matches_dev_and_names_configured_commit(
    tmp_path, dev_collector,
):
    lane = _fixture_repo(tmp_path)
    repo = lane.repo
    _write_wave_files(repo)
    _git(repo, "add", "--", *WAVE_PATHS)
    (repo / "docs" / "keep_one.md").write_text("unstaged edit\n", encoding="utf-8")
    (repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
    _configure_comparison(repo, lane.base)
    assert _git(repo, "rev-parse", "HEAD") == lane.base
    # Dev's indicator in this state: dev's own collector, run as dev's Step 5
    # runs it, with no comparison input. Its artifact leaves the fixture
    # repository before the candidate's Step 5 runs.
    dev_record = tmp_path / "dev_record.jsonl"
    dev_run = _run_collector(
        _write_selection_harness(tmp_path / "dev_collector.py", dev_record, dev_collector),
        repo, "--wave-id", WAVE, "--output", INDICATOR,
    )
    assert dev_run.returncode == 0, dev_run.stderr
    dev_output = (repo / INDICATOR).rename(tmp_path / "dev_indicator.json")
    # Both fixture collectors replace the same probes with fixed values; the
    # candidate keeps dev's definitions of them.
    replaced = _definitions(COLLECTOR_PATH.read_text(encoding="utf-8"), REPLACED_PROBES)
    assert set(replaced) == REPLACED_PROBES
    assert replaced == _definitions(dev_collector.read_text(encoding="utf-8"), REPLACED_PROBES)

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=BUS)

    assert outcome == {
        "status": "success", "step": "collect_and_stage_indicator",
        "indicator_path": INDICATOR, "comparison_commit": lane.base,
    }
    assert INDICATOR in _staged(repo)
    [selection] = _selections(lane.record)
    assert selection["argv"] == [
        "--wave-id", WAVE, "--output", INDICATOR, "--comparison-commit", lane.base,
    ]
    assert selection["selector"] == _selector(None, lane.base)
    assert sorted(selection["selected"]) == WAVE_PATHS
    # Dev's one-argument selection chose the same files.
    [dev_selection] = _selections(dev_record)
    assert dev_selection["argv"] == ["--wave-id", WAVE, "--output", INDICATOR]
    assert dev_selection["selector"] == {"git_range": None}
    assert sorted(dev_selection["selected"]) == WAVE_PATHS
    staged = _staged_indicator(repo)
    dev = json.loads(dev_output.read_text(encoding="utf-8"))
    assert staged["comparison_commit"] == dev["comparison_commit"] == lane.base
    assert set(staged) == set(dev) == DEV_INDICATOR_KEYS
    staged.pop("collection_timestamp_utc")
    dev.pop("collection_timestamp_utc")
    assert staged == dev


def test_case_b_retry_measures_committed_wave_and_staged_fix_against_configured_commit(
    tmp_path, monkeypatch,
):
    lane = _retry_repo(tmp_path)
    repo = lane.repo
    _configure_comparison(repo, lane.base)
    expected = sorted([*WAVE_PATHS, FIX_PATH])
    # Each wrong selection differs from the whole-wave selection in this fixture.
    monkeypatch.chdir(repo)
    assert sorted(collector_mod.get_changed_files(None, lane.base)) == expected
    assert collector_mod.get_changed_files(None) == [FIX_PATH]
    assert sorted(_git(repo, "diff", "--name-only", lane.base, "HEAD").splitlines()) == WAVE_PATHS
    assert "docs/keep_one.md" in _git(repo, "diff", "--name-only", lane.base).splitlines()
    assert "docs/keep_two.md" in _git(repo, "ls-files").splitlines()

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=BUS)

    assert outcome["status"] == "success", outcome
    assert outcome["comparison_commit"] == lane.base
    assert INDICATOR in _staged(repo)
    [selection] = _selections(lane.record)
    assert selection["argv"][-2:] == ["--comparison-commit", lane.base]
    assert selection["selector"] == _selector(None, lane.base)
    assert sorted(selection["selected"]) == expected
    assert _staged_indicator(repo)["comparison_commit"] == lane.base != lane.wave_head


@pytest.mark.parametrize("bus_dir", [BUS, None], ids=["bus-without-spec", "default-bus"])
def test_case_c_without_configured_commit_step5_collects_as_dev(tmp_path, bus_dir):
    lane = _retry_repo(tmp_path)
    repo = lane.repo
    (repo / BUS / "meta").mkdir(parents=True)

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=bus_dir)

    assert outcome["status"] == "success", outcome
    assert outcome["comparison_commit"] is None
    [selection] = _selections(lane.record)
    # Dev's Step 5: no comparison input, HEAD recorded, staged files selected.
    assert selection["argv"] == ["--wave-id", WAVE, "--output", INDICATOR]
    assert selection["selector"] == _selector(None, None)
    assert selection["selected"] == [FIX_PATH]
    assert INDICATOR in _staged(repo)
    assert _staged_indicator(repo)["comparison_commit"] == lane.wave_head


@pytest.mark.parametrize("kind", ["unresolved", "not_ancestor", "moved", "unbound"])
def test_case_d_unusable_configured_commit_stops_step5_with_typed_error(tmp_path, kind):
    lane = _retry_repo(tmp_path)
    repo = lane.repo
    if kind == "unresolved":
        # Launch bound C; the spec's commit no longer resolves.
        configured = "0123456789abcdef0123456789abcdef01234567"
        _configure_comparison(repo, configured, launched=lane.base)
        reason = "does not resolve to a commit"
    elif kind == "not_ancestor":
        configured = _side_commit(repo, lane.base)
        _configure_comparison(repo, configured)
        reason = f"is not an ancestor of HEAD {lane.wave_head}"
    elif kind == "moved":
        # Launch bound C while HEAD named it; on the retry HEAD names the
        # wave's own commit, so launch authority no longer verifies the spec.
        configured = "HEAD"
        _configure_comparison(repo, configured, launched=lane.base)
        reason = (
            f"resolves to {lane.wave_head}, not the launch-bound comparison commit {lane.base}"
        )
    else:
        configured = lane.base
        _configure_comparison(repo, configured, bound=False)
        reason = "has no launch-bound comparison commit"
    index_before = _git(repo, "diff", "--cached", "--binary")

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=BUS)

    assert outcome["status"] == "error", outcome
    assert outcome["step"] == "collect_and_stage_indicator"
    assert outcome["error_type"] == TYPED_ERROR
    assert outcome["comparison_commit"] == configured
    [message] = outcome["errors"]
    assert repr(configured) in message and reason in message
    assert not (repo / INDICATOR).exists()
    assert not lane.record.exists(), "the collector ran"
    assert _git(repo, "diff", "--cached", "--binary") == index_before


@pytest.mark.parametrize("kind", ACCEPTED_SPELLINGS)
def test_case_f_step5_collects_against_full_id_of_accepted_spelling(tmp_path, kind):
    lane = _retry_repo(tmp_path)
    repo = lane.repo
    spelling = _accepted_spelling(kind, lane.base)
    # Launch authority accepts the spelling and resolves it to C's full id.
    assert spelling != lane.base
    assert candidate_authority_mod.validate_comparison_commit(repo, spelling) == lane.base
    spec_path = _configure_comparison(repo, spelling)

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=BUS)

    assert outcome == {
        "status": "success", "step": "collect_and_stage_indicator",
        "indicator_path": INDICATOR, "comparison_commit": lane.base,
    }
    [selection] = _selections(lane.record)
    assert selection["argv"] == [
        "--wave-id", WAVE, "--output", INDICATOR, "--comparison-commit", lane.base,
    ]
    assert selection["selector"] == _selector(None, lane.base)
    assert sorted(selection["selected"]) == sorted([*WAVE_PATHS, FIX_PATH])
    assert _staged_indicator(repo)["comparison_commit"] == lane.base
    # The launch spec keeps the spelling as written.
    assert json.loads(spec_path.read_text(encoding="utf-8"))["comparison_commit"] == spelling


@pytest.mark.parametrize("kind", ["unresolved", "not_ancestor", "abbreviated"])
def test_collector_refuses_unusable_comparison_input_without_output(tmp_path, kind):
    lane = _retry_repo(tmp_path)
    repo = lane.repo
    supplied = {
        "unresolved": "0123456789abcdef0123456789abcdef01234567",
        "not_ancestor": _side_commit(repo, lane.base),
        "abbreviated": lane.base[:12],
    }[kind]
    reason = {
        "unresolved": f"Comparison commit {supplied} does not resolve to a commit",
        "not_ancestor": f"Comparison commit {supplied} is not an ancestor of HEAD",
        "abbreviated": f"Comparison commit {supplied!r} is not a full lowercase Git object id",
    }[kind]
    output = tmp_path / "refused.json"
    record = tmp_path / "direct_record.jsonl"

    proc = _run_collector(
        _write_selection_harness(tmp_path / "direct_collector.py", record), repo,
        "--wave-id", WAVE, "--output", str(output), "--comparison-commit", supplied,
    )

    assert proc.returncode == 1
    assert reason in proc.stderr
    assert not output.exists()
    assert not record.exists()


def test_case_e_collector_without_comparison_input_keeps_current_behavior(
    tmp_path, monkeypatch,
):
    lane = _retry_repo(tmp_path)
    repo = lane.repo
    record = tmp_path / "direct_record.jsonl"
    harness = _write_selection_harness(tmp_path / "direct_collector.py", record)
    output = tmp_path / "direct.json"

    proc = _run_collector(harness, repo, "--wave-id", WAVE, "--output", str(output))

    assert proc.returncode == 0, proc.stderr
    indicator = json.loads(output.read_text(encoding="utf-8"))
    assert set(indicator) == DEV_INDICATOR_KEYS
    assert indicator["comparison_commit"] == lane.wave_head
    assert _selections(record) == [{
        "argv": ["--wave-id", WAVE, "--output", str(output)],
        "selector": _selector(None, None),
        "selected": [FIX_PATH],
    }]
    monkeypatch.chdir(repo)
    assert collector_mod.resolve_staged_comparison_commit() == lane.wave_head
    assert collector_mod.get_changed_files(None) == _staged(repo) == [FIX_PATH]

    # --range keeps its behavior: the range is selected and no commit recorded.
    range_output = tmp_path / "range.json"
    proc = _run_collector(
        harness, repo, "--wave-id", WAVE, "--output", str(range_output),
        "--range", f"{lane.base}..HEAD",
    )
    assert proc.returncode == 0, proc.stderr
    assert "comparison_commit" not in json.loads(range_output.read_text(encoding="utf-8"))
    assert _selections(record)[-1]["selector"] == _selector(f"{lane.base}..HEAD", None)
    assert sorted(_selections(record)[-1]["selected"]) == WAVE_PATHS


def test_collector_range_and_comparison_commit_are_one_selector_last_wins(tmp_path):
    lane = _retry_repo(tmp_path)
    repo = lane.repo
    record = tmp_path / "direct_record.jsonl"
    harness = _write_selection_harness(tmp_path / "direct_collector.py", record)
    git_range = f"{lane.base}..HEAD"

    # The comparison commit given last selects the whole wave against it.
    comparison_last = tmp_path / "comparison_last.json"
    proc = _run_collector(
        harness, repo, "--wave-id", WAVE, "--output", str(comparison_last),
        "--range", git_range, "--comparison-commit", lane.base,
    )
    assert proc.returncode == 0, proc.stderr
    written = json.loads(comparison_last.read_text(encoding="utf-8"))
    assert written["comparison_commit"] == lane.base
    # The range given last selects the range and records no comparison commit.
    range_last = tmp_path / "range_last.json"
    proc = _run_collector(
        harness, repo, "--wave-id", WAVE, "--output", str(range_last),
        "--comparison-commit", lane.base, "--range", git_range,
    )
    assert proc.returncode == 0, proc.stderr
    assert "comparison_commit" not in json.loads(range_last.read_text(encoding="utf-8"))

    first, second = _selections(record)
    assert first["selector"] == _selector(None, lane.base)
    assert sorted(first["selected"]) == sorted([*WAVE_PATHS, FIX_PATH])
    assert second["selector"] == _selector(git_range, None)
    assert sorted(second["selected"]) == WAVE_PATHS


@pytest.mark.parametrize("pass_kind", ["first-pass", "retry"])
def test_step5_selects_both_paths_of_a_rename_since_configured_commit(
    tmp_path, monkeypatch, pass_kind,
):
    if pass_kind == "retry":
        # The wave's own commit renamed the file; the retry stages a fix.
        lane = _retry_repo(tmp_path, rename=True)
        expected = sorted([*RENAMING_WAVE_PATHS, FIX_PATH])
    else:
        lane = _fixture_repo(tmp_path)
        _stage_renaming_wave(lane.repo)
        assert _git(lane.repo, "rev-parse", "HEAD") == lane.base
        expected = RENAMING_WAVE_PATHS
    repo = lane.repo
    _configure_comparison(repo, lane.base)
    # Git pairs the rename's two paths into one entry, which a name list that
    # keeps the pair shows by its target alone.
    assert f"R100\t{RENAME_SOURCE}\t{RENAME_TARGET}" in _git(
        repo, "diff", "--cached", "--name-status", lane.base, "--",
    ).splitlines()
    assert RENAME_SOURCE not in _git(
        repo, "diff", "--cached", "--name-only", lane.base, "--",
    ).splitlines()
    monkeypatch.chdir(repo)
    assert sorted(collector_mod.get_changed_files(None, lane.base)) == expected

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=BUS)

    assert outcome == {
        "status": "success", "step": "collect_and_stage_indicator",
        "indicator_path": INDICATOR, "comparison_commit": lane.base,
    }
    [selection] = _selections(lane.record)
    assert selection["selector"] == _selector(None, lane.base)
    assert sorted(selection["selected"]) == expected
    assert _staged_indicator(repo)["comparison_commit"] == lane.base


@pytest.mark.parametrize("entry", ["file", "directory"])
def test_step5_collects_with_an_untracked_entry_named_after_configured_commit(
    tmp_path, monkeypatch, entry,
):
    lane = _retry_repo(tmp_path)
    repo = lane.repo
    _configure_comparison(repo, lane.base)
    # An untracked entry at the repository root named after C's full id.
    named = repo / lane.base
    if entry == "directory":
        named.mkdir()
        (named / "inside.txt").write_text("untracked\n", encoding="utf-8")
    else:
        named.write_text("untracked\n", encoding="utf-8")
    # Without the separator Git cannot tell whether C is a revision or a path.
    ambiguous = subprocess.run(
        ["git", "diff", "--cached", "--no-renames", "--name-only", lane.base],
        cwd=repo, capture_output=True, text=True,
    )
    assert ambiguous.returncode == 128
    assert "both revision and filename" in ambiguous.stderr
    expected = sorted([*WAVE_PATHS, FIX_PATH])
    monkeypatch.chdir(repo)
    assert sorted(collector_mod.get_changed_files(None, lane.base)) == expected

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=BUS)

    assert outcome == {
        "status": "success", "step": "collect_and_stage_indicator",
        "indicator_path": INDICATOR, "comparison_commit": lane.base,
    }
    [selection] = _selections(lane.record)
    assert selection["selector"] == _selector(None, lane.base)
    assert sorted(selection["selected"]) == expected
    assert _staged_indicator(repo)["comparison_commit"] == lane.base


@pytest.mark.parametrize("kind", list(LITERAL_NAMES))
def test_step5_selects_literal_names_since_configured_commit(tmp_path, monkeypatch, kind):
    committed, staged = LITERAL_NAMES[kind]
    # The wave's own commit adds the first name; the retry stages the second.
    lane = _retry_repo(tmp_path, committed=(committed,), staged=(staged,))
    repo = lane.repo
    _configure_comparison(repo, lane.base)
    names = [_literal(committed), _literal(staged)]
    expected = sorted([*WAVE_PATHS, FIX_PATH, *names])
    # Read as text and trimmed, Git's display listing misnames both: it quotes
    # them, or trimming it cuts their spaces.
    _git(repo, "config", "core.quotePath", "true")
    display = subprocess.run(
        ["git", "diff", "--cached", "--no-renames", "--name-only", lane.base, "--"],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip().split("\n")
    assert not set(names) & set(display)
    monkeypatch.chdir(repo)
    assert sorted(collector_mod.get_changed_files(None, lane.base)) == expected

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=BUS)

    assert outcome == {
        "status": "success", "step": "collect_and_stage_indicator",
        "indicator_path": INDICATOR, "comparison_commit": lane.base,
    }
    [selection] = _selections(lane.record)
    assert selection["selector"] == _selector(None, lane.base)
    assert sorted(selection["selected"]) == expected
    assert _staged_indicator(repo)["comparison_commit"] == lane.base


@pytest.mark.parametrize("ignore_source", SUBMODULE_IGNORE_SOURCES)
@pytest.mark.parametrize("shape", SUBMODULE_WAVE_SHAPES)
def test_case_g_step5_collects_a_submodule_update_git_configuration_hides(
    tmp_path, monkeypatch, shape, ignore_source,
):
    lane = _submodule_lane(tmp_path, shape, ignore_source)
    repo = lane.repo
    _configure_comparison(repo, lane.base)
    first, second = lane.library
    retry_fix = [FIX_PATH] if shape == "mixed-retry" else []
    expected = sorted([SUBMODULE_PATH, *retry_fix])
    # C records the first library commit and the index the second: staged on
    # C on the first pass, committed by the wave's own commit on a retry.
    assert _submodule_records(repo, lane.base) == {
        "C": first, "HEAD": first if shape == "first-pass" else second, "index": second,
    }
    assert (lane.wave_head == lane.base) == (shape == "first-pass")
    # Under this configuration the comparison without the override lists no
    # change of the submodule, so a selection made with it would be empty
    # unless the retry staged a fix.
    plain = [arg for arg in COMPARISON_QUERY if arg != "--ignore-submodules=none"]
    assert _listed_paths(repo, *plain, lane.base, "--") == retry_fix
    monkeypatch.chdir(repo)
    assert sorted(collector_mod.get_changed_files(None, lane.base)) == expected

    outcome = commit_mod.collect_and_stage_indicator(repo, wave_id=WAVE, bus_dir=BUS)

    assert outcome == {
        "status": "success", "step": "collect_and_stage_indicator",
        "indicator_path": INDICATOR, "comparison_commit": lane.base,
    }
    [selection] = _selections(lane.record)
    assert selection["argv"] == [
        "--wave-id", WAVE, "--output", INDICATOR, "--comparison-commit", lane.base,
    ]
    assert selection["selector"] == _selector(None, lane.base)
    assert sorted(selection["selected"]) == expected
    assert INDICATOR in _staged(repo)
    assert _staged_indicator(repo)["comparison_commit"] == lane.base


def _retry_pipeline_case(
    tmp_path: Path,
    declared_tokens: tuple[str, ...] = (),
    spelling: str | None = None,
    *,
    committed: tuple[bytes, ...] = (),
    staged: tuple[bytes, ...] = (),
):
    """A clean retry lane with launch authority, as the commit executor sees it.

    The launch declaration's collector command ends with ``declared_tokens``
    ("{wave_commit}" in them names the wave's first own commit). The launch
    spec spells C as its full id, or as the ACCEPTED_SPELLINGS kind
    ``spelling``. ``committed`` and ``staged`` add paths, by their literal
    bytes, to the wave's own commit and to the retry fix, as in ``_retry_repo``;
    the launch allowlist and the handoff list them.
    """
    lane = _retry_repo(tmp_path, noise=False, committed=committed, staged=staged)
    repo = lane.repo
    extra_paths = [_literal(name) for name in (*committed, *staged)]
    # The wave's own commit carried its first-pass indicator.
    (repo / INDICATOR).parent.mkdir(parents=True)
    (repo / INDICATOR).write_text(
        json.dumps({"wave_id": WAVE, "comparison_commit": lane.base}) + "\n", encoding="utf-8",
    )
    _git(repo, "add", "--", INDICATOR)
    _git(repo, "commit", "-q", "-m", "wave's own indicator", "--", INDICATOR)
    lane.wave_commit = lane.wave_head
    lane.wave_head = _git(repo, "rev-parse", "HEAD")
    assert sorted(_staged(repo)) == sorted([FIX_PATH, *(_literal(name) for name in staged)])
    lane.declared_tokens = [
        token.format(wave_commit=lane.wave_commit) for token in declared_tokens
    ]
    lane.declared_command = " ".join([DECLARED_COMMAND, *lane.declared_tokens])
    allowlist = sorted([*WAVE_PATHS, FIX_PATH, INDICATOR, "TASKS.md", *extra_paths])
    lane.spelling = lane.base if spelling is None else _accepted_spelling(spelling, lane.base)
    spec, spec_path = _launch_spec(repo, lane.spelling, allowlist, lane.declared_command)
    lane.spec_path = spec_path
    _write_launch_route(repo, spec_path, candidate_authority_mod.authority_spec_identity(
        repo, spec, authority_required=True,
    ))
    receipt = f"{BUS}/meta/phase_b_receipt.json"
    (repo / receipt).write_text(json.dumps({"decision": "COMMIT_GO"}))
    lane.handoff = {
        "wave_id": WAVE,
        "task_id": "[TEST]",
        "wave_class": "L4_ENABLER",
        "target_gate_id": "G8",
        "caller": "phase_b",
        "branch_prefix": "jabramsja",
        "files_to_stage": [*WAVE_PATHS, FIX_PATH, *extra_paths],
        "force_add_files": [],
        "commit_message": "fix: retry\n\nCo-Authored-By: test",
        "pr_title": "fix: retry",
        "pr_body": "## Summary\nretry",
        "base_branch": "dev",
        "pre_commit_receipt_path": receipt,
        "fixes_implemented": ["retry fix"],
        "tracker_note_text": (
            f"- Tracker sync note (2026-11-30, {WAVE}): **TEST - indicator comparison retry.** "
            "Class: L4_ENABLER. target_gate_id: G8. "
            "evidence_command: `PYTHONHASHSEED=0 python3 -m pytest -q "
            "mu/tests/tools/test_commit_indicator_comparison.py`. "
            "evidence_delta: (1) Step 5 measures the whole wave. (2) Preparation keeps it. "
            "(3) The indicator binds the wave. "
            "progress_proof_before: A retry measured only its fix. "
            "progress_proof_after: A retry measures the whole wave. "
            "primary_blocker_class: INTEGRATION. "
            "primary_invariant_id: INV_STRUCTURAL_FORWARD_MOTION. "
            f"indicator_artifact_ref: {INDICATOR}. "
            f"indicator_collection_command: {lane.declared_command}. "
            "bootstrap_endgame_policy: SUBSTRATE_INDEPENDENT_MINIMAL_BOOTSTRAP. "
            "boot0_track_id: V1. boot0_progress_state: HOLD."
        ),
    }
    return lane


def _run_retry_pipeline(lane, monkeypatch) -> tuple[dict, dict]:
    """Run the public commit pipeline; the supervisor stand-in captures and stops."""
    repo = lane.repo
    captured: dict = {}

    def supervisor(package_path, **kwargs):
        captured["indicator"] = _staged_indicator(repo)
        captured["index_against_comparison"] = sorted(_listed_paths(
            repo, *COMPARISON_QUERY, lane.base, "--",
        ))
        # Candidate authority's own inventory of the index against C, which
        # pairs renames and keeps both paths of each.
        inventory = candidate_authority_mod.collect_staged_literal_base_inventory(repo, lane.base)
        captured["authority_paths"] = sorted({
            path for entry in inventory for path in (entry["path"], entry.get("old_path")) if path
        })
        captured["head"] = _git(repo, "rev-parse", "HEAD")
        return SimpleNamespace(decision="FIXTURE_STOP", summary="captured the staged indicator")

    client = types.ModuleType("meta_bridge_client")
    client.run_meta_bridge_package = supervisor
    client.MetaBridgeClientError = RuntimeError
    monkeypatch.setitem(sys.modules, "meta_bridge_client", client)
    result = commit_mod.run_commit_pipeline(lane.handoff, repo_root=repo, bus_dir=BUS)
    return result, captured


@pytest.mark.parametrize("shape", list(DECLARED_SELECTORS))
def test_retry_pipeline_stages_whole_wave_indicator_after_candidate_preparation(
    tmp_path, monkeypatch, shape,
):
    selector, alone_selector, alone_query, alone_records = DECLARED_SELECTORS[shape]
    lane = _retry_pipeline_case(tmp_path, selector)
    repo = lane.repo
    # Candidate authority accepts the declaration, as the launch identity did.
    candidate_authority_mod.validate_indicator_declaration(
        wave_id=WAVE, indicator_artifact_ref=INDICATOR,
        indicator_collection_command=lane.declared_command,
    )

    result, captured = _run_retry_pipeline(lane, monkeypatch)

    assert result["step"] == "build_and_run_supervisor", result
    assert result["pre_commit_decision"] == "FIXTURE_STOP"
    assert "collect_and_stage_indicator" in result["steps_completed"]
    assert "prepare_commit_candidate_authority" in result["steps_completed"]
    assert captured["head"] == lane.wave_head != lane.base
    # The indicator the supervisor reviews names the configured commit, not HEAD.
    assert captured["indicator"]["comparison_commit"] == lane.base
    # Step 5, then candidate preparation, which collects the indicator again.
    # Step 5 passes the configured commit. Preparation passes every declared
    # token, then the configured commit as the last selector, which wins over
    # a declared one. Each selection is made against the configured commit.
    step5, step5f = _selections(lane.record)
    declared_args = ["--wave-id", WAVE, "--output", INDICATOR, *lane.declared_tokens]
    assert step5["argv"] == [
        "--wave-id", WAVE, "--output", INDICATOR, "--comparison-commit", lane.base,
    ]
    assert step5f["argv"] == [*declared_args, "--comparison-commit", lane.base]
    for selection in (step5, step5f):
        assert selection["selector"] == _selector(None, lane.base)
        assert {*WAVE_PATHS, FIX_PATH, INDICATOR} <= set(selection["selected"])
    assert sorted(step5f["selected"]) == captured["index_against_comparison"]

    # The launch declaration is unchanged, and run alone it keeps its own selector.
    launch = candidate_authority_mod.load_authority_spec(lane.spec_path)
    assert launch.indicator_collection_command == lane.declared_command
    alone_run = subprocess.run(
        shlex.split(lane.declared_command), cwd=repo, capture_output=True, text=True,
    )
    assert alone_run.returncode == 0, alone_run.stderr
    *earlier, alone = _selections(lane.record)
    assert earlier == [step5, step5f]
    assert alone["argv"] == declared_args
    assert alone["selector"] == _selector(*(
        None if part is None else part.format(wave_commit=lane.wave_commit)
        for part in alone_selector
    ))
    query = [part.format(wave_commit=lane.wave_commit) for part in alone_query]
    assert sorted(alone["selected"]) == sorted(_listed_paths(repo, *query))
    recorded = (
        None if alone_records is None
        else _git(repo, "rev-parse", alone_records.format(wave_commit=lane.wave_commit))
    )
    written = json.loads((repo / INDICATOR).read_text(encoding="utf-8"))
    # A range records no comparison commit; any other declaration records one.
    expected_keys = DEV_INDICATOR_KEYS if recorded else DEV_INDICATOR_KEYS - {"comparison_commit"}
    assert set(written) == expected_keys
    assert written.get("comparison_commit") == recorded


@pytest.mark.parametrize("shape", list(REJECTED_DECLARATIONS))
def test_retry_pipeline_stops_step5f_on_declared_argument_the_collector_rejects(
    tmp_path, monkeypatch, shape,
):
    tokens, collector_error = REJECTED_DECLARATIONS[shape]
    lane = _retry_pipeline_case(tmp_path, tokens)
    repo = lane.repo
    # Candidate authority accepts the declaration, as the launch identity did.
    candidate_authority_mod.validate_indicator_declaration(
        wave_id=WAVE, indicator_artifact_ref=INDICATOR,
        indicator_collection_command=lane.declared_command,
    )
    # Run alone, as launch, Phase B and dev's Step 5f run it, the declaration
    # fails in the collector's parser before anything is selected.
    alone_run = subprocess.run(
        shlex.split(lane.declared_command), cwd=repo, capture_output=True, text=True,
    )
    assert alone_run.returncode == 2
    alone_error = alone_run.stderr.strip().splitlines()[-1]
    assert alone_error.endswith(f"error: {collector_error}")
    assert not lane.record.exists()

    result, captured = _run_retry_pipeline(lane, monkeypatch)

    # Candidate preparation passes the rejected tokens to the collector, which
    # stops Step 5f with the same error before supervisor review.
    assert result["status"] == "error", result
    assert result["step"] == "prepare_commit_candidate_authority"
    [message] = result["errors"]
    assert "indicator collector failed with exit=2" in message
    assert alone_error in message
    assert "collect_and_stage_indicator" in result["steps_completed"]
    assert "prepare_commit_candidate_authority" not in result["steps_completed"]
    assert captured == {}
    # Only Step 5 selected: preparation's collector stopped at its arguments.
    [step5] = _selections(lane.record)
    assert step5["argv"] == [
        "--wave-id", WAVE, "--output", INDICATOR, "--comparison-commit", lane.base,
    ]
    assert step5["selector"] == _selector(None, lane.base)


@pytest.mark.parametrize("kind", ["not_ancestor", "moved"])
def test_retry_pipeline_stops_at_step5_on_unusable_configured_commit(
    tmp_path, monkeypatch, kind,
):
    lane = _retry_pipeline_case(tmp_path)
    allowlist = sorted([*WAVE_PATHS, FIX_PATH, INDICATOR, "TASKS.md"])
    if kind == "not_ancestor":
        # Launch configured and bound a commit that is not an ancestor of HEAD.
        configured = _side_commit(lane.repo, lane.base)
        spec, spec_path = _launch_spec(lane.repo, configured, allowlist)
        _write_launch_route(lane.repo, spec_path, candidate_authority_mod.authority_spec_identity(
            lane.repo, spec, authority_required=True,
        ))
        reason = f"is not an ancestor of HEAD {lane.wave_head}"
    else:
        # The spec now spells the commit HEAD, which names the wave's own
        # commit on the retry; launch bound C.
        configured = "HEAD"
        _launch_spec(lane.repo, configured, allowlist)
        reason = (
            f"resolves to {lane.wave_head}, not the launch-bound comparison commit {lane.base}"
        )

    result, captured = _run_retry_pipeline(lane, monkeypatch)

    assert result["status"] == "error", result
    assert result["step"] == "collect_and_stage_indicator"
    assert result["error_type"] == TYPED_ERROR
    assert result["comparison_commit"] == configured
    [message] = result["errors"]
    assert repr(configured) in message and reason in message
    assert result["steps_completed"] == [
        "validate_inputs", "ensure_feature_branch", "ensure_tracker_note", "stage_files",
    ]
    assert captured == {}
    assert not lane.record.exists()
    assert INDICATOR not in _staged(lane.repo)


@pytest.mark.parametrize("kind", ACCEPTED_SPELLINGS)
def test_case_f_retry_pipeline_stages_full_id_indicator_for_launch_spec_spelling(
    tmp_path, monkeypatch, kind,
):
    lane = _retry_pipeline_case(tmp_path, spelling=kind)
    repo = lane.repo
    # The saved launch spec keeps the spelling; launch authority bound C's full id.
    assert candidate_authority_mod.load_authority_spec(lane.spec_path).comparison_commit == (
        lane.spelling
    )
    assert lane.spelling != lane.base
    route = json.loads((repo / BUS / "meta" / "post_merge_routing.json").read_text())
    assert route["candidate_authority"]["spec_identity"]["comparison_commit"] == lane.base

    result, captured = _run_retry_pipeline(lane, monkeypatch)

    assert result["step"] == "build_and_run_supervisor", result
    assert result["pre_commit_decision"] == "FIXTURE_STOP"
    assert "collect_and_stage_indicator" in result["steps_completed"]
    assert "prepare_commit_candidate_authority" in result["steps_completed"]
    assert captured["head"] == lane.wave_head != lane.base
    # The staged indicator at supervisor handoff records C's full id.
    assert captured["indicator"]["comparison_commit"] == lane.base
    # Step 5 and candidate preparation both select against C's full id.
    step5, step5f = _selections(lane.record)
    full_id_args = ["--wave-id", WAVE, "--output", INDICATOR, "--comparison-commit", lane.base]
    assert step5["argv"] == step5f["argv"] == full_id_args
    for selection in (step5, step5f):
        assert selection["selector"] == _selector(None, lane.base)
        assert {*WAVE_PATHS, FIX_PATH, INDICATOR} <= set(selection["selected"])
    assert sorted(step5f["selected"]) == captured["index_against_comparison"]
    assert candidate_authority_mod.load_authority_spec(lane.spec_path).comparison_commit == (
        lane.spelling
    )


def test_retry_pipeline_collects_with_an_ignored_file_named_after_configured_commit(
    tmp_path, monkeypatch,
):
    lane = _retry_pipeline_case(tmp_path)
    repo = lane.repo
    # An ignored file at the repository root named after C's full id: candidate
    # preparation refuses untracked files outside the allowlist and does not
    # list ignored ones, and Git still sees the name.
    named = repo / lane.base
    named.write_text("ignored\n", encoding="utf-8")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as handle:
        handle.write(f"/{lane.base}\n")
    assert _git(repo, "status", "--porcelain", "--ignored", "--", lane.base) == f"!! {lane.base}"
    ambiguous = subprocess.run(
        ["git", "diff", "--cached", "--no-renames", "--name-only", lane.base],
        cwd=repo, capture_output=True, text=True,
    )
    assert ambiguous.returncode == 128
    assert "both revision and filename" in ambiguous.stderr

    result, captured = _run_retry_pipeline(lane, monkeypatch)

    assert result["step"] == "build_and_run_supervisor", result
    assert result["pre_commit_decision"] == "FIXTURE_STOP"
    assert captured["head"] == lane.wave_head != lane.base
    assert captured["indicator"]["comparison_commit"] == lane.base
    step5, step5f = _selections(lane.record)
    full_id_args = ["--wave-id", WAVE, "--output", INDICATOR, "--comparison-commit", lane.base]
    assert step5["argv"] == step5f["argv"] == full_id_args
    for selection in (step5, step5f):
        assert selection["selector"] == _selector(None, lane.base)
        assert {*WAVE_PATHS, FIX_PATH, INDICATOR} <= set(selection["selected"])
        assert lane.base not in selection["selected"]
    assert sorted(step5f["selected"]) == captured["index_against_comparison"]
    assert sorted(step5f["selected"]) == captured["authority_paths"]
    assert named.read_text(encoding="utf-8") == "ignored\n"


def test_retry_pipeline_selects_literal_non_ascii_names(tmp_path, monkeypatch):
    committed, staged = LITERAL_NAMES["non-ascii"]
    # The wave's own commit adds docs/cafe.md (e acute); the retry stages its
    # fix and docs/resume.md.
    lane = _retry_pipeline_case(tmp_path, committed=(committed,), staged=(staged,))
    repo = lane.repo
    names = {_literal(committed), _literal(staged)}
    # With Git's quoting of non-ASCII bytes on, its display listing spells the
    # committed name as Git quotes it, and names neither literally.
    _git(repo, "config", "core.quotePath", "true")
    display = _git(repo, "diff", "--cached", "--no-renames", "--name-only", lane.base, "--")
    assert '"docs/caf\\303\\251.md"' in display.splitlines()
    assert not names & set(display.splitlines())

    result, captured = _run_retry_pipeline(lane, monkeypatch)

    assert result["step"] == "build_and_run_supervisor", result
    assert result["pre_commit_decision"] == "FIXTURE_STOP"
    assert captured["head"] == lane.wave_head != lane.base
    assert captured["indicator"]["comparison_commit"] == lane.base
    # Step 5 and candidate preparation both select each committed and staged
    # path by its literal name.
    step5, step5f = _selections(lane.record)
    full_id_args = ["--wave-id", WAVE, "--output", INDICATOR, "--comparison-commit", lane.base]
    assert step5["argv"] == step5f["argv"] == full_id_args
    for selection in (step5, step5f):
        assert selection["selector"] == _selector(None, lane.base)
        assert {*WAVE_PATHS, FIX_PATH, INDICATOR, *names} <= set(selection["selected"])
    # Candidate authority's own inventory of the index against C names the
    # same paths.
    assert sorted(step5f["selected"]) == captured["authority_paths"]
    assert sorted(step5f["selected"]) == captured["index_against_comparison"]
