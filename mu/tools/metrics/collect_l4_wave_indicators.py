#!/usr/bin/env python3
"""
Collect L4 wave indicator metrics (v2.3.0).

Generates a JSON artifact with required indicator and provenance fields for
L4 contract enforcement.  Repo-state metrics (parity_diff_count,
net_host_semantic_delta) are deterministically computed from repo state.
Timing provenance metrics (repeat_run_speedup_ratio, step_growth_slope)
are environment-dependent but fail-closed.

Fail-closed policy: probe failures, timeouts, and unparseable outputs
abort with exit code 1 instead of silently coercing to zero/default values.

Usage:
    python tools/metrics/collect_l4_wave_indicators.py --wave-id <id> --output <path>
    python tools/metrics/collect_l4_wave_indicators.py --wave-id <id> --output <path> --range origin/dev...HEAD
    python tools/metrics/collect_l4_wave_indicators.py --wave-id <id> --output <path> --comparison-commit <sha>

Without --range or --comparison-commit the collector records HEAD as
comparison_commit and selects the staged files. With --comparison-commit it
records that commit and selects every path changed since it, committed or
staged, including a submodule whose recorded commit changed while Git's
configuration tells diffs to ignore that submodule. With --range it records
no comparison_commit and selects the paths the range changes. The two options
are one selector: when both are given, the last one wins. The selection is
read only to refuse an empty scope, in which case
no artifact is written. Every metric comes from a fixed probe of the
repository (the host-semantics ratchet, the JS debt check and a timed test
run); none of them reads the selected paths.

Exit codes:
    0 -> artifact written successfully
    1 -> required field could not be computed or probe failed
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

COLLECTOR_VERSION = "2.3.0"

_CANONICAL_GIT_OBJECT_ID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


class CollectorError(RuntimeError):
    """Raised when a probe or measurement fails (fail-closed)."""

METRIC_KEYS = {
    "repeat_run_speedup_ratio": (int, float),
    "parity_diff_count": (int,),
    "net_host_semantic_delta": (int,),
    "step_growth_slope": (int, float),
}

# Small, cheap probe command — runs 2 legacy-alias tests to produce
# wall-clock timing with minimal runtime cost.
PROBE_CMD = [
    sys.executable, "-m", "pytest",
    "tests/l4_gates/test_l4_governance_contract.py::TestLegacyAliasLock",
    "-q", "--tb=no", "--no-header",
]


def get_changed_files(
    git_range: str | None,
    comparison_commit: str | None = None,
) -> list[str]:
    """Return the collector's file selection: the paths in a collection's scope.

    - With ``git_range``: ``git diff --name-only <range>``.
    - With ``comparison_commit`` C:
      ``git diff --cached --no-renames --ignore-submodules=none --name-only
      -z C --``, the index compared with C. That is every path changed since
      C, committed or staged. A rename since C selects both its source and
      its target: ``--no-renames`` stops Git's rename detection from folding
      the source's deletion into the target's entry. A submodule whose
      recorded commit changed since C is selected even when Git's
      configuration tells diffs to ignore that submodule
      (``diff.ignoreSubmodules``, or the submodule's ``ignore`` setting in the
      repository configuration or in ``.gitmodules``):
      ``--ignore-submodules=none`` overrides each of those settings.
      Comparing the index with C never reads a submodule's work tree, so a
      submodule whose recorded commit is unchanged is not selected, whatever
      its work tree holds. The ``--`` ends the revisions, so a file or
      directory named after C cannot make C ambiguous. With ``-z``
      Git prints each path as it stores it and ends it with a NUL byte, so
      each selected path is the path's literal name: Git does not quote it
      and nothing trims it. The output is read as bytes, and each name is
      decoded as UTF-8, with surrogate escapes for bytes that are not UTF-8.
      A path whose only change is an unstaged edit, and an untracked file,
      are not selected.
    - With neither: ``git diff --cached --name-only``, the staged files.

    ``main()`` reads the selection only to refuse an empty scope. The metric
    probes never read it: each runs the same fixed probe whatever is selected.

    Fail-closed: raises CollectorError if both inputs are given, if the
    comparison commit is not a full Git object id, or if the git command fails.
    """
    if git_range and comparison_commit:
        raise CollectorError(
            "A git range and a comparison commit cannot both select files"
        )
    if git_range:
        cmd = ["git", "diff", "--name-only", git_range]
    elif comparison_commit:
        if _CANONICAL_GIT_OBJECT_ID_RE.fullmatch(comparison_commit) is None:
            raise CollectorError(
                f"Comparison commit {comparison_commit!r} is not a full "
                "lowercase Git object id"
            )
        result = subprocess.run(
            [
                "git", "diff", "--cached", "--no-renames", "--ignore-submodules=none",
                "--name-only", "-z", comparison_commit, "--",
            ],
            capture_output=True,
        )
        if result.returncode != 0:
            snippet = (result.stderr or result.stdout or b"").decode("utf-8", "replace")[:200]
            raise CollectorError(
                f"git diff failed (exit {result.returncode}): {snippet}"
            )
        return [
            name.decode("utf-8", "surrogateescape")
            for name in result.stdout.split(b"\0")
            if name
        ]
    else:
        cmd = ["git", "diff", "--cached", "--name-only"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        snippet = (result.stderr or result.stdout or "")[:200]
        raise CollectorError(
            f"git diff failed (exit {result.returncode}): {snippet}"
        )
    return [f for f in result.stdout.strip().split("\n") if f]


def resolve_staged_comparison_commit() -> str:
    """Resolve staged collection provenance from canonical Git HEAD authority.

    ``HEAD^{commit}`` both peels annotated tags and rejects any resolution that
    is not a commit.  Only Git's full lowercase SHA-1 or SHA-256 object identity
    is accepted; collection fails closed for every other result.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CollectorError(
            f"Unable to resolve staged comparison commit from HEAD: {exc}"
        ) from exc

    if result.returncode != 0:
        snippet = (result.stderr or result.stdout or "")[:200]
        raise CollectorError(
            "Unable to resolve staged comparison commit from HEAD "
            f"(git exit {result.returncode}): {snippet}"
        )

    comparison_commit = result.stdout.strip()
    if not comparison_commit:
        raise CollectorError(
            "Unable to resolve staged comparison commit from HEAD: empty output"
        )
    if _CANONICAL_GIT_OBJECT_ID_RE.fullmatch(comparison_commit) is None:
        raise CollectorError(
            "Unable to resolve staged comparison commit from HEAD: "
            f"malformed object identity {comparison_commit!r}"
        )
    return comparison_commit


