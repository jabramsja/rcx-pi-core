"""Run the registered evaluator image through the unchanged kernels of both hosts.

fixpoint_evaluator.v1.json is the image of kernel.v1, match.v2 and subst.v2
under one renaming. The helpers build the record the kernel itself starts from
for a small program and drive existing entry points only: Python's
run_mu_structural with its default modes, and JavaScript's
runAlgorithmWithBridge, one step per call. Expected states and results are the
kernel's own, read from step_kernel_mu; no second evaluator computes them.
"""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import json
import subprocess
from time import perf_counter

import pytest

from rcx_pi.selfhost.match_mu import denormalize_from_match, normalize_for_match
from rcx_pi.selfhost.seed_integrity import (
    EXPECTED_PROJECTION_IDS,
    RUN_ALGORITHM_AUTHORITY_SEEDS,
    SEED_CHECKSUMS,
    SEED_REGISTRY_MANIFEST,
    get_seed_path,
    load_verified_seed,
)
from rcx_pi.selfhost.step_mu import (
    list_to_linked,
    normalize_projection,
    run_mu_structural,
    step_kernel_mu,
)
from tests.repo_root import REPO_ROOT


SEED_NAME = "fixpoint_evaluator.v1.json"
SOURCE_SEEDS = ("kernel.v1.json", "match.v2.json", "subst.v2.json")
SCHEDULER_SEED = "rcx_engine_scheduler.v1.json"
PREFIX = "q_"
ID_PREFIX = "fix_eval."
LIMIT = 200
JS_TIMEOUT_SECONDS = 900
DOC_PATH = "mu/docs/core/FixpointEvaluator.v0.md"

START = {"id": "p1", "pattern": {"x": "start"}, "body": {"x": "done"}}
PROGRAMS = {
    "P1": ([START], {"x": "other"}),
    "P2": ([START, {"id": "p2", "pattern": {"x": "other"}, "body": {"x": "found"}}],
           {"x": "other"}),
    "P3": ([{"id": "p3", "pattern": {"a": {"var": "v"}, "b": {"var": "w"}},
             "body": {"c": {"var": "w"}, "d": {"var": "v"}}}],
           {"a": {"head": "one", "q_head": "two"}, "b": "three"}),
    "P4": ([{"id": "p4a", "pattern": {"x": "start"}, "body": {"x": "middle"}},
            {"id": "p4b", "pattern": {"x": "start"}, "body": {"x": "second"}},
            {"id": "p4c", "pattern": {"x": "middle"}, "body": {"x": "done"}}],
           {"x": "start"}),
    "P5": ([{"id": "p5", "pattern": {"a": {"var": "v"}}, "body": {"b": {"var": "w"}}}],
           {"a": "kept"}),
}
KERNEL_RESULTS = {
    "P1": {"x": "other"},
    "P2": {"x": "found"},
    "P3": {"c": "three", "d": {"head": "one", "q_head": "two"}},
    "P4": {"x": "middle"},
    "P5": {"b": {"_error": "unbound_variable", "_name": "w"}},
}
KERNEL_STATE_COUNTS = {"P1": 9, "P2": 30, "P3": 51, "P4": 21, "P5": 30}
AFTER_SUBSTITUTION = ["fix_eval.kernel.subst_success", "fix_eval.kernel.unwrap"]
AFTER_NO_MATCH = [
    "fix_eval.kernel.match_fail", "fix_eval.kernel.stall", "fix_eval.kernel.unwrap",
]
NONLINEAR_IDS = [
    "fix_eval.match.equal", "fix_eval.match.typed.descend", "fix_eval.subst.lookup.found",
]
TWO_OWN_RULES = ["fix_eval.kernel.stall", "fix_eval.kernel.unwrap"]
REMOVED_RULE_CASES = {
    "without_match_var": ("P3", "fix_eval.match.var"),
    "without_match_fail": ("P1", "fix_eval.kernel.match_fail"),
    "without_unwrap": ("P1", "fix_eval.kernel.unwrap"),
}
# Each case: (program or "two_own_rules", rule ids left out of the evaluator, step limit).
CASES = {
    **{label: (label, (), LIMIT) for label in PROGRAMS},
    "two_own_rules": ("two_own_rules", (), LIMIT),
    "limit_five": ("P1", (), 5),
    **{case: (label, (removed,), LIMIT)
       for case, (label, removed) in REMOVED_RULE_CASES.items()},
}

