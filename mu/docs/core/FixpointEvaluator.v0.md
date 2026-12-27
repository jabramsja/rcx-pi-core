<!--
DOC_STATUS
TYPE: IMPLEMENTATION
LAST_VERIFIED: 2026-12-27
OWNER: RCX Core Team
FOR_CURRENT_STATE: See STATUS.md and TASKS.md
GROUNDING_TESTS: mu/tests/l4_gates/test_fixpoint_evaluator_gate.py mu/tests/structural/test_execution_layer_truth_contract.py mu/tests/structural/test_seed_counts.py
-->

# The evaluator as a Mu program

This contract describes one bounded step of `[MU-FIXPOINT-PRODUCTION-PROOF]`.
RCX's evaluator, the kernel with its matcher and its substitution, is registered
as an ordinary Mu program, `mu/programs/fixpoint_evaluator.v1.json`, and runs on
the unchanged kernels of both hosts. The foundation description
[FixpointMetaCircularEvaluator.v0.md](FixpointMetaCircularEvaluator.v0.md) and
its test are unchanged.

## Decision card

| Field | Decision |
| --- | --- |
| Wave | `workingrcx-mu-evaluator-as-program-r2-2026-12-27` |
| Class / target | `L4_STRUCTURAL` / G8 |
| Workload | workload_target: execution_layer_truth |
| Structural artifact | `fixpoint_evaluator.v1.json`, the renamed image of every rule of `kernel.v1.json`, `match.v2.json` and `subst.v2.json`; ids and counts are pinned by `mu/seed_registry_manifest.v1.json` and `mu/tests/structural/test_seed_counts.py` |
| Registry | folder `programs`, status `production`, no dependencies, in the JavaScript command line view and locked set, no `run_algorithm` authority |
| Host code | unchanged, apart from the pinned hash of the seed registry in each host |

## The program

The program holds 28 rules and no other: the image of each rule of kernel.v1,
match.v2 and subst.v2, in the order of these three seeds and of the rules in
them. The image has the same pattern and body, except that each field name of
the table gets the prefix `q_`. The table is the set of the field names that
occur in the patterns and bodies of these rules, together with the four names
that a variable and the kernel's normal form use: `var`, `_type`, `head` and
`tail`. That makes 40 names, and none of them begins with `q_`. A rule's own
variable, a record whose one field is `var` and holds a text, stays as it is,
and so do all values. The id of an image is `fix_eval.` followed by the id of
its source.

The renaming is needed because the kernel keeps its own field names for itself
(domain validation refuses the reserved ones) and reads `var`, `head` and
`tail` in a program as its own. Under other names the same rules are a program
like any other. The image of match.var, for example, has the pattern field
`{"q_pattern_focus": {"q_var": {"var": "name"}}}`: the matcher's field `var` is
renamed, the rule's own variable `name` is not.

## The input

The evaluator starts from what the kernel itself starts from for a Mu program P
and an input x: the record with `_step`, the normal form of x, and `_projs`, the
linked list of P's rules in normal form. In that record each name of the table
is renamed, and here P's variables as well (`var` becomes `q_var`), because for
the evaluator they are data. In a normal form the field names of a user's data
stand as texts and not as field names, so the renaming does not mix them up.
P3 below has data with both `head` and `q_head`; its result keeps them as two
different texts, each with its own value, while the same renaming applied to
the data without the normal form would leave only one of them. The tests build
this record; no runtime module has code for it.

## Entry points

Three of the rules use a variable twice, the images of match.equal,
match.typed.descend and subst.lookup.found, so the program runs through the
kernel with the structural bridge, as on dev:

- Python: `run_mu_structural` with its default modes (the kernel with the
  structural bridge, domain validation), which also gives the trace.
- JavaScript: `runAlgorithmWithBridge`, one step per call, with the four
  compiled bundles of the kernel, the bridge, the matcher and the substitution,
  each checked against its registered seed.