def resolve_comparison_commit(comparison_commit: str) -> str:
    """Validate a supplied comparison commit before it is recorded.

    The commit must be a full lowercase Git object id (SHA-1 or SHA-256) that
    names a commit object, and it must be HEAD or an ancestor of HEAD.
    Fail-closed: raises CollectorError naming the commit otherwise.
    """
    if _CANONICAL_GIT_OBJECT_ID_RE.fullmatch(comparison_commit) is None:
        raise CollectorError(
            f"Comparison commit {comparison_commit!r} is not a full lowercase "
            "Git object id"
        )
    try:
        resolved = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{comparison_commit}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if resolved.returncode != 0 or resolved.stdout.strip() != comparison_commit:
            raise CollectorError(
                f"Comparison commit {comparison_commit} does not resolve to a commit"
            )
        ancestry = subprocess.run(
            ["git", "merge-base", "--is-ancestor", comparison_commit, "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CollectorError(
            f"Unable to validate comparison commit {comparison_commit}: {exc}"
        ) from exc
    if ancestry.returncode == 1:
        raise CollectorError(
            f"Comparison commit {comparison_commit} is not an ancestor of HEAD"
        )
    if ancestry.returncode != 0:
        snippet = (ancestry.stderr or ancestry.stdout or "")[:200]
        raise CollectorError(
            f"Unable to check comparison commit {comparison_commit} against HEAD "
            f"(git exit {ancestry.returncode}): {snippet}"
        )
    return comparison_commit


def compute_ratchet_net_delta() -> int:
    """Compute net host-semantics delta from ratchet probe (marker footprint).

    Runs check_host_semantics_ratchet.py --json and computes
    current_total - baseline_total. Fail-closed on probe errors.
    """
    checker = Path(__file__).resolve().parent.parent / "checks" / "check_host_semantics_ratchet.py"
    if not checker.exists():
        raise CollectorError(
            f"Host-semantics ratchet probe unavailable: missing script at '{checker}'"
        )

    try:
        proc = subprocess.run(
            [sys.executable, str(checker), "--json"],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise CollectorError(
            "Host-semantics ratchet probe timed out after 30s"
        ) from None
    if proc.returncode not in (0, 1):
        stderr = proc.stderr.strip() or "(no stderr)"
        raise CollectorError(
            f"Host-semantics ratchet probe failed (exit {proc.returncode}): {stderr}"
        )

    stdout = proc.stdout.strip()
    if not stdout:
        raise CollectorError("Host-semantics ratchet probe returned empty JSON output")

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise CollectorError(f"Ratchet probe JSON parse failed: {exc}") from None

    if not isinstance(data, dict) or "current" not in data or "baseline_counts" not in data:
        raise CollectorError("Ratchet probe missing required keys: 'current' and/or 'baseline_counts'")

    categories = ("host_iteration", "host_recursion", "host_builtin", "host_mutation")
    baseline_total = 0
    current_total = 0
    for substrate in ("python", "javascript"):
        base_sub = data.get("baseline_counts", {}).get(substrate, {})
        curr_sub = data.get("current", {}).get(substrate, {})
        for cat in categories:
            baseline_total += int(base_sub.get(cat, 0))
            current_total += int(curr_sub.get(cat, 0))

    return current_total - baseline_total


def count_parity_diffs() -> int:
    """Count JS debt markers as proxy for parity diff count.

    Fail-closed: raises CollectorError if the debt script fails or its
    output cannot be parsed for a JS debt count.
    """
    try:
        result = subprocess.run(
            ["bash", "tools/checks/check_js_debt.sh"],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise CollectorError(
            "check_js_debt.sh timed out after 30s"
        ) from None
    if result.returncode != 0:
        snippet = (result.stderr or result.stdout or "")[:200]
        raise CollectorError(
            f"check_js_debt.sh failed (exit {result.returncode}): {snippet}"
        )
    for line in result.stdout.split("\n"):
        if "JS debt" in line:
            m = re.search(r"JS debt.*?(\d+)", line)
            if m:
                return int(m.group(1))
    raise CollectorError(
        "check_js_debt.sh output did not contain parseable 'JS debt' count"
    )


def timed_probe() -> float:
    """Run a small fixed probe and return wall-clock seconds.

    Fail-closed: raises CollectorError if the probe command exits non-zero.
    """
    start = time.monotonic()
    try:
        result = subprocess.run(
            PROBE_CMD, capture_output=True, text=True, timeout=60,
            env={**os.environ, "PYTHONHASHSEED": "0"},
        )
    except subprocess.TimeoutExpired:
        raise CollectorError(
            "Probe command timed out after 60s"
        ) from None
    elapsed = round(time.monotonic() - start, 6)
    if result.returncode != 0:
        snippet = (result.stderr or result.stdout or "")[:200]
        raise CollectorError(
            f"Probe command failed (exit {result.returncode}): {snippet}"
        )
    return elapsed


def collect_repeat_run_raw() -> list[float]:
    """Two consecutive cheap probe runs → [t1, t2]."""
    t1 = timed_probe()
    t2 = timed_probe()
    return [t1, t2]


def collect_step_growth_points(raw_seconds: list[float]) -> list[dict]:
    """Generate step growth data points from repeat-run probe timings."""
    return [
        {"step": 1, "elapsed_seconds": round(raw_seconds[0], 6)},
        {"step": 2, "elapsed_seconds": round(raw_seconds[0] + raw_seconds[1], 6)},
    ]


def compute_slope(points: list[dict]) -> float:
    """Compute slope from step_growth_points: (y_last - y_first) / (x_last - x_first)."""
    first, last = points[0], points[-1]
    dx = last["step"] - first["step"]
    if dx == 0:
        return 0.0
    return round((last["elapsed_seconds"] - first["elapsed_seconds"]) / dx, 6)


class _SelectorAction(argparse.Action):
    """Store a file selector as (kind, value) in the shared ``selector`` slot.

    ``--range`` and ``--comparison-commit`` both choose the collector's file
    selection. They share one destination, so when both are given the last one
    wins, as with a repeated option. The commit executor's Step 5f relies on
    this: it appends the launch comparison commit to the declared collector
    command and passes every declared token through, so this parser still
    rejects any token it does not accept.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, (self.const, values))


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect L4 wave indicator metrics (v2)")
    parser.add_argument("--wave-id", required=True, help="Wave identifier")
    parser.add_argument("--output", required=True, help="Output JSON path")
    parser.add_argument(
        "--range",
        dest="selector",
        action=_SelectorAction,
        const="range",
        metavar="RANGE",
        help="Git range for diff analysis",
    )
    parser.add_argument(
        "--comparison-commit",
        dest="selector",
        action=_SelectorAction,
        const="comparison_commit",
        metavar="COMPARISON_COMMIT",
        help=(
            "Full commit id to collect against: recorded as comparison_commit; "
            "selects every path changed since it, committed or staged. "
            "With --range as well, the last of the two wins"
        ),
    )
    args = parser.parse_args()
    selector_kind, selector_value = args.selector or (None, None)
    git_range = selector_value if selector_kind == "range" else None
    requested_commit = selector_value if selector_kind == "comparison_commit" else None

    comparison_commit = None
    selection_commit = None
    if git_range is None:
        try:
            if requested_commit is None:
                comparison_commit = resolve_staged_comparison_commit()
            else:
                comparison_commit = resolve_comparison_commit(requested_commit)
                selection_commit = comparison_commit
        except CollectorError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    try:
        if selection_commit is None:
            scoped_files = get_changed_files(git_range)
        else:
            scoped_files = get_changed_files(None, comparison_commit=selection_commit)
    except CollectorError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if not scoped_files:
        if git_range:
            scope_hint = f"--range {git_range}"
        elif selection_commit:
            scope_hint = f"changes since comparison commit {selection_commit}"
        else:
            scope_hint = "staged files"
        print(
            f"ERROR: No changed files in {scope_hint}. "
            f"Provide a valid --range or stage files before collecting indicators.",
            file=sys.stderr,
        )
        return 1

    try:
        net_host_delta = compute_ratchet_net_delta()
    except CollectorError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        parity_diffs = count_parity_diffs()
    except CollectorError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    # Provenance: repeat-run timing
    try:
        raw_seconds = collect_repeat_run_raw()
    except CollectorError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if raw_seconds[1] <= 0:
        print(
            "ERROR: Second probe returned non-positive elapsed time "
            f"({raw_seconds[1]}); cannot compute speedup ratio.",
            file=sys.stderr,
        )
        return 1
    speedup_ratio = round(raw_seconds[0] / raw_seconds[1], 6)

    # Provenance: step growth
    growth_points = collect_step_growth_points(raw_seconds)
    slope = compute_slope(growth_points)

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    indicators = {
        "wave_id": args.wave_id,
        "repeat_run_speedup_ratio": speedup_ratio,
        "parity_diff_count": parity_diffs,
        "net_host_semantic_delta": net_host_delta,
        "step_growth_slope": slope,
        "repeat_run_raw_seconds": raw_seconds,
        "step_growth_points": growth_points,
        "parity_diff_source": "tools/checks/check_js_debt.sh",
        "collection_timestamp_utc": timestamp,
        "collector_version": COLLECTOR_VERSION,
    }
    if comparison_commit is not None:
        indicators["comparison_commit"] = comparison_commit

    # Validate core metric types
    for key, types in METRIC_KEYS.items():
        if key not in indicators:
            print(f"ERROR: Failed to compute required key: {key}", file=sys.stderr)
            return 1
        val = indicators[key]
        if isinstance(val, bool) or not isinstance(val, types):
            print(f"ERROR: Key '{key}' wrong type: {type(val).__name__}", file=sys.stderr)
            return 1

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(indicators, indent=2) + "\n", encoding="utf-8")
    print(f"Indicator artifact written: {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
