"""
KernelRunResult contract lock tests.

Verifies that step_kernel_mu (Python) and _stepKernelCore (JS) both produce
the canonical KernelRunResult shape with identical fields and semantics.

These tests lock the contract defined in the Canonical Machine Contract
design packet (v3, 2026-03-16).
"""

from __future__ import annotations

import ast
import json
import subprocess
from copy import deepcopy

import pytest

import rcx_pi.selfhost.step_mu as step_mu_mod
from rcx_pi.selfhost.step_mu import step_kernel_mu
from tests.repo_root import REPO_ROOT


# -- KernelRunResult shape contract --

REQUIRED_FIELDS = {"output", "stall", "termination_reason", "steps_used", "max_steps"}
VALID_TERM_REASONS = {
    "projection_applied",
    "kernel_stall",
    "hash_stall",
    "max_steps_exhausted",
    "fuel_exhausted",
}
FUEL_FIELDS = {"fuel_supplied", "fuel_remaining", "fuel_exhausted"}
PACKET_FIELDS = {"kind", "result", "continuation"}
ZERO = {"_num": None}
ONE = {"_num": {"xH": None}}
TWO = {"_num": {"xO": {"xH": None}}}
THREE = {"_num": {"xI": {"xH": None}}}
CONTINUATION_FIELDS = {
    "tag",
    "version",
    "kernel_state",
    "domain_input",
    "projection_cursor",
    "remaining_fuel",
    "fuel_mode",
    "steps_used",
    "watchdog_cap",
    "terminal",
}
TERMINAL_METADATA_FIELDS = {"reached", "reason", "error"}
SHARED_RESULT_FIELDS = (
    "output",
    "stall",
    "termination_reason",
    "steps_used",
    "max_steps",
)
def _shared_kernel_result(meta: dict) -> dict:
    return {field: meta[field] for field in SHARED_RESULT_FIELDS}

def _make_kernel_fuel(count: int):
    fuel = None
    for _ in range(count):
        fuel = {"head": None, "tail": fuel}
    return fuel


def _fuel_remaining_count(fuel) -> int:
    count = 0
    cursor = fuel
    while cursor is not None:
        assert isinstance(cursor, dict), f"fuel cursor must be dict/null, got {type(cursor).__name__}"
        assert set(cursor) == {"head", "tail"}
        count += 1
        cursor = cursor["tail"]
    return count