JavaScript's `runStructural` refuses the program with `input.nonlinear_pattern`.
A `run_algorithm` request that names the program is refused in both hosts; the
program has no authority for it.

## Evidence

The gate `mu/tests/l4_gates/test_fixpoint_evaluator_gate.py` holds the cases
(a) to (h) and (j); case (i) is in
`mu/tests/structural/test_execution_layer_truth_contract.py` and case (k) in
`mu/tests/structural/test_seed_counts.py`. The small programs and their inputs,
as JSON:

| Program | Rules (pattern, body) | Input | Kernel result |
| --- | --- | --- | --- |
| P1 | `{"x": "start"}`, `{"x": "done"}` | `{"x": "other"}` | `{"x": "other"}` (no rule matches) |
| P2 | the rule of P1, then `{"x": "other"}`, `{"x": "found"}` | `{"x": "other"}` | `{"x": "found"}` |
| P3 | `{"a": {"var": "v"}, "b": {"var": "w"}}`, `{"c": {"var": "w"}, "d": {"var": "v"}}` | `{"a": {"head": "one", "q_head": "two"}, "b": "three"}` | `{"c": "three", "d": {"head": "one", "q_head": "two"}}` |
| P4 | `{"x": "start"}`, `{"x": "middle"}`; `{"x": "start"}`, `{"x": "second"}`; `{"x": "middle"}`, `{"x": "done"}` | `{"x": "start"}` | `{"x": "middle"}` |
| P5 | `{"a": {"var": "v"}}`, `{"b": {"var": "w"}}` | `{"a": "kept"}` | `{"b": {"_error": "unbound_variable", "_name": "w"}}` |

### What the two counts take in

`step_kernel_mu` hands out the states between two of its steps: 9, 30, 51, 21
and 30 of them for P1 to P5. After the last of them the kernel driver makes one
more step, kernel.subst_success after a substitution, or kernel.match_fail when
no rule matched, and then ends in host code: it recognizes the end and takes
the result out of the done marker itself, or gives back the input, without
applying kernel.stall or kernel.unwrap. Its own count of steps is therefore one
more than the number of states it hands out. The evaluator applies the images
of these rules as steps of its own: two after the kernel's last state, the
images of kernel.subst_success and kernel.unwrap, or three when no rule
matched, the images of kernel.match_fail, kernel.stall and kernel.unwrap. That
makes 12, 32, 53, 23 and 32 steps of the evaluator until nothing changes any
more.

### Cases

- (a) The file is the exact image of the three verified seeds, computed in the
  test from the seeds; for each seed, a changed rule without the same change in
  the file is noticed at that rule.
- (b) Each state that `step_kernel_mu` hands out for P1 to P5 is, renamed, the
  evaluator's state after the same number of steps; after the last of them come
  exactly the two or three images named above.
- (c) The evaluator's last state is the kernel's own result, renamed, as the
  kernel's last state carries it in normal form, and one more step leaves it
  unchanged in both hosts. For P3 it holds `head` and `q_head` as two different
  texts, each with its own value. For P4 it is what the first rule gives,
  applied once: not the second rule's result and not what the third would make
  of the first one's. For P5 the record with `_error` and `_name` stands in it,
  renamed, as the substitution puts it there, that is not in normal form.
- (d) Both hosts go through the same states in (b), (e), (f) and (g).
- (e) The evaluator interprets a program made of two of its own rules, the
  images of kernel.stall and kernel.unwrap taken from the registered file, on
  one of its own states: the state right before it applies the image of
  kernel.unwrap when it runs P2. It passes over the first rule: right after the
  image of kernel.match_fail its state is, in both hosts, the image of the
  kernel's state that goes on with the same input and the second rule alone,
  and that state occurs once. It applies the second rule and ends, after 37
  steps, in what the kernel gives when it applies the same two rules itself.
- (f) With a limit of five steps the run of P1 ends without a result: Python's
  driver reports that it did not stall, and one further step changes the last
  state, in both hosts alike.