JS_BRIDGE_SETUP = r"""
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const { muCopy, validateBundle } = require('./mu/host/js/core/stage0_vm');
const {
  loadVerifiedSeed, loadVerifiedSeedImage, getSeedSubdir,
  SEED_IMAGE_VERIFICATION_MODES, SEED_CHECKSUMS,
} = require('./mu/host/js/core/seed_loader');

// The kernel with the structural bridge, in the production CLI verification view.
const kernel = ['kernel.v1.json', 'bootstrap_structural.v1.json', 'match.v2.json', 'subst.v2.json']
  .flatMap(name => {
    const bytes = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
    return loadVerifiedSeedImage(name, bytes, SEED_IMAGE_VERIFICATION_MODES.CLI).projections;
  });
const vmConfig = {};
for (const [slot, file, seedName] of [
  ['kernelBundle', 'kernel_v1.compiled.v1.json', 'kernel.v1.json'],
  ['bridgeBundle', 'bootstrap_structural_v1.compiled.v1.json', 'bootstrap_structural.v1.json'],
  ['matchBundle', 'match_v2.compiled.v1.json', 'match.v2.json'],
  ['substBundle', 'subst_v2.compiled.v1.json', 'subst.v2.json'],
]) {
  const bundle = JSON.parse(fs.readFileSync(path.join('mu/stage0/compiled', file), 'utf8'));
  validateBundle(bundle);
  assert.strictEqual(bundle.source_digest, 'sha256:' + SEED_CHECKSUMS[seedName]);
  vmConfig[slot] = bundle;
}
"""

JS_EVALUATOR = JS_BRIDGE_SETUP + r"""
const { runAlgorithmWithBridge } = require('./mu/host/js/engine/pipeline');
const { muHashControl } = require('./mu/host/js/core/types');
const request = muCopy(JSON.parse(fs.readFileSync(0, 'utf8')), true, 'evaluator request');
const omitted = new Set(request.omit);
const program = loadVerifiedSeed('fixpoint_evaluator.v1.json', 'programs')
  .projections.filter(projection => !omitted.has(projection.id));
const started = performance.now();
let state = request.initial;
const states = [state];
let calls = 0;
while (calls < request.max_calls) {
  // One step per call; the bridge driver returns only the state it ends in.
  const next = runAlgorithmWithBridge(kernel, state, program, 1, vmConfig);
  calls += 1;
  states.push(next);
  if (muHashControl(next, 'evaluator step') === muHashControl(state, 'evaluator step')) break;
  state = next;
}
console.log(JSON.stringify({states, calls, elapsed_seconds: (performance.now() - started) / 1000}));
"""

JS_RUN_ALGORITHM = JS_BRIDGE_SETUP + r"""
const pipeline = require('./mu/host/js/engine/pipeline');
const requests = muCopy(JSON.parse(fs.readFileSync(0, 'utf8')), true, 'run_algorithm requests');
const outcomes = [];
for (const request of requests) {
  try {
    const response = pipeline.serviceBoundaryEffect(
      kernel, Object.create(null), request, 10, function () {}, 0, {}, vmConfig,
    );
    outcomes.push({ok: true, response});
  } catch (error) {
    outcomes.push({ok: false, error_code: error.error_code ?? null, message: error.message});
  }
}
console.log(JSON.stringify(outcomes));
"""

JS_REGISTRATION = r"""
const fs = require('fs');
const loader = require('./mu/host/js/core/seed_loader');
const name = JSON.parse(fs.readFileSync(0, 'utf8')).seed;
console.log(JSON.stringify({
  cli_sha256: loader.SEED_CHECKSUMS[name] ?? null,
  core_sha256: loader.CORE_SEED_CHECKSUMS[name] ?? null,
  cli_ids: loader.EXPECTED_PROJECTION_IDS[name] ?? null,
  core_ids: loader.CORE_SEED_PROJECTION_IDS[name] ?? null,
  subdir: loader.getSeedSubdir(name),
  locked: loader.isFullyLockedSeed(name),
  loaded_ids: loader.loadVerifiedSeed(name, 'programs').projections.map(p => p.id),
  authority: Object.prototype.hasOwnProperty.call(loader.RUN_ALGORITHM_AUTHORITY_SEEDS, name),
}));
"""