class TestKernelRunResultPython:
    """Python step_kernel_mu(return_meta=True) must produce KernelRunResult."""

    def test_raw_step_kernel_returns_packet_shape(self):
        """Raw Python kernel-driver call returns terminal-or-continuation packet."""
        packet = step_kernel_mu(
            [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            {"x": ONE},
            max_steps=100,
            return_packet=True,
        )
        assert set(packet.keys()) == PACKET_FIELDS
        assert packet["kind"] in {"terminal", "continuation"}
        if packet["kind"] == "terminal":
            assert packet["continuation"] is None
            assert REQUIRED_FIELDS <= set(packet["result"].keys())
        else:
            assert packet["result"] is None
            continuation = packet["continuation"]
            assert set(continuation.keys()) == CONTINUATION_FIELDS
            assert continuation["tag"] == "kernel_driver_continuation_state"
            assert continuation["version"] == 1
            assert continuation["fuel_mode"] in {"explicit", "omitted_compatibility"}
            assert continuation["remaining_fuel"] is None
            assert set(continuation["terminal"].keys()) == TERMINAL_METADATA_FIELDS
            assert continuation["terminal"] == {"reached": False, "reason": None, "error": None}

    def test_raw_step_kernel_terminal_packet_carries_kernel_run_result(self):
        """Terminal packets carry the existing KernelRunResult unchanged."""
        packet = step_kernel_mu(
            [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            {"x": ONE},
            kernel_fuel=None,
            max_steps=100,
            return_packet=True,
        )
        assert packet["kind"] == "terminal"
        assert packet["continuation"] is None
        assert REQUIRED_FIELDS <= set(packet["result"].keys())
        assert packet["result"]["termination_reason"] == "fuel_exhausted"
        assert packet["result"]["fuel_supplied"] is True

    def test_continuation_resume_rejects_terminal_metadata_claim(self):
        """Continuation packets must not smuggle terminal result metadata."""
        packet = step_kernel_mu(
            [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            {"x": ONE},
            max_steps=100,
            return_packet=True,
        )
        assert packet["kind"] == "continuation"
        forged = deepcopy(packet["continuation"])
        forged["terminal"] = {
            "reached": True,
            "reason": "accepted",
            "error": None,
        }

        with pytest.raises(ValueError, match="terminal metadata"):
            step_kernel_mu(
                [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
                {"x": ONE},
                continuation_state=forged,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_unsupplied_projection_state(self):
        """Continuation resume must not execute projections absent from the call."""
        forged_projection = {
            "pattern": step_mu_mod.normalize_for_match({"x": ONE}),
            "body": step_mu_mod.normalize_for_match({"x": TWO}),
        }
        state = {
            "tag": "kernel_driver_continuation_state",
            "version": 1,
            "kernel_state": {
                "_step": step_mu_mod.normalize_for_match({"ignored": True}),
                "_projs": step_mu_mod.list_to_linked([forged_projection]),
            },
            "domain_input": {"ignored": True},
            "projection_cursor": None,
            "remaining_fuel": None,
            "fuel_mode": "omitted_compatibility",
            "steps_used": 1,
            "watchdog_cap": 100,
            "terminal": {"reached": False, "reason": None, "error": None},
        }

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                [],
                {"ignored": True},
                continuation_state=state,
                return_meta=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_broader_matching_prefix_projection(self):
        """Continuation resume must not skip an earlier matching caller projection."""
        first = {"pattern": {"x": ONE}, "body": {"winner": "first"}}
        second = {"pattern": {"x": ONE}, "body": {"winner": "second"}}
        packet = step_kernel_mu(
            [second],
            {"x": ONE},
            return_packet=True,
            max_steps=100,
        )
        assert packet["kind"] == "continuation"

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                [first, second],
                {"x": ONE},
                continuation_state=packet["continuation"],
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_binds_remaining_cursor_without_hashing_tail(self, monkeypatch):
        """Continuation binding must compare projection cursors without hashing full tails."""
        first = {"pattern": {"x": {"var": "v"}}, "body": {"winner": {"var": "v"}}}
        second = {"pattern": {"x": {"var": "v"}}, "body": {"shadow": {"var": "v"}}}
        projs = [first, second]
        inp = {"x": ONE}
        packet = step_kernel_mu(projs, inp, return_packet=True, max_steps=100)
        assert packet["kind"] == "continuation"
        packet = step_kernel_mu(
            projs,
            inp,
            continuation_state=packet["continuation"],
            return_packet=True,
            max_steps=100,
        )
        assert packet["kind"] == "continuation"
        match_ctx = packet["continuation"]["kernel_state"]["_match_ctx"]
        assert match_ctx["_remaining"] is not None

        real_mu_hash = step_mu_mod.mu_hash

        def guarded_mu_hash(value):
            if isinstance(value, dict) and set(value.keys()) == {"head", "tail"}:
                head = value["head"]
                if isinstance(head, dict) and set(head.keys()) == {"pattern", "body"}:
                    raise AssertionError("projection cursor tail was hashed")
            return real_mu_hash(value)

        monkeypatch.setattr(step_mu_mod, "mu_hash", guarded_mu_hash)
        resumed = step_kernel_mu(
            projs,
            inp,
            continuation_state=packet["continuation"],
            return_packet=True,
            max_steps=100,
        )
        assert resumed["kind"] == "continuation"

    def test_continuation_resume_rejects_forged_later_phase_projection_state(self):
        """Continuation resume must reject later states whose selected projection no longer matches."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        forged = {
            "tag": "kernel_driver_continuation_state",
            "version": 1,
            "kernel_state": {
                "_mode": "match_done",
                "_status": "success",
                "_bindings": None,
                "_match_ctx": {
                    "_input": step_mu_mod.normalize_for_match({"x": ZERO}),
                    "_body": step_mu_mod.normalize_for_match({"x": TWO}),
                    "_remaining": None,
                },
            },
            "domain_input": {"x": ZERO},
            "projection_cursor": None,
            "remaining_fuel": None,
            "fuel_mode": "omitted_compatibility",
            "steps_used": 5,
            "watchdog_cap": 100,
            "terminal": {"reached": False, "reason": None, "error": None},
        }

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                projs,
                {"x": ZERO},
                continuation_state=forged,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_forged_match_no_match_for_matching_projection(self):
        """Continuation resume must reject no_match when the selected projection matches."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        forged = {
            "tag": "kernel_driver_continuation_state",
            "version": 1,
            "kernel_state": {
                "_mode": "match_done",
                "_status": "no_match",
                "_match_ctx": {
                    "_input": step_mu_mod.normalize_for_match({"x": ONE}),
                    "_body": step_mu_mod.normalize_for_match({"x": TWO}),
                    "_remaining": None,
                },
            },
            "domain_input": {"x": ONE},
            "projection_cursor": None,
            "remaining_fuel": None,
            "fuel_mode": "omitted_compatibility",
            "steps_used": 5,
            "watchdog_cap": 100,
            "terminal": {"reached": False, "reason": None, "error": None},
        }

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=forged,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_forged_match_success_precursor(self):
        """Packet mode must not advance a forged match state into success."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        forged = {
            "tag": "kernel_driver_continuation_state",
            "version": 1,
            "kernel_state": {
                "mode": "match",
                "pattern_focus": None,
                "value_focus": None,
                "bindings": None,
                "stack": None,
                "_match_ctx": {
                    "_input": step_mu_mod.normalize_for_match({"x": ZERO}),
                    "_body": step_mu_mod.normalize_for_match({"x": TWO}),
                    "_remaining": None,
                },
            },
            "domain_input": {"x": ZERO},
            "projection_cursor": None,
            "remaining_fuel": None,
            "fuel_mode": "omitted_compatibility",
            "steps_used": 4,
            "watchdog_cap": 100,
            "terminal": {"reached": False, "reason": None, "error": None},
        }

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                projs,
                {"x": ZERO},
                continuation_state=forged,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_forged_subst_done_result(self):
        """Continuation resume must not trust a caller-supplied subst_done result."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        state = {
            "tag": "kernel_driver_continuation_state",
            "version": 1,
            "kernel_state": {
                "_mode": "subst_done",
                "_result": step_mu_mod.normalize_for_match({"x": THREE}),
                "_subst_ctx": {
                    "_input": step_mu_mod.normalize_for_match({"x": ONE}),
                    "_remaining": None,
                },
            },
            "domain_input": {"x": ONE},
            "projection_cursor": None,
            "remaining_fuel": None,
            "fuel_mode": "omitted_compatibility",
            "steps_used": 21,
            "watchdog_cap": 100,
            "terminal": {"reached": False, "reason": None, "error": None},
        }

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=state,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_forged_final_subst_result_focus(self):
        """Continuation resume must bind final subst result focus to the selected body."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        state = {
            "tag": "kernel_driver_continuation_state",
            "version": 1,
            "kernel_state": {
                "mode": "subst",
                "phase": "result",
                "focus": step_mu_mod.normalize_for_match({"x": THREE}),
                "bindings": None,
                "context": None,
                "_subst_ctx": {
                    "_input": step_mu_mod.normalize_for_match({"x": ONE}),
                    "_remaining": None,
                },
            },
            "domain_input": {"x": ONE},
            "projection_cursor": None,
            "remaining_fuel": None,
            "fuel_mode": "omitted_compatibility",
            "steps_used": 7,
            "watchdog_cap": 100,
            "terminal": {"reached": False, "reason": None, "error": None},
        }

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=state,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_watchdog_cap_tampering(self):
        """Continuation watchdog metadata must stay bound to the supplied watchdog."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        packet = step_kernel_mu(projs, {"x": ONE}, max_steps=2, return_packet=True)
        assert packet["kind"] == "continuation"

        forged = deepcopy(packet["continuation"])
        forged["watchdog_cap"] = 100

        with pytest.raises(ValueError, match="watchdog_cap"):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=forged,
                return_packet=True,
                max_steps=2,
            )

    def test_continuation_resume_rejects_boolean_versions(self):
        """Python continuation version fields must reject bools like JS strict equality."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        packet = step_kernel_mu(projs, {"x": ONE}, max_steps=2, return_packet=True)
        assert packet["kind"] == "continuation"
        assert packet["continuation"]["projection_cursor"] is not None

        forged = deepcopy(packet["continuation"])
        forged["version"] = True
        with pytest.raises(ValueError, match="version mismatch"):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=forged,
                return_packet=True,
                max_steps=2,
            )

        forged = deepcopy(packet["continuation"])
        forged["projection_cursor"]["version"] = True
        with pytest.raises(ValueError, match="version mismatch"):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=forged,
                return_packet=True,
                max_steps=2,
            )

    def test_continuation_resume_rejects_primitive_kernel_state_with_projection_cursor(self):
        """Python continuation resume rejects scalar kernel_state values carrying cursor authority."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        packet = step_kernel_mu(projs, {"x": ONE}, max_steps=100, return_packet=True)
        assert packet["kind"] == "continuation"

        forged = deepcopy(packet["continuation"])
        forged["kernel_state"] = "forged_non_state"

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=forged,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_allows_cursorless_primitive_hash_stall_state(self):
        """Python cursorless scalar continuation states preserve defensive hash_stall."""
        projs = [{"pattern": "a", "body": "b"}]
        sentinel = "hash_stall_sentinel"
        packet = step_kernel_mu(projs, "a", max_steps=100, return_packet=True)
        assert packet["kind"] == "continuation"
        continuation = deepcopy(packet["continuation"])
        continuation["kernel_state"] = sentinel
        continuation["projection_cursor"] = None

        terminal = step_kernel_mu(
            projs,
            "a",
            continuation_state=continuation,
            return_packet=True,
            max_steps=100,
        )

        assert terminal["kind"] == "terminal"
        assert terminal["result"]["termination_reason"] == "hash_stall"
        assert terminal["result"]["output"] == "a"
        assert terminal["result"]["steps_used"] == 2

    @pytest.mark.parametrize("kernel_state", [{"foo": "bar"}, {"_mode": "bogus"}])
    def test_continuation_resume_rejects_unknown_kernel_state_shape(self, kernel_state):
        """Python continuation resume rejects object states that are not emitted kernel shapes."""
        state = {
            "tag": "kernel_driver_continuation_state",
            "version": 1,
            "kernel_state": kernel_state,
            "domain_input": {"x": ONE},
            "projection_cursor": None,
            "remaining_fuel": None,
            "fuel_mode": "omitted_compatibility",
            "steps_used": 2,
            "watchdog_cap": 100,
            "terminal": {"reached": False, "reason": None, "error": None},
        }

        with pytest.raises(ValueError, match="kernel_state"):
            step_kernel_mu(
                [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
                {"x": ONE},
                continuation_state=state,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_steps_used_cursor_tampering(self):
        """Python continuation resume rejects steps_used values not bound to the cursor."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        packet = step_kernel_mu(projs, {"x": ONE}, max_steps=100, return_packet=True)
        assert packet["kind"] == "continuation"

        forged = deepcopy(packet["continuation"])
        forged["steps_used"] = 100

        with pytest.raises(ValueError, match="steps_used"):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=forged,
                return_packet=True,
                max_steps=100,
            )

    def test_continuation_resume_rejects_steps_used_null_cursor_tampering(self):
        """Python continuation resume rejects cursorless steps_used tampering."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        packet = step_kernel_mu(projs, {"x": ONE}, max_steps=100, return_packet=True)
        assert packet["kind"] == "continuation"
        packet = step_kernel_mu(
            projs,
            {"x": ONE},
            continuation_state=packet["continuation"],
            return_packet=True,
            max_steps=100,
        )
        assert packet["kind"] == "continuation"
        assert packet["continuation"]["projection_cursor"] is None
        assert packet["continuation"]["steps_used"] == 2

        for forged_steps_used in (0, 1, 100):
            forged = deepcopy(packet["continuation"])
            forged["steps_used"] = forged_steps_used
            with pytest.raises(ValueError, match="steps_used"):
                step_kernel_mu(
                    projs,
                    {"x": ONE},
                    continuation_state=forged,
                    return_packet=True,
                    max_steps=100,
                )

    def test_continuation_resume_rejects_subst_null_bindings_when_required(self):
        """Python continuation resume rejects null subst bindings for a bound projection."""
        projs = [{"pattern": {"x": {"var": "v"}}, "body": {"y": {"var": "v"}}}]
        packet = step_kernel_mu(projs, {"x": ONE}, max_steps=100, return_packet=True)
        for _ in range(40):
            assert packet["kind"] == "continuation"
            kernel_state = packet["continuation"]["kernel_state"]
            if isinstance(kernel_state, dict) and "subst" in kernel_state:
                forged = deepcopy(packet["continuation"])
                forged["kernel_state"]["subst"]["bindings"] = None
                with pytest.raises(ValueError, match="kernel_state"):
                    step_kernel_mu(
                        projs,
                        {"x": ONE},
                        continuation_state=forged,
                        return_packet=True,
                        max_steps=100,
                    )
                break
            packet = step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=packet["continuation"],
                return_packet=True,
                max_steps=100,
            )
        else:
            raise AssertionError("expected subst continuation state")

    @pytest.mark.parametrize(
        ("case_name", "expected_error"),
        [
            ("null_match_ctx", "_match_ctx"),
            ("null_match_request", "match request"),
            ("null_subst_ctx", "_subst_ctx"),
            ("null_subst_request", "subst request"),
            ("missing_bindings", "binding cursor"),
        ],
    )
    def test_continuation_resume_rejects_malformed_phase_fields(self, case_name, expected_error):
        """Python continuation resume rejects supplied null/missing phase fields like JS."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        state = {
            "tag": "kernel_driver_continuation_state",
            "version": 1,
            "kernel_state": {
                "_mode": "match_done",
                "_status": "success",
                "_bindings": None,
                "_match_ctx": {
                    "_input": step_mu_mod.normalize_for_match({"x": ONE}),
                    "_body": step_mu_mod.normalize_for_match({"x": TWO}),
                    "_remaining": None,
                },
                "_subst_ctx": {
                    "_input": step_mu_mod.normalize_for_match({"x": ONE}),
                    "_remaining": None,
                },
            },
            "domain_input": {"x": ONE},
            "projection_cursor": None,
            "remaining_fuel": None,
            "fuel_mode": "omitted_compatibility",
            "steps_used": 5,
            "watchdog_cap": 100,
            "terminal": {"reached": False, "reason": None, "error": None},
        }
        kernel_state = state["kernel_state"]
        if case_name == "null_match_ctx":
            kernel_state["_match_ctx"] = None
        elif case_name == "null_match_request":
            kernel_state["match"] = None
        elif case_name == "null_subst_ctx":
            kernel_state["_subst_ctx"] = None
        elif case_name == "null_subst_request":
            kernel_state["subst"] = None
        elif case_name == "missing_bindings":
            del kernel_state["_bindings"]
        else:  # pragma: no cover - parametrization guard
            raise AssertionError(case_name)

        with pytest.raises((TypeError, ValueError), match=expected_error):
            step_kernel_mu(
                projs,
                {"x": ONE},
                continuation_state=state,
                return_packet=True,
                max_steps=100,
            )

    def test_projection_applied_shape(self):
        """Successful projection produces all required fields."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        meta = step_kernel_mu(projs, {"x": ONE}, return_meta=True)
        assert isinstance(meta, dict)
        assert REQUIRED_FIELDS <= set(meta.keys()), f"Missing fields: {REQUIRED_FIELDS - set(meta.keys())}"
        assert meta["termination_reason"] in VALID_TERM_REASONS
        assert meta["termination_reason"] == "projection_applied"
        assert meta["stall"] is False
        assert meta["output"] == {"x": TWO}

    def test_kernel_stall_shape(self):
        """No matching projection produces kernel_stall with undefined_motif."""
        meta = step_kernel_mu([], {"x": ONE}, return_meta=True)
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "kernel_stall"
        assert meta["stall"] is True
        assert "undefined_motif" in meta, "kernel_stall must include undefined_motif"
        assert meta["undefined_motif"]["_undefined"] is True

    def test_stall_shape(self):
        """Stall (kernel_stall or hash_stall) produces stall=True with required fields."""
        # No projections -> kernel_stall (no projection matches)
        meta = step_kernel_mu([], {"x": ONE}, return_meta=True)
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] in ("hash_stall", "kernel_stall")
        assert meta["stall"] is True

    def test_max_steps_exhausted_shape(self):
        """Oscillating projection with low max_steps produces max_steps_exhausted."""
        projs = [
            {"pattern": {"s": "a"}, "body": {"s": "b"}},
            {"pattern": {"s": "b"}, "body": {"s": "a"}},
        ]
        meta = step_kernel_mu(projs, {"s": "a"}, return_meta=True, max_steps=4)
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "max_steps_exhausted"
        assert meta["stall"] is True, "NB4 fix: max_steps must have stall=True"
        assert meta["steps_used"] == 4
        assert FUEL_FIELDS.isdisjoint(meta), (
            "omitted kernel_fuel compatibility must not expose internal fuel metadata"
        )

    def test_no_fuel_compatibility_does_not_build_max_steps_fuel(self, monkeypatch):
        """Omitted kernel_fuel must not turn max_steps into a host-sized fuel list."""
        lengths = []
        original = step_mu_mod.list_to_linked

        def spy_list_to_linked(items):
            lengths.append(len(items))
            return original(items)

        monkeypatch.setattr(step_mu_mod, "list_to_linked", spy_list_to_linked)
        max_steps = 4
        meta = step_kernel_mu(
            [
                {"pattern": {"s": "a"}, "body": {"s": "b"}},
                {"pattern": {"s": "b"}, "body": {"s": "a"}},
            ],
            {"s": "a"},
            return_meta=True,
            max_steps=max_steps,
        )

        assert meta["termination_reason"] == "max_steps_exhausted"
        assert meta["steps_used"] == max_steps
        assert max_steps + 1 not in lengths, lengths

    def test_no_fuel_compatibility_reuses_prepared_normalization(self, monkeypatch):
        """Public omitted-fuel compatibility must not normalize once per continuation."""
        counts = {"normalize_projection": 0, "normalize_for_match": 0}
        real_normalize_projection = step_mu_mod.normalize_projection
        real_normalize_for_match = step_mu_mod.normalize_for_match

        def counting_normalize_projection(value):
            counts["normalize_projection"] += 1
            return real_normalize_projection(value)

        def counting_normalize_for_match(value):
            counts["normalize_for_match"] += 1
            return real_normalize_for_match(value)

        monkeypatch.setattr(step_mu_mod, "normalize_projection", counting_normalize_projection)
        monkeypatch.setattr(step_mu_mod, "normalize_for_match", counting_normalize_for_match)

        meta = step_kernel_mu(
            [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            {"x": ONE},
            return_meta=True,
            max_steps=100,
        )

        assert meta["termination_reason"] == "projection_applied"
        assert meta["output"] == {"x": TWO}
        assert counts["normalize_projection"] == 1
        assert counts["normalize_for_match"] <= 4

    def test_direct_packet_resume_keeps_public_boundary_normalization(self, monkeypatch):
        """External return_packet resume still enters the public resume boundary."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        packet = step_kernel_mu(projs, {"x": ONE}, return_packet=True, max_steps=100)
        assert packet["kind"] == "continuation"

        counts = {"normalize_projection": 0}
        real_normalize_projection = step_mu_mod.normalize_projection

        def counting_normalize_projection(value):
            counts["normalize_projection"] += 1
            return real_normalize_projection(value)

        monkeypatch.setattr(step_mu_mod, "normalize_projection", counting_normalize_projection)
        resumed = step_kernel_mu(
            projs,
            {"x": ONE},
            continuation_state=packet["continuation"],
            return_packet=True,
            max_steps=100,
        )

        assert resumed["kind"] == "continuation"
        assert counts["normalize_projection"] == 1

    def test_kernel_fuel_zero_exhausts_before_attempting_step(self):
        """Python kernel fuel uses explicit empty Mu fuel as execution authority."""
        meta = step_kernel_mu(
            [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            {"x": ONE},
            return_meta=True,
            max_steps=100,
            kernel_fuel=None,
        )
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "fuel_exhausted"
        assert meta["stall"] is True
        assert meta["output"] == {"x": ONE}
        assert meta["steps_used"] == 0
        assert meta["max_steps"] == 100
        assert meta["fuel_supplied"] is True
        assert meta["fuel_remaining"] is None
        assert meta["fuel_exhausted"] is True

    def test_kernel_fuel_exhaustion_is_authority_not_max_steps(self):
        """Python Mu fuel exhaustion terminates before the numeric watchdog cap."""
        projs = [
            {"pattern": {"s": "a"}, "body": {"s": "b"}},
            {"pattern": {"s": "b"}, "body": {"s": "a"}},
        ]
        fuel_count = 4
        meta = step_kernel_mu(
            projs,
            {"s": "a"},
            return_meta=True,
            max_steps=100,
            kernel_fuel=_make_kernel_fuel(fuel_count),
        )
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "fuel_exhausted"
        assert meta["stall"] is True
        assert meta["steps_used"] == fuel_count
        assert meta["max_steps"] == 100
        assert meta["fuel_supplied"] is True
        assert meta["fuel_remaining"] is None
        assert meta["fuel_exhausted"] is True

    def test_kernel_fuel_numeric_watchdog_reports_remaining_fuel(self):
        """Python numeric cap is a watchdog when Mu fuel still remains."""
        projs = [
            {"pattern": {"s": "a"}, "body": {"s": "b"}},
            {"pattern": {"s": "b"}, "body": {"s": "a"}},
        ]
        max_steps = 3
        fuel_count = 5
        meta = step_kernel_mu(
            projs,
            {"s": "a"},
            return_meta=True,
            max_steps=max_steps,
            kernel_fuel=_make_kernel_fuel(fuel_count),
        )
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "max_steps_exhausted"
        assert meta["stall"] is True
        assert meta["steps_used"] == max_steps
        assert meta["max_steps"] == max_steps
        assert meta["fuel_supplied"] is True
        assert meta["fuel_exhausted"] is False
        assert _fuel_remaining_count(meta["fuel_remaining"]) == fuel_count - max_steps

    @pytest.mark.parametrize(
        "bad_max_steps",
        [
            pytest.param(float("nan"), id="nan"),
            pytest.param(float("inf"), id="positive-infinity"),
            pytest.param(float("-inf"), id="negative-infinity"),
        ],
    )
    def test_kernel_watchdog_rejects_non_finite_max_steps(self, bad_max_steps):
        """Python rejects non-finite watchdog values before the fuel driver can run."""
        with pytest.raises(ValueError, match="max_steps"):
            step_kernel_mu(
                [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
                {"x": ONE},
                return_meta=True,
                max_steps=bad_max_steps,
                kernel_fuel=_make_kernel_fuel(2),
            )

    def test_python_watchdog_guard_does_not_add_math_host_capability(self):
        """The watchdog guard must not import math into the runtime kernel."""
        step_mu_path = REPO_ROOT / "mu" / "host" / "python" / "rcx_pi" / "selfhost" / "step_mu.py"
        tree = ast.parse(step_mu_path.read_text(), filename=str(step_mu_path))
        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split(".", 1)[0])
        assert "math" not in imported_modules

    def test_kernel_fuel_success_reports_remaining_mu_fuel(self):
        """Python successful projection returns remaining Mu fuel."""
        fuel_count = 80
        meta = step_kernel_mu(
            [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            {"x": ONE},
            return_meta=True,
            max_steps=100,
            kernel_fuel=_make_kernel_fuel(fuel_count),
        )
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "projection_applied"
        assert meta["stall"] is False
        assert meta["output"] == {"x": TWO}
        assert meta["fuel_supplied"] is True
        assert meta["fuel_exhausted"] is False
        assert 0 < meta["steps_used"] < fuel_count
        assert _fuel_remaining_count(meta["fuel_remaining"]) == fuel_count - meta["steps_used"]

    @pytest.mark.parametrize(
        "kernel_fuel",
        [
            [],
            {"head": None, "tail": 0},
            {"head": None, "tail": None, "extra": None},
        ],
    )
    def test_kernel_fuel_rejects_non_linked_mu_data(self, kernel_fuel):
        """Python kernel fuel fails closed when consumed fuel is not head/tail linked-list data."""
        projs = [
            {"pattern": {"s": "a"}, "body": {"s": "b"}},
            {"pattern": {"s": "b"}, "body": {"s": "a"}},
        ]
        with pytest.raises(TypeError, match="kernel_fuel"):
            step_kernel_mu(
                projs,
                {"s": "a"},
                return_meta=True,
                max_steps=4,
                kernel_fuel=kernel_fuel,
            )

    def test_kernel_fuel_rejects_malformed_tail_before_returning_remaining(self):
        """Python validates the full fuel list before returning remaining fuel."""
        with pytest.raises(TypeError, match="kernel_fuel"):
            step_kernel_mu(
                [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
                {"x": ONE},
                return_meta=True,
                max_steps=100,
                kernel_fuel={"head": None, "tail": 0},
            )

    def test_undefined_motif_only_on_kernel_stall(self):
        """undefined_motif must NOT be present on non-kernel_stall results."""
        # projection_applied
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        meta = step_kernel_mu(projs, {"x": ONE}, return_meta=True)
        assert "undefined_motif" not in meta, "undefined_motif must not appear on projection_applied"

        # max_steps_exhausted
        projs2 = [
            {"pattern": {"s": "a"}, "body": {"s": "b"}},
            {"pattern": {"s": "b"}, "body": {"s": "a"}},
        ]
        meta2 = step_kernel_mu(projs2, {"s": "a"}, return_meta=True, max_steps=4)
        assert "undefined_motif" not in meta2, "undefined_motif must not appear on max_steps_exhausted"

    def test_return_meta_false_returns_bare_output(self):
        """return_meta=False returns bare Mu value, not KernelRunResult dict."""
        projs = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        result = step_kernel_mu(projs, {"x": ONE}, return_meta=False)
        assert result == {"x": TWO}
        assert not isinstance(result, dict) or "termination_reason" not in result


@pytest.mark.slow
def test_coinduction_continuation_substitution_replay():
    # SPEED_OK: replay the actual malformed-machine vector's kernel continuation.
    from rcx_pi.selfhost.seed_integrity import get_seed_path, load_verified_seed
    from tests.l4_gates.test_coinduction_prefix_gate import (
        VECTORS, assert_complete_outcomes, run_python, trace_entries,
    )
    from tests.parity.test_coinduction_prefix_parity import JS_KERNEL_SETUP

    outcomes, _ = run_python("malformed_machine_tail")
    assert_complete_outcomes(VECTORS["malformed_machine_tail"], outcomes)
    # Select a real reduction from the causal trace, not a fabricated machine.
    entry = next(e for e in trace_entries(outcomes[0])
                 if e["projection"] == "co_prefix.position_end")
    seed = load_verified_seed(get_seed_path("coinduction_prefix.v1.json"), verify=True)
    projection = next(p for p in seed["projections"] if p["id"] == entry["projection"])
    initial = entry["state"]
    options = {"kernel_mode": "core", "validation_mode": "domain",
               "return_packet": True, "max_steps": 10000}
    packet = step_kernel_mu([projection], initial, **options)
    for _ in range(1000):
        assert packet["kind"] == "continuation"
        continuation = packet["continuation"]
        if "subst" in continuation["kernel_state"]:
            break
        packet = step_kernel_mu([projection], initial, continuation_state=continuation, **options)
    else:
        pytest.fail("real kernel never reached substitution replay")

    resumed = step_kernel_mu([projection], initial, continuation_state=continuation, **options)
    changed_input = deepcopy(initial)
    changed_input["co_position"]["context"]["machine"]["rest"] = None
    changed_projection = {**projection, "body": {"forged": True}}
    for candidate_input, candidate_projection in (
        (changed_input, projection), (initial, changed_projection),
    ):
        with pytest.raises(ValueError, match="SECURITY"):
            step_kernel_mu([candidate_projection], candidate_input,
                           continuation_state=continuation, **options)

    script = JS_KERNEL_SETUP + r"""
const { stepKernel } = require('./mu/host/js/engine/kernel');
const { stage0VmRun } = require('./mu/host/js/core/stage0_vm');
const request = muCopy(JSON.parse(fs.readFileSync(0, 'utf8')), true, 'replay regression');
// The public VM independently measures this actual substitution workload.
const replay = stage0VmRun(vmConfig.substBundle, request.continuation.kernel_state, 1000);
const options = {continuationState: request.continuation, returnPacket: true,
                 maxSteps: 10000, validationMode: 'domain', vmConfig};
const resumed = stepKernel(kernel, request.input, [request.projection], options);
const rejected = [];
for (const [input, projection] of [
  [request.changed_input, request.projection],
  [request.input, request.changed_projection],
]) {
  try {
    stepKernel(kernel, input, [projection], options);
    rejected.push(null);
  } catch (error) {
    rejected.push(error.message);
  }
}
console.log(JSON.stringify({resumed, replay_steps: replay.steps.length, rejected}));
"""
    process = subprocess.run(
        ["node", "-e", script], cwd=REPO_ROOT, text=True, capture_output=True,
        input=json.dumps({"input": initial, "projection": projection,
                          "continuation": continuation, "changed_input": changed_input,
                          "changed_projection": changed_projection}), timeout=60,
    )
    assert process.returncode == 0, process.stderr
    actual = json.loads(process.stdout)
    assert 100 < actual["replay_steps"] < 1000
    assert actual["resumed"] == resumed
    assert all(error and "SECURITY" in error for error in actual["rejected"])


@pytest.mark.slow
def test_internal_domain_continuations_do_not_replay_external_binding(record_property):
    # SPEED_OK: count real continuation replays without a long vector timeout.
    from rcx_pi.selfhost.step_mu import run_mu_structural
    from tests.parity.test_coinduction_prefix_parity import JS_KERNEL_SETUP

    projections = [
        {"id": "probe.miss", "pattern": {"x": "other"}, "body": {"x": "unused"}},
        {"id": "probe.apply", "pattern": {"x": "start"}, "body": {"x": "done"}},
    ]
    initial = {"x": "start"}
    expected = run_mu_structural(
        projections, initial, max_steps=4, kernel_mode="core",
        validation_mode="domain", trace_output=True, reject_nonlinear=True,
    )
    script = JS_KERNEL_SETUP + r"""
// Instrument only counters in a disposable module; run the unchanged kernel
// branches, VM bundles and public exports. No replacement evaluator or proof.
const Module = require('module');
const kernelPath = require.resolve('./mu/host/js/engine/kernel');
let source = fs.readFileSync(kernelPath, 'utf8');
const resumeAnchor = 'const kernelState = continuationState.kernel_state;';
const replayAnchor = 'const projectionHashes = new Set();';
assert.strictEqual(source.split(resumeAnchor).length, 2);
assert.strictEqual(source.split(replayAnchor).length, 2);
globalThis.prefixReplayProbe = {internalResumes: 0, internalReplays: 0, externalReplays: 0};
source = source.replace(resumeAnchor, `
  if (useDomainValidation && trustedContinuationProof) {
    globalThis.prefixReplayProbe.internalResumes++;
  }
  ${resumeAnchor}`);
source = source.replace(replayAnchor, `
  globalThis.prefixReplayProbe[trustedContinuationProof ? 'internalReplays' : 'externalReplays']++;
  ${replayAnchor}`);
const instrumented = new Module(kernelPath, module);
instrumented.filename = kernelPath;
instrumented.paths = module.paths;
instrumented._compile(source, kernelPath);
assert.deepStrictEqual(Object.keys(instrumented.exports).sort(),
                       Object.keys(require(kernelPath)).sort());
const request = muCopy(JSON.parse(fs.readFileSync(0, 'utf8')), true, 'replay probe');
const outcome = instrumented.exports.runStructural(
  kernel, request.projections, request.input, 4, vmConfig);
const afterTrace = {...globalThis.prefixReplayProbe};
const options = {validationMode: 'domain', vmConfig, maxSteps: 10000};
const meta = instrumented.exports.stepKernel(
  kernel, request.input, request.projections, {...options, returnMeta: true});
const afterCompatibility = {...globalThis.prefixReplayProbe};
const packet = instrumented.exports.stepKernel(
  kernel, request.input, request.projections, {...options, returnPacket: true});
assert.strictEqual(packet.kind, 'continuation');
assert.deepStrictEqual(Object.keys(packet).sort(), ['continuation', 'kind', 'result']);
instrumented.exports.stepKernel(kernel, request.input, request.projections,
  {...options, returnPacket: true, continuationState: packet.continuation});
const afterExternal = {...globalThis.prefixReplayProbe};
// A structurally valid custom bundle with unchanged executable behavior keeps
// full replay. Content trust is recomputed, never accepted from the caller.
const customConfig = {...vmConfig, domainContinuationSafe: true,
  matchBundle: {...vmConfig.matchBundle, note: 'noncanonical replay control'}};
const customMeta = instrumented.exports.stepKernel(
  kernel, request.input, request.projections,
  {...options, vmConfig: customConfig, returnMeta: true});
console.log(JSON.stringify({outcome, meta, afterTrace, afterCompatibility,
                           afterExternal, customMeta,
                           afterCustom: globalThis.prefixReplayProbe}));
"""
    process = subprocess.run(
        ["node", "-e", script], cwd=REPO_ROOT, text=True, capture_output=True,
        input=json.dumps({"input": initial, "projections": projections}), timeout=60,
    )
    assert process.returncode == 0, process.stderr
    actual = json.loads(process.stdout)
    assert actual["outcome"] == expected
    assert actual["meta"]["output"] == {"x": "done"}
    assert actual["meta"]["termination_reason"] == "projection_applied"
    trace_counts = actual["afterTrace"]
    compatibility_counts = actual["afterCompatibility"]
    external_counts = actual["afterExternal"]
    assert trace_counts["internalResumes"] > 0
    assert compatibility_counts["internalResumes"] > trace_counts["internalResumes"]
    assert external_counts["externalReplays"] == 1
    assert compatibility_counts["externalReplays"] == 0
    record_property("continuation_replay_counts", actual)
    assert external_counts["internalReplays"] == 0, external_counts
    assert actual["customMeta"] == actual["meta"]
    assert actual["afterCustom"]["internalReplays"] > 0
    assert actual["afterCustom"]["externalReplays"] == external_counts["externalReplays"]


class TestKernelRunResultJS:
    """JS stepKernel via --json-api (live seeded kernel) must produce KernelRunResult."""

    def test_algorithm_runtime_validation_does_not_use_host_cache_metadata(self):
        """Algorithm-runtime validation authority must be derived each transition."""
        source = (REPO_ROOT / "mu/host/js/engine/kernel.js").read_text(encoding="utf-8")

        assert "new WeakMap" not in source
        assert "new WeakSet" not in source
        assert "runtimeValidationCache" not in source
        assert "RUNTIME_VALIDATION_CACHE_METADATA" not in source

    def test_js_return_packet_exposes_only_mu_continuation_fields(self):
        """Internal continuation proof must not become public packet data."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const packet = stepKernel(
  [],
  trust({ x: 'one' }),
  [{ pattern: trust({ x: 'one' }), body: trust({ x: 'two' }) }],
  { returnPacket: true, maxSteps: 1 }
);
console.log(JSON.stringify(Object.keys(packet).sort()));
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        assert json.loads(result.stdout.strip()) == ["continuation", "kind", "result"]

    def _run_json_api_response(self, payload: dict) -> dict:
        """Run JS via eval_step.js --json-api with real seed loading."""
        result = subprocess.run(
            ["node", "mu/host/js/eval_step.js", "--json-api", json.dumps(payload)],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS error: {result.stderr}"
        # Extract JSON_API_RESPONSE from stdout (self-tests print first)
        stdout = result.stdout
        marker = "JSON_API_RESPONSE:"
        idx = stdout.find(marker)
        assert idx >= 0, f"No JSON_API_RESPONSE in output: {stdout[-200:]}"
        json_str = stdout[idx + len(marker):]
        return json.loads(json_str.strip())

    def _run_json_api(self, payload: dict) -> dict:
        resp = self._run_json_api_response(payload)
        assert resp.get("success"), f"JS API error: {resp.get('error', 'unknown')}"
        return resp["result"]

    def _run_direct_step_kernel_with_max_steps(self, max_steps_expr: str) -> dict:
        script = f"""
const {{ stepKernel }} = require('./mu/host/js/engine/kernel');
try {{
  stepKernel(
    [],
    {{ x: 1 }},
    [{{ pattern: {{ x: 1 }}, body: {{ x: 2 }} }}],
    {{
      returnMeta: true,
      maxSteps: {max_steps_expr},
      kernelFuel: {{ head: null, tail: {{ head: null, tail: null }} }},
    }}
  );
  console.log(JSON.stringify({{ success: true }}));
}} catch (e) {{
  console.log(JSON.stringify({{
    success: false,
    error_code: e.error_code || null,
    error: e.message,
  }}));
}}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        return json.loads(result.stdout.strip())

    def test_direct_step_kernel_rejects_unsupplied_projection_continuation(self):
        """JS continuation resume rejects embedded projections absent from the call."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize, listToLinked } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const forgedProjection = muContainers.record([
  ['pattern', normalize(trust({ x: 'one' }))],
  ['body', normalize(trust({ x: 'two' }))],
]);
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_step', normalize(trust({ ignored: true }))],
    ['_projs', listToLinked([forgedProjection])],
  ])],
  ['domain_input', trust({ ignored: true })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 1],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ ignored: true }),
    [],
    { continuationState: state, returnMeta: true, maxSteps: 100 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_rejects_terminal_metadata_claim(self):
        """JS continuation resume rejects terminal metadata on continuation data."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize, listToLinked } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const projection = muContainers.record([
  ['pattern', normalize(trust({ x: 'one' }))],
  ['body', normalize(trust({ x: 'two' }))],
]);
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_step', normalize(trust({ x: 'one' }))],
    ['_projs', listToLinked([projection])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 1],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', true],
    ['reason', 'accepted'],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [trust({ pattern: { x: 'one' }, body: { x: 'two' } })],
    { continuationState: state, returnMeta: true, maxSteps: 100 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "terminal metadata" in payload["error"]

    def test_direct_step_kernel_rejects_broader_matching_prefix_projection(self):
        """JS continuation resume must not skip an earlier matching caller projection."""
        script = """
const fs = require('fs');
const path = require('path');
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const stage0Vm = require('./mu/host/js/core/stage0_vm');
const {
  getSeedSubdir,
  loadVerifiedSeedImage,
  SEED_IMAGE_VERIFICATION_MODES,
} = require('./mu/host/js/core/seed_loader');
const muRoot = path.join(process.cwd(), 'mu');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const kernel = loadVerifiedSeedImage(
  'kernel.v1.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('kernel.v1.json'), 'kernel.v1.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const matchSeed = loadVerifiedSeedImage(
  'match.v2.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('match.v2.json'), 'match.v2.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const substSeed = loadVerifiedSeedImage(
  'subst.v2.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('subst.v2.json'), 'subst.v2.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const compiledDir = path.join(muRoot, 'stage0', 'compiled');
const kernelBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'kernel_v1.compiled.v1.json'), 'utf8'));
const matchBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'match_v2.compiled.v1.json'), 'utf8'));
const substBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'subst_v2.compiled.v1.json'), 'utf8'));
stage0Vm.validateBundle(kernelBundle);
stage0Vm.validateBundle(matchBundle);
stage0Vm.validateBundle(substBundle);
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const vmConfig = { kernelBundle, bridgeBundle: null, matchBundle, substBundle };
const first = trust({ pattern: { x: 'one' }, body: { winner: 'first' } });
const second = trust({ pattern: { x: 'one' }, body: { winner: 'second' } });
const input = trust({ x: 'one' });
let packet = stepKernel(
  allProjections,
  input,
  [second],
  { returnPacket: true, maxSteps: 100, vmConfig }
);
try {
  stepKernel(
    allProjections,
    input,
    [first, second],
    { continuationState: packet.continuation, returnPacket: true, maxSteps: 100, vmConfig }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_matching_prefix_projection(self):
        """JS algorithm_runtime continuation resume must not skip the first matching projection."""
        script = """
const fs = require('fs');
const path = require('path');
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const {
  getSeedSubdir,
  loadVerifiedSeedImage,
  SEED_IMAGE_VERIFICATION_MODES,
} = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const kernel = seed('kernel.v1.json');
const matchSeed = seed('match.v2.json');
const substSeed = seed('subst.v2.json');
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const input = trust({ x: 'one' });
const first = trust({ pattern: { x: 'one' }, body: { winner: 'first' } });
const second = trust({ pattern: { x: 'one' }, body: { winner: 'second' } });
let packet = stepKernel(
  allProjections,
  input,
  [second],
  { returnPacket: true, maxSteps: 100, validationMode: 'algorithm_runtime' }
);
for (let i = 0; i < 30 && packet.kind === 'continuation'; i++) {
  const kernelState = packet.continuation.kernel_state;
  if (kernelState &&
      typeof kernelState === 'object' &&
      kernelState._mode === 'match_done' &&
      kernelState._status === 'success') {
    break;
  }
  packet = stepKernel(
    allProjections,
    input,
    [second],
    {
      continuationState: packet.continuation,
      returnPacket: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
}
try {
  stepKernel(
    allProjections,
    input,
    [first, second],
    {
      continuationState: packet.continuation,
      returnPacket: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_matching_prefix_cursor(self):
        """JS algorithm_runtime resume must reject a kernel cursor behind a new matching prefix."""
        script = """
const fs = require('fs');
const path = require('path');
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const {
  getSeedSubdir,
  loadVerifiedSeedImage,
  SEED_IMAGE_VERIFICATION_MODES,
} = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const kernel = seed('kernel.v1.json');
const matchSeed = seed('match.v2.json');
const substSeed = seed('subst.v2.json');
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const input = trust({ x: 'one' });
const first = trust({ pattern: { x: 'one' }, body: { winner: 'first' } });
const second = trust({ pattern: { x: 'one' }, body: { winner: 'second' } });
const packet = stepKernel(
  allProjections,
  input,
  [second],
  { returnPacket: true, maxSteps: 100, validationMode: 'algorithm_runtime' }
);
try {
  stepKernel(
    allProjections,
    input,
    [first, second],
    {
      continuationState: packet.continuation,
      returnPacket: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_forged_kernel_try_input(self):
        """JS algorithm_runtime resume binds kernel try _input to the supplied domain input."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize, normalizeProjection, listToLinked } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const projection = trust({ pattern: { x: 'one' }, body: { accepted: true } });
const normalizedProjection = normalizeProjection(projection);
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_mode', 'kernel'],
    ['_phase', 'try'],
    ['_input', normalize(trust({ x: 'forged' }))],
    ['_remaining', listToLinked([normalizedProjection])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', muContainers.record([
    ['tag', 'kernel_projection_cursor'],
    ['version', 1],
    ['position', 1],
    ['exhausted', false],
  ])],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 1],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [projection],
    {
      continuationState: state,
      returnPacket: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_forged_success_bindings(self):
        """JS algorithm_runtime continuation resume must prove match_done bindings from input/projection."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const projection = trust({ pattern: { x: { var: 'v' } }, body: { y: { var: 'v' } } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_mode', 'match_done'],
    ['_status', 'success'],
    ['_bindings', muContainers.record([
      ['name', 'v'],
      ['value', 'forged'],
      ['rest', null],
    ])],
    ['_match_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 'one' }))],
      ['_body', normalize(trust({ y: { var: 'v' } }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 4],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [projection],
    {
      continuationState: state,
      returnPacket: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_forged_final_match_precursor_bindings(self):
        """JS algorithm_runtime resume must prove final match precursor bindings."""
        script = """
const fs = require('fs');
const path = require('path');
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize } = require('./mu/host/js/core/normalize');
const {
  getSeedSubdir,
  loadVerifiedSeedImage,
  SEED_IMAGE_VERIFICATION_MODES,
} = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const matchSeed = seed('match.v2.json');
const matchProjections = muContainers.list([...matchSeed.projections]);
const projection = trust({ pattern: { x: { var: 'v' } }, body: { y: { var: 'v' } } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['mode', 'match'],
    ['pattern_focus', null],
    ['value_focus', null],
    ['bindings', muContainers.record([
      ['name', 'v'],
      ['value', 'forged'],
      ['rest', null],
    ])],
    ['stack', null],
    ['_match_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 'one' }))],
      ['_body', normalize(trust({ y: { var: 'v' } }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 3],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    matchProjections,
    trust({ x: 'one' }),
    [projection],
    {
      continuationState: state,
      returnPacket: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_forged_in_progress_match_binding(self):
        """JS algorithm_runtime resume must not advance forged match focus into bindings."""
        script = """
const fs = require('fs');
const path = require('path');
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize } = require('./mu/host/js/core/normalize');
const {
  getSeedSubdir,
  loadVerifiedSeedImage,
  SEED_IMAGE_VERIFICATION_MODES,
} = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const kernel = seed('kernel.v1.json');
const matchSeed = seed('match.v2.json');
const substSeed = seed('subst.v2.json');
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const projection = trust({ pattern: { x: { var: 'v' } }, body: { y: { var: 'v' } } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['mode', 'match'],
    ['pattern_focus', muContainers.record([['var', 'v']])],
    ['value_focus', 'forged'],
    ['bindings', null],
    ['stack', null],
    ['_match_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 'one' }))],
      ['_body', normalize(trust({ y: { var: 'v' } }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 3],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    allProjections,
    trust({ x: 'one' }),
    [projection],
    {
      continuationState: state,
      returnPacket: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_cache_rejects_forged_in_progress_match_binding(self):
        """JS runtime validation cache must not disable in-progress match binding proof."""
        script = """
const { _stepKernelCore } = require('./mu/host/js/engine/kernel');
const { validateAlgorithmRuntimeFields } = require('./mu/host/js/core/security');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize, normalizeProjection, listToLinked } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const input = trust({ x: 'one' });
const normalizedInput = normalize(input);
const projection = normalizeProjection(trust({ pattern: { x: { var: 'v' } }, body: { y: { var: 'v' } } }));
const kernelInput = muContainers.record([
  ['_step', normalizedInput],
  ['_projs', listToLinked([
    muContainers.record([
      ['pattern', projection.pattern],
      ['body', projection.body],
    ]),
  ])],
]);
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['mode', 'match'],
    ['pattern_focus', muContainers.record([['var', 'v']])],
    ['value_focus', 'forged'],
    ['bindings', null],
    ['stack', null],
    ['_match_ctx', muContainers.record([
      ['_input', normalizedInput],
      ['_body', projection.body],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', input],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 3],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  _stepKernelCore(
    [],
    kernelInput,
    input,
    validateAlgorithmRuntimeFields,
    100,
    null,
    undefined,
    state,
    Object.create(null)
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct _stepKernelCore error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_caller_forged_cache_context(self):
        """JS runtime validation cache authority must not come from caller-controlled fields."""
        script = """
const { _stepKernelCore } = require('./mu/host/js/engine/kernel');
const { validateAlgorithmRuntimeFields } = require('./mu/host/js/core/security');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize, normalizeProjection, listToLinked } = require('./mu/host/js/core/normalize');
const { muHash } = require('./mu/host/js/core/types');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const input = trust({ x: 'two' });
const normalizedInput = normalize(input);
const projection = normalizeProjection(trust({ pattern: { x: 'one' }, body: { accepted: true } }));
const projectionRecord = muContainers.record([
  ['pattern', projection.pattern],
  ['body', projection.body],
]);
const projectionCursor = listToLinked([projectionRecord]);
const kernelInput = muContainers.record([
  ['_step', normalizedInput],
  ['_projs', projectionCursor],
]);
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_mode', 'match_done'],
    ['_status', 'success'],
    ['_bindings', null],
    ['_match_ctx', muContainers.record([
      ['_input', normalizedInput],
      ['_body', projection.body],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', input],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 4],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
const fakeCache = Object.create(null);
fakeCache.inputHash = muHash(normalizedInput);
fakeCache.projectionAuthorityHash = muHash(projectionCursor);
fakeCache.projectionContexts = [{
  projection: projectionRecord,
  projectionCursor,
  projectionRest: null,
  bodyHash: muHash(projection.body),
  patternHash: muHash(projection.pattern),
  restHash: muHash(null),
  cursorHash: muHash(projectionCursor),
  prefixCleared: true,
  matchBindings: {},
  projectionMatches: true,
}];
fakeCache.prefixHasMatchingProjection = true;
try {
  _stepKernelCore(
    [],
    kernelInput,
    input,
    validateAlgorithmRuntimeFields,
    100,
    null,
    undefined,
    state,
    fakeCache
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct _stepKernelCore error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_forged_subst_traverse_focus(self):
        """JS algorithm_runtime resume must bind in-progress subst traverse focus."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const projection = trust({ pattern: { x: { var: 'v' } }, body: { y: { var: 'v' } } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['mode', 'subst'],
    ['phase', 'traverse'],
    ['focus', normalize(trust({ forged: 999 }))],
    ['bindings', muContainers.record([
      ['name', 'v'],
      ['value', 1],
      ['rest', null],
    ])],
    ['context', null],
    ['_subst_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 'one' }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 14],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [projection],
    {
      continuationState: state,
      returnPacket: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_algorithm_runtime_rejects_forged_final_subst_result_focus(self):
        """JS algorithm_runtime resume must bind final subst focus to selected projection output."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const projection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['mode', 'subst'],
    ['phase', 'result'],
    ['focus', normalize(trust({ forged: 999 }))],
    ['bindings', null],
    ['context', null],
    ['_subst_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 'one' }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 7],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [projection],
    {
      continuationState: state,
      returnMeta: true,
      maxSteps: 100,
      validationMode: 'algorithm_runtime',
    }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_rejects_forged_later_phase_projection_state(self):
        """JS continuation resume rejects later states whose selected projection no longer matches."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_mode', 'subst_done'],
    ['_result', normalize(trust({ x: 'two' }))],
    ['_subst_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 0 }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 0 })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 21],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 0 }),
    [trust({ pattern: { x: 'one' }, body: { x: 'two' } })],
    { continuationState: state, returnPacket: true, maxSteps: 100 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_rejects_forged_match_no_match_for_matching_projection(self):
        """JS continuation resume rejects no_match when the selected projection matches."""
        script = """
const fs = require('fs');
const path = require('path');
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const stage0Vm = require('./mu/host/js/core/stage0_vm');
const { normalize } = require('./mu/host/js/core/normalize');
const {
  getSeedSubdir,
  loadVerifiedSeedImage,
  SEED_IMAGE_VERIFICATION_MODES,
} = require('./mu/host/js/core/seed_loader');
const muRoot = path.join(process.cwd(), 'mu');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const kernel = loadVerifiedSeedImage(
  'kernel.v1.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('kernel.v1.json'), 'kernel.v1.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const matchSeed = loadVerifiedSeedImage(
  'match.v2.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('match.v2.json'), 'match.v2.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const substSeed = loadVerifiedSeedImage(
  'subst.v2.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('subst.v2.json'), 'subst.v2.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const compiledDir = path.join(muRoot, 'stage0', 'compiled');
const kernelBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'kernel_v1.compiled.v1.json'), 'utf8'));
const matchBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'match_v2.compiled.v1.json'), 'utf8'));
const substBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'subst_v2.compiled.v1.json'), 'utf8'));
stage0Vm.validateBundle(kernelBundle);
stage0Vm.validateBundle(matchBundle);
stage0Vm.validateBundle(substBundle);
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const vmConfig = { kernelBundle, bridgeBundle: null, matchBundle, substBundle };
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_mode', 'match_done'],
    ['_status', 'no_match'],
    ['_match_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 'one' }))],
      ['_body', normalize(trust({ x: 'two' }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 5],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    allProjections,
    trust({ x: 'one' }),
    [domainProjection],
    { continuationState: state, returnPacket: true, maxSteps: 100, vmConfig }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_rejects_forged_match_success_precursor(self):
        """JS packet mode must not advance a forged match state into success."""
        script = """
const fs = require('fs');
const path = require('path');
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const stage0Vm = require('./mu/host/js/core/stage0_vm');
const { normalize } = require('./mu/host/js/core/normalize');
const {
  getSeedSubdir,
  loadVerifiedSeedImage,
  SEED_IMAGE_VERIFICATION_MODES,
} = require('./mu/host/js/core/seed_loader');
const muRoot = path.join(process.cwd(), 'mu');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const kernel = loadVerifiedSeedImage(
  'kernel.v1.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('kernel.v1.json'), 'kernel.v1.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const matchSeed = loadVerifiedSeedImage(
  'match.v2.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('match.v2.json'), 'match.v2.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const substSeed = loadVerifiedSeedImage(
  'subst.v2.json',
  fs.readFileSync(path.join(muRoot, getSeedSubdir('subst.v2.json'), 'subst.v2.json')),
  SEED_IMAGE_VERIFICATION_MODES.CLI
);
const compiledDir = path.join(muRoot, 'stage0', 'compiled');
const kernelBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'kernel_v1.compiled.v1.json'), 'utf8'));
const matchBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'match_v2.compiled.v1.json'), 'utf8'));
const substBundle = JSON.parse(fs.readFileSync(path.join(compiledDir, 'subst_v2.compiled.v1.json'), 'utf8'));
stage0Vm.validateBundle(kernelBundle);
stage0Vm.validateBundle(matchBundle);
stage0Vm.validateBundle(substBundle);
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const vmConfig = { kernelBundle, bridgeBundle: null, matchBundle, substBundle };
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['mode', 'match'],
    ['pattern_focus', null],
    ['value_focus', null],
    ['bindings', null],
    ['stack', null],
    ['_match_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 0 }))],
      ['_body', normalize(trust({ x: 'two' }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 0 })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 4],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    allProjections,
    trust({ x: 0 }),
    [domainProjection],
    { continuationState: state, returnPacket: true, maxSteps: 100, vmConfig }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_rejects_forged_subst_done_result(self):
        """JS continuation resume must not trust a caller-supplied subst_done result."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_mode', 'subst_done'],
    ['_result', normalize(trust({ x: 'forged' }))],
    ['_subst_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 'one' }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 21],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [domainProjection],
    { continuationState: state, returnPacket: true, maxSteps: 100 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_rejects_forged_final_subst_result_focus(self):
        """JS continuation resume must bind final subst result focus to the selected body."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['mode', 'subst'],
    ['phase', 'result'],
    ['focus', normalize(trust({ x: 'forged' }))],
    ['bindings', null],
    ['context', null],
    ['_subst_ctx', muContainers.record([
      ['_input', normalize(trust({ x: 'one' }))],
      ['_remaining', null],
    ])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 7],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [domainProjection],
    { continuationState: state, returnPacket: true, maxSteps: 100 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_rejects_watchdog_cap_tampering(self):
        """JS continuation watchdog metadata must stay bound to the supplied watchdog."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize, normalizeProjection, listToLinked } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const kernelProjection = normalizeProjection(domainProjection);
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_mode', 'kernel'],
    ['_phase', 'try'],
    ['_input', normalize(trust({ x: 'one' }))],
    ['_remaining', listToLinked([kernelProjection])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', muContainers.record([
    ['tag', 'kernel_projection_cursor'],
    ['version', 1],
    ['position', 1],
    ['exhausted', false],
  ])],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 1],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [domainProjection],
    { continuationState: state, returnPacket: true, maxSteps: 1 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "watchdog_cap" in payload["error"]

    def test_direct_step_kernel_rejects_cursor_backed_watchdog_cap_terminalization(self):
        """JS continuation resume rejects cursor-backed state already at watchdog cap."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const { normalize, normalizeProjection, listToLinked } = require('./mu/host/js/core/normalize');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const kernelProjection = normalizeProjection(domainProjection);
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', muContainers.record([
    ['_mode', 'kernel'],
    ['_phase', 'try'],
    ['_input', normalize(trust({ x: 'one' }))],
    ['_remaining', listToLinked([kernelProjection])],
  ])],
  ['domain_input', trust({ x: 'one' })],
  ['projection_cursor', muContainers.record([
    ['tag', 'kernel_projection_cursor'],
    ['version', 1],
    ['position', 1],
    ['exhausted', false],
  ])],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 1],
  ['watchdog_cap', 1],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  stepKernel(
    [],
    trust({ x: 'one' }),
    [domainProjection],
    { continuationState: state, returnPacket: true, maxSteps: 1 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "watchdog_cap" in payload["error"]

    def test_direct_step_kernel_rejects_primitive_kernel_state(self):
        """JS continuation resume rejects scalar kernel_state values carrying cursor authority."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const fs = require('fs');
const path = require('path');
const { loadVerifiedSeedImage, getSeedSubdir, SEED_IMAGE_VERIFICATION_MODES } = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const kernel = seed('kernel.v1.json');
const matchSeed = seed('match.v2.json');
const substSeed = seed('subst.v2.json');
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const packet = stepKernel(
  allProjections,
  trust({ x: 'one' }),
  [domainProjection],
  { returnPacket: true, maxSteps: 100 }
);
packet.continuation.kernel_state = 'forged_non_state';
try {
  stepKernel(
    allProjections,
    trust({ x: 'one' }),
    [domainProjection],
    { continuationState: packet.continuation, returnPacket: true, maxSteps: 100 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "kernel_state" in payload["error"]

    def test_direct_step_kernel_allows_cursorless_primitive_hash_stall_state(self):
        """JS cursorless scalar continuation states preserve defensive hash_stall."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const fs = require('fs');
const path = require('path');
const { loadVerifiedSeedImage, getSeedSubdir, SEED_IMAGE_VERIFICATION_MODES } = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const kernel = seed('kernel.v1.json');
const matchSeed = seed('match.v2.json');
const substSeed = seed('subst.v2.json');
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const domainProjection = trust({ pattern: 'a', body: 'b' });
const state = muContainers.record([
  ['tag', 'kernel_driver_continuation_state'],
  ['version', 1],
  ['kernel_state', 'hash_stall_sentinel'],
  ['domain_input', 'a'],
  ['projection_cursor', null],
  ['remaining_fuel', null],
  ['fuel_mode', 'omitted_compatibility'],
  ['steps_used', 1],
  ['watchdog_cap', 100],
  ['terminal', muContainers.record([
    ['reached', false],
    ['reason', null],
    ['error', null],
  ])],
]);
try {
  const packet = stepKernel(
    allProjections,
    'a',
    [domainProjection],
    { continuationState: state, returnPacket: true, maxSteps: 100 }
  );
  console.log(JSON.stringify({
    success: true,
    kind: packet.kind,
    reason: packet.result && packet.result.termination_reason,
    output: packet.result && packet.result.output,
    steps: packet.result && packet.result.steps_used,
  }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload == {
            "success": True,
            "kind": "terminal",
            "reason": "hash_stall",
            "output": "a",
            "steps": 2,
        }

    def test_direct_step_kernel_rejects_unknown_kernel_state_shape(self):
        """JS continuation resume rejects object states that are not emitted kernel shapes."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const malformedKernelStates = [
  muContainers.record([['foo', 'bar']]),
  muContainers.record([['_mode', 'bogus']]),
];
const errors = [];
for (const kernelState of malformedKernelStates) {
  const state = muContainers.record([
    ['tag', 'kernel_driver_continuation_state'],
    ['version', 1],
    ['kernel_state', kernelState],
    ['domain_input', trust({ x: 'one' })],
    ['projection_cursor', null],
    ['remaining_fuel', null],
    ['fuel_mode', 'omitted_compatibility'],
    ['steps_used', 2],
    ['watchdog_cap', 100],
    ['terminal', muContainers.record([
      ['reached', false],
      ['reason', null],
      ['error', null],
    ])],
  ]);
  try {
    stepKernel(
      [],
      trust({ x: 'one' }),
      [domainProjection],
      { continuationState: state, returnPacket: true, maxSteps: 100 }
    );
    errors.push(null);
  } catch (e) {
    errors.push(e.message);
  }
}
console.log(JSON.stringify({ errors }));
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert len(payload["errors"]) == 2
        assert all(error and "kernel_state" in error for error in payload["errors"])

    def test_direct_step_kernel_rejects_steps_used_cursor_tampering(self):
        """JS continuation resume rejects steps_used values not bound to the cursor."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const fs = require('fs');
const path = require('path');
const { loadVerifiedSeedImage, getSeedSubdir, SEED_IMAGE_VERIFICATION_MODES } = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const kernel = seed('kernel.v1.json');
const matchSeed = seed('match.v2.json');
const substSeed = seed('subst.v2.json');
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const packet = stepKernel(
  allProjections,
  trust({ x: 'one' }),
  [domainProjection],
  { returnPacket: true, maxSteps: 100 }
);
packet.continuation.steps_used = 100;
try {
  stepKernel(
    allProjections,
    trust({ x: 'one' }),
    [domainProjection],
    { continuationState: packet.continuation, returnPacket: true, maxSteps: 100 }
  );
  console.log(JSON.stringify({ success: true }));
} catch (e) {
  console.log(JSON.stringify({ success: false, error: e.message }));
}
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["success"] is False
        assert "steps_used" in payload["error"]

    def test_direct_step_kernel_rejects_steps_used_null_cursor_tampering(self):
        """JS continuation resume rejects cursorless steps_used tampering."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const fs = require('fs');
const path = require('path');
const { loadVerifiedSeedImage, getSeedSubdir, SEED_IMAGE_VERIFICATION_MODES } = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const kernel = seed('kernel.v1.json');
const matchSeed = seed('match.v2.json');
const substSeed = seed('subst.v2.json');
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const domainProjection = trust({ pattern: { x: 'one' }, body: { x: 'two' } });
const first = stepKernel(
  allProjections,
  trust({ x: 'one' }),
  [domainProjection],
  { returnPacket: true, maxSteps: 100 }
);
const second = stepKernel(
  allProjections,
  trust({ x: 'one' }),
  [domainProjection],
  { continuationState: first.continuation, returnPacket: true, maxSteps: 100 }
);
const errors = [];
const originalStepsUsed = second.continuation.steps_used;
for (const forgedStepsUsed of [0, 1, 100]) {
  second.continuation.steps_used = forgedStepsUsed;
  try {
    stepKernel(
      allProjections,
      trust({ x: 'one' }),
      [domainProjection],
      { continuationState: second.continuation, returnPacket: true, maxSteps: 100 }
    );
    errors.push(null);
  } catch (e) {
    errors.push(e.message);
  } finally {
    second.continuation.steps_used = originalStepsUsed;
  }
}
console.log(JSON.stringify({
  secondKind: second.kind,
  projectionCursor: second.continuation.projection_cursor,
  stepsUsed: second.continuation.steps_used,
  errors,
}));
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["secondKind"] == "continuation"
        assert payload["projectionCursor"] is None
        assert payload["stepsUsed"] == 2
        assert len(payload["errors"]) == 3
        assert all(error and "steps_used" in error for error in payload["errors"])

    def test_direct_step_kernel_rejects_subst_null_bindings_when_required(self):
        """JS continuation resume rejects null subst bindings for a bound projection."""
        script = """
const { stepKernel } = require('./mu/host/js/engine/kernel');
const muContainers = require('./mu/host/js/core/container_factory');
const fs = require('fs');
const path = require('path');
const { loadVerifiedSeedImage, getSeedSubdir, SEED_IMAGE_VERIFICATION_MODES } = require('./mu/host/js/core/seed_loader');
function trust(value) {
  if (Array.isArray(value)) return muContainers.list(value.map(item => trust(item)));
  if (value !== null && typeof value === 'object') {
    return muContainers.record(Object.keys(value).map(key => [key, trust(value[key])]));
  }
  return value;
}
function seed(name) {
  const raw = fs.readFileSync(path.join('mu', getSeedSubdir(name), name));
  return loadVerifiedSeedImage(name, raw, SEED_IMAGE_VERIFICATION_MODES.CLI);
}
const kernel = seed('kernel.v1.json');
const matchSeed = seed('match.v2.json');
const substSeed = seed('subst.v2.json');
const allProjections = muContainers.list([...kernel.projections, ...matchSeed.projections, ...substSeed.projections]);
const domainProjection = trust({ pattern: { x: { var: 'v' } }, body: { y: { var: 'v' } } });
let packet = stepKernel(
  allProjections,
  trust({ x: 'one' }),
  [domainProjection],
  { returnPacket: true, maxSteps: 100 }
);
let error = null;
let found = false;
for (let i = 0; i < 40; i++) {
  if (packet.kind !== 'continuation') break;
  if (Object.hasOwn(packet.continuation.kernel_state, 'subst')) {
    found = true;
    packet.continuation.kernel_state.subst.bindings = null;
    try {
      stepKernel(
        allProjections,
        trust({ x: 'one' }),
        [domainProjection],
        { continuationState: packet.continuation, returnPacket: true, maxSteps: 100 }
      );
    } catch (e) {
      error = e.message;
    }
    break;
  }
  packet = stepKernel(
    allProjections,
    trust({ x: 'one' }),
    [domainProjection],
    { continuationState: packet.continuation, returnPacket: true, maxSteps: 100 }
  );
}
console.log(JSON.stringify({ found, error }));
"""
        result = subprocess.run(
            ["node", "-e", script],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=15,
        )
        assert result.returncode == 0, f"JS direct stepKernel error: {result.stderr}"
        payload = json.loads(result.stdout.strip())
        assert payload["found"] is True
        assert payload["error"] and "kernel_state" in payload["error"]

    def test_projection_applied_has_required_fields(self):
        """JS live kernel produces KernelRunResult on successful projection."""
        meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            "input": {"x": ONE},
            "maxSteps": 100,
        })
        assert REQUIRED_FIELDS <= set(meta.keys()), f"JS missing: {REQUIRED_FIELDS - set(meta.keys())}"
        assert meta["termination_reason"] == "projection_applied"
        assert meta["stall"] is False
        assert isinstance(meta["steps_used"], int)
        assert isinstance(meta["max_steps"], int)
        assert not (FUEL_FIELDS & set(meta)), "default path must not emit fuel metadata"

    def test_kernel_stall_has_required_fields(self):
        """JS live kernel produces KernelRunResult on stall."""
        meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": [],
            "input": {"x": ONE},
            "maxSteps": 100,
        })
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "kernel_stall"
        assert meta["stall"] is True
        assert not (FUEL_FIELDS & set(meta)), "default path must not emit fuel metadata"

    def test_max_steps_stall_true(self):
        """JS live kernel: max_steps must have stall=true (NB4 parity)."""
        meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": [
                {"pattern": {"s": "a"}, "body": {"s": "b"}},
                {"pattern": {"s": "b"}, "body": {"s": "a"}},
            ],
            "input": {"s": "a"},
            "maxSteps": 4,
        })
        assert meta["termination_reason"] == "max_steps_exhausted"
        assert meta["stall"] is True, "JS NB4: max_steps must have stall=true"
        assert not (FUEL_FIELDS & set(meta)), "default path must not emit fuel metadata"

    def test_kernel_fuel_zero_exhausts_before_attempting_step(self):
        """JS live kernel consumes no step when caller supplies empty Mu fuel."""
        meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            "input": {"x": ONE},
            "maxSteps": 100,
            "kernelFuel": None,
        })
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "fuel_exhausted"
        assert meta["stall"] is True
        assert meta["output"] == {"x": ONE}
        assert meta["steps_used"] == 0
        assert meta["max_steps"] == 100
        assert meta["fuel_supplied"] is True
        assert meta["fuel_remaining"] is None
        assert meta["fuel_exhausted"] is True

    def test_kernel_fuel_exhaustion_consumes_one_node_per_kernel_step(self):
        """JS live kernel classifies exact structural-fuel exhaustion at maxSteps."""
        fuel_count = 3
        meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": [
                {"pattern": {"s": "a"}, "body": {"s": "b"}},
                {"pattern": {"s": "b"}, "body": {"s": "a"}},
            ],
            "input": {"s": "a"},
            "maxSteps": fuel_count,
            "kernelFuel": _make_kernel_fuel(fuel_count),
        })
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "fuel_exhausted"
        assert meta["stall"] is True
        assert meta["steps_used"] == fuel_count
        assert meta["max_steps"] == fuel_count
        assert meta["fuel_supplied"] is True
        assert meta["fuel_remaining"] is None
        assert meta["fuel_exhausted"] is True

    def test_kernel_fuel_numeric_watchdog_reports_remaining_fuel(self):
        """JS live kernel reports watchdog exhaustion while Mu fuel remains."""
        max_steps = 3
        fuel_count = 5
        meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": [
                {"pattern": {"s": "a"}, "body": {"s": "b"}},
                {"pattern": {"s": "b"}, "body": {"s": "a"}},
            ],
            "input": {"s": "a"},
            "maxSteps": max_steps,
            "kernelFuel": _make_kernel_fuel(fuel_count),
        })
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "max_steps_exhausted"
        assert meta["stall"] is True
        assert meta["steps_used"] == max_steps
        assert meta["max_steps"] == max_steps
        assert meta["fuel_supplied"] is True
        assert meta["fuel_exhausted"] is False
        assert _fuel_remaining_count(meta["fuel_remaining"]) == fuel_count - max_steps

    @pytest.mark.parametrize(
        "max_steps_expr",
        [
            pytest.param("NaN", id="nan"),
            pytest.param("Infinity", id="positive-infinity"),
            pytest.param("-Infinity", id="negative-infinity"),
        ],
    )
    def test_direct_step_kernel_watchdog_rejects_non_finite_max_steps(self, max_steps_expr):
        """JS direct stepKernel rejects non-finite watchdog values before the fuel driver can run."""
        resp = self._run_direct_step_kernel_with_max_steps(max_steps_expr)
        assert resp["success"] is False
        assert resp.get("error_code") == "api.bad_request"
        assert "maxSteps" in resp.get("error", "")

    def test_kernel_fuel_success_reports_remaining_mu_fuel(self):
        """JS live kernel returns unconsumed Mu fuel when fuel exceeds required steps."""
        fuel_count = 80
        meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            "input": {"x": ONE},
            "maxSteps": 100,
            "kernelFuel": _make_kernel_fuel(fuel_count),
        })
        assert REQUIRED_FIELDS <= set(meta.keys())
        assert meta["termination_reason"] == "projection_applied"
        assert meta["stall"] is False
        assert meta["output"] == {"x": TWO}
        assert meta["fuel_supplied"] is True
        assert meta["fuel_exhausted"] is False
        assert 0 < meta["steps_used"] < fuel_count
        assert _fuel_remaining_count(meta["fuel_remaining"]) == fuel_count - meta["steps_used"]

    def test_kernel_fuel_success_shared_result_matches_python(self):
        """Fuel-backed JS success preserves the Python/JS KernelRunResult contract."""
        projections = [{"pattern": {"x": ONE}, "body": {"x": TWO}}]
        input_value = {"x": ONE}
        max_steps = 100
        fuel_count = 80

        js_meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": projections,
            "input": input_value,
            "maxSteps": max_steps,
            "kernelFuel": _make_kernel_fuel(fuel_count),
        })
        py_meta = step_kernel_mu(
            projections,
            input_value,
            return_meta=True,
            max_steps=max_steps,
            kernel_fuel=_make_kernel_fuel(fuel_count),
        )

        assert _shared_kernel_result(js_meta) == _shared_kernel_result(py_meta)
        assert js_meta["fuel_supplied"] is True
        assert js_meta["fuel_exhausted"] is False
        assert _fuel_remaining_count(js_meta["fuel_remaining"]) == (
            fuel_count - py_meta["steps_used"]
        )

    def test_kernel_fuel_exhaustion_shared_result_matches_python_budget(self):
        """JS fuel exhaustion matches Python's shared fields for the same step budget."""
        projections = [
            {"pattern": {"s": "a"}, "body": {"s": "b"}},
            {"pattern": {"s": "b"}, "body": {"s": "a"}},
        ]
        input_value = {"s": "a"}
        fuel_count = 4
        max_steps = 100

        js_meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": projections,
            "input": input_value,
            "maxSteps": max_steps,
            "kernelFuel": _make_kernel_fuel(fuel_count),
        })
        py_meta = step_kernel_mu(
            projections,
            input_value,
            return_meta=True,
            max_steps=max_steps,
            kernel_fuel=_make_kernel_fuel(fuel_count),
        )

        assert js_meta["output"] == py_meta["output"]
        assert js_meta["stall"] == py_meta["stall"] is True
        assert js_meta["steps_used"] == py_meta["steps_used"] == fuel_count
        assert js_meta["termination_reason"] == "fuel_exhausted"
        assert py_meta["termination_reason"] == "fuel_exhausted"
        assert js_meta["max_steps"] == py_meta["max_steps"] == max_steps
        assert js_meta["fuel_supplied"] is True
        assert py_meta["fuel_supplied"] is True
        assert js_meta["fuel_remaining"] is None
        assert py_meta["fuel_remaining"] is None
        assert js_meta["fuel_exhausted"] is True
        assert py_meta["fuel_exhausted"] is True

    @pytest.mark.parametrize(
        "kernel_fuel",
        [
            {"head": None, "tail": 0},
            {"head": None, "tail": None, "extra": None},
            [],
        ],
    )
    def test_kernel_fuel_rejects_non_linked_mu_data(self, kernel_fuel):
        """JSON API fuel is fail-closed as Mu head/tail linked-list data."""
        resp = self._run_json_api_response({
            "action": "step_kernel_meta",
            "projections": [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            "input": {"x": ONE},
            "maxSteps": 100,
            "kernelFuel": kernel_fuel,
        })
        assert not resp.get("success")
        assert resp.get("error_code") == "api.bad_request"
        assert "kernelFuel" in resp.get("error", "")

    def test_field_set_parity_with_python(self):
        """JS and Python KernelRunResult must have identical required field sets."""
        # JS projection_applied via live seeded kernel
        js_meta = self._run_json_api({
            "action": "step_kernel_meta",
            "projections": [{"pattern": {"x": ONE}, "body": {"x": TWO}}],
            "input": {"x": ONE},
        })
        js_fields = set(js_meta.keys())

        # Python projection_applied
        py_meta = step_kernel_mu(
            [{"pattern": {"x": ONE}, "body": {"x": TWO}}], {"x": ONE}, return_meta=True
        )
        py_fields = set(py_meta.keys())

        # Required fields must be present in both
        assert REQUIRED_FIELDS <= js_fields, f"JS missing: {REQUIRED_FIELDS - js_fields}"
        assert REQUIRED_FIELDS <= py_fields, f"Python missing: {REQUIRED_FIELDS - py_fields}"
        # Required fields must match exactly (no extra required fields on either side)
        js_required = js_fields & REQUIRED_FIELDS
        py_required = py_fields & REQUIRED_FIELDS
        assert js_required == py_required, (
            f"Required field mismatch: JS={js_required}, Python={py_required}"
        )


# -- Continuation custody: a continuation that has been outside kernel.js --
#
# A caller that holds a continuation can change it in place and hand it back.
# Such a continuation gets every check of a public resume, whatever else the
# caller hands in with it; the checks left out between two steps are left out
# only while kernel.js itself has held the continuation since the step that
# made it. Two domain projections; the CUSTODY_DEV_* values are dev's results.

CUSTODY_REQUEST = {
    "projections": [
        {"id": "probe.miss", "pattern": {"x": "other"}, "body": {"x": "unused"}},
        {"id": "probe.apply", "pattern": {"x": {"var": "v"}}, "body": {"y": {"var": "v"}}},
    ],
    "input": {"x": "alpha"},
    "other_input": {"x": "beta"},
    "stall_input": {"z": "alpha"},
    "changed_after_steps": [1, 5],
}
CUSTODY_WAYS = tuple(
    (mode, config)
    for mode in ("domain", "algorithm_runtime")
    for config in ("canonical", "custom", "none")
)
CUSTODY_CHANGES = ("other_state", "value_in_place")
CUSTODY_HAND_PROOFS = ("dev_fields_lookalike_token", "plain_true", "text")
CUSTODY_PACKET_KEYS = sorted(PACKET_FIELDS)
CUSTODY_PUBLIC_RESUME_ERROR = (
    "SECURITY: continuationState kernel_state is not bound to supplied projections/input"
)
CUSTODY_OTHER_OUTPUT = {"y": "beta"}
CUSTODY_DEV_RUN = {
    "output": {"y": "alpha"}, "stall": False, "termination_reason": "projection_applied",
    "steps_used": 39, "max_steps": 10000,
}
CUSTODY_DEV_LEGACY = {
    "result": {
        "_type": "dict", "head": {"head": "y", "tail": {"head": "alpha", "tail": None}},
        "tail": None,
    },
    "steps": 39, "stalled": False, "trace": [],
}
CUSTODY_DEV_WATCHDOG = {
    "output": {"x": "alpha"}, "stall": True, "termination_reason": "max_steps_exhausted",
    "steps_used": 5, "max_steps": 5,
}
CUSTODY_DEV_FUEL = {
    "output": {"x": "alpha"}, "stall": True, "termination_reason": "fuel_exhausted",
    "steps_used": 3, "max_steps": 10000,
    "fuel_supplied": True, "fuel_remaining": None, "fuel_exhausted": True,
}
CUSTODY_DEV_STALL = {
    "output": {"z": "alpha"}, "stall": True, "termination_reason": "kernel_stall",
    "steps_used": 13, "max_steps": 10000,
    "undefined_motif": {
        "_undefined": True, "op": "kernel",
        "lhs_hash": "24f0e7ce5c21ecdcbec48da74613acf9845e9402298d42bdd944d1d8ff979dab",
        "rhs_hash": None, "cause": "no_matching_projection", "details": None,
    },
}


def _custody_trace(*entries):
    """Linked runStructural trace from (step numeral, state, projection, extra)."""
    trace = None
    for step_numeral, state, projection, extra in reversed(entries):
        trace = {
            "head": {"step": {"_num": step_numeral}, "state": state,
                     "projection": projection, **extra},
            "tail": trace,
        }
    return trace


CUSTODY_DEV_STRUCTURAL = {
    "run": {
        "result": {"y": "alpha"}, "stall": True, "steps": 2,
        "trace": _custody_trace(
            (None, {"x": "alpha"}, "probe.apply", {}),
            ({"xH": None}, {"y": "alpha"}, None, {}),
            ({"xO": {"xH": None}}, {"y": "alpha"}, None, {"stall": True}),
        ),
    },
    "watchdog": {
        "result": {"y": "alpha"}, "stall": False, "steps": 1,
        "trace": _custody_trace(
            (None, {"x": "alpha"}, "probe.apply", {}),
            ({"xH": None}, {"y": "alpha"}, None, {"max_steps": True}),
        ),
    },
    "stall": {
        "result": {"z": "alpha"}, "stall": True, "steps": 1,
        "trace": _custody_trace(
            (None, {"z": "alpha"}, None, {}),
            ({"xH": None}, {"z": "alpha"}, None, {"stall": True}),
        ),
    },
}

CUSTODY_JS_SETUP = r"""
// Custody harness: the real kernel module with the verified substrate seeds and
// canonical compiled bundles of JS_KERNEL_SETUP; no replacement evaluator.
const kernelModule = require('./mu/host/js/engine/kernel');
const { runAlgorithmWithBridge } = require('./mu/host/js/engine/pipeline');
const {
  validateNoKernelReservedFields, validateAlgorithmRuntimeFields,
} = require('./mu/host/js/core/security');
const { normalize, normalizeProjection, listToLinked } = require('./mu/host/js/core/normalize');
const muContainers = require('./mu/host/js/core/container_factory');
const request = muCopy(JSON.parse(fs.readFileSync(0, 'utf8')), true, 'custody request');
const projections = request.projections;
const CONFIGS = {
  canonical: vmConfig,
  custom: {...vmConfig, matchBundle: {...vmConfig.matchBundle, note: 'noncanonical custody control'}},
  none: null,
};
const VALIDATORS = {
  domain: validateNoKernelReservedFields,
  algorithm_runtime: validateAlgorithmRuntimeFields,
};
const WAYS = Object.keys(VALIDATORS).flatMap(mode => Object.keys(CONFIGS).map(config => [mode, config]));
function kernelInputFor(input) {
  // The kernel input that stepKernel and runAlgorithmWithBridge build for input.
  const kernelDomainProjs = projections.map(normalizeProjection).map(proj => muContainers.record([
    ['pattern', proj.pattern],
    ['body', proj.body],
  ]));
  return muContainers.record([
    ['_step', normalize(input)],
    ['_projs', listToLinked(kernelDomainProjs)],
  ]);
}
function publicOptions(mode, config, extra) {
  const options = {validationMode: mode, maxSteps: 10000, ...extra};
  if (CONFIGS[config] !== null) {
    options.vmConfig = CONFIGS[config];
  }
  return options;
}
function coreStep(mode, config, kernelInput, input, continuation, proof, maxSteps = 10000) {
  return kernelModule._stepKernelCore(
    kernel, kernelInput, input, VALIDATORS[mode], maxSteps, CONFIGS[config],
    undefined, continuation, proof);
}
function runToEnd(kernelExports, mode, config, input, maxSteps = 10000, fuel = undefined) {
  // Drive the runner the way runAlgorithmWithBridge drove it on dev: while it
  // hands out a continuation, hand back everything the packet held.
  const run = kernelExports._vmConfigTrust.makeStepKernelCoreRunner(CONFIGS[config]);
  const kernelInput = kernelInputFor(input);
  let packet = run(kernel, kernelInput, input, VALIDATORS[mode], maxSteps, fuel);
  while (packet.kind === 'continuation') {
    packet = run(kernel, kernelInput, input, VALIDATORS[mode], maxSteps, undefined,
                 packet.continuation, packet.continuationProof);
  }
  return packet;
}
function untouchedStates(mode, config, input) {
  // The kernel state after each step of an untouched run of input.
  const kernelInput = kernelInputFor(input);
  const states = [];
  let packet = coreStep(mode, config, kernelInput, input, null, null);
  while (packet.kind === 'continuation') {
    states.push(packet.continuation.kernel_state);
    packet = coreStep(mode, config, kernelInput, input, packet.continuation,
                      packet.continuationProof);
  }
  return {states, output: packet.result.output};
}
function sharedNodes(value, other) {
  // How many objects are reachable from both value and other.
  const reachable = root => {
    const seen = new Set();
    const pending = [root];
    while (pending.length > 0) {
      const node = pending.pop();
      if (node !== null && typeof node === 'object' && !seen.has(node)) {
        seen.add(node);
        for (const key of Object.keys(node)) {
          pending.push(node[key]);
        }
      }
    }
    return seen;
  };
  const fromOther = reachable(other);
  return [...reachable(value)].filter(node => fromOther.has(node)).length;
}
const CHANGES = {
  // (a) the kernel state of the other input after the same number of steps.
  other_state(continuation, steps, other) {
    assert.notDeepStrictEqual(continuation.kernel_state, other.states[steps - 1]);
    continuation.kernel_state = other.states[steps - 1];
    return 1;
  },
  // (b) the input's own value replaced in place inside the state. Without a VM
  // configuration the state shares nodes with the caller's kernelInput; there
  // the state is copied first, so that the change stays a change of the
  // continuation and the caller's own input stays as handed in.
  value_in_place(continuation, steps, other, kernelInput) {
    if (sharedNodes(continuation.kernel_state, kernelInput) > 0) {
      continuation.kernel_state = muCopy(continuation.kernel_state, true, 'unshared kernel state');
      assert.strictEqual(sharedNodes(continuation.kernel_state, kernelInput), 0);
    }
    let sites = 0;
    const pending = [continuation.kernel_state];
    while (pending.length > 0) {
      const node = pending.pop();
      if (node !== null && typeof node === 'object') {
        for (const key of Object.keys(node)) {
          if (node[key] === request.input.x) {
            node[key] = request.other_input.x;
            sites += 1;
          } else {
            pending.push(node[key]);
          }
        }
      }
    }
    return sites;
  },
};
const HAND_PROOFS = {
  // (c) dev's proof fields next to the changed continuation, with a token of the same shape.
  dev_fields_lookalike_token: (continuation, kernelInput, config) => Object.freeze({
    _token: Object.freeze({tag: 'kernel_continuation_proof_token'}),
    continuation,
    domainInput: request.input,
    normalizedInput: kernelInput._step,
    projectionAuthority: kernelInput._projs,
    watchdogCap: 10000,
    vmConfig: CONFIGS[config],
  }),
  plain_true: () => true,
  text: () => 'kernel_continuation_proof_token',
};
function callerData(kernelInput) {
  return JSON.stringify([request.input, kernelInput]);
}
function publicResumeError(mode, config, continuation) {
  // What dev's public resume (stepKernel continuationState) gets for this continuation.
  try {
    kernelModule.stepKernel(kernel, request.input, projections, publicOptions(mode, config, {
      returnPacket: true,
      continuationState: muCopy(continuation, true, 'public resume copy'),
    }));
    return null;
  } catch (error) {
    return error.message;
  }
}
function changedThroughCore(mode, config, change, steps, other, handProof) {
  const kernelInput = kernelInputFor(request.input);
  const before = callerData(kernelInput);
  const outcome = {calls: 0, changed_sites: 0, public_resume_error: null};
  try {
    let packet = coreStep(mode, config, kernelInput, request.input, null, null);
    outcome.calls = 1;
    while (packet.kind === 'continuation') {
      let proof = packet.continuationProof;
      if (outcome.calls === steps) {
        outcome.changed_sites = CHANGES[change](packet.continuation, steps, other, kernelInput);
        outcome.public_resume_error = publicResumeError(mode, config, packet.continuation);
        if (handProof !== null) {
          proof = HAND_PROOFS[handProof](packet.continuation, kernelInput, config);
        }
      }
      // Hand back everything the packet held, or the hand-made proof of (c).
      packet = coreStep(mode, config, kernelInput, request.input, packet.continuation, proof);
      outcome.calls += 1;
    }
    outcome.output = packet.result.output;
    outcome.steps_used = packet.result.steps_used;
  } catch (error) {
    outcome.refused_at_call = outcome.calls + 1;
    outcome.error = error.message;
  }
  outcome.caller_data_unchanged = callerData(kernelInput) === before;
  return outcome;
}
function packetShape(packet) {
  return {
    kind: packet.kind,
    keys: Object.getOwnPropertyNames(packet).sort(),
    symbols: Object.getOwnPropertySymbols(packet).length,
  };
}
"""


def _run_custody_js(body: str) -> dict:
    from tests.parity.test_coinduction_prefix_parity import JS_KERNEL_SETUP

    process = subprocess.run(
        ["node", "-e", JS_KERNEL_SETUP + CUSTODY_JS_SETUP + body],
        cwd=REPO_ROOT, text=True, capture_output=True,
        input=json.dumps(CUSTODY_REQUEST), timeout=60,
    )
    assert process.returncode == 0, process.stderr
    return json.loads(process.stdout)


class TestContinuationCustodyJS:
    """A continuation that has been outside kernel.js gets every public-resume check."""

    def test_runner_hands_out_no_continuation_and_returns_input_own_result(self):
        """(a)/(b) through the runner that runAlgorithmWithBridge uses.

        On dev the runner handed out continuations together with a private
        proof. The other input's kernel state (a), or the other input's value
        written into the state in place (b), handed back with everything the
        packet held, returned the other input's result wherever dev left the
        binding checks out (domain validation with the canonical bundles, and
        algorithm validation). The runner now hands out no continuation: one
        call returns the input's own terminal result.
        """
        actual = _run_custody_js(r"""
const outcomes = {};
for (const [mode, config] of WAYS) {
  const other = untouchedStates(mode, config, request.other_input);
  outcomes[`${mode}/${config}/other_output`] = other.output;
  for (const change of Object.keys(CHANGES)) {
    for (const steps of request.changed_after_steps) {
      const run = kernelModule._vmConfigTrust.makeStepKernelCoreRunner(CONFIGS[config]);
      const kernelInput = kernelInputFor(request.input);
      const before = callerData(kernelInput);
      const outcome = {handed_out: 0, changed_sites: 0};
      try {
        let packet = run(kernel, kernelInput, request.input, VALIDATORS[mode], 10000);
        while (packet.kind === 'continuation') {
          outcome.handed_out += 1;
          if (outcome.handed_out === steps) {
            outcome.changed_sites = CHANGES[change](packet.continuation, steps, other, kernelInput);
          }
          // Hand back everything the packet held.
          packet = run(kernel, kernelInput, request.input, VALIDATORS[mode], 10000,
                       undefined, packet.continuation, packet.continuationProof);
        }
        outcome.kind = packet.kind;
        outcome.keys = Object.keys(packet).sort();
        outcome.output = packet.result.output;
        outcome.steps_used = packet.result.steps_used;
      } catch (error) {
        outcome.error = error.message;
      }
      outcome.caller_data_unchanged = callerData(kernelInput) === before;
      outcomes[`${mode}/${config}/${change}/${steps}`] = outcome;
    }
  }
}
console.log(JSON.stringify(outcomes));
""")
        expected_keys = set()
        for mode, config in CUSTODY_WAYS:
            expected_keys.add(f"{mode}/{config}/other_output")
            assert actual[f"{mode}/{config}/other_output"] == CUSTODY_OTHER_OUTPUT
            for change in CUSTODY_CHANGES:
                for steps in CUSTODY_REQUEST["changed_after_steps"]:
                    key = f"{mode}/{config}/{change}/{steps}"
                    expected_keys.add(key)
                    # Hands out none: the input's own result, never the other one.
                    assert actual[key] == {
                        "handed_out": 0,
                        "changed_sites": 0,
                        "kind": "terminal",
                        "keys": CUSTODY_PACKET_KEYS,
                        "output": CUSTODY_DEV_RUN["output"],
                        "steps_used": CUSTODY_DEV_RUN["steps_used"],
                        "caller_data_unchanged": True,
                    }, key
        assert set(actual) == expected_keys

    def test_step_kernel_core_refuses_changed_continuation_like_public_resume(self):
        """(a)/(b) through _stepKernelCore, which still hands out continuations.

        On dev a continuation of algorithm validation, changed as in (a) or (b)
        and handed back with everything the packet held, returned the other
        input's result. It is now refused at the call that hands it back, with
        the SECURITY error that a public resume of it gets on dev.
        """
        actual = _run_custody_js(r"""
const outcomes = {};
for (const [mode, config] of WAYS) {
  const other = untouchedStates(mode, config, request.other_input);
  outcomes[`${mode}/${config}/other_output`] = other.output;
  for (const change of Object.keys(CHANGES)) {
    for (const steps of request.changed_after_steps) {
      outcomes[`${mode}/${config}/${change}/${steps}`] =
        changedThroughCore(mode, config, change, steps, other, null);
    }
  }
}
console.log(JSON.stringify(outcomes));
""")
        expected_keys = set()
        for mode, config in CUSTODY_WAYS:
            expected_keys.add(f"{mode}/{config}/other_output")
            assert actual[f"{mode}/{config}/other_output"] == CUSTODY_OTHER_OUTPUT
            for change in CUSTODY_CHANGES:
                for steps in CUSTODY_REQUEST["changed_after_steps"]:
                    key = f"{mode}/{config}/{change}/{steps}"
                    expected_keys.add(key)
                    outcome = actual[key]
                    assert outcome["changed_sites"] >= 1, (key, outcome)
                    # Refused like a public resume, never another input's result.
                    assert outcome == {
                        "calls": steps,
                        "changed_sites": outcome["changed_sites"],
                        "public_resume_error": CUSTODY_PUBLIC_RESUME_ERROR,
                        "refused_at_call": steps + 1,
                        "error": CUSTODY_PUBLIC_RESUME_ERROR,
                        "caller_data_unchanged": True,
                    }, key
        assert set(actual) == expected_keys

    def test_step_kernel_core_refuses_hand_made_proofs_like_public_resume(self):
        """(c) a hand-made proof next to the changed continuation of (a).

        Dev's proof fields with a token of the same shape, a plain true, and a
        text are each refused the way a public resume of the continuation is.
        """
        actual = _run_custody_js(r"""
const outcomes = {};
for (const [mode, config] of WAYS) {
  const other = untouchedStates(mode, config, request.other_input);
  for (const handProof of Object.keys(HAND_PROOFS)) {
    for (const steps of request.changed_after_steps) {
      outcomes[`${mode}/${config}/${handProof}/${steps}`] =
        changedThroughCore(mode, config, 'other_state', steps, other, handProof);
    }
  }
}
console.log(JSON.stringify(outcomes));
""")
        expected_keys = set()
        for mode, config in CUSTODY_WAYS:
            for hand_proof in CUSTODY_HAND_PROOFS:
                for steps in CUSTODY_REQUEST["changed_after_steps"]:
                    key = f"{mode}/{config}/{hand_proof}/{steps}"
                    expected_keys.add(key)
                    assert actual[key] == {
                        "calls": steps,
                        "changed_sites": 1,
                        "public_resume_error": CUSTODY_PUBLIC_RESUME_ERROR,
                        "refused_at_call": steps + 1,
                        "error": CUSTODY_PUBLIC_RESUME_ERROR,
                        "caller_data_unchanged": True,
                    }, key
        assert set(actual) == expected_keys

    def test_untouched_continuation_handed_back_step_by_step_reaches_dev_result(self):
        """(d) untouched continuations handed back one step at a time.

        Through _stepKernelCore (everything each packet held) and through
        stepKernel public resumes, in both validation modes, the run reaches
        dev's result in dev's number of steps.
        """
        actual = _run_custody_js(r"""
const outcomes = {};
for (const [mode, config] of WAYS) {
  const kernelInput = kernelInputFor(request.input);
  let packet = coreStep(mode, config, kernelInput, request.input, null, null);
  let calls = 1;
  while (packet.kind === 'continuation') {
    packet = coreStep(mode, config, kernelInput, request.input, packet.continuation,
                      packet.continuationProof);
    calls += 1;
  }
  outcomes[`_stepKernelCore/${mode}/${config}`] = {calls, result: packet.result};
  let resumed = kernelModule.stepKernel(kernel, request.input, projections,
                                        publicOptions(mode, config, {returnPacket: true}));
  calls = 1;
  while (resumed.kind === 'continuation') {
    resumed = kernelModule.stepKernel(kernel, request.input, projections, publicOptions(
      mode, config, {returnPacket: true, continuationState: resumed.continuation}));
    calls += 1;
  }
  outcomes[`stepKernel/${mode}/${config}`] = {calls, result: resumed.result};
}
console.log(JSON.stringify(outcomes));
""")
        expected = {
            f"{way}/{mode}/{config}": {
                "calls": CUSTODY_DEV_RUN["steps_used"], "result": CUSTODY_DEV_RUN,
            }
            for way in ("_stepKernelCore", "stepKernel")
            for mode, config in CUSTODY_WAYS
        }
        assert actual == expected

    def test_untouched_runs_end_as_on_dev(self):
        """(e) stepKernel, the runner, runStructural and runAlgorithmWithBridge."""
        actual = _run_custody_js(r"""
const outcomes = {};
for (const [mode, config] of WAYS) {
  outcomes[`stepKernel/meta/${mode}/${config}`] = kernelModule.stepKernel(
    kernel, request.input, projections, publicOptions(mode, config, {returnMeta: true}));
  outcomes[`stepKernel/legacy/${mode}/${config}`] = kernelModule.stepKernel(
    kernel, request.input, projections, publicOptions(mode, config, {}));
  outcomes[`runner/${mode}/${config}`] = runToEnd(kernelModule, mode, config, request.input);
}
for (const config of Object.keys(CONFIGS)) {
  outcomes[`runStructural/${config}`] = runStructural(
    kernel, projections, request.input, 4, CONFIGS[config]);
  outcomes[`runAlgorithmWithBridge/${config}`] = runAlgorithmWithBridge(
    kernel, request.input, projections, 200, CONFIGS[config]);
}
console.log(JSON.stringify(outcomes));
""")
        expected = {}
        for mode, config in CUSTODY_WAYS:
            expected[f"stepKernel/meta/{mode}/{config}"] = CUSTODY_DEV_RUN
            expected[f"stepKernel/legacy/{mode}/{config}"] = CUSTODY_DEV_LEGACY
            expected[f"runner/{mode}/{config}"] = {
                "kind": "terminal", "result": CUSTODY_DEV_RUN, "continuation": None,
            }
        for config in ("canonical", "custom", "none"):
            expected[f"runStructural/{config}"] = CUSTODY_DEV_STRUCTURAL["run"]
            expected[f"runAlgorithmWithBridge/{config}"] = CUSTODY_DEV_RUN["output"]
        assert actual == expected

    def test_domain_validation_without_vm_config_replays_binding_between_own_steps(self):
        """(e) replays of the binding between two steps of the kernel's own.

        Counted the way test_internal_domain_continuations_do_not_replay_external_binding
        counts them for canonical and custom bundles: domain validation without
        a VM configuration replays the binding between its own steps, and the
        runner's own steps keep dev's split by bundle.
        """
        actual = _run_custody_js(r"""
const Module = require('module');
const kernelPath = require.resolve('./mu/host/js/engine/kernel');
let source = fs.readFileSync(kernelPath, 'utf8');
const resumeAnchor = 'const kernelState = continuationState.kernel_state;';
const replayAnchor = 'const projectionHashes = new Set();';
assert.strictEqual(source.split(resumeAnchor).length, 2);
assert.strictEqual(source.split(replayAnchor).length, 2);
globalThis.custodyReplayProbe = {internalResumes: 0, internalReplays: 0, externalReplays: 0};
source = source.replace(resumeAnchor, `
  if (useDomainValidation && trustedContinuationProof) {
    globalThis.custodyReplayProbe.internalResumes++;
  }
  ${resumeAnchor}`);
source = source.replace(replayAnchor, `
  globalThis.custodyReplayProbe[trustedContinuationProof ? 'internalReplays' : 'externalReplays']++;
  ${replayAnchor}`);
const instrumented = new Module(kernelPath, module);
instrumented.filename = kernelPath;
instrumented.paths = module.paths;
instrumented._compile(source, kernelPath);
assert.deepStrictEqual(Object.keys(instrumented.exports).sort(), Object.keys(kernelModule).sort());
function counted(run) {
  globalThis.custodyReplayProbe = {internalResumes: 0, internalReplays: 0, externalReplays: 0};
  const value = run();
  return {value, counts: {...globalThis.custodyReplayProbe}};
}
const outcomes = {
  stepKernel_none: counted(() => instrumented.exports.stepKernel(
    kernel, request.input, projections, publicOptions('domain', 'none', {returnMeta: true}))),
  runStructural_none: counted(() => instrumented.exports.runStructural(
    kernel, projections, request.input, 4, CONFIGS.none)),
};
for (const config of Object.keys(CONFIGS)) {
  outcomes[`runner_${config}`] = counted(() => runToEnd(
    instrumented.exports, 'domain', config, request.input));
}
console.log(JSON.stringify(outcomes));
""")
        compatibility = actual["stepKernel_none"]
        assert compatibility["value"] == CUSTODY_DEV_RUN
        assert compatibility["counts"]["internalResumes"] > 0
        assert compatibility["counts"]["internalReplays"] > 0, compatibility
        assert compatibility["counts"]["externalReplays"] == 0
        trace = actual["runStructural_none"]
        assert trace["value"] == CUSTODY_DEV_STRUCTURAL["run"]
        assert trace["counts"]["internalResumes"] > 0
        assert trace["counts"]["internalReplays"] > 0, trace
        assert trace["counts"]["externalReplays"] == 0
        for config, replays in (("canonical", False), ("custom", True), ("none", True)):
            runner = actual[f"runner_{config}"]
            assert runner["value"] == {
                "kind": "terminal", "result": CUSTODY_DEV_RUN, "continuation": None,
            }
            assert runner["counts"]["internalResumes"] > 0, (config, runner)
            assert (runner["counts"]["internalReplays"] > 0) is replays, (config, runner)
            assert runner["counts"]["externalReplays"] == 0, (config, runner)

    def test_watchdog_fuel_and_stall_endings_end_as_on_dev(self):
        """(f) runs that end by the watchdog, by used-up fuel and by a stall."""
        actual = _run_custody_js(r"""
function fuel(count) {
  let list = null;
  for (let i = 0; i < count; i++) {
    list = muContainers.record([['head', null], ['tail', list]]);
  }
  return list;
}
const outcomes = {};
for (const [mode, config] of WAYS) {
  outcomes[`stepKernel/watchdog/${mode}/${config}`] = kernelModule.stepKernel(
    kernel, request.input, projections, publicOptions(mode, config, {returnMeta: true, maxSteps: 5}));
  outcomes[`stepKernel/fuel/${mode}/${config}`] = kernelModule.stepKernel(
    kernel, request.input, projections, publicOptions(mode, config, {returnMeta: true, kernelFuel: fuel(3)}));
  outcomes[`stepKernel/stall/${mode}/${config}`] = kernelModule.stepKernel(
    kernel, request.stall_input, projections, publicOptions(mode, config, {returnMeta: true}));
  outcomes[`runner/watchdog/${mode}/${config}`] = runToEnd(
    kernelModule, mode, config, request.input, 5);
  outcomes[`runner/fuel/${mode}/${config}`] = runToEnd(
    kernelModule, mode, config, request.input, 10000, fuel(3));
  outcomes[`runner/stall/${mode}/${config}`] = runToEnd(
    kernelModule, mode, config, request.stall_input);
}
for (const config of Object.keys(CONFIGS)) {
  outcomes[`runStructural/watchdog/${config}`] = runStructural(
    kernel, projections, request.input, 1, CONFIGS[config]);
  outcomes[`runStructural/stall/${config}`] = runStructural(
    kernel, projections, request.stall_input, 4, CONFIGS[config]);
  outcomes[`runAlgorithmWithBridge/limit/${config}`] = runAlgorithmWithBridge(
    kernel, request.input, projections, 0, CONFIGS[config]);
  outcomes[`runAlgorithmWithBridge/stall/${config}`] = runAlgorithmWithBridge(
    kernel, request.stall_input, projections, 200, CONFIGS[config]);
}
console.log(JSON.stringify(outcomes));
""")
        endings = {
            "watchdog": CUSTODY_DEV_WATCHDOG,
            "fuel": CUSTODY_DEV_FUEL,
            "stall": CUSTODY_DEV_STALL,
        }
        expected = {}
        for mode, config in CUSTODY_WAYS:
            for ending, result in endings.items():
                expected[f"stepKernel/{ending}/{mode}/{config}"] = result
                expected[f"runner/{ending}/{mode}/{config}"] = {
                    "kind": "terminal", "result": result, "continuation": None,
                }
        for config in ("canonical", "custom", "none"):
            expected[f"runStructural/watchdog/{config}"] = CUSTODY_DEV_STRUCTURAL["watchdog"]
            expected[f"runStructural/stall/{config}"] = CUSTODY_DEV_STRUCTURAL["stall"]
            expected[f"runAlgorithmWithBridge/limit/{config}"] = CUSTODY_REQUEST["input"]
            expected[f"runAlgorithmWithBridge/stall/{config}"] = CUSTODY_REQUEST["stall_input"]
        assert actual == expected

    def test_exported_packets_hold_kind_result_and_continuation_only(self):
        """(g) packets of stepKernel, _stepKernelCore and the runner."""
        actual = _run_custody_js(r"""
const outcomes = {};
for (const [mode, config] of WAYS) {
  const kernelInput = kernelInputFor(request.input);
  outcomes[`_stepKernelCore/continuation/${mode}/${config}`] = packetShape(
    coreStep(mode, config, kernelInput, request.input, null, null));
  outcomes[`_stepKernelCore/terminal/${mode}/${config}`] = packetShape(
    coreStep(mode, config, kernelInput, request.input, null, null, 1));
  const run = kernelModule._vmConfigTrust.makeStepKernelCoreRunner(CONFIGS[config]);
  outcomes[`runner/terminal/${mode}/${config}`] = packetShape(run(
    kernel, kernelInputFor(request.input), request.input, VALIDATORS[mode], 10000));
  outcomes[`stepKernel/continuation/${mode}/${config}`] = packetShape(kernelModule.stepKernel(
    kernel, request.input, projections, publicOptions(mode, config, {returnPacket: true})));
  outcomes[`stepKernel/terminal/${mode}/${config}`] = packetShape(kernelModule.stepKernel(
    kernel, request.input, projections, publicOptions(mode, config, {returnPacket: true, maxSteps: 1})));
}
console.log(JSON.stringify(outcomes));
""")
        expected = {}
        for mode, config in CUSTODY_WAYS:
            for export, kind in (
                ("_stepKernelCore", "continuation"),
                ("_stepKernelCore", "terminal"),
                ("runner", "terminal"),
                ("stepKernel", "continuation"),
                ("stepKernel", "terminal"),
            ):
                expected[f"{export}/{kind}/{mode}/{config}"] = {
                    "kind": kind, "keys": CUSTODY_PACKET_KEYS, "symbols": 0,
                }
        assert actual == expected

    def test_runner_started_with_handed_out_continuation_refuses_change_like_public_resume(self):
        """(i) the runner started with a continuation that _stepKernelCore handed out.

        The continuation after the first and after the fifth step of
        _stepKernelCore is the runner's argument, in both validation modes.
        Changed as in (a) or (b), it is refused with the SECURITY error that a
        public resume of it gets on dev; untouched, the run ends with dev's
        result in dev's number of steps. Dev's runner did so when no proof came
        with the continuation. The runner now does so whatever else the caller
        hands in with it: nothing, everything the packet held, or a hand-made
        proof; and it hands out no continuation of its own. A run that the
        runner starts without a continuation is case (a), not this one.
        """
        actual = _run_custody_js(r"""
const HANDED_IN = {
  continuation_only: () => [],
  everything_the_packet_held: handedOut => [handedOut.continuationProof],
  hand_made_proof: (handedOut, kernelInput, config) => [
    HAND_PROOFS.dev_fields_lookalike_token(handedOut.continuation, kernelInput, config),
  ],
};
const outcomes = {};
for (const [mode, config] of WAYS) {
  const other = untouchedStates(mode, config, request.other_input);
  for (const change of ['untouched', ...Object.keys(CHANGES)]) {
    for (const steps of request.changed_after_steps) {
      for (const handedIn of Object.keys(HANDED_IN)) {
        const kernelInput = kernelInputFor(request.input);
        const before = callerData(kernelInput);
        const outcome = {changed_sites: 0, runner_handed_out: 0};
        // The continuation that _stepKernelCore hands out after its first or fifth step.
        let handedOut = coreStep(mode, config, kernelInput, request.input, null, null);
        for (let call = 1; call < steps; call++) {
          handedOut = coreStep(mode, config, kernelInput, request.input,
                               handedOut.continuation, handedOut.continuationProof);
        }
        outcome.start_kind = handedOut.kind;
        outcome.start_steps_used = handedOut.continuation.steps_used;
        if (change !== 'untouched') {
          outcome.changed_sites = CHANGES[change](handedOut.continuation, steps, other, kernelInput);
        }
        outcome.public_resume_error = publicResumeError(mode, config, handedOut.continuation);
        const run = kernelModule._vmConfigTrust.makeStepKernelCoreRunner(CONFIGS[config]);
        try {
          // The continuation is the runner's argument, with what HANDED_IN names.
          let packet = run(kernel, kernelInput, request.input, VALIDATORS[mode], 10000,
                           undefined, handedOut.continuation,
                           ...HANDED_IN[handedIn](handedOut, kernelInput, config));
          // Drive it the way runAlgorithmWithBridge drove the runner on dev.
          while (packet.kind === 'continuation') {
            outcome.runner_handed_out += 1;
            packet = run(kernel, kernelInput, request.input, VALIDATORS[mode], 10000,
                         undefined, packet.continuation, packet.continuationProof);
          }
          outcome.kind = packet.kind;
          outcome.keys = Object.keys(packet).sort();
          outcome.result = packet.result;
        } catch (error) {
          outcome.error = error.message;
        }
        outcome.caller_data_unchanged = callerData(kernelInput) === before;
        outcomes[`${mode}/${config}/${change}/${steps}/${handedIn}`] = outcome;
      }
    }
  }
}
console.log(JSON.stringify(outcomes));
""")
        expected_keys = set()
        for mode, config in CUSTODY_WAYS:
            for change in ("untouched", *CUSTODY_CHANGES):
                for steps in CUSTODY_REQUEST["changed_after_steps"]:
                    for handed_in in (
                        "continuation_only", "everything_the_packet_held", "hand_made_proof",
                    ):
                        key = f"{mode}/{config}/{change}/{steps}/{handed_in}"
                        expected_keys.add(key)
                        outcome = actual[key]
                        started = {
                            "start_kind": "continuation",
                            "start_steps_used": steps,
                            "runner_handed_out": 0,
                            "caller_data_unchanged": True,
                        }
                        if change == "untouched":
                            # Dev's result in dev's number of steps.
                            assert outcome == {
                                **started,
                                "changed_sites": 0,
                                "public_resume_error": None,
                                "kind": "terminal",
                                "keys": CUSTODY_PACKET_KEYS,
                                "result": CUSTODY_DEV_RUN,
                            }, key
                            continue
                        if change == "other_state":
                            assert outcome["changed_sites"] == 1, (key, outcome)
                        else:
                            assert outcome["changed_sites"] >= 1, (key, outcome)
                        # Refused like a public resume, never another input's result.
                        assert outcome == {
                            **started,
                            "changed_sites": outcome["changed_sites"],
                            "public_resume_error": CUSTODY_PUBLIC_RESUME_ERROR,
                            "error": CUSTODY_PUBLIC_RESUME_ERROR,
                        }, key
        assert set(actual) == expected_keys
