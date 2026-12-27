"""
A20.2: Execution-Layer Truth Contract.

Proves that claimed execution layers are distinguishable via observer evidence:
- L0 (step-only): No observer events — step() is a primitive with no observer support.
- L2 (engine): Observer captures step_boundary + engine_terminal events.
- No hemisphere events without hemisphere routing.
- Layer claims are falsifiable: L0 vs L2 produce detectably different evidence.
- Guarded prefixes: registered Mu projections produce finite kernel traces;
  removing the emission rule destroys that result, without implying L2 events
  or infinite Coinduction productivity.
- Evaluator image: the registered evaluator program gives the kernel's own
  result as a finite kernel trace; without the image of kernel.match_fail the
  run ends earlier on another state, without implying self-hosting.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from mu.tests.tools.module_loader import load_module
from rcx_pi.selfhost.eval_seed import step
from rcx_pi.selfhost.engine_pipeline import run_engine_pipeline

from rcx_pi.selfhost.projection_loader import load_verified_seed, get_seed_path
from rcx_pi.selfhost.mu_type import mu_equal
from tests.repo_root import REPO_ROOT

pytestmark = [pytest.mark.slow]

VALID_ENGINE_EVENT_NAMES = frozenset({
    "step_boundary",
    "stall_detected",
    "closure_detected",
    "fail_closed",
    "engine_terminal",
})


@pytest.fixture
def engine_projections() -> list:
    seed = load_verified_seed(get_seed_path("rcx_engine.v1.json"))
    return seed["projections"]


@pytest.fixture
def identity_projections() -> list:
    return [{"id": "identity", "pattern": {"x": "x"}, "body": {"x": "x"}}]


class TestExecutionLayerTruth:
    """Execution layers are distinguishable via observer evidence."""

    def test_l0_step_no_engine_events(self, engine_projections):
        """step() is a primitive with no observer parameter.

        L0 execution produces a result but cannot emit observer events.
        This is the structural proof that L0 and L2 are distinguishable.
        """
        # step() accepts exactly (projections, input) — no observer parameter
        import inspect
        sig = inspect.signature(step)
        param_names = set(sig.parameters.keys())
        assert "observer" not in param_names, (
            "step() must not accept observer parameter — "
            "it is L0 (primitive), not L2 (engine-observable)"
        )

        # step() produces a result (it works), but there's no way to observe it
        result = step(engine_projections, {"value": "one"})
        assert result is not None, "step() must produce a result"

    def test_l2_engine_produces_boundary_events(self, identity_projections):
        """run_engine_pipeline with observer captures step_boundary events.

        This proves L2 execution is observable — the engine emits heartbeat
        events at each iteration boundary.
        """
        observer = []
        run_engine_pipeline(identity_projections, {"value": "one"}, observer=observer)

        # Must have at least one step_boundary event
        step_events = [e for e in observer if e["event_name"] == "step_boundary"]
        assert len(step_events) > 0, (
            "L2 engine must emit step_boundary events. "
            f"Got events: {[e['event_name'] for e in observer]}"
        )

        # Must have exactly one engine_terminal event
        terminal_events = [e for e in observer if e["event_name"] == "engine_terminal"]
        assert len(terminal_events) == 1, (
            f"L2 engine must emit exactly 1 engine_terminal. "
            f"Got {len(terminal_events)}"
        )

        # All events must have required schema fields
        required_fields = {"event_name", "step", "state_hash", "error_code", "substrate", "timestamp"}
        for event in observer:
            missing = required_fields - set(event.keys())
            assert not missing, (
                f"Event missing fields: {missing}. Event: {event}"
            )

    def test_l2_engine_no_hemisphere_events(self, identity_projections):
        """run_engine_pipeline observer output contains only engine-level events.

        No hemisphere-specific event names appear — those require
        run_hemisphere_routing / run_engine_with_routing.
        """
        observer = []
        run_engine_pipeline(identity_projections, {"value": "one"}, observer=observer)

        # All event names must be in the valid engine set
        for event in observer:
            assert event["event_name"] in VALID_ENGINE_EVENT_NAMES, (
                f"Unexpected event type in engine-only execution: "
                f"{event['event_name']}. Valid: {sorted(VALID_ENGINE_EVENT_NAMES)}"
            )

    def test_layer_claim_mismatch_fails_closed(self, identity_projections):
        """L0 and L2 produce detectably different evidence.

        If someone claims L0 execution but actually used L2,
        the presence of observer events betrays the claim.
        This is the falsifiability proof.
        """
        # L0: step() — no observer, returns raw result
        l0_result = step(identity_projections, {"value": "one"})

        # L2: run_engine_pipeline — observer captures events
        observer = []
        l2_result = run_engine_pipeline(
            identity_projections, {"value": "one"}, observer=observer,
        )

        # The evidence distinction: L2 has observer events, L0 cannot
        assert len(observer) > 0, "L2 must produce observer events"

        # L2 terminal shape differs from L0 (L2 adds engine metadata)
        assert isinstance(l2_result, dict), "L2 result must be dict (terminal shape)"
        l2_keys = set(l2_result.keys())
        # L2 terminal has engine-specific keys that L0 step result does not
        engine_keys = {"closure_detected", "exhaustion_detected", "tau_step", "stall", "action"}
        assert engine_keys.issubset(l2_keys), (
            f"L2 terminal must contain engine metadata keys. "
            f"Missing: {engine_keys - l2_keys}"
        )


# ===========================================================================
# Guarded-prefix workload proof binding for execution_layer_truth
# ===========================================================================

class TestGuardedPrefixExecutionLayer:
    """A finite structural-kernel trace is distinct from engine observability."""

    @pytest.mark.l4_expensive
    def test_registered_prefix_progress_and_projection_causality(self, record_property):
        # SPEED_OK: real registered Mu execution plus a necessary-projection control.
        from time import perf_counter

        from rcx_pi.selfhost.step_mu import run_mu_structural
        from tests.l4_gates.test_coinduction_prefix_gate import (
            FIXTURE, SEED_NAME, VECTORS, assert_complete_outcomes, trace_entries,
        )

        projections = load_verified_seed(get_seed_path(SEED_NAME), verify=True)["projections"]
        vector = VECTORS["alternating_three"]
        options = dict(
            max_steps=FIXTURE["max_steps"], kernel_mode="core",
            validation_mode="domain", trace_output=True, reject_nonlinear=True,
        )
        started = perf_counter()
        outcome = run_mu_structural(projections, vector["input"], **options)
        assert_complete_outcomes(vector, [outcome])
        assert outcome["steps"] == 42

        # Observe actual selected projections and their states, not engine events.
        assert set(outcome) == {"result", "trace", "stall", "steps"}
        entries = list(trace_entries(outcome))
        applied = [entry["projection"] for entry in entries
                   if entry["projection"] is not None]
        assert set(applied) <= {projection["id"] for projection in projections}
        assert applied.count("co_prefix.take") == 3
        assert applied.count("co_prefix.guarded") == 3
        assert applied.count("co_prefix.emit") == 3
        assert applied[-1] == "co_prefix.done"
        assert all("event_name" not in entry for entry in entries)
        emitted = [entry["state"]["co_emit"]["payload"] for entry in entries
                   if entry["projection"] == "co_prefix.emit"]
        assert emitted == ["B", "A", "B"]
        result = outcome["result"]["coinduction_prefix_result"]
        assert result["window"]["_co_window"]["finite"] is True
        assert result["tail"]["_co_tail"]["open"] is True

        # Same verified program and request, with only its emission rule removed.
        # Real guarded selection still occurs, but no prefix result can be claimed.
        without_emission = [p for p in projections if p["id"] != "co_prefix.emit"]
        assert len(without_emission) == len(projections) - 1
        control = run_mu_structural(without_emission, vector["input"], **options)
        control_entries = list(trace_entries(control))
        assert control["stall"] is True
        assert 0 < control["steps"] < outcome["steps"] < FIXTURE["max_steps"]
        assert "co_emit" in control["result"]
        assert "coinduction_prefix_result" not in control["result"]
        assert control["result"] != outcome["result"]
        assert any(e["projection"] == "co_prefix.guarded" for e in control_entries)
        assert all(e["projection"] != "co_prefix.emit" for e in control_entries)
        assert not any(e.get("max_steps") for e in control_entries)
        record_property("kernel_elapsed_seconds", perf_counter() - started)
        record_property("domain_steps", outcome["steps"])
        record_property("control_domain_steps", control["steps"])
        # The result retains an open obligation: neither this trace nor its final
        # stall is engine observer evidence, bisimulation or infinite productivity.


# ===========================================================================
# Evaluator-image workload proof binding for execution_layer_truth
# ===========================================================================

class TestFixpointEvaluatorExecutionLayer:
    """The registered evaluator image gives the kernel's result as a finite trace."""

    @pytest.mark.l4_expensive
    def test_registered_evaluator_gives_kernel_result_and_needs_its_fail_rule(self, record_property):
        # SPEED_OK: real registered Mu execution plus a necessary-projection control.
        from time import perf_counter

        from rcx_pi.selfhost.step_mu import run_mu_structural
        from tests.l4_gates.test_fixpoint_evaluator_gate import (
            LIMIT, SEED_NAME, evaluator_input, kernel_result_image, trace_entries,
        )

        projections = load_verified_seed(get_seed_path(SEED_NAME), verify=True)["projections"]
        initial = evaluator_input("P1")
        expected = kernel_result_image("P1")
        started = perf_counter()
        # Default modes: the kernel with the structural bridge, domain validation, trace.
        outcome = run_mu_structural(projections, initial, max_steps=LIMIT)
        assert set(outcome) == {"result", "trace", "stall", "steps"}
        assert outcome["stall"] is True
        assert 0 < outcome["steps"] < LIMIT
        assert outcome["result"] == expected

        # Observe actual selected projections and their states, not engine events.
        entries = trace_entries(outcome)
        applied = [entry["projection"] for entry in entries
                   if entry["projection"] is not None]
        assert set(applied) <= {projection["id"] for projection in projections}
        assert applied.count("fix_eval.kernel.match_fail") == 1
        assert applied[-1] == "fix_eval.kernel.unwrap"
        assert entries[-1]["stall"] is True
        assert entries[-1]["state"] == expected
        assert not any(entry.get("max_steps") for entry in entries)
        assert all("event_name" not in entry for entry in entries)

        # Same verified program and input with only the image of kernel.match_fail
        # removed: the run comes to its own end on the state where that rule applied.
        without_fail = [p for p in projections if p["id"] != "fix_eval.kernel.match_fail"]
        assert len(without_fail) == len(projections) - 1
        control = run_mu_structural(without_fail, initial, max_steps=LIMIT)
        control_entries = trace_entries(control)
        assert control["stall"] is True
        assert 0 < control["steps"] < outcome["steps"] < LIMIT
        assert not any(entry.get("max_steps") for entry in control_entries)
        assert all(e["projection"] != "fix_eval.kernel.match_fail" for e in control_entries)
        assert control["result"] != outcome["result"]
        before_fail = [entry["state"] for entry in entries
                       if entry["projection"] == "fix_eval.kernel.match_fail"]
        assert control["result"] == before_fail[0]
        record_property("kernel_elapsed_seconds", perf_counter() - started)
        record_property("domain_steps", outcome["steps"])
        record_property("control_domain_steps", control["steps"])
        # Finite step-relation evidence only: the outer steps are still made by the
        # host kernel; it is neither a self-run of all its rules nor self-hosting.