- (g) Without the image of match.var the run of P3, and without the image of
  kernel.match_fail or of kernel.unwrap the run of P1, comes to its own end in
  both hosts before the limit of 200 steps, and its last state is not the
  kernel's result.
- (h) Python's trace names only rules of the program, the last rule applied in
  each run is the image of kernel.unwrap, and the five runs together apply each
  of the 28 rules. The bridge driver of JavaScript gives no trace; the equal
  states of (d) stand for it there.
- (i) In the execution-layer contract module, in Python: the verified program
  on P1 gives the kernel's result as a finite kernel trace; without the image of
  kernel.match_fail the run stalls before its limit, no entry of its trace is a
  used-up budget, and its last state is another one. In JavaScript, (c) on P1
  and (g) without kernel.match_fail show the same two outcomes.
- (j) JavaScript's `runStructural` refuses the program with
  `input.nonlinear_pattern`, while the 25 rules that use each variable once run
  there without an error. In both hosts a `run_algorithm` request that names
  the program is refused with `api.bad_request` and the reason that it is not an
  authorized algorithm seed; the same request with `rcx_engine_scheduler.v1.json`
  ends without an error and gives the request's input, an empty record, back.
- (k) The order test `test_done_projection_before_wrap` demands that every rule
  with `.done` in its id stands before every rule with `.wrap` in its id. The
  program holds the kernel's, the matcher's and the substitution's rules one
  after the other, so for this seed alone, by its name, the test compares a
  `.done` only with the `.wrap` rules whose id has the same part before the
  marker, those of its own machine: the matcher's pair and the substitution's
  pair. Every other seed is compared as before, and the test of the exact image
  in (a) pins the whole order of the 28 rules. The test beside it shows that the
  program's 28 ids pass under its name, that they are objected to under the name
  of each of the 22 other seeds, and that a swap of the matcher's pair or of the
  substitution's pair is objected to under its name.

A run of the evaluator hands back no continuation: in Python
`run_mu_structural` makes the whole run, and in JavaScript each call starts a
run of its own from the program's state. The comparison run of `step_kernel_mu`
hands each continuation back as it got it. The evidence therefore does not rest
on the still open check of changed continuations that a caller hands back,
which TASKS.md tracks.

### Running it

The tests that run a kernel carry the marks `slow` and `l4_expensive`. Within
one pytest process the gate module makes each run of a case once in each host
and shares it among the tests that read it. With several workers (`-n`) each
worker makes the runs that its own tests need, so the same run can be made in
more than one of them. The proof of case (i) makes runs of its own: with the
command below, which starts one process and names the contract module as well,
Python runs P1 and the run without the image of kernel.match_fail once more
there, through the evaluator. For the expected result it also runs the kernel
itself on P1 once more, because the contract module reads the gate module's
helpers through an import of its own, which keeps its own cache.

```bash
PYTHONHASHSEED=0 PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q -p no:cacheprovider \
  mu/tests/l4_gates/test_fixpoint_evaluator_gate.py \
  mu/tests/structural/test_execution_layer_truth_contract.py \
  mu/tests/structural/test_seed_counts.py
```

## Limits

The tests show what they run: these programs and these states. They do not show
that the evaluator runs itself with all 28 of its rules, that it can do so again
and again, that it treats each program as the kernel does, for example one whose
own pattern uses a variable twice, which none of these programs has, or that RCX
hosts itself: the outer steps are still made by the kernels of the two hosts.

Of the seven later obligations of
[FixpointMetaCircularEvaluator.v0.md](FixpointMetaCircularEvaluator.v0.md), this
gives evidence for the first, the step relation, with the programs that it runs,
and for a part of the second, the self-application, with a program of two of the
evaluator's own rules, one of which is applied. The trace that the second
obligation asks for, of an envelope with the evaluator as data that passes
through the evaluator, is still missing. It closes none of the seven obligations
and says nothing about the other five, among them the check of a fixed-point
witness.