# ---------------------------------------------------------------------------
# The renaming of PROGRAM and INPUT
# ---------------------------------------------------------------------------

def is_variable(node):
    """A projection's own variable: a record whose one field is var and holds a text."""
    return isinstance(node, dict) and list(node) == ["var"] and isinstance(node["var"], str)


def field_names(node):
    """Field names in a pattern or body; a variable record is a value, not a name."""
    names, pending = set(), [node]
    while pending:
        current = pending.pop()
        if isinstance(current, dict) and not is_variable(current):
            names.update(current)
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)
    return names


def variable_names(node):
    names, pending = [], [node]
    while pending:
        current = pending.pop()
        if is_variable(current):
            names.append(current["var"])
        elif isinstance(current, dict):
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)
    return names


def uses_a_variable_twice(pattern):
    names = variable_names(pattern)
    return len(names) != len(set(names))


def source_projections():
    return [
        projection
        for name in SOURCE_SEEDS
        for projection in load_verified_seed(get_seed_path(name), verify=True)["projections"]
    ]


def rename_table(projections):
    """The names in the patterns and bodies, and the four a variable and the normal form use."""
    table = {"var", "_type", "head", "tail"}
    for projection in projections:
        table |= field_names(projection["pattern"]) | field_names(projection["body"])
    return frozenset(table)