# ===========================================================================
# TestD005Stage0Contract — Rule-18 proof binding for execution_layer_truth
# ===========================================================================

class TestD005Stage0Contract:
    """D005 Stage 0 production contract assertions.

    Proves Stage 0 functions are the sole production path (flag removed Wave 4).
    Required by Rule-18 workload_target=execution_layer_truth.
    """

    def test_stage0_functions_exist(self):
        """Stage 0 match/substitute must be importable from eval_seed."""
        from rcx_pi.selfhost.eval_seed import _stage0_match, _stage0_substitute  # ANTICHEAT_OK: contract test
        assert callable(_stage0_match)
        assert callable(_stage0_substitute)

    def test_stage0_sources_use_structural_worklists(self):
        """Stage 0 match/substitute must not retain recursive host traversal."""
        import inspect
        from rcx_pi.selfhost.eval_seed import _stage0_match, _stage0_substitute  # ANTICHEAT_OK: contract test

        py_match = inspect.getsource(_stage0_match)
        py_subst = inspect.getsource(_stage0_substitute)
        assert "@host_recursion" not in py_match
        assert "@host_recursion" not in py_subst
        assert py_match.count("_stage0_match(") == 1
        assert py_subst.count("_stage0_substitute(") == 1
        assert ".append(" not in py_subst

        repo_root = Path(__file__).resolve().parents[2]
        js_source = (repo_root / "host/js/core/bootstrap_core.js").read_text()
        js_stage0 = js_source[
            js_source.index("// Stage 0 micro-kernel"):
            js_source.index("module.exports")
        ]
        js_match = js_source[
            js_source.index("function stage0Match"):
            js_source.index("function stage0Substitute")
        ]
        js_subst = js_source[
            js_source.index("function stage0Substitute"):
            js_source.index("module.exports")
        ]
        assert "@host_recursion" not in js_stage0
        assert js_match.count("stage0Match(") == 1
        assert js_subst.count("stage0Substitute(") == 1

    def test_bootstrap_core_change_selects_pre_commit_carveout_gate(self, tmp_path):
        """Runtime Stage0 JS changes must bind to the bootstrap core carveout gate."""
        commit_mod = load_module(
            "commit_executor_truth_contract",
            REPO_ROOT / "mu" / "tools" / "executors" / "commit_executor.py",
        )
        repo = tmp_path / "repo"
        gate = repo / "tests" / "l4_gates" / "test_bootstrap_core_carveout_gate.py"
        gate.parent.mkdir(parents=True)
        gate.write_text("def test_gate(): pass\n")

        selected = commit_mod._collect_commit_test_files(  # ANTICHEAT_OK: proof-binding gate selection
            repo,
            ["mu/host/js/core/bootstrap_core.js"],
        )

        assert selected == ["tests/l4_gates/test_bootstrap_core_carveout_gate.py"]

    def test_bootstrap_core_change_selects_phase_b_carveout_gate(self):
        """Phase B handoff validation must see the same bootstrap core gate."""
        phase_b_mod = load_module(
            "phase_b_executor_truth_contract",
            REPO_ROOT / "mu" / "tools" / "executors" / "phase_b_executor.py",
        )

        selected = phase_b_mod._select_pytest_gate_files(  # ANTICHEAT_OK: proof-binding gate selection
            ["mu/host/js/core/bootstrap_core.js"],
        )

        assert selected == ["tests/l4_gates/test_bootstrap_core_carveout_gate.py"]

    def test_no_stage0_in_wrapper_functions(self):
        """Forbidden wrappers (step/match/substitute) must not reference
        _STAGE0_ or _stage0_ symbols — proves wrappers untouched.

        Note: step_kernel_mu is excluded because P7-d added structural
        _STAGE0_VM_CUTOVER/_STAGE0_SHADOW_ENABLED references for the
        VM cutover path. Those are architectural, not pilot routing.
        """
        import inspect
        from rcx_pi.selfhost.eval_seed import step, match, substitute

        for func in [step, match, substitute]:
            source = inspect.getsource(func)
            assert "_STAGE0_" not in source, (
                f"{func.__name__} references _STAGE0_ — forbidden wrapper modified"
            )
            assert "_stage0_" not in source, (
                f"{func.__name__} references _stage0_ — forbidden wrapper modified"
            )

    def test_trusted_path_uses_stage0_directly(self):
        """_apply_projection_trusted must call Stage0 directly (flag removed).

        After Wave 4, the trusted path calls _stage0_match/_stage0_substitute
        directly with no conditional routing.
        """
        import inspect
        from rcx_pi.selfhost.eval_seed import _apply_projection_trusted  # ANTICHEAT_OK: contract test
        source = inspect.getsource(_apply_projection_trusted)
        assert "_stage0_match(" in source, (
            "_apply_projection_trusted must call _stage0_match directly"
        )
        assert "_stage0_substitute(" in source, (
            "_apply_projection_trusted must call _stage0_substitute directly"
        )
        assert "_STAGE0_PILOT" not in source, (
            "_apply_projection_trusted must not reference _STAGE0_PILOT (removed Wave 4)"
        )

    def test_canonical_vectors_through_step(self):
        """5 D003 canonical vectors produce correct results through step()."""
        from rcx_pi.selfhost.eval_seed import step

        vectors = [
            ([{"id": "lit", "pattern": "x", "body": "y"}], "x", "y"),
            ([{"id": "var", "pattern": {"var": "a"}, "body": {"var": "a"}}], 42, 42),
            ([{"id": "list", "pattern": [{"var": "a"}, {"var": "b"}], "body": [{"var": "b"}, {"var": "a"}]}], [1, 2], [2, 1]),
            ([{"id": "dict", "pattern": {"k": {"var": "v"}}, "body": {"out": {"var": "v"}}}], {"k": 99}, {"out": 99}),
            ([{"id": "stall", "pattern": "z", "body": "z"}], "no_match", "no_match"),
        ]

        for projections, input_value, expected in vectors:
            result = step(projections, input_value)
            assert result == expected, f"step() failed: {result} != {expected}"


# ===========================================================================
# TestContinuationResumeParity — one program and input in both hosts
# ===========================================================================

class TestContinuationResumeParity:
    """A changed public resume is refused alike by step_kernel_mu and stepKernel."""

    def test_changed_public_resume_refused_and_untouched_run_alike_in_both_hosts(self):
        """The input's value replaced in the state after the first step.

        Python step_kernel_mu and JS stepKernel make the same continuation
        after the first step. Both refuse a public resume of it once the
        input's value inside its state has been replaced, and the untouched
        run has the same result and number of steps in both. Both hosts do so
        on dev already; this keeps the two hosts alike.
        """
        import json
        import subprocess
        from copy import deepcopy

        from rcx_pi.selfhost.step_mu import step_kernel_mu
        from tests.parity.test_coinduction_prefix_parity import JS_KERNEL_SETUP

        projections = [
            {"id": "probe.miss", "pattern": {"x": "other"}, "body": {"x": "unused"}},
            {"id": "probe.apply", "pattern": {"x": {"var": "v"}}, "body": {"y": {"var": "v"}}},
        ]
        initial = {"x": "alpha"}
        py_meta = step_kernel_mu(projections, initial, return_meta=True)
        py_first = step_kernel_mu(projections, initial, return_packet=True)
        assert py_first["kind"] == "continuation"

        changed = deepcopy(py_first["continuation"])
        replaced = 0
        pending = [changed["kernel_state"]]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                entries = list(node.items())
            elif isinstance(node, list):
                entries = list(enumerate(node))
            else:
                continue
            for key, value in entries:
                if value == initial["x"]:
                    node[key] = "beta"
                    replaced += 1
                else:
                    pending.append(value)
        assert replaced >= 1
        with pytest.raises(ValueError) as py_refusal:
            step_kernel_mu(
                projections, initial, return_packet=True, continuation_state=changed,
            )
        assert str(py_refusal.value) == (
            "SECURITY: continuation_state kernel_state is not bound to supplied projections/input"
        )

        script = JS_KERNEL_SETUP + r"""
const { stepKernel } = require('./mu/host/js/engine/kernel');
const request = muCopy(JSON.parse(fs.readFileSync(0, 'utf8')), true, 'resume parity request');
const options = {validationMode: 'domain', maxSteps: 10000, vmConfig};
const meta = stepKernel(kernel, request.input, request.projections, {...options, returnMeta: true});
const first = stepKernel(kernel, request.input, request.projections, {...options, returnPacket: true});
let refusal = null;
try {
  stepKernel(kernel, request.input, request.projections,
             {...options, returnPacket: true, continuationState: request.changed});
} catch (error) {
  refusal = error.message;
}
console.log(JSON.stringify({meta, first, refusal}));
"""
        process = subprocess.run(
            ["node", "-e", script], cwd=REPO_ROOT, text=True, capture_output=True,
            input=json.dumps({"projections": projections, "input": initial, "changed": changed}),
            timeout=60,
        )
        assert process.returncode == 0, process.stderr
        js = json.loads(process.stdout)
        # Both hosts make the same continuation after the first step ...
        assert js["first"] == json.loads(json.dumps(py_first))
        # ... both refuse the public resume in which its input value was replaced ...
        assert js["refusal"] == (
            "SECURITY: continuationState kernel_state is not bound to supplied projections/input"
        )
        # ... and the untouched run has the same result and number of steps in both.
        assert js["meta"] == py_meta
        assert py_meta["output"] == {"y": "alpha"}
        assert py_meta["steps_used"] == 39