def renamed(node, table, *, keep_variables):
    """Prefix each field name with q_; with keep_variables a rule's own variables stay."""
    if keep_variables and is_variable(node):
        return node
    if isinstance(node, dict):
        outside = set(node) - table
        assert not outside, f"field names outside the table: {sorted(outside)}"
        return {
            PREFIX + key: renamed(value, table, keep_variables=keep_variables)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [renamed(value, table, keep_variables=keep_variables) for value in node]
    return node


def image(projections, table):
    return [
        {
            "id": ID_PREFIX + projection["id"],
            "pattern": renamed(projection["pattern"], table, keep_variables=True),
            "body": renamed(projection["body"], table, keep_variables=True),
        }
        for projection in projections
    ]


TABLE = rename_table(source_projections())


def entry_record(program, value):
    """What the kernel starts from for P and x, each table name renamed, P's variables too."""
    entry = {
        "_step": normalize_for_match(value),
        "_projs": list_to_linked([normalize_projection(p) for p in program]),
    }
    return renamed(entry, TABLE, keep_variables=False)


def evaluator_input(label):
    return entry_record(*PROGRAMS[label])


def renamed_record_fields(cell):
    """Read a renamed normal-form record as (field text, value) pairs."""
    assert cell["q__type"] == "dict"
    fields = []
    while cell is not None:
        pair = cell["q_head"]
        fields.append((pair["q_head"], pair["q_tail"]["q_head"]))
        cell = cell["q_tail"]
    return fields


# ---------------------------------------------------------------------------
# The kernel's own run, and the evaluator's runs in both hosts
# ---------------------------------------------------------------------------

def kernel_states(program, value):
    """States step_kernel_mu hands out between two of its steps, and its terminal result."""
    states = []
    packet = step_kernel_mu(program, value, return_packet=True)
    while packet["kind"] == "continuation":
        states.append(packet["continuation"]["kernel_state"])
        # Each continuation goes back exactly as the kernel handed it out.
        packet = step_kernel_mu(
            program, value, return_packet=True, continuation_state=packet["continuation"],
        )
    return states, packet["result"]


@lru_cache(maxsize=None)
def kernel_run(label):
    return kernel_states(*PROGRAMS[label])


def kernel_raw_result(states):
    """The value the kernel's remaining rules carry into its result, still in normal form.

    After a substitution, kernel.subst_success and kernel.unwrap pass _result on;
    when no projection matched, kernel.match_fail, kernel.stall and kernel.unwrap
    pass the input on.
    """
    last = states[-1]
    if last.get("_mode") == "subst_done":
        return last["_result"]
    assert last.get("_mode") == "match_done" and last.get("_status") == "no_match"
    assert last["_match_ctx"]["_remaining"] is None
    return last["_match_ctx"]["_input"]


def kernel_result_image(label):
    return renamed(kernel_raw_result(kernel_run(label)[0]), TABLE, keep_variables=False)


def program_projections(omit=()):
    projections = load_verified_seed(get_seed_path(SEED_NAME), verify=True)["projections"]
    kept = [projection for projection in projections if projection["id"] not in omit]
    assert len(kept) == len(projections) - len(omit)
    return kept


def trace_entries(outcome):
    """Read the kernel's linked trace for assertions, never for computation."""
    entries, cursor = [], outcome["trace"]
    while cursor is not None:
        entries.append(cursor["head"])
        cursor = cursor["tail"]
    return entries


def two_own_rules():
    """(e): two rules from the registered file and the evaluator's own state as input.

    The state is the one right before the evaluator applies the image of
    kernel.unwrap when it runs P2.
    """
    rules = [p for p in program_projections() if p["id"] in TWO_OWN_RULES]
    before_unwrap = [
        entry["state"] for entry in trace_entries(python_run("P2")[0])
        if entry["projection"] == "fix_eval.kernel.unwrap"
    ]
    assert len(before_unwrap) == 1
    return rules, before_unwrap[0]


def case_setup(case):
    program, omit, limit = CASES[case]
    if program == "two_own_rules":
        return entry_record(*two_own_rules()), omit, limit
    return evaluator_input(program), omit, limit


@lru_cache(maxsize=None)
def python_run(case):
    initial, omit, limit = case_setup(case)
    started = perf_counter()
    # Default modes: the kernel with the structural bridge, domain validation, trace.
    outcome = run_mu_structural(program_projections(omit), initial, max_steps=limit)
    return outcome, perf_counter() - started


def start_js(initial, omit, max_calls):
    request = json.dumps({"initial": initial, "omit": list(omit), "max_calls": max_calls})
    process = subprocess.Popen(
        ["node", "-e", JS_EVALUATOR], cwd=REPO_ROOT, text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    # The request goes in now, so node computes while Python does. The pipe
    # leaves the process first: communicate() flushes a stdin the process still
    # holds, and before Python 3.13 that flush raises ValueError once the pipe
    # is closed. communicate() then reads only node's stdout and stderr.
    stdin, process.stdin = process.stdin, None
    try:
        with stdin:
            stdin.write(request)
    except BrokenPipeError:
        pass  # As in communicate(): node ended before reading; finish_js says why.
    return process


def finish_js(process):
    try:
        stdout, stderr = process.communicate(timeout=JS_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise
    assert process.returncode == 0, f"JS evaluator run failed:\n{stdout}\n{stderr}"
    return json.loads(stdout)


def python_while_js_runs(process, python_step):
    try:
        result = python_step()
    except BaseException:
        process.kill()
        process.communicate()
        raise
    return result, finish_js(process)


@lru_cache(maxsize=None)
def evaluated(case):
    """One case in both hosts; node runs beside Python, and the tests share the outcome."""
    initial, omit, limit = case_setup(case)
    process = start_js(initial, omit, limit)
    (outcome, python_seconds), js = python_while_js_runs(process, lambda: python_run(case))
    return outcome, python_seconds, js


@lru_cache(maxsize=None)
def further_step():
    """(f): one more step from the last state of the five-step run, in both hosts."""
    outcome, _, js = evaluated("limit_five")
    process = start_js(js["states"][-1], (), 1)
    return python_while_js_runs(
        process, lambda: run_mu_structural(program_projections(), outcome["result"], max_steps=1),
    )


def run_node(script, request):
    process = subprocess.run(
        ["node", "-e", script], input=json.dumps(request), cwd=REPO_ROOT,
        text=True, capture_output=True, timeout=JS_TIMEOUT_SECONDS, check=False,
    )
    assert process.returncode == 0, f"node failed:\n{process.stdout}\n{process.stderr}"
    return json.loads(process.stdout)


# ---------------------------------------------------------------------------
# (a) The program and its registration
# ---------------------------------------------------------------------------

def test_a_program_is_the_exact_image_of_the_three_verified_seeds():
    sources = source_projections()
    table = rename_table(sources)
    assert len(table) == 40
    assert not any(name.startswith(PREFIX) for name in table)
    program = program_projections()
    assert program == image(sources, table)
    assert len(program) == 28
    assert [p["id"] for p in program] == [ID_PREFIX + p["id"] for p in sources]
    # The matcher's own field var is renamed; the rule's own variable stays.
    match_var = next(p for p in program if p["id"] == "fix_eval.match.var")
    assert match_var["pattern"]["q_pattern_focus"] == {"q_var": {"var": "name"}}


@pytest.mark.parametrize("changed_seed", SOURCE_SEEDS)
def test_a_changed_source_rule_without_the_same_change_here_is_noticed(changed_seed):
    sources, changed_index = [], None
    for name in SOURCE_SEEDS:
        projections = deepcopy(load_verified_seed(get_seed_path(name), verify=True)["projections"])
        if name == changed_seed:
            projections[-1]["body"] = {"changed": projections[-1]["body"]}
            changed_index = len(sources) + len(projections) - 1
        sources.extend(projections)
    program = program_projections()
    changed_image = image(sources, rename_table(sources))
    assert changed_image != program
    assert [i for i, (a, b) in enumerate(zip(changed_image, program)) if a != b] == [changed_index]


def test_registered_in_both_hosts_without_run_algorithm_authority():
    seed = load_verified_seed(get_seed_path(SEED_NAME), verify=True)
    ids = [projection["id"] for projection in seed["projections"]]
    assert ids == EXPECTED_PROJECTION_IDS[SEED_NAME]
    assert len(ids) == len(set(ids)) == 28
    assert SEED_REGISTRY_MANIFEST["seeds"][SEED_NAME] == {
        "subdir": "programs",
        "sha256": SEED_CHECKSUMS[SEED_NAME],
        "projection_ids": ids,
        "status": "production",
        "dependencies": [],  # No program has to be there at run time.
        "js_cli_registered": True,
        "js_core_locked": True,
    }
    assert SEED_NAME not in RUN_ALGORITHM_AUTHORITY_SEEDS
    assert run_node(JS_REGISTRATION, {"seed": SEED_NAME}) == {
        "cli_sha256": SEED_CHECKSUMS[SEED_NAME],
        "core_sha256": SEED_CHECKSUMS[SEED_NAME],
        "cli_ids": ids,
        "core_ids": ids,
        "subdir": "programs",
        "locked": True,
        "loaded_ids": ids,
        "authority": False,
    }


# ---------------------------------------------------------------------------
# (b) to (h): the evaluator runs the small programs
# ---------------------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.l4_expensive
@pytest.mark.parametrize("label", list(PROGRAMS))
def test_b_evaluator_goes_through_the_kernels_own_states(label, record_property):
    # SPEED_OK: the evaluator image runs a small program through the real kernel, both hosts.
    states, terminal = kernel_run(label)
    count = len(states)
    assert count == KERNEL_STATE_COUNTS[label]
    # The driver makes one more step after its last state and ends in host code.
    assert terminal["steps_used"] == count + 1
    assert (terminal["termination_reason"] == "kernel_stall") == (label == "P1")
    outcome, python_seconds, js = evaluated(label)
    entries = trace_entries(outcome)
    assert entries[0]["state"] == evaluator_input(label)
    for step, state in enumerate(states, start=1):
        assert entries[step]["state"] == renamed(state, TABLE, keep_variables=False)
    rest = AFTER_NO_MATCH if label == "P1" else AFTER_SUBSTITUTION
    # From the kernel's last state on: the images of its remaining rules, then nothing.
    assert [entry["projection"] for entry in entries[count:]] == rest + [None, None]
    assert outcome["steps"] == count + len(rest) + 1
    record_property("kernel_states", count)
    record_property("evaluator_steps", count + len(rest))
    record_property("python_kernel_seconds", python_seconds)
    record_property("javascript_kernel_seconds", js["elapsed_seconds"])


@pytest.mark.slow
@pytest.mark.l4_expensive
@pytest.mark.parametrize("label", list(PROGRAMS))
def test_c_last_state_is_the_kernels_result_renamed_in_both_hosts(label):
    # SPEED_OK: reads the shared real-kernel runs of the evaluator image in both hosts.
    states, terminal = kernel_run(label)
    assert terminal["output"] == KERNEL_RESULTS[label]
    raw = kernel_raw_result(states)
    assert denormalize_from_match(raw) == KERNEL_RESULTS[label]
    expected = renamed(raw, TABLE, keep_variables=False)
    outcome, _, js = evaluated(label)
    entries = trace_entries(outcome)
    assert outcome["stall"] is True
    assert outcome["result"] == expected
    # Python's driver made one more step from the last state and got it back unchanged.
    assert entries[-1]["stall"] is True
    assert entries[-1]["state"] == entries[-2]["state"] == expected
    # JavaScript's last call returned its input unchanged.
    assert js["states"][-1] == js["states"][-2] == expected


@pytest.mark.slow
@pytest.mark.l4_expensive
def test_c_p3_keeps_head_and_q_head_as_two_texts():
    # SPEED_OK: reads the shared real-kernel run of P3.
    result = evaluated("P3")[0]["result"]
    fields = dict(renamed_record_fields(result))
    assert fields["c"] == "three"
    assert renamed_record_fields(fields["d"]) == [("head", "one"), ("q_head", "two")]
    # The same renaming on the data itself, without the normal form, keeps one of the two.
    data = PROGRAMS["P3"][1]["a"]
    assert len({(PREFIX + key) if key in TABLE else key for key in data}) == 1


@pytest.mark.slow
@pytest.mark.l4_expensive
def test_c_p4_gives_what_the_first_rule_gives_applied_once():
    # SPEED_OK: reads the shared real-kernel run of P4.
    outcome = evaluated("P4")[0]

    def image_of(value):
        return renamed(normalize_for_match(value), TABLE, keep_variables=False)

    assert outcome["result"] == image_of({"x": "middle"})
    assert outcome["result"] != image_of({"x": "second"})
    assert outcome["result"] != image_of({"x": "done"})
    applied = [entry["projection"] for entry in trace_entries(outcome)]
    assert applied.count("fix_eval.kernel.subst_success") == 1


@pytest.mark.slow
@pytest.mark.l4_expensive
def test_c_p5_error_record_stands_as_the_substitution_puts_it():
    # SPEED_OK: reads the shared real-kernel run of P5.
    result = evaluated("P5")[0]["result"]
    assert result == {
        "q__type": "dict",
        "q_head": {
            "q_head": "b",
            "q_tail": {"q_head": {"q__error": "unbound_variable", "q__name": "w"}, "q_tail": None},
        },
        "q_tail": None,
    }
    normal_form = renamed(normalize_for_match(KERNEL_RESULTS["P5"]), TABLE, keep_variables=False)
    assert result != normal_form


@pytest.mark.slow
@pytest.mark.l4_expensive
@pytest.mark.parametrize("case", list(CASES))
def test_d_both_hosts_go_through_the_same_states(case, record_property):
    # SPEED_OK: compares the real-kernel state sequences of both hosts.
    outcome, python_seconds, js = evaluated(case)
    assert js["states"] == [entry["state"] for entry in trace_entries(outcome)]
    assert js["calls"] == len(js["states"]) - 1
    record_property("python_kernel_seconds", python_seconds)
    record_property("javascript_kernel_seconds", js["elapsed_seconds"])


@pytest.mark.slow
@pytest.mark.l4_expensive
def test_d_both_hosts_make_the_same_further_step():
    # SPEED_OK: one more real-kernel step after the five-step run, both hosts.
    further, js = further_step()
    assert js["states"] == [entry["state"] for entry in trace_entries(further)]


@pytest.mark.slow
@pytest.mark.l4_expensive
def test_e_evaluator_interprets_two_of_its_own_rules(record_property):
    # SPEED_OK: the evaluator interprets two of its own registered rules on its own state.
    rules, state = two_own_rules()
    assert [rule["id"] for rule in rules] == TWO_OWN_RULES
    states, terminal = kernel_states(rules, state)
    assert terminal["termination_reason"] == "projection_applied"
    assert terminal["output"] == state["q__result"]
    raw = kernel_raw_result(states)
    assert denormalize_from_match(raw) == terminal["output"]
    outcome, _, js = evaluated("two_own_rules")
    entries = trace_entries(outcome)
    for step, kernel_state in enumerate(states, start=1):
        assert entries[step]["state"] == renamed(kernel_state, TABLE, keep_variables=False)
    applied = [entry["projection"] for entry in entries if entry["projection"] is not None]
    assert len(applied) == len(states) + len(AFTER_SUBSTITUTION) == 37
    assert applied[-2:] == AFTER_SUBSTITUTION
    assert outcome["stall"] is True
    assert outcome["result"] == renamed(raw, TABLE, keep_variables=False)
    assert js["states"][-1] == outcome["result"]
    # Passed over: right after the image of kernel.match_fail the state is the image
    # of the kernel's state that goes on with the same input and the second rule alone.
    after_fail = [
        entries[i + 1]["state"] for i, entry in enumerate(entries)
        if entry["projection"] == "fix_eval.kernel.match_fail"
    ]
    assert len(after_fail) == 1
    alone, _ = kernel_states(rules[1:], state)
    assert after_fail[0] == renamed(alone[0], TABLE, keep_variables=False)
    assert sum(entry["state"] == after_fail[0] for entry in entries[:-1]) == 1
    assert js["states"].count(after_fail[0]) == 1
    record_property("evaluator_steps", len(applied))


@pytest.mark.slow
@pytest.mark.l4_expensive
def test_f_limit_of_five_steps_ends_without_a_result():
    # SPEED_OK: five real-kernel steps and one more, both hosts.
    outcome, _, js = evaluated("limit_five")
    entries = trace_entries(outcome)
    assert outcome["stall"] is False
    assert outcome["steps"] == 5
    assert entries[-1]["max_steps"] is True
    assert outcome["result"] != kernel_result_image("P1")
    full = trace_entries(evaluated("P1")[0])
    assert [entry["state"] for entry in entries] == [entry["state"] for entry in full[:6]]
    further, js_further = further_step()
    assert further["result"] != outcome["result"]
    assert js_further["states"][0] == js["states"][-1] == outcome["result"]
    assert js_further["states"][1] == further["result"]


@pytest.mark.slow
@pytest.mark.l4_expensive
@pytest.mark.parametrize("case", list(REMOVED_RULE_CASES))
def test_g_without_one_rule_the_run_ends_elsewhere_before_its_limit(case):
    # SPEED_OK: a removed-rule control runs through the real kernel in both hosts.
    label, removed = REMOVED_RULE_CASES[case]
    full = [entry["projection"] for entry in trace_entries(evaluated(label)[0])]
    assert removed in full
    outcome, _, js = evaluated(case)
    entries = trace_entries(outcome)
    assert outcome["stall"] is True
    assert outcome["steps"] < LIMIT
    assert not any(entry.get("max_steps") for entry in entries)
    assert all(entry["projection"] != removed for entry in entries)
    assert js["calls"] < LIMIT
    assert js["states"][-1] == js["states"][-2] == outcome["result"]
    assert outcome["result"] != kernel_result_image(label)


@pytest.mark.slow
@pytest.mark.l4_expensive
def test_h_trace_names_program_rules_and_the_five_runs_apply_each_one():
    # SPEED_OK: reads the shared real-kernel traces of P1 to P5.
    ids = [projection["id"] for projection in program_projections()]
    applied_anywhere = set()
    for label in PROGRAMS:
        applied = [
            entry["projection"] for entry in trace_entries(evaluated(label)[0])
            if entry["projection"] is not None
        ]
        assert set(applied) <= set(ids)
        assert applied[-1] == "fix_eval.kernel.unwrap"
        assert applied.count("fix_eval.kernel.unwrap") == 1
        applied_anywhere |= set(applied)
    assert applied_anywhere == set(ids)


# ---------------------------------------------------------------------------
# (j) Two other ways in refuse the program
# ---------------------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.l4_expensive
def test_j_run_structural_refuses_the_program_and_runs_its_linear_rules():
    # SPEED_OK: JS runStructural runs the linear rules through the core kernel.
    from tests.parity.test_coinduction_prefix_parity import JS_KERNEL_SETUP

    program = program_projections()
    nonlinear = [p["id"] for p in program if uses_a_variable_twice(p["pattern"])]
    assert nonlinear == NONLINEAR_IDS
    # The shared setup binds runStructural, the core kernel and its three bundles.
    script = JS_KERNEL_SETUP + r"""
const request = muCopy(JSON.parse(fs.readFileSync(0, 'utf8')), true, 'runStructural request');
const program = loadVerifiedSeed('fixpoint_evaluator.v1.json', 'programs').projections;
let refusal = null;
try {
  runStructural(kernel, program, request.initial, request.max_steps, vmConfig);
} catch (error) {
  refusal = {error_code: error.error_code ?? null, message: error.message};
}
const omitted = new Set(request.omit);
const linearRules = program.filter(projection => !omitted.has(projection.id));
let linear;
try {
  const outcome = runStructural(kernel, linearRules, request.initial, request.max_steps, vmConfig);
  linear = {count: linearRules.length, error: null, stall: outcome.stall, steps: outcome.steps};
} catch (error) {
  linear = {count: linearRules.length, error: error.message, stall: null, steps: null};
}
console.log(JSON.stringify({refusal, linear}));
"""
    js = run_node(script, {"initial": evaluator_input("P1"), "omit": nonlinear, "max_steps": LIMIT})
    assert js["refusal"]["error_code"] == "input.nonlinear_pattern"
    assert "'fix_eval.match.equal' has non-linear pattern" in js["refusal"]["message"]
    assert js["linear"]["count"] == 25
    assert js["linear"]["error"] is None
    assert js["linear"]["stall"] is True
    assert 0 < js["linear"]["steps"] < LIMIT


@pytest.mark.slow
@pytest.mark.l4_expensive
def test_j_run_algorithm_refuses_the_program_in_both_hosts():
    # SPEED_OK: the authorized scheduler request runs a kernel in both hosts.
    from rcx_pi.selfhost.engine_pipeline import _service_boundary_effect  # ANTICHEAT_OK: refusal under test
    from rcx_pi.selfhost.step_mu import RcxEngineError

    def request(algorithm):
        return {
            "operation": "run_algorithm", "input": {}, "context": {},
            "inject_key": "algo_result", "algorithm": algorithm,
        }

    def ignore_event(*_args, **_kwargs):
        return None

    with pytest.raises(RcxEngineError) as refused:
        _service_boundary_effect(
            request(SEED_NAME), max_algorithm_iterations=10,
            emit_fn=ignore_event, step=0, state={},
        )
    assert refused.value.error_code == "api.bad_request"
    assert "must be an authorized algorithm seed" in str(refused.value)
    assert _service_boundary_effect(
        request(SCHEDULER_SEED), max_algorithm_iterations=10,
        emit_fn=ignore_event, step=0, state={},
    ) == {"algo_result": {}}
    js = run_node(JS_RUN_ALGORITHM, [request(SEED_NAME), request(SCHEDULER_SEED)])
    assert js[0]["ok"] is False
    assert js[0]["error_code"] == "api.bad_request"
    assert "must be an authorized algorithm seed" in js[0]["message"]
    assert js[1] == {"ok": True, "response": {"algo_result": {}}}


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------

def test_document_states_program_input_entry_points_evidence_and_limits():
    doc = (REPO_ROOT / DOC_PATH).read_text()
    assert "TYPE: IMPLEMENTATION" in doc[:500]
    for text in (
        "fixpoint_evaluator.v1.json", "run_mu_structural", "runAlgorithmWithBridge",
        "runStructural", "step_kernel_mu", "test_fixpoint_evaluator_gate.py",
        "test_execution_layer_truth_contract.py", "FixpointMetaCircularEvaluator.v0.md",
        "## Limits",
    ):
        assert text in doc
    assert "FixpointEvaluator.v0.md" in (REPO_ROOT / "roadmap/MANIFEST.md").read_text()
    assert "FixpointEvaluator.v0.md" in (REPO_ROOT / "mu/docs/README.md").read_text()
