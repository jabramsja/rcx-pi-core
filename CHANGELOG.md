# Changelog

This file is a selected historical changelog, not the complete current
merge ledger. For live recent wave chronology, use `TASKS.md` plus
`git log --oneline`.

## 2026-12-27

### Mu evaluator as a Mu program: the kernel's rules run as a registered program (local Phase B; native delivery pending)

- New `mu/programs/fixpoint_evaluator.v1.json` holds 28 projections: the
  image of each projection of kernel.v1, match.v2 and subst.v2, in their
  order, with each of the 40 field names of their table (the names in their
  patterns and bodies, and var, _type, head and tail) prefixed by `q_`. A
  projection's own variables and all values stay as they are; each id is
  `fix_eval.` followed by the source id. Under these names the kernel reads
  the rules as an ordinary program and not as its own fields.
- The registry gets one entry (programs, production, no dependencies, in
  JavaScript's command line view and locked set, as
  `coinduction_prefix.v1.json` has it): 23 seeds, 18 of them in the command
  line view. Both hosts' pinned registry hash changes; no other runtime code
  changes. Three of the projections use a variable twice, so the program runs
  through the structural bridge: `run_mu_structural` in Python and
  `runAlgorithmWithBridge`, one step per call, in JavaScript. JavaScript's
  `runStructural` refuses it, and it gets no `run_algorithm` authority.
- New `test_fixpoint_evaluator_gate.py`: the file is the exact image of the
  three verified seeds, computed from them. For five small programs the
  evaluator goes through the kernel's own states (9, 30, 51, 21 and 30 of
  them) and ends in the kernel's result, renamed, with the same states in
  both hosts. It interprets a program of two of its own rules; a limit of five
  steps ends without a result; without each of three rules the run ends on
  another state; the five traces together apply all 28 projections; and
  `runStructural` and `run_algorithm` refuse the program.
  `test_execution_layer_truth_contract.py` gains one proof: the registered
  program gives the kernel's result for the first program as a finite trace,
  and without the image of `kernel.match_fail` it stalls earlier on another
  state.
- Counts and name lists change in `test_seed_counts.py`,
  `test_seed_loading_parity.py` and `test_growth_caps.py` (one more test
  module and one more core document). `test_done_projection_before_wrap`
  keeps its comparison for every other seed, each done projection with each
  wrap projection. For `fixpoint_evaluator.v1.json` alone, by its name, it
  compares a done projection only with the wrap projections whose id has the
  same part before the marker, those of its own machine, because this program
  holds the kernel's, the matcher's and the substitution's rules one after the
  other; the test of the exact image pins the whole order of the 28. A new test
  beside it shows that the program's 28 ids pass under its name, that they are
  objected to under the name of each of the 22 other seeds, and that a swap of
  the matcher's pair or of the substitution's pair is objected to under its
  name.
- New `FixpointEvaluator.v0.md` states the program, its input, the entry
  points, the evidence and the limits: finite step-relation evidence for these
  programs, not a self-run with all 28 rules, not a fixed point and not
  self-hosting. The foundation document and its test are unchanged.

### Mu continuation custody: a continuation stays inside the JS kernel module (local Phase B; native delivery pending)

- On dev, `_stepKernelCore` and the runner from
  `_vmConfigTrust.makeStepKernelCoreRunner` (which `runAlgorithmWithBridge`
  uses) handed callers each continuation together with a private proof that
  compares identities only. A caller could change the continuation in place,
  hand both back, and get another input's result: through the runner with
  domain validation and canonical bundles and with algorithm validation, and
  through `_stepKernelCore` with algorithm validation.
- The proof now counts only on a call that carries the module-private VM-config
  trust token, so only between two steps of the kernel module's own drivers,
  which pass it only with the continuation that the previous step returned to
  them. The runner drives its own continuations and returns the finished run;
  `runAlgorithmWithBridge` takes that terminal packet instead of looping over
  continuations. Every packet that leaves the module holds kind, result and
  continuation, as Python's does, and a continuation that a caller has held
  gets every check of a public resume. Results, termination reasons, step
  counts, traces, error texts, exports and where the kernel replays the
  binding between its own steps are as on dev. One driver loop moves from
  `runAlgorithmWithBridge` into the kernel module; no other loop, recursion,
  host builtin, inventory site or Python change is added.
- New regressions in `test_kernel_run_result_contract.py` change a handed-out
  continuation after its first and fifth step (another input's state, and the
  input's value replaced in place), hand it back with everything the packet
  held or with hand-made proofs, also as the argument that starts the runner,
  and require refusal with dev's public-resume SECURITY error or the input's
  own result; an untouched one that starts the runner ends with dev's result
  in dev's number of steps. They also pin dev's untouched results, run
  endings, replay counts and packet fields.
  `test_execution_layer_truth_contract.py` keeps the public-resume refusal and
  the untouched run alike in Python and JS.

## 2026-11-26

### Throughput R14: shared bounded validation (local Phase B; native delivery pending)

- Carry R13's reviewed candidate onto `baced34f`. R13 converged in Phase B
  (re-entry review GO, pre-commit supervisor COMMIT_GO), then its final docs
  check stopped the wave before commit: the docs sync report counted four
  git-ignored `.agents/skills` copies, written by the Codex desktop app's
  import sync, as unclassified markdown. Nothing was committed. All 22 carried
  files, the three closure records and the TASKS.md checkpoint matched the R14
  admission record byte for byte. Configured roles and models are unchanged,
  as are the 300-second ordinary leaf and the 7200-second validation ceiling.
- Docs checks ignore git-ignored markdown. `docs_sync_report.py`, including
  its docs/ subfolder discovery, and the walks in `test_doc_governance.py`
  now cover only markdown that git tracks or could add (`git ls-files --cached
  --others --exclude-standard`), through one shared helper. Every
  classification rule is unchanged. If git cannot list that set, the report
  exits 2 instead of walking the filesystem. On the new regression fixtures
  the HEAD report fails `--check` on ignored `.agents` and `.codex` copies and
  an ignored docs/ subfolder; the new report passes and still reports
  untracked, non-ignored markdown. The agent-memory exemption test also runs
  its probe through the report's rules explicitly, so it still fails if the
  registry entry regresses. `test_doc_governance.py` gains the `tools` shadow
  guard its sibling module already carries: collected after a `mu/tests/tools`
  module, as this wave's gate does, it failed to import at HEAD too.
- Two doc tests outside this wave's scope still walk the filesystem
  (`test_docs_registry_coverage.py`, `test_doc_placement_rules.py`), so
  ignored copies in a lane can still fail them. That is an owner-40 follow-up.
- R14's reproduction and handoff controls, the 20-run fixture series, and the
  declared fourteen-module gate and identical sweep bound to the
  admission-pinned catalog are recorded with their receipts in this wave's
  implementation evidence file. The rest of this entry is R13's history,
  carried with its candidate; its measurements are R13's.
- Carry R12's reviewed candidate onto `baced34f` (R13): R7's preserved shared
  validation execution, source-bound supervisor handoff, finite budget
  transport and typed HOLD propagation, with R8's handoff deltas, R10's
  implementer work, the reviewed Phase B heartbeat test fix, R11's
  founder-authorized test migration and fixture quoting fix, and R12's
  stale-import repair. R12 converged in Phase B (re-entry review GO,
  pre-commit supervisor COMMIT_GO) but committed nothing: the commit
  executor's pre-commit targeted gate failed one test that is new in the
  candidate, and recovery refused the tier-3 delegate's fixture fix because
  the launcher's log inside the lane counted as out-of-scope drift. R13 also
  carries that fixture fix. All 22 carried files, the three closure records
  and the TASKS.md checkpoint matched the admission record byte for byte.
  Configured roles and models are unchanged, as are the 300-second ordinary
  leaf and the 7200-second validation ceiling.
- Re-run the stale common-bytecode reproduction first: all 24 normal and `-B`
  controls passed (warm, stale, cold and absent caches). A same-size,
  same-mtime timestamp cache of a 9900-second ceiling sits beside source
  declaring 7200 seconds, and in every case the exact-bytes handoff refuses a
  9000-second request.
- Verify R12's stale-import repair. Each handoff dependency keeps the module
  code object its import actually ran. The supervisor's transaction keeps a
  registered pair only when that object equals the code the bound bytes
  compile to; otherwise it executes the bound source for both dependencies.
  The focused cached-client/stale-owner, retained-pair failure and bare
  supervisor-import controls (40 cases) and the complete client module (150
  tests) pass, and the code-object facts the witness relies on hold on
  Python 3.13.13.
- Review the recovery delegate's fixture fix. `retained_native_scratch` now
  sets repo-local `gc.auto 0` and `maintenance.auto false` before its first
  commit, so `git commit` no longer detaches an automatic maintenance repack
  that races the exact `.git` byte snapshot. Its new regression checks the
  config scope and that no maintenance child ran.
  `test_hybrid_child_receipts_and_live_environment_are_contained` passed 20
  consecutive fresh-process runs, each covering all three owner cases. No
  assertion was weakened.
- Verify the carried migration and quoting fix. The post-merge cleanup module
  passes 354 tests. With the shared runner unmutated, the seven migrated tests
  pass (151 cases), and each of seven injected runner regressions fails the
  tests that guard it. The JUnit-path regression passes for both native
  callers under a base temporary directory containing a space.
- Re-entry repair (pre-commit supervisor NEEDS_PHASE_B). The shared runner
  treated leader exit as completion. A descendant still holding the inherited
  output could therefore keep writing after the runner reported success and
  hashed the files. Reproduced: success after 0.10s with the descendant's
  output missing and the recorded hash invalidated, where the earlier
  captured-pipe behaviour waited 3.05s for both lines. The child now writes
  pipes that only the runner copies into the durable files. Completion needs
  leader exit and end-of-file on both streams within the same finite
  allowance. A writer still open at that boundary is a structured ownership
  HOLD, which every native caller transports before restoration or further
  admission. Timeout, interruption and release semantics are unchanged. A
  failed durable write or close is an execution error, never success. New
  real-process regressions cover the direct runner, both native gate callers
  and the supervisor's evidence restoration. Six of them fail on behavioural
  assertions against the pre-repair runner taught to claim completion at leader
  exit. The seventh is a termination-drain control: it guards against the
  drain manufacturing a HOLD, and fails there only on the new field. Two
  fault-injection tests cover the new error paths, and each fails under a
  mutation that removes its guard.
- Local measurements on the repaired candidate, which are not delivery claims:
  - Eight-job fixture: 3.86s in parallel against 12.38s serially (ratio 0.31,
    acceptance below 0.80), with identical identities.
  - Commit Step 8b: `test_phase_b_executor.py` (1520 tests) ran in 258.71s
    within its 600-second budget.
  - Hybrid recovery: the actual caller passed the four-target full selector
    as four ordered 300-second leaves with a clean scope audit and complete
    output. Its `test_phase_b_executor.py` leaf took 245.96s.
  - The declared eleven-module gate also ran through the supervisor's actual
    evidence path on the repaired runner. It passed with complete output, with
    no leaked writer held open past pytest's exit.
  - `test_hybrid_child_receipts_and_live_environment_are_contained` passed 20
    consecutive fresh-process runs again on the repaired runner.
  - R13's declared eleven-module gate and identical sweep, bound to the
    admission-pinned catalog, were recorded in R13's own evidence file, which
    stays with R13's preserved lane and is not carried here.
- A single validator item holding all four targets exceeds the 300-second leaf
  on this host. R12's first round timed out at 300.07s and held, as both R11
  runs did. That shape is a recorded fail-closed observation, not the
  criterion. Two questions remain owner-40 follow-ups: whether recovery
  delegates should get measured per-target allowances or split multi-module
  selections, and how the hybrid audit should treat the launcher's in-lane
  log.
- Native review, hooks, CI, merge and PRIMARY sync remain pending. Owner38
  retention and the open original PRs are unchanged.

## 2026-10-21

### PR1344 landed; R8 recovered; PR1341 closed; PR1329 coverage R10 in Phase B

- Closeout repair PR1344 merged final head `108e2cf3d6b85367a41f327d3bd6b76f4b0341be`
  at `cb6ab69c68b80464db386ac626bf739e42653805` on 2026-10-21T02:38:33Z.
  Captured PRIMARY records seven current-head CI successes on attempt1,
  MainSync, native successor COMPLETE and foreground launcher exit0.
- Fresh public R8 recovery reached RECOVERED/MOVED. Verified WD snapshot
  `6815ad24` retains its original source, raw index and history; old R8
  launcher exit1 and ESCALATED completion stay historical. PR1341 separately
  reached CLOSED_VERIFIED under operation `1a32f9f7f8b24c399e4f79a609cbd498`,
  retaining head `167dd035` and its branch. The old R8 manifest is unchanged.
- R9 `da269cfd` stopped after its 2400-second native pre-push timeout and three
  exhausted recovery attempts. Its local 239/239 pair, GO and staged L4 are
  historical; it has no PR, CI, merge or COMPLETE. Verified snapshots `2c714f5e`
  and `7a0895c2` retain committed bytes and the later staged packet demotion.
- R10 independently accounts for original PR1329's 20 paths/62 hunks at
  `537fb046`, against actual landed `cb6ab69c`. Current lifecycle production
  and tests are reviewed after PR1344; the removed one-time Mu exception stays
  superseded and default protection remains. The schema2 manifest targets only
  PR1329. Local results and source bindings belong in its implementation
  evidence; independent native review, generated/indexed authority and delivery
  remain pending, followed by separate public disposition after landing.
- Reconcile captured PRIMARY while preserving all 268 IDs, 44 ordered owners,
  history and native tracker-restoration anchors. The declared initial runtime
  context `9a4d39a1` admits pre-push 3600/baseline2400/outer3600 per invocation;
  physical config `7ce64811` is unchanged. Runner, retention, Mu, docs inventory,
  timeout/CI automation, permanent retry regression, tmux provisioning and
  linked-dev holds remain with their existing owners.

## 2026-10-20

### Landed closeout R4 (historical Phase B observation, before PR1344 landed)

- Fold exactly ten hash/mode-verified R3 code/test files against PR1343 merge
  `609270f0`. Observe exact remote PR/head/base/merge after wrapper timeout;
  never repeat an uncertain request. Retain continuation until successful
  closeout publication under the lifecycle completion lock.
- Bind restored canonical tracker notes to config/spec/route and the actual
  producer stage. Preserve the full receipt/package/index success path and
  adversarial drift refusals. Retain fixture module/clock isolation and all
  17 config refusals.
- Include dispatcher caller fixtures explicitly: initialize the real success
  status, keep successful continuation deletion, and use the public writer to
  prove byte-exact continuation retention after exact package-refresh failure.
  Record the earlier caller-test scope miss as a standing obligation.
- Expose fresh sealed landed recovery with one new request and exact current
  source/index/ref/stash/owner/receipt authority. Historical seals and interrupted
  or spent intents remain immutable; no live historical recovery is performed.
- Reconcile captured PRIMARY outside byte-exact native Ra/restoration anchors,
  preserving 268 IDs, 44 ordered owners and all history. Local validation and
  source/index bindings are in the R4 implementation evidence. Native review,
  generated/indexed authority, final gates and landing remain pending.
  Runner policy, deadlines, retention integration and runtime are unchanged.

### PR1329 / PR1341 coverage R8 (historical Phase B observation, before PR1343 landed)

- Account independently for original PR1329's 20 paths/62 hunks and failed
  R7 PR1341's 9 paths/14 hunks, retaining exact branches and source inventories.
  Attribute watcher adoption/protection to PR1333, the separate default-bus pin
  to PR1331, executor recovery to PR1334 and fixture changes to PR1339/PR1342.
  The aggregate parent alone is not evidence that each ancestor implemented them.
- Explicitly supersede the removed one-time Mu retirement exception with
  current default protection and guard/policy evidence. Keep tmux provisioning
  P2 OPEN under existing row40. R4 fixes stable birth identity, actual wait/reaping
  and query-failure cleanup; it does not establish availability or the cause of
  R7's initial release-positive child-presence failure.
- Preserve useful R7 tracker, owner-ledger and evidence-accounting contributions.
  Its corrected `167dd035` final inventory binds those artifact bytes only;
  historical `19f499d6` receipts and failed attempts are not retroactively approved.
  Reconcile captured PRIMARY regions while preserving 268 IDs, 44 ordered owners,
  all history and the exact outer-owned Ra restoration boundary.
- Record the complete eight-module gate and identical sweep with immutable
  command/environment/source/index receipts in R8 implementation evidence.
  Keep the required row40 report distinct from optional generated findings.
  Native indexed delivery, independent review and all publication/lifecycle
  stages remain pending. No production, workflow or fixture source is edited.

### Private tmux/process fixture R4 landed as PR1342

- PR1342 merged `68c6558502addb867ba78b3544eac427730ccd96` at
  `9e3323108d81561e31cb5b83e72cc21b13accca2` on 2026-10-20T10:11:26Z.
  Main synchronization, native COMPLETE and fresh attempt1 CI are separately
  recorded in the captured R4 evidence. Retain snapshot
  `3cc9fe25150bbd614ba87436828bab372c887ca7f2675390577e0c4d45625379`.
- PR1340/R6 had already landed at `5921cf35`; original PR1330/PR1338 remain
  CLOSED_VERIFIED. PR1329/PR1341 and independently owned PR1325/1335/1336/1337
  remain OPEN. Runner, retention, Mu and linked-dev ownership holds remain.
- Main startup's docs-inventory failure is distinct from the clean worktree's
  passing admission baseline. Existing row40 owns the inventory-boundary and
  stage-aware executor-envelope followups. Native 3600-to-5400 recovery was a
  temporary execution-envelope adjustment, not a durable fix or a test change.

### Private tmux/process fixture R4 (Phase B implementation; unmerged)

Historical implementation snapshot recorded before PR1342 landed. The following
unmerged/pending wording is preserved as the stage observed at that time.

- Compare a real waitable controller's PID, PPID and birth time while retaining
  startup/current command diagnostics and independent private-socket server
  identity. Add actual exec/title-transition and identity/server drift controls.
- Give the positive detached timeout fixture a real waiting parent. Require its
  child wait acknowledgement and actual absence before root termination, then
  run the unchanged production signal and release checks. Keep negative
  observation boundaries intact; add interrupted-fixture teardown and real
  unreaped-process controls. Linux fixture orphan adoption is scoped and restored.
- Retain both R7 CI failure logs. Attempt1's exact cause remains unproved;
  attempt2 demonstrates mutable command text with unchanged PID/PPID/birth.
  Record local commands and source/index bindings in the R4 implementation
  evidence. Independent native review and delivery stages remain pending.
- Reconcile captured PRIMARY history without replacing native tracker restore
  anchors; retain all 268 task IDs and 44 ordered owners. STATUS architecture,
  host debt, production executors and runtime semantics are unchanged.
- Re-entry repair: give fixture descendants a private cleanup pipe and unwind
  root waits, streams and descendant absence checks even after a teardown query
  failure. Preserve birth-checked signaling and propagate the original error.
  Add real-process persistent-query and changed-birth controls for waiting,
  open-pipe and reparented descendants; keep earlier gate receipts historical.

### Coverage PR1340 landed; originals PR1330 / PR1338 closed

- Captured native/provider evidence records PR1340 merged at
  `5921cf352db0f52aa469655371e8977c3f1a0848` on 2026-10-20T02:36:40Z,
  Main synchronized and lifecycle COMPLETE. The original PRs1330/1338 are
  CLOSED_VERIFIED with their branches retained. PR1339 was already landed.
- R7/PR1341 and original PR1329 remain OPEN/unmerged/HOLD after the two failed
  current-head CI attempts and correct scope rejection. Retention and R19
  remain unmerged. The following R6 entry is its historical Phase B observation.

### PR1330 and PR1338 coverage R6 (Phase B; unmerged)

- Account independently for PR1330's 7 paths/14 hunks and PR1338's 9 paths/20
  hunks at their exact retained heads. Cite actual PR1334 budget/recovery and
  PR1339 foreign-proof/watcher fixture lineage, including exact current-dev
  whole-file and source-range hashes. Historical packets, draft coverage,
  indicators and run receipts retain their original authority limits.
- Record PR1339 merge `ca6c3a93c176fc1da6b6bb6f0169edebf8c1a654`, actual Main
  synchronization and completed prior lifecycle. Reconcile the captured PRIMARY
  and its 15 recovered operator notes outside native Ra/restoration anchors,
  preserving 268 task IDs and 44 ordered owners. Keep the immutable R6 packet.
- Deliver a required standing report separate from optional bridge findings:
  partial stdout/stderr preservation has landed evidence; unchanged undersized
  retry suppression remains unproved. Native runner/R19, retention, Mu, monitor
  and linked dev ownership sync HOLD retain their existing owners.
- Local validation and its source-bound receipts belong in
  `reports/control_plane/workingrcx-fleet-pr-coverage-r6-2026-10-20_implementation_evidence.json`.
  Both original PRs remain OPEN. Native indexed indicators/growth applicability,
  independent review, precommit, full prepush, current-head CI, protected merge,
  Main sync and released ownership precede separately verified public lifecycle
  disposition. No production/fixture change, source retirement or purge.

### Private tmux fixture prerequisite actually landed

- PR1339 merged at `ca6c3a93c176fc1da6b6bb6f0169edebf8c1a654` on
  2026-10-20T00:51:26Z, with Main synchronized and native lifecycle COMPLETE.
  Its 14,882-pass/22-skip CI group and separate 1/516/154-pass groups apply to
  that landed head only. The following Phase B entry remains historical.

## 2026-10-19

### Private tmux watcher fixtures R3 (Phase B implementation, unmerged)

- Port only the three hash/mode-verified donor test deltas. Own and reap the
  private foreground tmux controller and its real watcher children; retain
  paused-parent HOLD, delayed reaping, writer/unknown-reader, identity/query
  refusals and teardown controls. Production release and claim guards stay intact.
- Reproduce premature restoration of the positive late-consumer observer, then
  retain coherent fresh OS observation only for the unchanged consumer. Restore
  the original observer before every adverse callback; preserve all 23 original
  cases and the R5 foreign-proof setup repair with three failure controls.
  Added controls verify fresh query counts and restoration on callback/consumer
  interruption, with actual released-process absence.
- Keep the generated packet untouched. Reconcile captured PRIMARY history
  outside byte-exact native Ra and restoration anchors, preserving 268 IDs and
  44 ordered owners. Exact local results and all limitations belong in
  `reports/control_plane/workingrcx-private-tmux-fixture-r3-2026-10-19_implementation_evidence.json`.
  Historical Linux zombies and R2's unknown changing PID remain qualified;
  refreshed native evidence, independent review, commit/prepush/CI/merge and
  PRIMARY synchronization remain required.

## 2026-10-13

### Native timeout recovery R4 (Phase B implementation)

- Correct the bridge round 1 dispatcher mismatch: native status-refresh
  continuation must match the supervisor step in its sealed checkpoint;
  existing post-reentry checkpoints retain their original default. Exercise
  generated native packets through both public dispatcher entry points, with
  exhausted-budget, stale-checkpoint, foreign-route and candidate-drift holds.
  Keep completed SDK work and prior approvals intact while one repair performs
  its owed review and validation.
- The round 1 reproduction gate also captured a conservative ancestry-change
  refusal during the identity-negative fixture's initial observation. Capture
  that initial identity from one real OS snapshot, ending the fixture boundary
  before PID-reuse, owner-loss, query-failure and permission injections. Preserve
  every no-signal assertion and production observation behavior. Exact failed
  and corrected gate receipts remain in the implementation evidence below.
- Bridge round 1 final local validation passes 2,839 tests in 305.08s, exit 0,
  with the declared command unchanged. Private-attribute integrity passes;
  three fixed 24-case real-process runs pass without retries. Retain both failed
  complete runs (8/2,832 and 11/2,828 failed/passed), their fixture diagnoses,
  and every source/hash/exit receipt. Outer native governance remains pending.
- Carry exactly eight independently restored R3 source/test paths after parent,
  hash and mode verification. Retain strict timeout release, canonical/inline
  ownership, detached-child, PID reuse, unresolved observation-gap and legacy
  cleanup controls. Production process observation remains conservative.
- Give positive release fixtures one fresh full OS snapshot per observation;
  retain real transport, parser, signaling and fresh absence checks. End that
  fixture boundary before adverse consumer injections. Real reparenting between
  the production observer's two queries explicitly produces uncertainty. The
  historical R3 assertNone failures do not establish their exact observer cause.
- Admit native commit-ready status-refresh NEEDS_PHASE_B through the existing
  sealed one-cycle latest-finding continuation. Bind the refreshed packet,
  completed owner, source/index/package, launch metadata and config before review
  and recheck before consumption. Preserve newest rejection on exhaustion and
  completed actor accounting; neither approval nor budget is refreshed.
- The complete donor baseline passed 2,792 tests. New status-refresh regressions
  first failed 15 cases with four rejection controls passing. Corrected focused
  coverage passes 120 cases plus two actor-interruption cases; exact commands,
  all failed fixture attempts and final validation belong in
  `reports/control_plane/workingrcx-native-timeout-recovery-r4-2026-10-13_implementation_evidence.json`.
  Preserve 268 tracker IDs, 44 ordered owners, every prior candidate line and the
  exact captured Ra section; retain PRIMARY history outside it. Indexed
  L4/Step5e, independent review, final COMMIT_GO, CI, merge and PRIMARY sync
  remain outer-owned and unclaimed.

### Preserved folder recovery R4 (Phase B implementation)

- Verify all ten restored donor hashes against comparison `27e35ed4` and carry
  their reviewed patches: exact live reader adoption, literal process discovery,
  explicitly protected sources, and committed-plan versus cleanup-enabler routing.
  Preserve the landed monitor default-bus pin and actual `primary_worktree_sync`
  held-transaction context. Merge, sync, package refresh and retirement stay distinct.
- Reproduce all eight private test accesses with the unchanged checker, then
  replace only the provisional private calls with public lifecycle completion,
  monitor health, persisted claim/release evidence and independent OS observations.
  Retain all nine literal-filename cases, writer/unknown-reader and identity-race
  negatives, both PID-absence controls, and independent classification-copy isolation.
  The five-module integrity check passes; 58 focused regressions pass in 17.11s.
  The exact declared six-module gate passes 2,248 tests in 187.90s, exit 0
  (188.175s process wall), with unchanged candidate hashes throughout execution.
  The base ordinary-enabler defect first reproduced in two real-Git cases with
  `git show` exit 128. Fresh complete six-module results, timings and hashes belong
  in `reports/control_plane/workingrcx-fleet-folder-recovery-r4-2026-10-13_implementation_evidence.json`.
- Reconcile current PRIMARY prose outside the byte-exact candidate Ra section,
  retaining 268 canonical IDs, 44 ordered owners and all historical outcomes.
  PR1332/1331 are merged; PRIMARY retains its HELD transaction and the older local
  development owner retains its genuine closeout HOLD. R1/R2 remain preserved and
  unmerged; R3 stopped before implementation. Keep both R2 300-second timeouts,
  retry_requested without an invented final count/time, packet refusal and failed
  continuation. Prior approvals do not approve this candidate.
- Preserve complete original PR1329 20-path/62-hunk and PR1330 7-path/14-hunk
  semantic provenance. Obsolete one-time physical authority is explicitly
  superseded. Final source-unchanged coverage/native disposition follows actual
  folder and separate retention landing; resumed PR1325 and useful work stay owned.
  Native tracker restoration, staging, generated governance, independent review,
  corrected-head CI, merge and separate PRIMARY sync remain outer-owned. No source
  retirement, retention implementation or PR closure is claimed by this wave.

## 2026-10-12

### Bounded authenticated clearance wording (Phase B local validation PASS)

- Accept the captured complete service sentence `Already looking forward to the
  next diff.` alongside `Nice work!`. Keep compact forms, full-message consumption,
  the 65,536-character limit, explicit head token and exact known footer. The
  classification, authentication, request/time, finding and merge gates are unchanged.
- Pin the complete PR1332 comment6132765003 as an offline fixture. Disposable real
  Git carriers exercise Step15, quota-history clearance and protected exact-head
  merge with fake remote/model I/O. Add both-form actor/request/head/time/pagination
  and mixed-content negatives, plus new-variant retained finding channels; preserve
  every baseline collected node and assertion. Baseline collection passed2,343,
  exit0; corrected cohort and unchanged integrity receipts are recorded in
  `reports/control_plane/workingrcx-local-review-clearance-format-r1-2026-10-12_2026-10-12_implementation_evidence.json`.
- Retain the first corrected-source gate:2,531passed/4failed in206.55s, exit1.
  The four new initial missing/wrong recorded-head cases exposed the fixture's
  reused request ID when native code posts a new request. Give that fake post a
  distinct ID and require the old response to HOLD; preserve the direct native
  binding rejection, baseline assertions and full failure output. Production
  authority is unchanged. The repeated complete declared cohort passed2,535tests
  in194.07s, exit0 (194.442s process wall); unchanged test integrity passed, exit0.
  All2,343baseline nodes and674original assertions remain, with192new cases.
  The final tracker bytes receive the same declared gate; its receipt remains
  separate in the implementation evidence.
- R10's native COMMIT_GO decisions, published e043 commit and green-gate38306008740
  are real historical outcomes: CI recorded14,381passed/22skipped, then516passed
  and154passed. The authenticated21:17:21Z service response names e043abde39;
  the strict parser rejected its courtesy sentence. Terminal snapshot586b37ae
  preserves122files/bridge integrity. Service review, native clearance, CI,
  publication, preservation and actual landing remain separate.
- Reconcile PRIMARY observations and the current checkpoint/to-do/rows38/40 under
  the existing owner. Retain268IDs,44owners, historical notes, R1 interruption,
  a705 approval=false, a928 negative review and R6/R7/R8/R9 terminal histories.
  Keep the same physical checkout, e043 comparison and original PR1332 branch.
  Cap175/64 and historical provenance remain unchanged; packet/indicator generation
  and indexed handoff verification belong to native automation.
- Fresh independent review, native final validation/commit/pre-push, corrected-head
  CI and authenticated full-PR review, protected PR1332 merge and PRIMARY sync
  remain required. Then verify PR1331 disposition, prepared folder work, separate
  retention and final coverage/native disposition/physical/useful-work obligations.
  Unlaunched v4 drafts require a fresh landed base; pausedPR1325, unrelated WIP,
  startup-canary and PRIMARY docs-registry limitations remain protected.


### Explicit original-PR candidate admission (R10 Phase B)

- R10 Phase B local validation PASS2204/150.33s, exit0 (185.489s process wall time). The exact
  docs-first complete-module cohort collects 2,204 cases and includes all 180
  original required nodes. Native producer, frozen-config packet, clean 175/64
  cap no-op and unchanged test-integrity checks pass. Execution receipts and
  source/index bindings belong in `reports/control_plane/workingrcx-local-review-legacy-history-r10-2026-10-12_2026-10-12_implementation_evidence.json`.
- The 15 carried paths are individually enumerated: TASKS/CHANGELOG are mutable,
  while the 13 source/historical files remain byte-exact, including the held R9
  packet, both preserved fixtures, cache-eviction regression and original
  negative assertions. Four own governance paths are separately admitted.
- R10 retains the exact existing PR branch and comparison parent85d0274.
  Actual rendered/locked producer checks include R5 positive, original R8
  omission, protected-branch and wrong-owner negatives. Indexed handoff and
  packet/cap checks must be repeated by native automation after outer staging.
  No generated cap transition exists; historical R5 provenance is unchanged.
- R9 REQUEST_CHANGES, corrected-config-required, launcher exit1 and no operator
  signals remain historical. Verified terminal snapshot1f885b33 restores63files.
  R8 remains stopped after the producer/consumer routing mismatch; three
  2204PASS runs, staged-only proofs and two COMMIT_GO receipts did not create a
  commit. Snapshot857cfd73 preserves wrong-base authority. Bounded restoration
  retained14candidate/59protected/187authority files and unchanged refs in the
  same checkout; no absent checkpoint is recreated.
- Reconcile PRIMARY observations, current checkpoint/to-do and ordered rows38/40
  while retaining268canonical IDs,44owners and every historical tracker note.
  Existing row40 retains exact collection/coverage, deliberate-owner-cancellation
  and branch-target/comparison continuity follow-ups. No source, loader, guard,
  cancellation fix or separate hardening prerequisite is admitted.
- Preserve R3 operator-error correction, R4 packet hold, R5 local commit/negative
  publication/failed pre-push, R6 failed/passing gates/QUESTION and both R7 failed
  gates/reviews. R7 operator interruption and subsequent automatic native retry
  are separate; lifecycle ESCALATED is not Phase B review-budget exhaustion.
  Original a705 remains approval=false and a928 remains negative; no old plan
  is republished at a new HEAD.
- Fresh native staging/review/commit/pre-push, corrected-head CI, complete current
  authenticated PR review, protected PR1332 merge and verified PRIMARY sync
  remain required. Then verify actual PR1331 remote disposition and the locked
  latest v3 folder, retention and coverage preparations in order. PRIMARY's v4
  drafts are observations only. Physical/registration/useful-work and pausedPR1325
  obligations, quota-stop policy and startup/docs-registry limits remain open.


### Admit complete-module validation for preserved fixtures (R8 Phase B)

- Fresh declared Phase B validation passed 2,204 tests in 127.78s, exit 0
  (128.598s process wall time). Collection verified all 180 required original
  nodes. Native packet, clean cap no-op and unchanged test-integrity gates pass;
  source, index, refs and old authority stayed unchanged. Final tracker edits
  receive the same declared gate; actual final result is bound in the evidence
  report. Independent native review, commit and landing remain pending.
- Carry exact R6 fixture bytes, every original negative assertion and the cache
  eviction regression. The source-bound 9,411-pass/1-skip R6 gate is historical
  support. Fresh admission uses the complete docs-first six-module cohort,
  retaining all 180 original nodes within 2,204 cases. Current execution and
  source/index evidence are recorded in
  `reports/control_plane/workingrcx-local-review-legacy-history-r8-2026-10-12_2026-10-12_implementation_evidence.json`.
- Keep both failed R7 gates (138 passed/1 collection error in 8.18s and 8.41s),
  both REQUEST_CHANGES reviews, the bounded operator interruption and launcher
  exit -15. Native transient-kill recovery then cleared the checkpoint, retried
  initial Phase A against the advanced packet and hard-failed at 09:28:42Z.
  Actual post-lock packet validation remains true. Lifecycle completion's three
  exhausted attempts and ESCALATED active-process-reference outcome are separate;
  no Phase B review-budget exhaustion is claimed. Pre-stop checkpoint values
  remain in the stop record; the absent original file is never recreated.
- Native Step5e requires exact clean HEAD/index/worktree cap bytes at 175/64,
  with historical R5 provenance and no generated transition. Repeat the actual
  frozen-config packet predicate and indexed cap-no-op check after outer staging.
  The packet and native indicator remain builder-owned.
- Reconcile latest PRIMARY observations, top checkpoint/to-do and both ordered
  rows38/40, retaining all 268 canonical IDs, 44 owners and historical notes.
  Row40 keeps the precise collection/coverage and deliberate-owner-cancellation
  follow-ups, including negative controls, the complete-module command,
  subprocess/PID identity and interrupted-checkpoint preservation. No source,
  loader, production guard, cancellation fix or new hardening wave is admitted.
- Preserve R3 operator-error correction, R4 packet hold, R5 local commit/negative
  history publication/failed pre-push and R6 failed/passing gates/QUESTION.
  Original a705 and a928 artifacts stay intact; a705 approval=false is never
  republished for a new HEAD. Fresh native review/commit, pre-push, corrected-head
  CI, complete authenticated current-request PR review, protected PR1332 merge
  and verified PRIMARY sync remain separate requirements. Then verify PR1331
  remote disposition and latest v2 folder, retention and final coverage inputs
  in order. Physical/registration/useful-work and pausedPR1325 obligations,
  quota-stop policy and startup/PRIMARY docs-registry limitations remain protected.

### Admit unchanged native cap no-op (R7 Phase B; focused gate held)

- Bridge round 1 remains blocked. At 09:14:15Z the exact locked focused command
  again exited 1 with 138 passed and 1 collection error in 8.41s (8.688s process
  wall time): `test_doc_freshness.py:37` cannot import
  `tools.docs.shared_doc_config`. Preserve both failed receipts and the separate
  successful R6 tools/growth receipt. The unchanged test-integrity gate and
  actual already-staged native packet/cap checks pass; all 52 protected paths,
  124 old authority records, frozen source hashes, refs and raw index remain
  exact. Reconcile PRIMARY's 09:12 observation and existing-owner cohort
  follow-up without running or admitting its proposed alternate command.
  Completion requires resolution through existing owner/native authority;
  no source/test change, new cap provenance or substitute gate is admitted.
- Carry the exact preserved R6 dispatcher and local-review fixture corrections,
  including every original assertion and the module-cache eviction regression.
  The bound complete R6 tools/growth run passed 9,411 tests with 1 skip in
  980.24s, exit 0 at 08:10:57Z; its failed predecessor remains separate evidence.
- Under standing founder autonomous same-owner scope, root admits the exact
  committed cap at 175/64. This is no new per-wave founder answer, cap budget
  or production-policy change. Actual native capture requires identical
  HEAD/index/worktree cap bytes, returns `preimage` with no new governed files,
  and has no generated path. R5 provenance remains historical; generated
  postimage verification applies only to a real generated transition, which
  would hold this no-op-only scope.
- Keep R5/R6 packets, evidence and indicators, the original R6 `QUESTION` and
  unclaimed terminal receipt byte-exact. Native lifecycle `ESCALATED` for active
  process references is a separate outcome; foreign references were not killed.
  The R3 operator-error correction and R4 packet hold remain separate history.
- Reconcile current PRIMARY observations with WT history, retaining all 268
  canonical IDs, 44 ordered owners and historical tracker notes. The R7 tracker
  sync note remains the sole L4 field authority; its native packet and indicator
  remain builder-owned. The unchanged private-attribute/import test-integrity
  gate passes. The exact focused regression/tracker command is held: 138 passed
  and 1 collection error in 8.18s, exit 1 (37.731s process wall time).
  `test_doc_freshness.py` cannot import `tools.docs.shared_doc_config`:
  `ModuleNotFoundError: No module named tools.docs`. All source hashes, the raw
  index and refs stayed unchanged. No source/test or alternate-command workaround
  is admitted; the own R7 implementation evidence retains the complete failure.
- R5 is locally committed at `85d02749642d704776e21eea332ceeb2e27a30f6`.
  Its verified a705 negative-history publication remains approval=false and its
  later failed pre-push remains distinct. Preserve a928 REQUEST_CHANGES; do not
  republish old plans for a new HEAD or inherit old approval.
- Outer staging must repeat actual frozen-config packet and indexed cap-no-op
  checks, followed by fresh native review/commit, pre-push, corrected-head CI,
  complete authenticated current-request PR review, protected ordered-parent
  PR1332 landing and verified PRIMARY sync. PR1331 remote disposition precedes
  the latest v2 WD folder, separate retention and final coverage preparations
  in that order, each after actual dependencies resolve. Physical/registration/
  preserved-useful-work obligations, paused PR1325, quota-stop policy and
  startup/PRIMARY docs-registry limitations remain open or protected.

### Repair shared local-review fixture consumers (R6 Phase B; held)

- Reproduce the dispatcher setup failure before adding its missing
  `carrier_repository` fixture import. The focused consumer then passes, and
  the first full native-context tools/growth run has no dispatcher setup errors.
  All 72 original dispatcher negative cases and their assertions remain.
- Capture the distinct broad failure with complete output: 1 failed, 9,409
  passed, 1 skipped in 951.14s. The legacy-recovery test fails at
  `sys.modules[__name__]` with a missing `tools.test_commit_executor_local_review`
  cache entry. Retain its fixture helpers directly and add a consumer regression
  that evicts that entry before running every original recovery assertion.
  No production code, module loader, checker exemption, skip or policy changes.
- The repeated full declared native-context tools/growth gate passed 9,411
  tests with 1 skip in 980.24s (exit 0; 980.746s process wall time), with
  stable source hashes and raw index. Both full runs retain exact argv/environment
  pins, complete stdout/stderr, elapsed time, exit and source hashes on the
  UUID-verified WD store, bound by the own implementation evidence JSON.
- The actual locked R6 packet passes its frozen-config native predicate.
  Completion remains HELD: at the required committed parent `85d02749642d704776e21eea332ceeb2e27a30f6`,
  the actual HEAD/index has no new governed files. Native cap classification is
  `preimage`, with no R6 generated postimage; the generated-candidate verifier
  rejects that absence. Leave numerical caps 175/64 and committed R5 cap bytes
  unchanged. Fresh owner admission must reconcile the locked requirement with
  this existing-file-only wave; no handwritten provenance or guard changes.
- Reconcile PRIMARY admission baseline `2105ea76…` and later phase-specific
  observations while retaining all 268 canonical IDs, 44 ordered owners and
  historical tracker notes. Preserve the R3 operator-error correction and R4
  packet hold. R5 is the reviewed local commit `85d0274`, with four COMMIT_GO
  receipts and verified approval=false history publication, followed by a
  separate failed pre-push and native escalation. Earlier R5 prose below is its
  pre-commit observation, not current landing status.
- All protected production and old authority, original a705 artifacts, a928
  negative receipt, published negative intent/seal and the exact native R5
  packet demotion remain intact. Native staging, indexed verification, fresh
  review/commit, push, current-head CI/full-PR approval, protected PR1332 merge
  and verified PRIMARY sync remain pending. PR1331 disposition, prepared useful
  folder work, separate retention, final coverage/native disposition and fresh
  physical/registration/useful-work obligations remain with existing row38/row40.
  Paused PR1325, quota-stop policy and startup/docs-registry limitations remain.

### Preserve exact native packet authority (R5 pre-commit Phase B observation)

- Carry the independently preserved R4 implementation with all production
  source and tests frozen. Materialize the entire native HEAD/index-derived
  R5 cap postimage; only the two R4 provenance suffixes change and numerical
  caps remain 175/64. All 114 local-review test definitions stay byte-exact.
- The actual locked R5 packet passes the existing launcher predicate against
  the frozen config. Its seven launcher headings and body are untouched;
  implementation prose and diagnostics belong in the R5 implementation JSON
  and hash-bound external evidence on the UUID-resolved WD recovery volume.
- Preserve the R4 packet's failing predicate and operator stop after final
  native pytest passed at 04:57:17Z. The unsupported implementation-evidence
  heading caused that hold; the supported indicator machine section needs no
  guard change. Retain the separate R3 operator-error correction and all old
  verdicts, receipts, budgets and the R1 IN_FLIGHT checkpoint.
- Reconcile PRIMARY TASKS admission baseline `649ed45b…`, retaining all
  268 canonical IDs, 44 ordered owners and every historical tracker line.
  Only R5's newly collected indicator is active; R2/R3/R4 remain history.
- The full declared five-selector/four-worker gate passes 2,935 tests in
  153.01s, exit 0, with stable source hashes and raw index. The exact pinned
  public a705 history plan passes with approval=false; original bytes/modes,
  all 543 refs, HEAD/branch/index and the a928 ERROR/REQUEST_CHANGES binding
  remain unchanged. All 43 protected paths and 79 old authority records match
  admission. Exact argv, environment, output, timings and current hashes are
  in the R5 implementation JSON, with large diagnostics bound externally.
- The cap worktree matches R5; the unchanged actual index retains R4 bytes.
  Outer native staging and independent repeats of the SAME actual packet
  predicate and indexed-cap classifier after staging and before commit remain
  required. No current review, commit, live recovery or landing is claimed.
- Fresh native supervision/commit, explicit recovery from reviewed committed
  code, corrected-head CI and authenticated complete-PR review/aggregate
  clearance precede protected PR1332 landing and verified PRIMARY sync.
  PR1331 disposition, prepared useful folder work, separate deduplicated
  retention, final coverage/native disposition and physical/registration/useful
  work remain open. Paused PR1325 and the main repository remain protected.

### Reconcile carried growth-cap provenance (R4 Phase B; uncommitted)

- Materialize the entire exact R4 postimage from the existing native HEAD/index
  computation. Only the two inherited R2 provenance suffixes change; numerical
  caps remain 175/64. Production executors and strict authority guards are frozen.
- The preserved prior-wave rejection/preservation/demotion regression passes
  unchanged. Add a real-Git positive control requiring exact index and worktree
  agreement before current-wave settlement, with no further cap increment.
  All 112 pre-existing local-review tests and the preserved regression retain
  their exact definitions, assertions and parameter cases; no fixture fix needed.
- Scoped private-attribute integrity passes. The full declared five-selector,
  four-worker gate passes 2,935 tests in 166.22s with stable source hashes.
  The pinned actual a705 read-only plan succeeds with approval=false; the
  separate a928 ERROR/REQUEST_CHANGES binding and default orphan hold remain.
  Exact argv, output, timing, source hashes and external diagnostic bindings
  are in the R4 implementation evidence.
- Reconcile PRIMARY TASKS admission baseline `5833b7b3…`, retaining all 268 IDs,
  44 ordered owners and historical tracker notes. Preserve the correction that
  root interrupted an admitted R3 regression after an incorrect scope inference;
  no delegate scope violation or executor defect was established. Only R4's
  indicator is active; R2/R3 indicators remain immutable historical artifacts.
- This implementer corrected the worktree only. The actual index still carries
  R2 bytes and native classification remains invalid pending outer staging.
  Fresh verification of both actual surfaces, independent review and native
  commit precede explicit recovery from reviewed committed code, corrected-head
  CI/full-PR review, protected PR1332 landing and verified PRIMARY sync. PR1331
  disposition, folder work, separate retention, final disposition and physical
  obligations remain open. All 39 protected files and 60 old authority records
  remain unchanged; no live recovery, staging, commit or landing is claimed here.

## 2026-10-11


### Bound legacy interruption commentary and full-review workers (R3 Phase B; uncommitted)

- Hold unknown or refusal-bearing commentary unless the complete message sequence
  exactly matches the neutral interruption or the preserved original a705 progress
  evidence. Preserve Git/remote-base identity, independent provenance, original
  artifacts, default orphan/same-content holds and all fresh-review requirements.
- Use four workers for the exact full local-review module, including its history
  module mixture. Keep its caller deadline and all existing fleet/ordinary/node
  policies. Public fixtures cover exact argv, foreign-target rejection, real child
  failures/deadlines, provider isolation and temporary-directory cleanup.
- Validation: 179 focused controls and scoped private-attribute integrity pass.
  The unchanged full declared four-selector gate passes 2,927 tests in 143.24s.
  The initial full run exposed a missing reusable fixture import and asynchronous
  pager writes; fixture-only corrections retain all existing assertions/cases.
  Final actual a705 read-only planning and a928 historical binding pass; default
  orphan admission remains held. Exact commands, output,
  timing and hashes are in the R3 implementation evidence. No earlier R2 result
  validates these changes: its later refusal finding and exhausted three-attempt
  recovery remain terminal history, with no durable final per-case third result.
- Reconcile PRIMARY baseline `21b24e23…`, retaining 268 IDs, 44 ordered owners and
  prior negative notes. Native approval/commit, live recovery, CI/full-PR review,
  protected landing and PRIMARY sync precede folder, separate retention, final
  disposition and physical cleanup. All protected governance remains unchanged.


### Finish preserved legacy review-history recovery (R2 Phase B; unmerged)

- Reproduce the actual a705 read-only plan hold and bind recovery to the exact
  origin repository, fetch mapping and direct remote base. Stale local `dev`
  no longer selects recovery authority. Preserve full historical diff/identity
  proof; reject missing, altered or ambiguous remote evidence without fetching
  or moving refs. Revalidate that authority on apply, verify and admission.
- Extend public real-Git fixtures for stale/absent local bases and incorrect
  remote identity, mapping and refs. Preserve default orphan/same-content holds,
  append-only negative recovery provenance and fresh CI/review/merge requirements.
- Declared gate: 1,281 passed in 237.13s with stable source hashes. The scoped
  private-attribute checker and pinned actual-history read-only plan pass; live
  default orphan admission still holds. Exact results are in the R2 evidence.
  Inherited R1
  packet/evidence/advisory remain unchanged historical input; its interrupted
  third gate and unknown actor outcome are not current validation or approval.
- Reconcile PRIMARY TASKS checkpoint `114c54c6…`, preserving 268 task IDs,
  44 ordered owners, restored R2/R3/R4 notes and all previous negative findings.
  R6 remains local, PR1332 unmerged and live recovery unpublished. Native
  approval/commit/landing and verified PRIMARY sync precede the open folder,
  retention, final disposition and physical cleanup obligations. Row40 retains
  future deterministic recovery of interrupted implementers with unknown outcome.

## 2026-10-09

### Recover preserved interrupted legacy review history explicitly (historical R1 Phase B; unfinished, unmerged)

- Add a read-only native recovery plan and explicit append-only apply/verify
  operation. Pin the preservation binding, independently restored bytes/modes,
  complete original Git PR diff, repository/PR/branches and native job/turn.
  Recovery records current provenance and unknown interruption cause separately
  from original reviewer receipts; it never supplies approval or resets a budget.
- Retain default orphan, corruption, refusal, ambiguity and concurrent-owner
  holds. Original and same-content descendants remain stopped; corrected content
  requires fresh authenticated review, CI and the protected merge path. Recheck
  recovered history on resumes and at protected merge admission.
- R6 is committed locally at `e75ce9f7db3fd66cb240026e75f7066d68b9f6fc`,
  held before push/landing. Preserve the exact a705 files, complete a928 negative
  receipt, all R2-R6 repairs/governance and restored R2/R3/R4 tracker notes.
  Reconcile PRIMARY checkpoint `ec5cc2b7…` with 268 IDs and 44 ordered owners.
  Live recovery, current-wave commit and landing remain outer-owned; retain
  folder, separate retention, final disposition/cleanup and paused PR1325 work.
- Exact validation runs, failures if any, source hashes and the read-only actual
  history plan are recorded in this wave's implementation evidence. The R6
  entry below records its earlier Phase B state, before its local commit.

### Bind tracker recovery to the current supervisor failure (R6 Phase B; unmerged)

- Reproduce the 820968-byte captured-stream defect through the public recovery
  entrypoint in disposable Git repositories: the complete provider/tool stream
  removed three historical tracker additions, while its terminal result alone
  selected `needs_phase_b` and preserved TASKS/index bytes. Neither replay
  matched a learned pattern.
- Read one coherent supervisor failure with the existing strict terminal
  parser; exclude incidental source, tool and document output from tracker
  authority. Require an explicit current finding and matching recovery wave
  before deletion, including learned routes and direct action entry. Preserve
  complete raw diagnostics, existing Phase A policy, legitimate tracker repair,
  anchored negation and mixed-positive controls.
- Restore the exact three R2/R3/R4 notes from verified snapshot `d2333765…`.
  Reconcile PRIMARY checkpoint `f8f8cac9…`, retaining 268 canonical task IDs and
  44 ordered owners, and update the active checkpoint/to-do to R6. Retain R5's
  original evidence payload as history and append the later packet-fixture and
  timeout-diagnostic corrections, hashes, validation and scope exceptions.
  Supervisor343c3277's `NEEDS_PHASE_B` remains a negative historical verdict.
- Local focused validation passes 182 recovery/classifier/timeout controls and
  12 historical packet/index/builder controls. The full declared gate passes
  3,675 tests in 265.41 seconds, exit 0, with six stable source/test hashes.
  Commands, hashes, retained failed-run diagnostics and complete outputs are
  recorded in the R6 implementation evidence. All four carried source/test files, ten R2/R3/R4 governance files
  and the R5 packet/indicator/advisory remain admission-byte-exact.
- Actual indexed preparation, fresh independent approval, corrected-head CI and
  complete-PR review, protected landing and separately verified PRIMARY sync
  remain outer-owned. Row38 retains landing, useful folder work, separate
  deduplicated retention and PR disposition; row40 retains remaining automatic
  lifecycle/validation follow-ups. Paused PR1325 remains open.

### Verify historical local-review verdicts before fresh admission (R4 Phase B; unmerged)

- Reproduce all three receipt-relabeling cases with the actual f36 native-v1
  producer in disposable Git/provider fixtures. R3 admitted a second review
  for identical candidate/request identity with unchanged negative raw evidence;
  R3's passing tests and Phase B GO did not clear that operator finding.
- Require a claimed historical approval to retain the complete native artifact
  inventory, matching original/observed hashes, reviewed diff identity and a
  successful completed outcome. Parse the retained raw verdict with the native
  validator and require exact agreement with the receipt before fresh admission.
  Conflicting, missing, damaged or unapproved evidence holds without new review,
  recovery, remediation, backoff or merge; original evidence is never rewritten.
- Add actual historical-producer and public-continuation regressions, including
  genuine old approval and corrected-candidate controls. Preserve every earlier
  test definition, canonical owner/lock and terminal transport fence, and all
  six R2/R3 governance files byte-for-byte. Reconcile PRIMARY TASKS checkpoint
  `67bb2913ea1e30f3eef718781723022daa0476c35cf7645725d5b630ec46003c`
  while retaining all 268 canonical task IDs and 44 ordered owners.
- The full declared three-module four-worker worksteal gate passes 3,497 tests
  in 249.08 seconds, exit 0, after the private-attribute test-integrity repair;
  the earlier 254.17-second pass remains recorded. The concurrent-admission
  regression now writes a native continuation and enters through the public
  pipeline API, with checks that no extra review runs and original evidence
  stays intact.
  The private-attribute checker and 65 focused serial cases also pass. This
  changes one existing test body; all other test definitions and all six R2/R3
  governance files remain byte-exact. Source/test hashes stayed stable during
  the gate. Exact probes,
  validation runs (including the initial approval-fixture failure), hashes and
  proof limits are in
  `reports/control_plane/workingrcx-local-review-terminal-r4-2026-10-09_2026-10-09_implementation_evidence.json`.
  Native staging, final indexed authority, independent approvals, corrected-head
  CI/full-PR review, protected landing and separately verified PRIMARY sync
  remain pending. Rows38/40 retain PR/folder/useful-work and separate retention
  obligations; preserved and tested work is not merged work.

### Bind failed native local reviews across governed buses (R3 Phase B; unmerged)

- Reproduce the active-bus admission gap with the native CLI and production
  continuation: an identical rejected candidate/request obtained two reviews
  after a bus change, with unchanged original evidence and zero recovery,
  remediation or merge calls.
- Publish candidate/request admission in a fixed repository-owned directory
  before provider entry, serialize admission, and retain original bus-local
  evidence. Read compatible historical receipts only from governed root buses.
  Historical negatives and interrupted attempts stop reentry; historical
  approvals require fresh review. Damaged evidence holds for governed repair.
- Extend the three existing modules with fresh-bus native/public controls,
  corrected input, empty commits, legacy receipts, identity separation,
  tampering, interruption and concurrency. The final declared gate passes
  3,433 tests in 879.18 seconds, exit 0, with stable source/test hashes. The
  earlier two new-fixture failures and 3,423 passes remain recorded; the repaired
  fixtures and damaged-directory hold also pass 19 focused storage controls.
  Commands, output, timing and source hashes are in
  `reports/control_plane/workingrcx-local-review-terminal-r3-2026-10-09_2026-10-09_implementation_evidence.json`.
- Reconcile PRIMARY checkpoint `bbdfc59052379befdcdd956f97b3bdef4029c2fd894247b509a13e6499bc87a6`
  into candidate history, preserving 268 canonical task IDs and 44 ordered
  owners. Retain the three R2 governance files byte-for-byte. R2's 3,327-test
  pass and Phase B GO remain historical; differing supervisor envelopes yielded
  no accepted receipt. Native staging, generated governance, final approvals,
  corrected-head CI/review, commit/landing and actual PRIMARY sync remain pending.

### Make native local-review failures terminal (Phase B; unmerged)

- Retain adapter refusal metadata, process exit status, complete available raw
  streams, reviewer/job/turn identity, full verdicts and evidence hashes in the
  native local-review receipt and typed terminal result.
- Persist the candidate/request attempt before reviewer entry. Negative or
  interrupted attempts stop native reentry before review, remediation or merge;
  a corrected head requires fresh governed review. Prior receipts remain intact.
- Parse one bound terminal commit result through direct, surface and chained
  dispatcher paths, and fence it before recovery learning, remediation or
  backoff. Preserve unrelated transient recovery and existing approval/merge
  protections. Exercise real producers and consumers with isolated external I/O.
- The declared full three-module gate passes: 3,327 tests in 732.48 seconds,
  exit 0, with unchanged source/test hashes throughout the run. The initial
  reproduction recorded six missing-terminal-field failures and 3,251 passes;
  the first correction run recorded eight failures and 3,317 passes before
  repairing merge-protection ordering, the tier expectation and chain fixtures.
  Exact commands, outputs, timings and hashes remain in the own implementation
  evidence; no failed run was discarded and no existing test was disabled.
- Synchronize the exact PRIMARY TASKS checkpoint into candidate documentation,
  retaining all 268 task IDs, 44 ordered owners and native historical notes.
  Targeted-gate-budget R2 committed `f36b982b8b45774cf68fc621acf0d9727d72e6d5`
  and passed CI, then received REQUEST_CHANGES from complete-PR review. The
  finding used source probes; it was not an observed live provider refusal.
  Native final governance, fresh CI/review, landing and verified PRIMARY sync
  remain pending, with PR/folder/retention follow-ups owned by rows38/40.

### Finish targeted pytest budgets with adjacent receipt coverage (R2 Phase B; landing pending)

- Allocate 600 seconds only to the exact full Phase B and lifecycle modules;
  retain the fleet module's 900 seconds, ordinary/node/foreign selectors' 240
  seconds, summed mixed gates, caller maxima and bounded fleet parallelism.
- Reuse pending PR1330 commit `817e470362ef632b60ab13bb4321571676f564ee`'s
  lifecycle policy and every meaningful budget/failure regression case. Local
  reuse does not establish landed coverage or PR disposition; fresh full-PR CI
  and later native verification remain required.
- Preserve complete available timeout progress, including byte/text/absent
  streams, and retain the actual pytest command plus selected deadline through
  Step8b's failure result. Success, nonzero and collection behavior stay intact.
  Existing tests cover the real runner and public pipeline failure boundary with
  disposable Git/receipt fixtures and isolated external effects.
- Carry both terminal-result R1 and R2 packets, implementation evidence and
  indicators as preserved predecessors. R2 stopped after the 480-second Step8b
  gate and three nonexistent-module recovery requests. Its later 2,154-pass,
  473.648-second diagnostic leaves the original interruption unidentified.
  Protected parser/Phase B/review/merge code remains unchanged.
- Preserve targeted-gate-budget R1 as an unfinished predecessor: its gate began
  at 09:01:14Z and was interrupted, with no completed gate result or final receipt.
  R2 updates only the three admitted receipt policy methods to 600/840 seconds,
  including the timeout fixture; every other receipt-test byte remains intact.
- Fresh R2 validation: 2482 passed in 532.02s (0:08:52), exit 0; the entire receipt gate
  class separately passes 22 tests in 4.51s, exit 0. Source/test hashes are stable
  across both runs. Exact commands, output, timing and source identity are in
  `reports/control_plane/workingrcx-targeted-gate-budget-r2-2026-10-09_2026-10-09_implementation_evidence.json`.
  Native final gates, approvals, current-head CI/review, conditional individual
  finding disposition, landing and separately verified PRIMARY sync remain
  pipeline-owned. Producer retention and remaining PR/cleanup obligations stay open.

### Complete PR1332 terminal-result repair with R2 indexed packet authority (stopped, preserved unmerged)

- Retain the R1 dispatcher repair, actual producer-format and dispatcher-route
  regressions, and all ten recovery-added real-builder cases. Add two cases
  separating parser observations from authorization wording without changing
  commit enforcement or the Phase B producer.
- The complete R2 packet passes the actual positive/negative predicates and the
  indexed reader plus real Phase B selector/builder in temporary Git fixtures.
  The existing PR1332 branch is retained; negative controls keep their prior
  handoff and Git identity intact. The fresh production probe corrects both
  parent parser failures and preserves both positive controls.
- The fresh declared two-module gate passes 2,154 tests in 430.44 seconds, exit 0,
  with unchanged source/test hashes. R1's 2,142-test receipt predates the
  recovery-added builder cases and is historical. R1 stopped before
  handoff/commit on packet authority; its subsequent Phase A retry hit the native
  skeleton guard. Preserve snapshot `f588d2de`, original buses, receipts and
  budgets. Existing row40 owns scanner, early builder-admission and recovery
  routing follow-ups.
- R2 evidence belongs in
  `reports/control_plane/workingrcx-terminal-result-r2-2026-10-09_2026-10-09_implementation_evidence.json`.
  Native staged governance, final review, hooks, CI, independent current-head
  review, individual finding disposition, landing and PRIMARY sync remain
  pending. Separate retention and cleanup order remains with rows38/40.

### Repair Phase B terminal-result transport on PR1332 (R1 stopped, preserved unmerged)

- Parse the final standalone result after verbose diagnostics or provider JSONL,
  retaining compact and pretty JSON compatibility. Consume complete JSON values
  without promoting nested/event objects; reject malformed, duplicate-key,
  ambiguous and trailing output. Existing terminal-status, checkpoint and handoff
  identity checks still govern continuation and commit entry.
- Preserve complete child stdout/stderr and actual exit code on terminal,
  continuation and handoff rejection. Keep the existing continuously drained
  subprocess transport and Phase B producer unchanged. Cover actual CLI formatting,
  public dispatcher routing, stale handoffs, recovery, protected checkpoints and
  a disposable child that exceeds both pipe buffers in the two existing modules.
- The production formatter/parser probe reproduces both reported failures before
  repair and passes all four controls afterward. The final declared two-module
  gate passes 2,142 tests in 422.96 seconds, exit 0, with unchanged execution
  hashes. Two new fixture assertions were corrected after preserved failing
  runs; production source remained unchanged. Commands, output, timing and hashes
  are recorded in
  `reports/control_plane/workingrcx-terminal-result-r1-2026-10-09_2026-10-09_implementation_evidence.json`.
- Preserve all six reviewed-base/isolation/prompt file hashes, the existing PR
  branch and parent `5780234`, all 268 task IDs and numbered queue owners. Native
  final approvals, corrected-head CI, independent current-head review, individual
  addressed-finding disposition, landing and PRIMARY sync remain outer-owned.
  Producer retention, remaining PRs and cleanup obligations remain pending.

## 2026-10-08

### Restore reviewed-base binding on the existing PR1332 branch (Phase B; landing pending)

- Restore only the three declared source/test files from verified pre-entry R1
  snapshot `896a300d21f4f145dc9b3b8c681082c59d7c3330a58f60eb19a09b9beb599cec`,
  retaining their exact required hashes. Version-2 protected intent preserves
  complete review identity across native reload; OPEN observations require the
  reviewed base, and completion requires ordered merge parents matching that
  base and the exact head. Existing receipt, findings, held-output and
  at-most-one-request/completion protections remain intact.
- The fresh R2 declared two-module gate passes 952 tests in 427.65 seconds,
  exit 0, with unchanged source hashes before/after. R1's eight drift failures,
  859 passing controls, intermediate failures, 952-pass result and approvals
  remain historical. Phase-scoped evidence is in
  `reports/control_plane/workingrcx-merge-base-binding-r2-2026-10-08_2026-10-08_implementation_evidence.json`.
- The actual Phase B selector returns the existing PR branch
  `jabramsja/workingrcx-local-review-quota-r3-2026-10-05`; local HEAD and the
  comparison commit remain `678ca40cfa00643a377a0902756540972738118a`.
  The outer executor must verify the actual handoff target, ancestry, allowed
  staged inventory and fresh receipt before any commit-entry branch mutation.
  Row40 retains typed branch authority and raw terminal-stream obligations.
- Preserve both unresolved Bot findings and all stopped R1 authority. Fresh
  native final approval, required corrected-head CI and independent current-head
  clearance precede conditional exact-thread disposition and aggregate clearance.
  Native indicator/cap generation, hooks, landing and PRIMARY sync remain pending;
  the separate ENOTEMPTY fixture issue and other PR/useful-work obligations stay open.

### Restore the protected-merge continuation repair for fresh PR1332 review (Phase B; landing pending)

- Recover exactly the three hash-verified R2 source/test files from snapshot
  `337faf8fc20d6d0b4493d4c31e49c2f1302157b122b2b37b7c1eb10c5ea0cd4d`.
  Preserve guarded public continuation seams, bounded exact-head polling,
  durable identity-bound merge intent and native held/resume output. Existing
  tests cover interruption, uncertain outcomes, retained findings, CLI/dispatcher
  boundaries and exactly-once verified completion with fake remote/model I/O.
- The fresh R3 declared two-module gate passes 855 tests in 216.10 seconds,
  exit 0, on the exact recovered hashes. Historical parent/R1 defect proofs and
  R2 gate/boundary observations remain labeled with their own source versions.
  All 113 R2 and 87 R1 historical/restored files and all three committed protected
  test hashes remain intact. Phase-scoped evidence is recorded in
  `reports/control_plane/workingrcx-merge-queue-review-r3-2026-10-08_2026-10-08_implementation_evidence.json`.
- R2's corrected source lacked fresh review because its pre-review inventory
  retained an added-then-deleted optional report; unprepared resume refused it.
  Existing row40 owns staged-inventory reconciliation, real deletion and drift
  guards, interrupted-preparation coverage and fresh prepared review authority.
- The exact unresolved Bot P1 remains blocking. Fresh native final approval,
  corrected-head CI and independent authenticated review must precede any
  conditional disposition; complete aggregate clearance must precede protected
  merge. Native indicator/staged-governance generation, review, hooks, landing
  and PRIMARY sync remain outer-pipeline owned. No GitHub action, physical APPLY,
  retirement, useful-work completion or producer dedup integration is claimed.

## 2026-10-07

### Recognize GitHub activity controls and protect PR1332 review transitions (Phase B; landing pending)

- Retain the complete recorded Running comment as an offline regression fixture,
  with the observed Completed variant and complete no-major-issues response.
  Recognize only fully consumed known payloads; mixed content, unknown rows,
  malformed boilerplate and retained findings remain blocking.
- Keep quota-history clearance on the protected exact-head merge path. Require
  authenticated current-head GitHub clearance or independent quota approval,
  fresh required CI, complete retained review evidence and unchanged PR identity.
  Activity metadata and timeouts grant no review or merge authority.
- The declared two-module gate passes 656 tests in 153.23 seconds. An isolated
  focused replay fails all six activity cases on the parent and passes all six
  on the corrected source, preserving the active candidate throughout.
- Record phase-scoped source/test evidence in
  `reports/control_plane/workingrcx-review-control-r1-2026-10-07_implementation_evidence.json`.
  Preserve all three committed bootstrap-isolation/prompt-checkout test hashes.
  Native final-candidate approval, hooks, CI, merge and PRIMARY sync remain pending.
  Existing row40 owns adjacent automation obligations; useful-work dispositions,
  physical cleanup and producer dedup integration remain open.

### Preserve prompt-checkout regression coverage on PR1332 (Phase B; landing pending)

- Verify all 74 restored prompt R1 files and carry only the preserved prompt
  contract test. Exempt exactly one verified active-checkout injection from the
  stale-path assertion; retain the actual-checkout check, all nine agents,
  27 nested/ordinary/canonical cases and 12 stale-reference controls.
- The declared five-module serial gate freshly passes 255 tests with one
  unchanged historical-snapshot skip in 20.68 seconds. The committed bootstrap
  isolation tests, production loader and templates remain unchanged.
- Preserve R1's passing gate and native code-review GO as historical evidence.
  Final approval stopped on outdated governance hashes; recovery then entered
  Phase A and failed the native packet contract, requiring this fresh R2 wave.
  Record source/test execution evidence in
  `reports/control_plane/workingrcx-prompt-checkout-test-r2-2026-10-07_implementation_evidence.json`.
  Fresh native receipts own the final staged package; approval, hooks, required
  CI, protected merge and PRIMARY sync remain pending on existing PR1332.
- Keep both observed automation defects with existing row40, alongside its
  structured-result transport and raw-stream retention obligations. Preserve
  PRIMARY WIP, prior receipts/budgets and all PR/useful-work dispositions.
  This auxiliary test repair produces no physical APPLY plan or retirement.

### Isolate bootstrap registry tests on existing PR1332 (Phase B; landing pending)

- Restore registry contents in place after each bootstrap registry test, including
  exceptional exits. Read empty-registry marker evidence in a fresh Python process
  so inspection preserves the live runtime's imported `NO_MATCH` identity.
- Carry only the two verified test modules from preserved CI isolation R1. Add
  five focused cases for registry/list/sentinel preservation and missing-marker
  rejection; retain the original marker/path assertions and both victim modules.
  Fresh R2 runs reproduce all nine original failures before repair and pass the
  eleven-case ordered reproduction afterward. Exact local commands, results and
  hashes are recorded in
  `reports/control_plane/workingrcx-local-review-ci-isolation-r2-2026-10-07_implementation_evidence.json`.
- Keep PR1332 on its existing branch. R1's tested code carries no review or
  continuation authority into this corrected R2 packet. Preserve exhausted R3/R1
  evidence and budgets; native review, governance, CI, merge and PRIMARY sync
  remain pending. The 2026-10-06 storage retirement of 86 fleet archive folders
  and 17 sibling checkouts does not complete useful-work or PR disposition.

## 2026-10-05

### Complete local quota review and preserve continuation authority (Phase B; landing pending)

- Reuse the three byte-verified R2 feature sources. Preserve authentic GitHub
  code-review quota eligibility, independent exact-head/diff/model-bound local
  approval, retained findings, native generated-governance authority and CI.
- Reject known-incomplete review connections before route classification and
  during pre-merge refresh, including the reproduced hidden finding among
  31 issue comments and truncation arriving during CI.
- Request JSON across native launcher/dispatcher continuation and require a
  structured terminal Phase B result before an existing handoff can select
  commit preparation. Valid continuation keeps its byte-bound checkpoint and
  original routing, task, bus, script owner and bounded recovery authority.
- The declared four-module gate passes 1,701 tests in 704.81 seconds (exit 0),
  retaining all 479 prior local/Step14 cases and all original assertions.
  Record failing reproductions, source-bound results and donor preservation
  in `reports/control_plane/workingrcx-local-review-quota-r3-2026-10-05_implementation_evidence.json`.
  Both donors remain preserved. Native review, generated cap/indicator evidence,
  CI, landing and protected sync remain pending before PR1330/PR1329 continuation,
  APPLY/VERIFY, all remaining folders/useful-work owners and PR1325 disposition,
  then existing Mu work. Keep row38, all 268 task IDs and 44 queue rows; no
  physical cleanup completion or runtime-investigation progress is claimed.

## 2026-10-04

### Preserve explicit default-bus monitor pin across owner startup (Phase B; landing pending)

- Forward an explicit `.agent_bus` selection into the native background owner.
  Unpinned default autofollow and existing named-bus/lane/session behavior remain.
- Extend the existing fake-tmux fixture to require real owner pane construction,
  verify its PID and wait for all four commands. Keep the original autofollow
  assertions and ordinary-start cases. The declared module fails on the original
  production script (1 failed, 23 passed, exit 1) and passes on the minimal fix
  (45 passed, exit 0). Exact evidence is recorded in
  `reports/control_plane/workingrcx-monitor-default-pin-r1-2026-10-04_implementation_evidence.json`.
- Keep row38 and all 268 task IDs/44 queue rows. Native review, indicators, CI,
  landing and protected PRIMARY sync remain pending before preserved PR1330,
  preserved PR1329, five-target APPLY/VERIFY and PR1325 useful-work disposition.
  No old PR closure, physical cleanup or runtime-investigation progress is claimed.

## 2026-10-03

### Complete postmerge cleanup fixtures on the preserved enabler (Phase B; landing pending)

- Adopt the hash-bound native R2 postmerge test repair exactly. Successful
  disposable transactions supply controlled `lsof` evidence to child processes;
  mount-warning and incomplete-process regressions retain dirty base owners,
  index/WIP/stashes and the carrier in HOLD. Existing assertions remain intact.
- Carry the six source/test files and four historical reports byte-for-byte from
  local, unmerged commit `8e26fd566bc188ea8d5b468ae6f6b9bbb578e40d`. Fresh native
  review must cover the complete cumulative candidate against dev
  `146ca4955dca1c56111fc482876290ee1c0b12e2` within the seventeen-path fence.
  Production process/lifecycle guards remain unchanged.
- Record fresh local gates and before/after preservation checks in
  `reports/control_plane/workingrcx-postmerge-fixture-r1-2026-10-03_implementation_evidence.json`.
  The prior stopped-tree result of 11,367 passed and 15 skipped is diagnostic
  evidence; this wave still requires fresh native review, hooks, CI, landing and
  PRIMARY synchronization. The successor retains row38, all 268 task IDs and
  44 queue rows. Original cleanup continuation, PR1325 exact coverage, useful
  work, held PRIMARY transaction/stash and the paused Mu finding remain owned.
  Fixture results establish no physical retirement or complete SMB evidence.

### Preserved cleanup continuation and isolated fleet fixtures (Phase B; landing pending)

- Carry the four hash-verified continuation source/test files from preserved
  commit `5547f803` and the two inventoried native fixture repairs. A separate
  commit-ready checkpoint binds native late progress; public legacy adoption
  preserves the prepared checkpoint, requires fresh approval of the unchanged
  candidate and retains single-use terminal receipt semantics.
- Isolate controlled `lsof` responses inside disposable repositories, including
  child interpreters. Preserve real system-probe descriptor tests with explicit
  availability skips. Incomplete evidence still blocks the public CLI before a
  claim and cannot convert an exhausted lifecycle hold into predecessor authority.
  Production process guards and attempt budgets are unchanged.
- Fresh local validation and both stopped lanes' hash bindings are recorded in
  `reports/control_plane/workingrcx-commit-ready-resume-r2-2026-10-03_implementation_evidence.json`.
  R2 replaces R1 under the existing cleanup owner. Native review, hooks, landing
  and the original cleanup continuation remain pending; no physical retirement,
  PR1325 disposition or useful-work completion is claimed.

## 2026-10-02

### Guarded finite Mu prefixes with dependency-safe continuation validation (Phase B; landing pending)

- Carry only R9 commit `e5753108`'s Mu implementation delta from `cefb39d`:
  the registered 32-projection program, 24 finite vectors, production Python/JS
  kernel parity, causal execution-layer proof and both independent seed-inventory
  repairs. Preserve canonical numeric admission and the original Coinduction foundation.
- Reproduce the four-import engine dependency failure. Replace import-time bundle
  hashes with data-only canonical-content pins, retaining the original dependency
  map, immutable snapshots, exact private proof identity and paired 1000-step
  substitution bound. Recompile verified seeds to check full artifacts and both
  hosts' hashes; mutate each slot's content and pin to prove replay remains active
  for noncanonical configurations. Original VM-order and public/forged continuation
  rejection controls remain unchanged.
- Generate the exact native growth-cap bytes from the immutable base and retain
  all 268 PRIMARY task IDs and the canonical same-wave Ra tracker. Actual local
  commands, results, timings and R9/R8 comparisons are recorded in
  `reports/control_plane/mu-coinduction-guarded-prefix-r10-2026-10-02_implementation_evidence.json`.
  Native review, indicators, commit, CI and landing remain pending. Finite prefix
  evidence does not establish infinite productivity, full Coinduction or full L4.
- PR1326's seven-source physical retirement remains independently verified in
  `reports/archive/control_plane/fleet-real-retirement-r1-evidence-2026-09-26/pr1326_landed_live_cleanup_20261002.json`.
  The same archive's `remaining_nine_landing_owner_recovery_paths_20261002.json`
  retains nine pending useful-work owners. Recovery is not semantic landing;
  R9, R8/PR1325 and retained-work owners remain open for native disposition after
  replacement landing, without a new Mu prerequisite.

## 2026-10-01

### Residual folders and owned-reader coordination (Phase B; landing and retirement pending)

- Reproduce the PR1324 reader-release ordering with the real named-bus
  autofollow resolver blocked through native completion: the original code
  exhausts all three claims while its tail remains attached. Give the generated
  follower an independent exact-terminal probe and a shared lock held through
  tail exit. Native completion acquires the lock exclusively before spending
  an unspent claim; failed acknowledgment retains the source without a new
  claim. Writer, unknown-reader, identity and native-owner gates remain intact.
- Generate exact-base native census, classification, useful-work coverage and
  a new unspent public plan against landed `3f9d33b0`. Seven intended older
  sources are conditional targets; ten entries remain HOLD. Mu R1's existing
  fixed classifier protection prevents its selection within this locked scope.
  Mu R8/PR1325 and this cleanup carrier remain explicitly protected.
- Preserve the complete PRIMARY tracker and unresolved source owners. Mu
  candidate comparisons remain unlanded evidence. The implementation report
  records generator commands, preservation observations and local validation.
  Native review/landing and foreground public APPLY/VERIFY remain pending;
  this preparation claims no physical removal or useful-work closure.

### Structural growth-cap invocation (Phase B; landing pending)

- Resolve explicit cap invocation authority independently of the structural
  supervisor override filter. Settle the validated growth-cap scope for
  structural handoffs while preserving their class, proof gates and empty
  supervisor override. Exact HEAD/index/postimage and same-wave checks remain
  unchanged; existing enabler and maintenance resolution is retained.
- Reproduce four failures through real commit orchestration on the landed
  consumer, then pass all 12 focused receipt/launcher/dispatcher cases.
  Missing or wrong-wave authority and noncanonical bytes remain rejected;
  canonical retries leave the cap and raw index unchanged during settlement.
  Complete local validation and preservation checks are recorded in
  `reports/control_plane/l4-growth-cap-structural-invocation-r1-2026-10-01_implementation_evidence.json`.
- Preserve all 268 PRIMARY task IDs, cleanup rows 38/40, retained-source owners
  and the frozen Mu R6 candidate/index/receipts. Native review, commit, CI,
  merge and protected synchronization remain pending. Mu remains blocked on
  this consumer landing and requires fresh continuation authority; seven
  prior physical retirements remain verified, with residual fleet and
  useful-work obligations open.

### Remaining-folder cleanup successor (Phase B; landing and retirement pending)

- Reuse the preserved R1 commit executor, receipt/cleanup regressions and
  lifecycle documentation from `6f2bd99b88d0f983ae35d255d4fd404b11c3c177`.
  Exact remote MERGED identity and fetched-base ancestry admit the existing
  landed-source sync/closeout after a failed sweep or already-merged reentry;
  mismatched or unmerged authority remains fail-closed. Failed receipts,
  consumed attempts and unresolved landed review owners remain intact.
- Carry the preserved dispatcher integration repair in the initial allowlist:
  source assertions use `post_commit_pipeline_source`, and late-conflict
  fixtures track the real OPEN PR head through resolution without disabling
  production identity checks. All three required integration selectors pass.
- Fresh native builders bind predecessor
  `702a145923f17c421da44f3e2b6f3cce6623c7e0` to 18 observed entries, seven
  original conditional targets and 11 explicit HOLDs in one new unspent
  operation. Frozen cleanup R1, active R2, latest Mu R4 and every unlisted
  source remain protected. Three targets are dev-covered; four retain
  useful-work landing owners and require independent recovery at APPLY.
- Preserve current PRIMARY TASKS, its queue and all 269 task IDs, the exact
  native Ra note, stopped source files/raw indices and historical action
  records. Final local validation is recorded in this wave's implementation
  evidence. Native review/commit/CI/merge, PRIMARY synchronization and
  foreground public APPLY/VERIFY remain pending.
  No physical retirement, Mu integration or fleet completion is claimed.

## 2026-09-28

### Native structural metadata through dispatcher handoffs (Phase B; landing pending)

- Recover the exact manifest-verified R1 launcher, Phase A, Phase B and three
  test files, including immutable structural metadata binding, early NOW/NEXT
  authorization and the test-only bridge reader clock. Preserve the stopped
  twelve-file R1 candidate and twenty-three-file Mu R4 candidate unchanged.
- Reproduce both missing-envelope projections with real disposable-repository
  builders: Phase A-to-B child arguments and canonical routing replacement.
  Carry the exact validated native envelope through both, preserving nested
  identity, contract and digest alongside candidate/founder/pager authority.
  Malformed or mismatched authority fails before dispatch or replacement;
  failed native authority cannot fall through to a generic routing rebuild.
- The final focused run passed 33 transport/integration tests after three
  failing reproduction assertions; all six complete declared modules passed
  2,889 tests in 222.53s. The whole chain retains explicit
  `execution_layer_truth` despite conflicting `stage0_vm` scope and preserves
  both exact host-semantics descriptions through both tracker stages, durable
  handoff and commit extraction. Changed headers with unchanged envelopes fail
  before tracker emission. Legacy absence and old native envelopes remain valid.
- Carry complete current PRIMARY TASKS and all 268 task IDs, preserving the
  native canonical Ra note. The current native packet, Ra and actual Mu NOW
  authorization probes pass. Native review, indicators, publication, CI and
  synchronization remain pending. Resume the
  preserved Mu runtime directly after this enabler lands, keeping all 24 vector
  outcomes and correcting only the new document's projection-count wording to
  cite the registry/count test. No runtime or Mu completion is claimed here.

### Structural launcher inputs for the existing Mu task (Phase B; landing pending)

- Reproduce the accepted structural configuration whose generated tracker omits
  `host_semantics_delta_before`, `host_semantics_delta_after` and `workload_target`;
  the real downstream L4 contract rejects all three before native review.
- Reuse the preserved, reviewed 20-line launcher change and 154-line regression.
  Admit the three existing tracker inputs, forward their supplied values unchanged
  and reject incomplete structural configuration before setup writes. Portable
  tests cover serialization, native setup, downstream metadata validation and
  the existing worktree/index checks for same-config tracker authority.
- Carry current PRIMARY TASKS with all 268 task IDs and rebuild this wave's exact
  canonical Ra note. Preserve the locked native packet and both stopped candidates.
  Native review, indicators and landing remain pending; the two actual Mu JS
  timeout cases remain obligations of the existing Mu production task.
- The declared packet/Ra probe passed, followed by all 357 launcher/tracker tests
  in 31.55s and 351 docs tests in 1.71s, with two existing freshness warnings.
  This validates the input repair; no runtime or Mu completion is claimed.

### Tested read-only fleet retirement and both stopped candidates (Phase B; landing pending)

- Reconstruct the manifest-verified R2 fleet implementation and direct tests,
  including descriptor-bound owner-write for the observed `0555` root rename,
  durable restoration intent, exact original-mode restoration and independent
  content/admin/raw-index/history recovery. Preserve the census
  `diff.autoRefreshIndex=false` correction and exact raw-index guards.
- Extend the finite admission from stopped R1 to the actual stopped R2 carrier.
  Separate manifest bindings require R1's unreviewed stop and R2's tested,
  review-GO stop respectively; both preserve their exact files, staged blobs,
  packets, receipts and consumed lifecycle budgets. Unlisted dirty sources
  remain ineligible. No source or old action authority is rewritten or replayed.
- Preserve PRIMARY's current queue and all 268 task IDs, using the existing
  tracker builder for the new Ra note. The declared first probe projects native
  lifecycle status in memory before strict packet validation; implementation
  leaves the locked packet unchanged. Native review, indicator collection,
  publication, CI and synchronization remain with the outer executors; Phase B
  performs zero live public actions or useful-work closure.

- Fresh native builders cover 15 census entries, six conditional retirements
  in one new operation and nine explicit holds. Sources 14/17 remain held for
  ambiguous/live native owner locks, and locked 12/116 remain protected. The
  245/55/122-owner ledgers, 37 spent public claims, 13 original raw indices and
  six protected WIP hashes remain intact; archival is not semantic integration.

- The declared lifecycle-aware packet/Ra probe passed, followed by 537 fleet
  tests with one skip in 331.13s and 351 docs tests in 1.73s. The two existing
  docs freshness warnings remain. Both stopped manifests, all candidate files,
  raw indices, receipts and lifecycle records are unchanged; the locked R3
  packet remains byte-exact. No live APPLY or old claim replay occurred.

## 2026-09-27

### Missing fleet registrations and finite historical retirement (Phase B; landing pending)

- Add exact read-only admin mapping and raw index/history inventory for absent
  registered checkouts. Explicit finite classification retains useful-work
  owners, including staged-only objects and unknown unstaged/untracked intent.
- Reuse standalone strict recovery and the consumed-once PRIMARY boundary for
  admin-only registration retirement. Raw admin/HEAD/index bytes and indexed
  object closure are preserved before exact non-force Git removal; independent
  verification checks recovery and registration deltas.
- Limit historical releases to the enumerated sources and exact empty container.
  PRIMARY, separate dev, stopped Mu, the active carrier and canonical preservation
  parent remain protected. The five PR1318 operations and original owner ledgers
  remain unchanged. Phase B performs no live cleanup or useful-work closure.

### Fleet preservation and native validation convergence (Phase B; landing pending)

- Carried forward the preserved cache-tree object closure correction, exact
  receipt-bound relocated lock evidence, creation-identity checks for reused
  status/lock PIDs, and fresh PREPARED journal device bindings. Raw indices,
  journals and historical owner records remain immutable; standalone strict
  recovery and real liveness checks remain mandatory.
- Carried forward the bounded TASKS fixture and disposable Git compression
  correction. The complete canonical fleet module now selects four xdist
  workers through the actual commit and recovery pytest helpers, including
  mixed selections. Commit retains its finite 900-second fleet allowance plus
  240 seconds per other selector; recovery uses that same allowance only when
  the complete fleet module is selected. Other targets keep their existing
  policy, isolation and failure enforcement.
- Fresh native builders bind predecessor `8ceb73fa792372e537535d3e4e2911e44fba8264`
  to 176 observed entries and five new operations for 51 conditional sources.
  They retain 125 HOLDs, 55 useful-work landing owners, all historical claims
  and all six protected file hashes. The prior 204 verified retirements and
  50 holds remain historical outcomes; Phase B performs zero live actions.

- Final local gates passed 463 fleet/classification tests in 278.06s, 1,667
  validator tests in 233.95s and 351 docs tests with two existing freshness
  warnings. The actual native commit/recovery helpers each passed all 378
  fleet tests in 264.216s/251.353s under 900s. Their exact four-selector mixed
  invocations each passed 2,067 tests in 333.178s/339.493s under 1,620s; recovery's
  mixed workload exceeds the old 300s cap even after parallelization. No
  publication, synchronization or live retirement is claimed by these tests.

### Fleet retirement authority renewal (Phase B; landing and live actions pending)

- The original public retirement batch consumed 12 HOLDs after reboot changed
  device identities; independent verification recorded zero retirements,
  unchanged 68 direct folders and zero registration delta. Original plans,
  receipts, claims and remaining stale operations stay immutable.
- Fresh successors explicitly bind their wave, exact predecessor, census hash
  and useful-work comparisons. Planning binds both useful-work reports, and
  foreground authority checks committed coverage bytes/index/mode along with
  the existing plan and dependencies. Legacy plan serialization is unchanged;
  exact identity, liveness, ownership, preservation and no-replay checks remain.
- A complete native census against PR1316 merge
  `48ed34c6e2d32d9121e072f3780cbe2189d692d3` records 378 rows and 372
  registrations. Classification conditionally admits 254 sources in 22 new
  operations and retains 124 HOLDs and 245 landing owners. Current evidence
  retains earlier batch outcomes and read-only identity checks.
- Final declared validation passed 440 fleet tests in 235.70s and 351 docs
  tests in 1.84s, with two existing freshness warnings. All 1,272 snapshotted
  historical artifact/batch/claim/lifecycle files and all 268 task IDs are
  unchanged. Native indicators report zero net host-semantic delta. Native
  review/merge, PRIMARY and dev sync, public apply/verify and useful-work
  disposition remain open under existing row38 before Mu; Phase B executes
  zero live fleet actions.

## 2026-09-26

### Recovery-validator temporary ownership (Phase B; landing pending)

- Targeted recovery validation gives pytest a disposable child basetemp beneath
  its owned temporary root. Configuration-time provider guards and temporary
  evidence survive the first `tmp_path` initialization. Explicit basetemp
  override, external temp/cache ownership, repository-write suppression, failure
  reporting and finite recovery budgets remain intact.
- A real child pytest regression loads the unchanged root provider policy,
  reproduces guard deletion with shared ownership, and verifies guard bytes,
  initialization evidence and provider blocking with separate ownership.
  Existing retained-scratch and environment safeguards remain. The actual
  validator passes all four focused contract cases; the original safe-fake
  detached receiver changes from one failure in 10.20s to one pass in 0.31s.
- The declared Phase B gate passed 1,589 tools tests in 47.98s and 351 docs
  tests in 1.82s, with two existing documentation freshness warnings.
- Preserved the native Python-only `rcx_pi/worlds/test_worlds_godel_liar.py`
  probe correction, both committed fleet ancestors and the prior pending-status
  packet. This continuation stays on the authorized existing feature branch.
  Native landing and sync remain executor-owned; original public apply/verify,
  unsafe holds and missing useful-work ownership remain open before Mu.

## 2026-09-23

### Actual fleet source and registration retirement (Phase B; live actions pending)

- Fresh explicit retirement handles detached/non-ancestor checkouts, standalone
  clones and native registered archives. It preserves original bytes, raw index,
  staged-only blobs, refs/reflog history, stashes, journals and inherited owners;
  independent empty-repository recovery precedes source removal.
- A fresh source/preservation binding uses synchronized PRIMARY's existing
  locked, consumed-once terminal boundary. Exact source rename and targeted
  absent-source registration removal produce RETIRED; historical MOVED receipts
  and active/PR never-behind policy remain unchanged. Lifecycle inspection can
  follow the separately verified retirement without replaying its old budget.
- Captured dangling bus adapter links and saved pytest FIFOs retain their exact
  form. The observed PREPARED owner remains immutable and unreplayed. Live,
  uncertain, locked or changed peers retain individual holds.
- Coverage records exact comparison blobs and reverse binary-patch evidence.
  Non-ancestry and unmatched hunks alone do not prove missing code; historical
  owners and held journal intent remain open under the existing cleanup task.
- The final declared gate passed 1,788 tool tests with one skip in 458.85s and
  351 docs tests in 1.86s, with two existing freshness warnings. Fresh native
  artifacts conditionally admit 253 targets in 22 finite operations, retain
  124 individual holds and account for all 500 original outcome receipts.
  No live fleet action, merge, useful-work integration or cleanup completion
  is claimed by Phase B.

### Preserved fleet closeout corrections and dispatcher fixtures (R3 Phase B; not landed)

- Verified the frozen R2 manifest and all 21 archived files. R3 reuses the
  preservation, checkout synchronization and finished-reader corrections;
  R1/R2 carriers, indices, histories, journals and receipts remain preserved.
- Tracked inventory retains separate index/worktree intent, including the
  captured Source84 AD blob and absent deferred report, through native stash
  preparation and exact restoration or verified HELD overlap with mixed WIP.
- The landed child coordinates PRIMARY and the exact separately checked-out
  base using locked preservation transactions. Per-owner CURRENT/HOLD and
  ahead/behind outcomes expose a retained sibling independently of PRIMARY.
- Native terminal identity and exited ownership release the generated log
  watcher's own follower and cwd. Heartbeat/restart cannot immediately reattach;
  active output, pinned/default monitoring and generic writer/live-owner holds
  retain their behavior and original completion budgets.
- The preserved receipt and dispatcher fixtures recognize the fetched merge
  tip, landed synchronization handoff and separate dirty index/worktree reads.
  Existing readiness, CI, review, retry and ownership assertions remain.
  Before correction, the declared six-file gate reproduced 12 failures and
  1,668 passes in 459.21s; recovery-monitor/docs short-circuited. The corrected
  chain passed: 1,680 tools tests in 437.92s (all 749 dispatcher and 300 receipt
  tests), 23 recovery-monitor tests in 56.38s, and 351 docs tests in 1.80s with
  two existing freshness warnings. Per-test output and stack/duration
  diagnostics are retained; no timeout or completion budget was increased.
- Supervisor re-entry reproduced stale implicit tee selection after an A-to-B
  carrier transition: 2 failures and 1,681 passes in 447.74s. The watcher now
  derives the tee path from the resolved carrier on each refresh; real generated
  watcher cases cover B's tee/executor output and retained explicit log pins.
  The corrected declared chain passed: 1,683 tools tests in 437.92s, 23
  recovery-monitor tests in 55.15s and 351 docs tests in 1.74s with the same two
  freshness warnings. Fresh supervisor review remains pending.
- R2 remains locally committed but never pushed or merged. All 13 orphan
  useful-work owners remain open despite 11 source relocations. Native review,
  candidate authority, CI/merge and actual postmerge verification remain
  outer-owned; existing row38 physical/useful-work/registration cleanup follows
  this correction before Mu. All 268 task IDs and 39 parked obligations remain.

### Orphaned recovery-owner admission (Phase B; landing and live actions pending)

- Reproduced all13captured unfinished recovery-owner HOLDs with unchanged
  original status hashes and clear whole-tree process/open-file observations.
  The before-correction gate failed24tests, including all13captured admission
  witnesses;531passed/1skipped. Documentation was short-circuited.
- The shared native preservation path now recognizes only the three observed
  coherent producer schemas after owner/child absence, native lock and existing
  process/open-file checks. It binds status bytes to the manifest and records
  original ownership, attempt counters and admission evidence in action receipts.
  Frozen fleet evidence also pins each captured status hash before preparation.
  Original active/finish fields, logs, consumed claims and budgets stay unchanged.
- Fresh native census/classification/useful-work artifacts bind exact comparison
  `d9db7172b8cf42c9984b037f99dbf55130c16376`:373rows,77direct folders,
  14conditional candidates in2operations,359HOLD rows and71useful-work owners.
  The cohort is exactly13orphan sources plus the independently inspected finished
  PR1313 carrier. All13orphan sources retain unresolved landing work and original
  owner mappings; preservation is not integration.
- Row38 now carries the two fresh foreground apply/verify pairs; row40 retains
  the finished-reader correction and its immutable diagnosis. Source84/source196
  journals, unsafe peers and stopped Mu remain protected. Native indicator and
  precommit authority, reviews, CI, merge, PRIMARY sync and real apply/verify
  remain with the outer executor and foreground owner. No physical cleanup or
  useful-work completion is claimed by this implementation.

- Required Phase B gates passed after correction:557tools tests passed/1skipped
  in278.44s;351documentation tests passed in1.77s, with2existing freshness
  warnings. Public native plan generation produced exactly2fresh bounded roots.

### Remaining fleet retirement authority (Phase B; landing and live actions pending)

- Generated a fresh373-row census against PR1312 merge
  `dafc4d6ff6d6301b38b99a9322655d2904280d13`:94 direct folders,
  88 behind/34 ahead (overlapping counts),38 conditional actions in4 bounded
  batches,335 holds, and88 native direct useful-work owners. The committed
  census/classification/apply tools and native useful-work schema are unchanged.
- Added exact source/index/history coverage for284 present sources,57 local
  commits,37 consumed residual/transaction batches and2 older legacy operations,
  188 retained journals and27 canonical preservation patches. Byte-identical
  bootstrap/lifecycle counterparts are identified; unresolved hunks and retained
  reports stay with existing owners. Source196's three held paths remain open.
- Protected PRIMARY, the active carrier, stopped Mu, canonical preservation roots
  and the specific FIFO/config-symlink/historical-active holds. Recorded the cold
  launch's native lifecycle registration and the admission-sample date correction.
- Synchronized the existing cleanup task with all4 fresh foreground apply/verify
  pairs, exact roots and the Mu baton; preserved268 task IDs and39 parked rows.
  Native review, indicator collection/commit, merge and PRIMARY sync remain with
  the outer dispatcher. No fleet mutations or cleanup completion are claimed.
- Required Phase B gates passed:423 fleet tests passed/1 skipped (195.32s);
  351 documentation tests passed (1.78s), with2 existing freshness warnings.

### PR1312 R2 lifecycle fixture isolation (Phase B; native landing pending)

- Reproduced the exact four-worker gate at **8 failed, 1,716 passed in 119.80s**.
  Retained process snapshots identify live dispatcher fixture PIDs 46727, 58730
  and 68578 matching other repositories solely through the shared `native-wave`
  branch literal in their child-program arguments. Failed completion receipts
  preserve all three process-identity holds; the R2 packet references raw evidence.
- Lifecycle tests now derive deterministic branch and wave identities from each
  disposable repository path and pass them through the real child processes,
  handoffs and owner assertions. Paired real-process controls prove that a shared
  branch exhausts three holds, an isolated lane completes while its peer lives,
  and each peer's own registered owner still prevents retirement. Releasing the
  collision leaves the sealed hold and consumed budget intact.
- Supervisor re-entry found the same interference in the cleanup fixture:
  **1 failed, 3 passed in 7.58s**, with three process-identity holds. Fresh
  process captures identify cleanup child PID 52701 matching independent
  repositories solely through `fixture-feature`. Keeping real cleanup peers
  alive made all four ambient-filter cases fail before correction. The cleanup
  fixture now derives branch and wave identities from each repository and passes
  its branch as a child argument. All four cases complete on their first attempt
  beside live peers; each peer's own lane, tree and index remain held. Exact
  branch/history and PR-owner assertions remain, with durable PID diagnostics.
- The exact declared chain passed: packet authorization; anti-theater with zero
  findings/exceptions; **1,726 tools/growth tests in 124.88s**; **351 docs tests in
  9.82s**, with two existing freshness warnings. The focused four-worker cleanup
  command passed **4 tests in 8.04s**. Production lifecycle/fleet guards, the R1
  ambient-Git boundary and classifier repair, and the original R1 packet/indicator
  are preserved. All 268 IDs and 39 parked obligations remain. The R2 packet
  references the retained failure, process captures and corrected validation.
- Native indexed handoff, review, commit, pre-push, CI, PR1312 merge, PRIMARY
  synchronization and carrier closeout remain outer-executor work. Eligible
  physical cleanup/useful-work landing stays directly next, then Mu.

### PR1312 R1 bounded CI continuation (preserved failed attempt)

- Reproduced the remaining cleanup fixture escalation with ambient runner Git
  filters. The fixture now isolates system/global configuration at Git exec,
  including the lifecycle child and census, while retaining actual retirement,
  closeout and PR-owner assertions. System/global clean/process cases also
  verify that exposed filters still trigger production retention without execution.
- Reproduced the historical successful TASKS read misclassification from the
  preserved 1,580,135-byte commit stdout and its exact CI terminal JSON. Recovery
  now recognizes the coherent native `wait_ci` test-failure envelope. Current
  outer/terminal diagnostics, CI excerpts and bootstrap faults retain authority;
  malformed or mismatched envelopes retain the full-stdout fallback.
- Adds a bounded self-contained capture regression and current-diagnostic
  negative controls. Scope/Git-control audits and finite attempt budgets remain
  intact. All 268 task IDs and 39 parked obligations stay with row40; eligible
  physical cleanup/useful-work landing remains directly next, then Mu.
- Packet authorization and anti-theater passed with zero findings/exceptions.
  The required tools/growth gate stopped at **7 failed, 1,717 passed in 119.51s**;
  all seven failures are in unchanged `test_worktree_lifecycle.py`. The repaired
  cleanup and recovery cases passed. The docs command short-circuited; the
  locked-plan stop condition remains in force. Exact selectors are in the packet.
  The governed footprint remains 361 test files,
  131 tool scripts and 67 core docs, so caps 171/63/19 need no adjustment.
  Native indicator collection, indexed handoff, review, commit, CI, PR1312 merge,
  PRIMARY synchronization and carrier closeout remain with the outer pipeline.
- Bridge-round-1 revalidation again passed packet authorization and anti-theater,
  then stopped at **8 failed, 1,716 passed in 122.96s** in the unchanged lifecycle
  tests. Six failing fixture receipts recorded three holds each with
  `Active process references target identity`. Shared fixture branch names and
  machine-wide process matching suggest worker interference; exact process
  attribution and candidate causation remain unresolved. The cleanup/recovery
  cases passed; docs again short-circuited. The blocking finding remains open
  under the locked scope, with lifecycle source/tests preserved.

## 2026-09-22

### Fleet native lifecycle R8 (Phase B implementation; native review and landing pending)

- Verified preserved R7 manifest SHA256
  `391c47f4c04f4524e411f8a8fb3ed15d0dd30740e8628dd15baac7a7c64af65a`
  and all 64 file lengths/hashes before carrying its 17 source/test/lifecycle-doc
  files onto the unchanged PR1311 merge `3fe05fdf8a61ec7d40398175e161a73e0006b20a`.
  R7 stopped at 2026-09-22T19:52:56Z on the live-dispatcher retry dependency.
  Its full evidence, original index and terminal authority remain preserved.
- A real dispatcher owner process and sequential commit children reproduced
  both missing pre-mutation completion evidence and reuse of a failed post-merge
  closeout at unchanged HEAD. Successor admission now accepts a verified failed
  closeout before completion only when no attempt has started. Fresh successful
  closeout remains mandatory; original failure bytes, consumed attempts and
  interrupted-mutation protections remain. The real worker completes retirement
  only after its dispatcher exits, using the original three-attempt budget.
- Retains the R7/R6 implementation and PR1311 receipt/fixture behavior described
  below. Canonical current-wave cap generation uses projected counts 361/131/67
  and exact caps 171/63/19; no new exception or optional report is introduced.
  All 268 task IDs and 39 parked obligations remain with existing row40.
- The actual native dispatcher/commit-boundary regression failed all three
  cases against the preserved R7 helper and passed with the correction,
  including an already-consumed completion attempt. Collection passed for
  4,546 tools/growth cases and 351 docs cases. The exact anti-theater-first
  chain exited 0: zero findings/exceptions, **4,546 tests passed in 677.85
  seconds**, then **351 docs tests passed in 1.79 seconds** with two existing
  freshness warnings. All fixtures used default system temporary storage;
  native stdout retains the results. Review, final gates, commit, CI, merge,
  PRIMARY synchronization and durable operational closeout remain outer-owned.
  Eligible physical cleanup/useful-work landing remains directly next, then Mu;
  all 37 consumed fleet operations and held source196 evidence remain unchanged.

The R7/R6 entries below retain their authoring-time validation evidence, not
current approval. Both attempts stopped without landing. PR1311
landed at 2026-09-22T16:25:05Z; its older pending-status entries are historical.

### Fleet native lifecycle R7 (stopped; preserved authoring-time evidence)

- Carries the preserved R6 lifecycle implementation onto verified PR1311 merge
  `3fe05fdf8a61ec7d40398175e161a73e0006b20a` using clean three-way source,
  test and lifecycle-document merges from R6 base `4cf7d5f4`. Verified the
  terminal manifest SHA256
  `dda50d4d72d5614d951d8b2627d44e7df4f4ce6f368aef229f7293f82e728c73`
  and all 69 preserved files. The original carrier, index and evidence remain.
- Retains PR1311 mechanical gates before fresh final approval, exact staged
  bytes, hook-receipt revocation with per-invocation provenance and isolated
  fixture repositories. Durable native completion, bounded same-HEAD
  stopped-to-merged ownership, committed-source sync, original transaction
  ownership, surviving-root coverage and tracked-report deletion intent now
  coexist with those repairs. Latest supervisor findings and failed shell
  diagnostics retain their bounded native continuation paths.
- Reconciles current row40 owner/parallel/next facts from PRIMARY and the
  durable R7 launch checkpoint. Preserves all 268 task IDs, the complete 39
  parked obligations, both substantive changelog histories and held journals.
  PR1311 landed at 2026-09-22T16:25:05Z; the older entries below describe their
  authoring-time evidence and pending status. R6 stopped without a commit.
- Derives current-base counts 361/131/67 and caps 171/63/19 from the unchanged
  committed algorithm v2 producer, with R7 provenance. Strict `note.txt`,
  existing L4 behavioral proofs and the empty exception registry remain.
  The exact optional nonblocking report is admitted without creating one.
- Initial implementation collection passed: 4,517 tools/growth cases and 351 docs cases.
  The exact anti-theater-first chain exited 0 with zero risks/exceptions:
  **4,517 tests passed in 693.90 seconds**, then **351 docs tests passed in
  1.73 seconds** with two existing freshness warnings. Fixtures use default
  system temporary storage outside checkouts; native stdout retains evidence.
  Native review, final gates, commit, CI, merge, PRIMARY sync and durable
  operational closeout remain with the outer pipeline. Existing eligible
  retirement and useful-work landing follow, then Mu; all 37 old fleet
  operations remain consumed.

- Supervisor reentry repairs commit-owned failed closeout followed by native
  continuation at unchanged HEAD, both before and after merge. The successor
  verifies and hashes the failed closeout, preserves prior terminal/attempt
  evidence, requires its own fresh successful closeout, and shares the original
  three-attempt budget across repeated failures. Interrupted preparation and
  changed predecessor evidence remain rejected. Reentry collection passed
  4,531 tools/growth cases and 351 docs cases. The exact anti-theater-first
  chain exited 0 with zero risks/exceptions: **4,531 tests passed in 678.23
  seconds**, then **351 docs tests passed in 1.77 seconds** with the same two
  freshness warnings. All 14 new regression cases passed. The preceding
  counts record the initial implementation only; native review and landing
  remain pending.

### Fleet native lifecycle R6 (stopped; preserved authoring-time evidence)

- Continues existing row40 on PR1310 merge `4cf7d5f4`. Verified the complete
  46-file R5 preservation manifest and the three-file generated-report failure
  manifest before selecting missing source, test and lifecycle-document hunks.
- Adds bounded durable completion for successful, stopped and failed native
  lanes, with useful-work and PR ownership, immutable attempts, and a verified
  same-HEAD stopped-to-merged successor sharing the original retry budget.
  Actual closeout/config/receipt evidence survives retirement in the common Git
  directory. Missing or failed closeout retains the source and correction owner.
- Uses freshly loaded committed recovery code and the existing identity/lock
  API for PRIMARY sync. Keeps transaction R2 as the R3 recovery enabler's plan
  owner and consumes replacement coverage from a synchronized surviving root.
  Stale localdev and unrelated untracked evidence remain preserved.
- Preserves source196 tracked-report deletion intent across admission, native
  journal and stash, including a real-layout fixture with a retained neighbor.
  Late-supervisor findings reach one bounded repair; failed shell diagnostics
  retain actionable stdout/stderr for the next planner and durable attempt log.
- The builder binds the exact optional same-wave nonblocking report before
  locking. Tests cover native production, absent/removed reports, unauthorized
  paths and refusal to expand an older locked contract. No placeholder report
  or persistence requirement is introduced.
- Uses the byte-verified committed PRIMARY algorithm v2 cap producer for the
  actual helper/test/doc additions: counts 361/131/67, caps 171/63/19, with R6
  provenance. Preserves the landed cap regressions, strict `note.txt` fixture,
  L4 behavioral proofs and empty exception registry.
- Separate collection passed: 4501 tool/growth cases and 351 docs cases. The
  exact anti-theater-first evidence chain exited 0: zero risks/exceptions,
  **4501 tests passed in 685.79 seconds**, then **351 docs tests passed in
  1.69 seconds** with two existing freshness warnings. Native review, final
  gate, commit, CI, merge, PRIMARY sync and completed-wave operational
  verification remain outer-owned.
- All 268 task IDs and 39 parked obligations remain. The 14 consumed/verified
  batches retain 137 MOVED / 1 SYNCED_LOCAL_DEV / 19 HOLD / 8 INCOMPLETE. The
  dated census of 92 direct folders and conservative 86 NEEDS_LANDING entries
  do not establish useful-hunk landing. Fresh eligible retirement authority and
  useful-work comparison remain with the existing cleanup owner immediately
  after this recurrence-control task; all 37 old operations are immutable.
### PR1311 existing-branch packet authority (Phase B; native review and landing pending)

- Preserves the explicit authorized control-surface L4_ENABLER purpose in the
  native R2 packet. Its real same-wave/authorization check passes before the
  declared evidence chain; final packet bookkeeping receives the same check.
- Carries all three reviewed receipt fixture repairs, both predecessor packets
  and the R1 indicator intact. The generated R2 indicator and canonical TASKS
  tracker note retain their incoming bytes. Production executor SHA256 remains
  `d72e695d1b564239ee91d5644b7a44d8f24ce10cceaa5f70106a3a25fbe4d239`.
- The declared evidence chain exited 0: zero theater risks or exceptions,
  **1,061 tool tests in 140.50 seconds** and **351 documentation tests in
  60.07 seconds**, with two existing freshness warnings. Native captured stdout
  and default system pytest temporary paths were used. Existing PR1311, row40
  and all 268 task IDs remain. Indexed handoff, fresh
  review, commit, full pre-push, CI, merge, PRIMARY sync and carrier closeout
  remain pending, followed by retained R6, physical cleanup/useful-work landing
  and Mu.

### Recovered PR1311 receipt fixtures (Phase B; native review and landing pending)

- Adopts the three preserved native fixture repairs. Durable Phase B and
  supervisor receipts use separate paths from canonical hook authority;
  temporary Git repositories isolate pager routing and ignore probes. Retains
  both approval checks, one final commit-ready event, exact missing-receipt
  rejection, persisted HOLD and no-replay assertions. The existing clock test
  also requires canonical hook revocation before final review while durable
  Phase B receipt bytes remain intact.
- The declared evidence chain passed: zero theater risks or exceptions,
  **1,061 tool tests in 142.10 seconds**, then **351 documentation tests in
  60.41 seconds**, with two existing documentation freshness warnings. Uses
  default system pytest temporary paths and captured stdout; the predecessor's
  reported 1,055 passes remain historical evidence.
- Continues on the existing PR1311 branch and carrier at local HEAD
  `21e55c437bb662838e90018661d9ccab4be0b6d8`. Production code, receipt lifetime
  and committed bot revocation remain unchanged. Same row40 and all 268 task
  IDs remain; native review/commit/full pre-push/CI/merge/PRIMARY sync and
  carrier closeout are pending, followed by R6, eligible physical cleanup,
  useful-work landing and Mu.

### Fresh final commit approval after mechanical validation (Phase B; native review and landing pending)

- Repairs the reproduced R6 ordering defect: successful native validation
  consumed 2,426 seconds after approval, beyond the unchanged 1,800-second
  receipt lifetime. The subsequent staged-hash mismatch is exactly accounted
  for by native failure-status demotion; the stale-item checker passed.
- Preserves the initial supervisor and receipt-checked mechanical hook, then
  requests fresh supervisor approval and validates the original handoff/final
  receipt chain after all mechanical checks pass. Candidate inventory and exact
  staged bytes reject drift before final review and again before Git, including
  legacy handoffs without inventory receipts. Commit-ready notification follows
  final approval; hold and post-commit continuation remain intact.
- Adds fast controlled-clock regressions using the shipped receipt writer,
  verifier and real temporary Git hooks, covering expired initial approval,
  failed gates/review, final staged drift, invalid receipts and hold/continuation.
  Existing canonical growth-cap producer/rejection, pager and no-replay tests
  remain selected. Separate collection passed 313 tool cases and 351 docs
  cases. The declared evidence chain passed with zero theater risks/exceptions,
  313 tool tests in 58.28 seconds and 351 docs tests in 1.65 seconds, with two
  existing documentation freshness warnings.
- Existing row40 retains ownership. Native review/commit/CI/merge/PRIMARY sync
  precede supported fresh-code R6 continuation, eligible fleet retirement and
  useful-work integration, then Mu. This repair does not close fleet cleanup.

## 2026-09-21

### Preserved cap producer R4 with complete native report authority (Phase B; native review and landing pending)

- Verified terminal R3 manifest SHA256
  `5a655745550b4c93a2af20479db6e3be092efc5ec97fbfeefd6ff1575fb051a6`
  and all 52 archived destination sizes/hashes. Restored exactly its seven
  scoped product files byte-for-byte onto fresh dev `59ddd15b`; old trackers,
  packets, indicators, reports, bus, receipts, claims and indexes remain history.
- Retains canonical three-cap producer algorithm v2, exact HEAD/index/worktree
  authority, finite shortfall, same-wave override and authored-content guards.
  Includes all six cap receipt regressions and six native recovery cases proving
  unlisted same-wave reports, other-wave reports and source paths are rejected
  before mutation. Diagnostics use actual errors without unlanded R5 fields.
- Preserves the ungoverned `note.txt` no-growth fixture with strict
  `no_new_test_files` and authority/cap/index/worktree assertions. All nine L4
  behavioral proof repairs retain route arguments, validator calls, depth 200,
  MAX_MU_DEPTH and JS/parity checks. The exception registry is empty; classifier,
  runtime/seed semantics and numeric cap bytes are unchanged. No governed file
  was added.
- The unchanged launch-owned 12-path authority admits only this wave's exact
  optional native `bridge_nonblockers.md` report. It remains absent without
  findings; this implementer creates no substitute artifact or new authority.
- Fresh local evidence at 2026-09-22T03:37:21Z: separate collections found
  **608 targeted cases and 351 docs cases**. The exact anti-theater-first chain
  exited 0: **current 0 / allowlist 0 / new 0 / expired 0 / real 0**, then
  **608 tests passed in 80.73 seconds** and **351 docs tests passed in 1.73 seconds**
  with two existing freshness warnings. Native final/review/precommit/prepush,
  CI, merge and PRIMARY sync remain pending with the outer executor.
- Keeps existing row40, all 268 task IDs, 39 parked obligations and useful-work
  owners. R1/R2 unpushed commits, stopped/uncommitted R3 and retained R5 remain
  distinct from current approval. Historical fleet results remain 14 consumed
  and verified operations, 137 MOVED / 1 SYNCED_LOCAL_DEV / 19 HOLD / 8 INCOMPLETE.
  After verified merge/sync, retained R5 lifecycle controls and deterministic
  optional-report admission precede eligible retained work, Mu and optimization.

## 2026-09-16

### PR1307 landed replacement coverage (Phase B; native review and disposition pending)

- Adds the same-wave schema-version2 coverage manifest for PR1307 only: all
  eight source paths and 23 hunks from `9e595b2bd8518e6debb4e88a51dca8412221db49`
  to `2be3fbfcde1dca0e409e9059fc52d9406f6ef750`. Canonical manifest digest:
  `12457690a8aec13d067368614862a82083da7f21391f0995ddda0f3e8daf68a6`.
  Thirteen useful hunks landed byte-exact; one is superseded by PR1308's two
  added eager-import dependencies and explanatory comments. Nine historical
  bookkeeping hunks remain preserved evidence, with current PRIMARY tracker
  facts authoritative. All four cited source/test files remain unchanged.
- Fresh native identity checks at 09:13:14Z confirm PR1307 OPEN at its retained
  source branch, PR1308 MERGED as `d774fbe711529e9bb9591f67fac5a8313941428a`,
  and live dev at that merge. The frozen R2 manifest SHA256
  `076b4e34cfdcaacfe989e07cabebb1e554c03edd7a54ec12f3f12a7c1b46933c`
  and all 48 stored sizes/hashes verify. Its separately staged import correction
  is credited to PR1308, not to the original PR1307 commit.
- Adds exact artifact identity, complete inventory, ancestry and byte-range
  proofs to the existing disposition tests, retaining all lifecycle/no-replay
  protections. The exact chained command passed **55 tool tests in 6.45 seconds**,
  then **351 full-docs tests in 1.60 seconds**, exit 0, with two existing
  documentation freshness warnings.
- Preserves all 268 task IDs, 39 parked obligations and existing row40 ownership.
  All 14 fleet batches have executed and been verified; 87 retained directories
  and held/useful-work obligations remain incomplete. Native staged indicator
  collection, review, commit, merge and PRIMARY sync precede foreground lifecycle
  plan/apply/verify with the actual landed authority. PR closure and permanent
  recurrence repairs remain pending under the same row40.

### Fleet live recovery R3 measured pytest deadline (Phase B; landing and live cleanup pending)

- Verified the stopped R2 manifest SHA256
  `076b4e34cfdcaacfe989e07cabebb1e554c03edd7a54ec12f3f12a7c1b46933c`
  and all 48 archived file sizes/hashes. Restored only its four scoped source/test
  files, including the staged P1 correction. Original stopped sources, raw index,
  PR1307, claims and stashes remain preserved; no old bookkeeping or wider R4
  source was copied.
- Retains recorded-owner journal isolation, Git-representable stash modes,
  exact saved filesystem permissions, authorized native behind-dev-marker
  removal, and the committed original-owner recovery CLI with single-use claims
  and no replay. Saved success remains checked against bound native completion
  and held-WIP evidence. Both eager imports, `bridge_adapters.py` and
  `tracker_sync_note.py`, are admitted before import/claim; all eight dependency
  rejection cases and prior recovery regressions remain intact.
- The shared targeted pytest runner grants 900 seconds to the exact full fleet
  module, retaining 240 seconds for each other selector and any larger explicit
  caller timeout. Twelve deterministic cases preserve selection, command flags,
  nonzero output, empty-selection behavior and finite timeout reporting. The
  preserved 293-test/574.48-second serial diagnostic is separate evidence from
  the failed 240-second gate; the interrupted 250.80-second run is not a pass.
- Both declared collection checks passed. The exact chained command passed
  **714 tool/receipt tests in 215.11 seconds**, then **351 documentation tests in
  1.65 seconds**, exit 0, with two existing freshness warnings. Post-bookkeeping
  full docs also passed **351 tests**, with the same two warnings. No module,
  counted file, cap or queue row was added.
- All 268 unique task IDs and useful-work owners remain. Row39 stays CURRENT:
  native review/final/receipt/commit/merge gates and PRIMARY sync precede committed
  original-owner recovery and unconsumed cleanup batches3-14. PR1307 remains
  STOPPED/PRESERVED until landed replacement coverage supports native disposition.
  Row40 retains broader lifecycle/PR/lost-feedback and wrong-scope recurrence
  ownership after actual eligible cleanup, before Mu. No live cleanup occurred.

## 2026-09-15

### Fleet transaction R2 ownership admission (Phase B; native landing and live actions pending)

- Verifies the newest stopped R1 manifest against SHA256
  `0257cefcc93dfed220c72047d3783446ec0343067e55f1e293b2999224a0e23f`
  and all 27 stored file sizes and hashes, then carries its eight source/test
  files. Complete transaction, index-blob, stash, safe-sync and committed
  authority repairs remain intact. The commit executor remains byte-exact
  to that snapshot; its baton regression additionally covers transaction R2.
- Contains ordinary exceptions at the existing read-only native ownership
  admission boundary as explicit uncertain-ownership HOLDs. Existing HOLD
  reasons and permission uncertainty remain protected, and operator
  interruptions propagate. No PID range allowlist or mutation-error catch is
  added.
- Extends the real disposable-Git batch regression with the synthetic oversized
  PID and a custom ordinary observation failure. Both retain the affected
  source, files, index and HEAD, record its HOLD, complete four eligible peers,
  verify outcomes and retain unchanged claims/receipts after rejected replay.
  Permission uncertainty and KeyboardInterrupt/SystemExit cases also pass.
- The declared eight-module command first reproduced **2 failed, 1533 passed,
  1 skipped in 281.73 seconds, exit 1**. With containment, the same command passed
  **1535 tests, 1 skipped in 277.79 seconds, exit 0**. The four witness modules
  remain unchanged; the earlier 1527 passing cases retain their coverage.
- Generates fresh R2 census/classification/useful-work/plan artifacts: 359
  entries, 218 direct directories, 140 behind-dev linked roots, and 14
  unconsumed operations for 164 worktree preservations and one local-dev sync.
  There are 194 HOLDs and 209 direct-source useful-work landing owners.
  PRIMARY, the current lane, preservation roots and all four stopped candidates
  remain protected. Historical consumed operations and stopped plans are
  unchanged. These artifacts record preparation, not physical cleanup.
- Preserves PRIMARY tracker history and all 39 parked obligations. Transaction
  R2 remains CURRENT at row 39, permanent native prevention and actual resume
  repair remain NEXT at row 40, then Mu. The locked Ra note retains L4
  authority; packet evidence uses the reserved non-normative clarification.
  Indicator collection, staged packet gates, independent native review/merge,
  PRIMARY synchronization and committed foreground apply/verify remain pending.

### Stopped fleet transaction R1 (historical; not landed)

Preserved from the hash-verified stopped R1 snapshot. Counts and validation
results in this section describe R1; its operations remain unconsumed.

- Carries the hash-verified R2 fleet inventory, detached-source, classification,
  complete lsof-reader, native-idle and saved-fixture repairs. The commit helper
  changes are limited to staged-deletion safe sync and the fresh task-keyed
  committed-action baton; baseline post-merge cleanup remains in place.
- Binds admitted semantic index entries and file content across preservation,
  native fast-forward/WIP preparation and retirement. Preserves index-only blob
  bytes and native temporary-stash history; later verification checks the
  retired index. Drift retains unresolved landing ownership and immutable
  evidence. Incidental Git stat-cache refreshes remain valid.
- Fresh bulk authority binds executing dependencies and wave artifacts to exact
  committed bytes, index entries and modes without the excluded lifecycle
  worker. Consumed operations cannot be replayed.
- Malformed stale native lock documents, holder types and timestamps produce
  explicit per-target HOLD receipts. Real Git regressions verify the held
  source's files, index and HEAD remain intact, eligible peers continue, and
  verification and rejected replay leave operation claims and receipts unchanged.
- Generates a complete 358-entry census with 217 present direct-prefix
  directories, including five standalone repositories and 140 behind-dev direct
  linked roots. The new plan contains 14 unconsumed operations for 164 worktree
  retirements and one separate local-dev synchronization; 193 rows remain HOLD
  and 208 direct sources retain useful-work landing owners. PRIMARY, live and
  stopped lanes, and preservation roots remain protected.
- Reproduces the original false-MOVED index race before the fix. Earlier Phase B
  evidence: 1505 passed, 1 skipped in 248.59 seconds (exit 0). Stale-lock re-entry
  reproduced 15 failures with 1512 passed and 1 skipped in 261.41 seconds (exit 1).
  After the repair, the same declared gate passed: 1527 passed, 1 skipped in
  268.04 seconds (exit 0). All fleet mutation in tests uses disposable
  repositories. Native merge, committed foreground apply/verify and the required
  NEXT permanent-prevention child remain outstanding.

## 2026-09-14

### Fleet residual completion (Phase B; landing and live actions pending)

- Retains PR1304's landed scalar `merged_pr` and native deferred-report
  provenance fixes at `ec14a25d44c3f70d9c7307b71ed863f36c1feafb`.
  The residual work does not reimplement those fixes or claim live retirement.
- Generates a fresh 440-row identity ledger, including 324 present direct
  prefix directories, and 23 bounded operations: 189 worktrees, 85 bus shells,
  one explicit local-dev synchronization candidate, and 165 owned HOLDs.
  The prior three incomplete targets are reassessed; canonical preservation,
  PRIMARY and the active lane remain protected. Old manifests and receipts
  are unchanged. Every candidate still needs committed action-time checks.
- Adds recoverable plan/apply/verify with byte archives, history bundles,
  retained Git registrations, native WIP-preserving checkout synchronization,
  separate local-dev outcomes and consumed-once terminal boundaries.
  Terminal pager events bind surviving PRIMARY and the selected route before
  lane retirement. Review activity metadata cannot mask unresolved findings;
  deferred resolution uses exact thread/comment snapshots and rechecks review
  after the asynchronous child commit.
- The exact declared eleven-module evidence command passed **1597 tests,
  1 skipped in 196.84s, exit 0**. Temporary repositories cover recoverable
  moves, registration retention, dirty local-dev WIP/stashes, no replay,
  terminal pager delivery after retirement and the demonstrated review races.
  The same fleet owner remains CURRENT after code merge until foreground
  outcomes and preservation are verified. Native landing, L4 collection and
  real directory retirement belong to the outer executor and foreground.

## 2026-09-13

### Hanging PR Lifecycle Completion R4 (Phase B; live outcomes incomplete)

- reconstructs the two production files and six regression modules from the
  content-addressed stopped R3 snapshot. All 85 preserved files match their
  recorded sizes and SHA256 hashes. Seven reconstructed files are byte-exact;
  `test_pr_disposition_executor.py` changes only its current-wave coverage path
  to R4. This retains manifest-bound one-time disposition, append-only ownership
  in the common Git directory, fresh per-target terminal authority, no replay,
  independent target HOLDs and the post-merge stop while live outcomes are owed
- rebinds the [coverage ledger](reports/control_plane/pr-open-lifecycle-completion-r4-2026-09-13_coverage.json)
  by changing only wave/owner/path identity and its canonical self-hash to
  `9cdc90d7471ce2b446a5833ecb446c415c96594fd6040e8dd3c9fe1043760603`.
  Local Git checks retain both exact source branches/heads, replacement
  PR1286/1299 ancestry, all 13 per-PR changed paths and 41 hunks, and all
  124 cited ranges (100 unique) against comparison commit
  `eb92c2e404addd69c2eb7dd54e808929bcff86a4`. These checks establish retained
  references and bytes; independent native review remains pending
- the declared six-module, four-worker evidence command passed **1232 tests in
  117.16s, exit 0**. No additional implementation/fixture repair or growth-cap
  adjustment was required. TASKS was synchronized mechanically from PRIMARY,
  preserving PR1303 landed history, all 142 task identities, 39 parked pipeline
  obligations, and the dirty-dev-checkout obligation under the next fleet owner.
  The same-wave tracker note remains the packet's L4 metadata authority
- R3 commit `1ed7b24e6b80488006b55ef83a0c7f39013e73ca` remains stopped and
  unpushed. R4 reviews, indicator collection, commit/pre-push/CI/merge and
  post-merge authority remain outer-executor work. PIPELINE-FIX-53 stays CURRENT
  until actual PR1284/1298 outcomes are verified or retain exact incomplete
  owners. After landing, committed lifecycle-plan/apply/verify must use surviving
  synchronized PRIMARY and the actual landed authority commit. Preserve any
  stale dirty-dev adoption HOLD and use the authorized committed CLI from
  verified PRIMARY. Fleet cleanup remains NEXT, then Mu production; code landing
  alone does not complete this task

### P0T3 Retained Fast-Root Process Ownership Closure R2 (Phase B, CURRENT)

- addresses only retained finding8 and subsumed P0A/P0B on exact PR #1302
  merge `75e323921116c2ea6cc739d3472c4cb97c730d9f`. Installs a unique
  inherited bridge ownership marker before launch and reconciles matching
  processes with recorded/current descendants at each cleanup boundary.
  This recovers ownership when the root exits before the first parent-graph
  snapshot, including when `on_started` raises. The existing bounded
  termination, received-output boundary and `on_result` ordering are retained
- adds two real-process cases in `TestBridgeReviewMonitoring`, arranging root
  exit before any snapshot without mocking discovery or liveness. The declared
  command `PYTHONHASHSEED=0 PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q -p no:cacheprovider mu/tests/tools/test_phase_b_executor.py::TestBridgeReviewMonitoring --tb=short`
  first produced **2 failed / 7 passed in 4.18s, exit 1** at the post-return
  child-liveness assertions, then **9 passed in 4.13s, exit 0** after the fix.
  Both cases verify owned children dead after return/unwind, unrelated
  processes alive and unconditional fixture cleanup. Existing recorded-child,
  monitor-exception, callback, timeout and ordinary cleanup retain their credit
- keeps the rich P0T3 row 36 CURRENT with class `L4_ENABLER`, P0T4 immediately
  NEXT, then P0R2/P1-P5 and every later queue identity/order. The 2026-09-13
  same-wave TASKS tracker note owns L4 fields; the native packet derives them
  while preserving its nine launcher-owned header lines. Native packet/indicator
  generation, changed-test/control-surface gates, independent reviews and
  commit/CI/merge remain outer-executor work. R1 stays stopped and preserved;
  no new prerequisite, fleet/stopped-PR/stash action or Mu semantic advancement.
  The proof covers the two retained environment-inheriting schedules with
  process enumeration available; it makes no arbitrary-process containment claim

### P0T2 Landed Private-Review Durability Evidence (Landed)

- landed through PR #1302 at
  `75e323921116c2ea6cc739d3472c4cb97c730d9f` on 2026-09-13T21:16:20Z,
  from head `917e460b979995451424a949f91e7d30e6389186`. The recorded
  predecessor closeout reports native exit 0 at 21:19:55Z, exact PRIMARY
  fast-forward, absent owners and all seven CI checks SUCCESS. Its green-gate
  passed 11689 tests with 22 skipped and 6 warnings in 615.84s, plus separate
  1/515/149 passing gates. These are historical results for that landed head

- documents existing P0L round-2 findings 5/6 and subsumed P0C on exact
  PR #1301 merge `8e7c32a1438c21d47337ad16c77e9cec4bcb5ab6`. Implementation
  credit belongs to ancestor PR #1291
  (`fdfc58d52c717785a5696a8c3d36f9c934ee0030`) for prepared byte/mode/blob
  review authority, PR #1294 (`cdf2e02507cde0a3f1909ed00177ab1c474155a9`)
  for pre-actor ownership and sealed success, and PR #1295
  (`e8bb22ee251c5bf81f7ca6d98651fd507e508257`) for reentry-private
  findings/runtime context retention. This MAINTENANCE wave changes no
  production or test bytes and adds no queue position
- the declared existing focused command passed again during class reconciliation:
  **28 tests, 1184 deselected in 53.70s, exit 0**, including all parametrizations. The
  [closure report](reports/control_plane/pr1219-p0t2-private-review-closure-r1-2026-09-13_closure.md)
  maps current guards/callers and tests to the retained requirements.
  Ambiguous IN_FLIGHT fails closed without actor replay; sealed-success
  continuation preserves owed fresh review. Historical inline fault scripts
  and the old P0C max_bridge_rounds=2 transcript were not independently
  replayed; no exhaustive crash or broader private-review proof is claimed
- explicitly declares `MAINTENANCE` in the governing packet header and canonical
  same-wave tracker note, including maintenance no-op/defer metadata. The native
  package reader uses that header for regeneration, matching the launch-bound
  specification, rich queue selector row and closure report
- synchronizes the live queue owners and native tracker notes: P0T1 row 34
  LANDED PR #1301, P0T2 row 35 LANDED PR #1302, rich P0T3 row 36
  CURRENT, P0T4 immediately NEXT, then P0R2/P1-P5 and all remaining recorded
  work, Mu production before optimization. P0T2 native independent reviews,
  indicator collection and commit/CI/merge completed; P0T3 has its own pending
  native gates. Held P0T2 TASKS `7bfc528ba351bf6800e3aea12278d584457505be`,
  the earlier `8271020746511cb9a7917f584dc23766660072de`, older stashes/stopped carriers,
  open stopped PR #1284/#1298 and consumed fleet 1 MOVED / 3 INCOMPLETE /
  407 prior HOLDs remain preserved. The late P0T1 bootstrap-exception review
  stays deferred/nonblocking; post-retirement pager fallback belongs to P0R2

### P0T1 Terminal Identity and QUESTION Journaling R2 (Landed)

- landed through PR #1301 at
  `8e7c32a1438c21d47337ad16c77e9cec4bcb5ab6` on 2026-09-13T19:35:02Z,
  from final head `0fe48c3a1754d396fb9ef70683b8dd8c4f83ef3f`. The preserved
  terminal observation records native exit 0 at 19:38:37Z, exact
  PRIMARY/origin/dev/remote equality, absent owners and retired carrier.
  All seven final-head CI checks succeeded; green-gate run `34777230279`,
  job `103777456749`, passed 11689 tests with 22 skipped and 6 warnings in
  702.90s, plus separate 1/515/149 passing gates. These are historical results
  for this exact head. The final review request returned no clearance within
  59s before native clean-head/CI merge policy proceeded; the late 19:44:33Z
  bootstrap-exception review is not premerge approval
- initially reconstructed the three locked R1 source/test files on landed IB2/PR #1300
  merge `3ed23cf38edc47eb13e23e5471016f810467b79f`. The Phase B executor,
  its complete test module and the existing dispatch fixture exactly matched
  the preserved SHA256 values at initial reconstruction
- binds terminal recovery to the contained bus, canonical contained plan,
  wave and existing invocation. Safe plan aliases retain founder authority;
  foreign identity is refused without erasing the checkpoint. Accepted
  QUESTION is journaled before existing cleanup, rendering or pager failures,
  and redispatch returns founder-wait without new actors, validation or commit
- preserves R1's shared accepted-decision parser for trailing diagnostics and
  output without a final newline. On the same final Phase B test bytes, R1's
  12 failed / 1200 passed became 1212 passed in 287.03s after native reentry
  `3c97c9f1`; those results are historical evidence
- initial reconstruction included native `4bae8b05`'s required dispatch mock repair: accept,
  assert callable and invoke `on_result`, retaining all 11 supervisor package
  fields and Codex reader routing. Its historical target failed in 1.83s,
  then the complete dispatch module passed 748 tests in 244.16s. R1 stopped
  because its immutable allowlist excluded this fixture; commit
  `723d0a865f860c98f48b0b41bfcc6e9ed373df46` remains preserved and unmerged,
  with no PR. R2 includes the fixture in scope and complete-module validation
- initial fresh R2 validation passed both complete modules: 1960 tests in 340.59s,
  exit0, using the declared four-worker command with `PYTHONHASHSEED=0`,
  bytecode writes disabled and ordinary external OS temporary fixtures.
  That result binds the initial three-file reconstruction, not every later
  follow-up. Same-PR changes normalized routing aliases, durably retained
  rendered questions and isolated timeout fixtures after actual inherited
  5400-second failures. Final-head native gates and CI above cover that final
  candidate; no additional final local full-suite count is invented
- completes existing P0T1 row 34. P0T2 row 35 remains CURRENT pending its
  native closure merge, with P0T3 immediately NEXT and all later identities
  and order retained. Held TASKS `8271020746511cb9a7917f584dc23766660072de`
  and every older stash/stopped carrier remain preserved, including stopped
  PR #1284/#1298. The original eight PR closures remain preservation and
  reconstruction dispositions; consumed fleet never replays, and Mu production
  remains before optimization. Predecessor evidence is in PRIMARY's
  `reports/archive/control_plane/p0t1-terminal-identity-r2-evidence-2026-09-13/terminal_closeout_observation.json`

### P0IB2 Commit-Time Candidate Inventory (Landed)

- landed through PR #1300 at `3ed23cf38edc47eb13e23e5471016f810467b79f`
  on 2026-09-13T11:56:37Z, from head
  `523c1755e87210288cdfee92a74a45b9137fba5f`. The preserved predecessor
  closeout records native exit0, exact PRIMARY/origin/dev/remote equality
  and all seven current-head GitHub checks passing. No returned fresh
  GitHub review clearance is claimed

- binds the candidate after native Step 5/5e settlement to the existing shared
  authority builder before supervisor packaging, using the selected bus's
  launch-bound spec and exact comparison commit. The builder and routing reader
  load from committed executor source; candidate Python cannot approve itself
- verifies the same reviewed receipt and current index without preparation or
  restaging immediately before git commit. Existing receipt-chain validation,
  hooks, private-review integrity, ownership and no-replay checks remain active;
  legacy routes without configured authority retain their optional behavior
- public-entry baseline on IB1 merge `56cb682c1d440b776496aa00d49f499dfcfa69b9`
  reproduced the missing finalized-candidate receipt: 9 failed / 306 passed.
  Current production/test postimages passed all 318 tests in 34.08s using the
  declared complete two-module command, four workers and external OS temp
  fixtures. Public controls cover finalized generated governance, exact-base
  scope, required authority, stale receipts, missing generated index artifacts,
  index drift, optional legacy paths and candidate/ambient-module nonexecution
  under both bytecode settings. The shared builder is unchanged
- completed the existing unnumbered IB2 baton; at that landing, P0T1 became
  sole CURRENT with P0T2 next and every other queue identity/order retained. No
  runtime/substrate changes or debt reduction are attributed to this wave

### P0IB1 Recovery Authority R2 Preserved Bytecode Repair (Landed)

- landed through PR #1299 at `56cb682c1d440b776496aa00d49f499dfcfa69b9`,
  final head `eb525d891b9be3bfaf50f0b05e2e359c1b652d6e`. The predecessor
  closeout records native success and exact PRIMARY/origin/dev/remote equality.
  The original 900-second CI wait completed through the existing receipt-bound
  native continuation; it added no wave or prerequisite. The same PR's final
  repair replaced candidate Phase B imports with committed task/scope readers.
  All seven final-head checks passed, including 11619 tests / 22 skipped and
  the separate 1/515/149-test gates

- restored only the preserved `recovery_gate.py` and `test_recovery_gate.py`
  postimages on exact PR #1297 merge
  `5d852e20bd73ff75147c8fb6b117c195c0ec4855`, matching SHA256
  `6021cf7ce3c1d3f60663c5686dcc3bbd84a45f427b3cbebb7a0ebe6e6cddd007`
  and `a4e8f95b5b52cf1ac62b216138e1ab05ba267b75568d5797e2c0679b7957316e`.
  The shared candidate-authority builder and its test remain unchanged
- preserves the selected launch bus, required/optional spec identity and
  committed builder authority through actual recovery retry. Recovery rebuilds
  and verifies the current receipt before producing the retry; helper imports
  suppress bytecode writes and restore the caller setting
- credits R1's preserved 15 authority-loss reproductions and later seven
  bytecode-enabled failures: the helper import generated an unallowlisted
  `phase_b_executor.pyc` before receipt preparation. The test-only dual-mode
  baseline was 7 failed / 1402 passed in 88.31s; the bounded repair then passed
  1409 recovery-module tests in 89.87s. These are historical results. The first
  delegate's new scratch log failed audit; the second repository-nested-temp
  rerun was interrupted with an undiagnosed failure marker, not a completed
  validation or a second final audit rejection
- fresh R2 validation passed all 1456 tests in 47.03s with the declared complete
  two-module command and four workers, ordinary external OS temp fixtures and
  streamed output. The retained tests force both bytecode settings, verify the
  producer receipt before the existing consumer can rebuild it, and retain
  required-authority, legacy, candidate-code nonexecution and receipt controls
- at IB1's landing, existing row33 became LANDED, the retained unnumbered IB2
  baton became sole CURRENT and P0T1 was next; all114 queue identities/order
  were retained and Mu remained before optimization.
  PR #1298 remains OPEN stopped evidence; its branch/worktree/logs and held
  TASKS stash `c5c096f235692045998e37c36533e89c0b84220a` remain preserved.
  Held overlapping TASKS stash `2c5be99d4dfecac3cd9bcc75ad08ccbb0fcd03c1`
  and all older stopped/held evidence remain preserved. The initial 1456-test
  result above predates the final committed-reader repair; final-head native
  and CI evidence is recorded in the predecessor closeout

### P0IBRR Reviewer-Refusal R2 Bounded Reconstruction (Landed)

- landed in PR #1297 at exact merge
  `5d852e20bd73ff75147c8fb6b117c195c0ec4855` on 2026-09-13T07:05:52Z.
  Native exit0 at 07:09:22Z and exact PRIMARY/dev fast-forward were verified
  in the terminal observation recorded by TASKS; all seven current-head GitHub
  checks succeeded. The held TASKS stash
  `c5c096f235692045998e37c36533e89c0b84220a` remains retained

- reconstructs the six owned bridge/recovery paths from hash-verified R1
  implementation evidence on exact PR #1296 merge
  `8aa09a6bde8b947ffe61810a0d616ce40d95b100`. Only the observed terminal
  nonzero Codex reviewer JSONL chronology produces invocation-bound refusal
  evidence. One fresh review retains provider safety and the tightened
  read-only prompt; repeated or unresolved refusal review stops durably
- closes the recorded stale-fresh terminal-before-render defect by invoking
  the existing `fresh_turn_stale` terminal producer before optional rendering.
  The real bridge producer, public Phase B transport and recovery fixture
  reproduced one missing-terminal/Tier3 classification failure in 2.50s before
  repair. After repair it proves durable terminal emission despite injected
  rendering failure, no extra refusal turn and no Tier3/candidate mutation
- fresh R2 controls passed 22 tests in 2.23s; focused refusal/staleness tests
  passed 78 in 9.64s; the complete declared two-module command passed 1625 in
  45.14s with four workers and unchanged six-file hashes. R1's 1624 tests in
  45.50s remain historical evidence; R1 is preserved STOPPED_NOT_LANDED
- RR is LANDED; existing IB1 remains sole CURRENT with IB2 immediately NEXT,
  all existing queue identities/order and held/stopped/consumed evidence
  retained. No runtime/substrate or launcher change

## 2026-09-12

### P0IBRRT Lossless Phase B Terminal-Result Transport (Landed)

- landed in PR #1296 at exact merge
  `8aa09a6bde8b947ffe61810a0d616ce40d95b100` on 2026-09-13T04:38:26Z.
  Native launcher/dispatcher exit0 at 04:42:03Z and exact PRIMARY/dev
  fast-forward were verified in the preserved terminal observation. The held
  TASKS stash `594557af7a878a2693b6dc3c6126bd5064f844e9` remains retained

- carries the complete final standalone reviewer terminal JSON object through
  ordinary, reentry, private-attribute and reentry-private-attribute review
  failures, including the prepared-review material error return. Qualification
  requires a nonzero integer exit other than the three executor sentinels,
  exact active/bridge/payload job identity, and nonblank direct error and
  terminal-decision strings. Opaque members retain their decoded values;
  companion exit, job and complete-stream paths bind to the failed invocation
- fresh public-path tests on exact PR #1295 merge
  `e8bb22ee251c5bf81f7ca6d98651fd507e508257` reproduced all 16 missing-object
  failures in 3.15s. Two prepared private-review resume cases then reproduced
  the same omission in the retained-material error return in 2.54s, with
  candidate bytes and checkpoint authority preserved. Existing verdict,
  timeout, prepared-review and cleanup controls passed all 138 tests in 38.18s.
  After repair, all 300 focused regressions/controls passed in 46.98s and the
  exact declared full Phase B module command passed all 1155 tests in 267.74s.
  Production and test SHA256 values remained unchanged throughout the full run
- keeps the existing recognized verdict branches and PR #1291/#1292/#1294/#1295
  lifecycle authority. RRT is LANDED; existing RR is the sole CURRENT policy
  consumer, followed by IB1/IB2 and every later task in order, Mu production
  before optimization. Its transport remains unchanged in RR reconstruction

### Preserved P0IBRRC Reentry-Private Checkpoint Handoff R2 (Landed)

- landed through PR #1295 at exact merge
  `e8bb22ee251c5bf81f7ca6d98651fd507e508257` on 2026-09-13T02:17:31Z,
  from head `f79a88188870caf01b1a92c20f4bb40ee779f2f0`; TASKS records exact
  PRIMARY/remote fast-forward and old-owner absence at 02:30:22Z. The native
  post-retirement exit1 remains preserved: pager import/fallback failed against
  retired source and terminal-receipt persistence lost routing authority.
  The original triggering failure payload was not retained. The held TASKS
  stash `249344221c03f8c1baa551f36e51efb61a2c4422` remains immutable evidence

- reconstructs the two production and two test modules from the preserved R1
  repair on exact PR #1294 merge
  `cdf2e02507cde0a3f1909ed00177ab1c474155a9`; all four tested source hashes
  match the archived 1720-test observation. The stopped second delta supplies
  the same-handoff tests and two bounded corrections evaluated freshly here
- retains explicit reentry-private identity, exact current findings and boolean
  runtime-pre-push authority through correction, finalization and owed review.
  A consumed private GO followed by supervisor NEEDS_PHASE_B atomically hands
  off to the fresh supervisor continuation, retained until the next mutator
  takes ownership. Both dispatcher routes preserve/refuse that authority,
  including interrupted notification before the actor, without repeating the
  successful private correction or review. Non-string supervisor steps refuse
  before membership testing
- fresh public baseline on unchanged PR1294 production reproduced both missing
  context-marker failures in 2.63s. The preserved repair with the stopped
  handoff tests reproduced 10 failures/51 passes in 29.51s: pre-actor checkpoint
  loss and a non-string supervisor-step exception. After the two corrections,
  all 134 focused regressions passed in 55.48s and all six control-surface
  invariants passed. The unchanged complete two-module evidence command passed
  all 1741 tests in 315.70s with four work-stealing workers; production and test
  hashes remained unchanged throughout validation. Independent Phase B GO,
  native final pytest PASS, three COMMIT_GO supervisors with all 11 gates PASS,
  and all seven current-head GitHub checks passed before the recorded merge
- credits PR #1291 prepared review, PR #1292 ordinary ownership and PR #1294
  general implementer ownership. R1 is STOPPED_NO_LANDING after actual
  pre-validation scratch-audit rejection; its evidence and all held stashes
  remain preserved. This run uses the ordinary external OS temporary directory
- retains existing RRC row30 as LANDED, RRT CURRENT and RR immediately NEXT, then
  IB1/IB2 and every later task in order, Mu production before optimization.
  Both consumed fleet operations retain 1 MOVED/3 INCOMPLETE/407 prior HOLD

### Preserved P0IBRRCO Implementer Ownership R2 (Landed)

- landed through PR #1294 at exact merge
  `cdf2e02507cde0a3f1909ed00177ab1c474155a9` on 2026-09-12T21:39:59Z,
  from head `465e9d547e3d12d1577dccecd90b2702ad496bb9`; native
  launcher/dispatcher exited 0 at 21:43:35Z and primary fast-forward reached
  the exact merge. The bounded landing evidence is recorded in TASKS.md
- ports exactly the two production and two test modules from the read-only
  R1 terminal `candidate_snapshot` under
  `reports/archive/control_plane/p0ibrrco-inflight-r1-evidence-2026-09-12/terminal_recovery_timeout_stop/`;
  all four SHA256 values match its manifest on exact PR #1293 merge
  `c7fed5bba8de7898b686a636cecc42e379968eec`. R1 execution artifacts and
  approvals remain historical evidence
- retains durable ownership before initial, private-remediation and reentry
  mutation; seals known success before fallible finalization; carries ownership
  through SDK review and post-GO pager/convergence checkpoint handling. Both
  dispatcher routes preserve unresolved ownership before retry, recovery or
  state clearing. Ordinary success, explicit failure, corrective
  REQUEST_CHANGES/NO_GO and QUESTION refusal retain their existing behavior
- credits the archived R1 public before/after reproductions: 14 initial
  ownership failures, three SDK replay failures and seven post-GO failures
  before their respective repairs. The completed candidate passed 51 focused
  checks and all 1613 tests in 268.76s with four work-stealing workers; these
  are historical results. R1 stopped after the separate native serial recovery
  validation hit its 300-second cap and repeated the same target, without a CO
  commit or merge
- the fresh R2 control-surface invariant check passes all six invariants,
  including INV-2; the exact full two-module command with four work-stealing
  workers passed all 1613 tests in 268.41s. Independent Phase B GO, native
  final pytest PASS, three COMMIT_GO supervisors and all seven current-head
  GitHub checks passed; no independent GitHub review clearance is claimed
- retains this same CO queue position as LANDED, with P0IBRRC CURRENT and
  P0IBRRT immediately NEXT, all later task identities in order, Mu production
  before optimization, stopped evidence and the held TASKS stash preserved.
  No later RRC semantics, recovery infrastructure, runtime, substrate or fleet
  behavior changes

### Exact P0IBRRCP Landed-Evidence and Queue Closure (Landed)

- landed through PR #1293 at exact merge
  `c7fed5bba8de7898b686a636cecc42e379968eec` on 2026-09-12T14:55:50Z,
  from repaired head `f39be0ab874ac951b386c957c684c3c5c779472e`;
  native launcher/dispatcher exited 0 at 14:59:27Z and primary fast-forward
  reached the exact merge
- verifies only the normal-root recorded-child requirement already implemented
  and tested in PR #1256, merge `0a4c24120141723d70e6dd1c476ffaa70b1ff9ca`,
  an ancestor of exact PR #1292 merge
  `f7e27eadabd7d599ae2fd550aef23b21349b9b96`; this MAINTENANCE wave changes
  documentation and native governance only
- the [bounded closure report](reports/control_plane/pr1219-p0ibrrcp-exact-closure-r1-2026-09-12_closure.md)
  maps current file:line evidence to preserved prior/current child snapshots,
  bounded cleanup before normal return, root exit/output preservation and the
  unchanged synchronized real-process regression; the single declared fresh
  regression passed (1 passed in 1.04s), and the identical command passed again
  during classification re-entry (1 passed in 0.93s)
- reconciles the existing closure baton into one rich numbered entry at its
  existing semantic position; the native selector returns this exact wave and
  canonical packet. The two inherited successor paragraphs retain their
  historical merge facts and now match current queue order
- exact P0IBRRCP closure and P0IBRRCO ownership are LANDED; P0IBRRC is
  CURRENT, then P0IBRRT immediately NEXT, P0IBRR, P0IB1, P0IB2 and every later
  recorded item, with Mu optimization last. Private-review R2, all aliases,
  stopped evidence, immutable cleanup claims/backups and consumed outcomes
  1 MOVED/3 INCOMPLETE/407 prior HOLD remain preserved; no fleet replay or PR
  terminal action is added by this ownership implementation
- predecessor Phase A/Phase B and three supervisors approved after same-wave
  MAINTENANCE class-header correction. The independent same-PR P1
  packet-lifecycle finding was repaired in two docs; green-gate run
  `34700014415`, attempt 1, passed 11107 main-suite tests with 22 skipped in
  529.75s, and all seven checks passed. Native current-head review wait timed
  out after 59s; its clean current-head snapshot policy proceeded through fresh
  CI verification and merge. No independent repaired-head review clearance is
  claimed. Full terminal evidence remains in
  `reports/archive/control_plane/p0ibrrcp-exact-closure-r1-evidence-2026-09-12/`;
  held TASKS stash `673a84136e45aba8d69686d41b2039e27447193d` remains preserved
- supervisor re-entry reconciled the same-wave canonical tracker to the locked
  MAINTENANCE classification, including its no-op proof and defer reason; a
  tracker-derived packet Class header prevented native package refresh from
  falling back to L4_ENABLER. No broader process, runtime, substrate or Mu
  completion is credited to this documentation closure

### Ordinary Bridge-Fix Outcome and Dispatcher Boundary R3C6-R4 (Landed)

- landed through PR #1292 at exact merge
  `f7e27eadabd7d599ae2fd550aef23b21349b9b96` on 2026-09-12T13:11:06Z, from
  head `9674ec343f0455efdfaca03109692477db3d308e`; primary HEAD and remote
  `dev` match the merge
- reconstructed only the four hash-preserved R3 source/test diffs on exact
  PR #1291 merge `fdfc58d52c717785a5696a8c3d36f9c934ee0030`; stopped R3/R2
  remain noncomplete evidence
- retains verified durable `IN_FLIGHT`, strictly sealed
  `SUCCESS_PENDING_FINALIZE`, independent input authority, actor-free
  finalization and exact-command success continuation
- preserves native ordinary authority, mutation, finalizer and post-success
  validation errors before dispatcher recovery or checkpoint clearing, through
  both CLI entrypoints, A-to-B chaining and later continuation results; shared
  pre-actor errors require the selected bus's ordinary checkpoint
- reproduced the required checkpoint-loss defect with eight failing public
  regressions before correction; those eight now pass, and the extended
  48-case native CLI/dispatcher set passes with no protected-error recovery or
  replay. Explicit actor failures retain their existing recovery behavior
- the complete declared two-module command passed 1510 tests in 912.78
  seconds, including the existing identity, private-review and reentry controls;
  independent Phase B passed 61 focused tests, three supervisors returned
  COMMIT_GO, and native pre-commit/pre-push and all seven GitHub checks passed.
  Green-gate run `34695050659`, attempt 1, passed 11107 main-suite tests with
  22 skipped on the exact head above. These are retained predecessor results,
  not fresh full-suite validation of this documentation closure
- post-retirement closeout is a separate nonblocking bookkeeping exception:
  native R4 exited 1 at 2026-09-12T13:12:50Z after carrier removal; recovery
  could not import the deleted pager and terminal-receipt persistence failed.
  The prior failed/timeout triggering payload was not retained; its cause and
  successful old successor-package publication remain NOT_ESTABLISHED.
  Read-only primary evidence is
  `reports/archive/control_plane/r3c6-r4-evidence-2026-09-12/terminal_closeout_observation.json`;
  no native exit 0, restored/replayed carrier or imported predecessor authority
  is claimed. The carrier is deregistered and no predecessor owner remains
- R4 landed in the same slot; exact P0IBRRCP closure later LANDED in PR #1293
  and P0IBRRCO in PR #1294; P0IBRRC is CURRENT with P0IBRRT immediately NEXT,
  and both consumed fleet operations and every later independent obligation
  remain unchanged

## 2026-09-11

### Commit-Supervisor NEEDS_PHASE_A Terminal Retry Fence R2

- landed through PR #1285 at exact merge
  `c382fcfc2277676a4354190e326ead312faab7dd`
- recovery now treats only an exact structured failed same-candidate
  `NEEDS_PHASE_A` decision as terminal, without combining status, decision, or
  provenance from different result objects

### Native Stub Same-Config Phase B Relaunch Repair R4 (Landed)

- landed through PR #1286 at exact merge
  `8bc47cfa28965fc629fc4e1eb113a7a6adc7427c`
- preserves corrected R2 after its three-finding Phase A stop and R3 after its
  five-finding broad-lock nonconvergence; neither carrier is completion or
  implementation authority
- records a versioned, artifact-bound terminal receipt only after a native
  dispatcher returns a normal nonzero integer, then gives one exact locked
  same-config Phase B candidate a single-use no-clobber claim
- revalidates route, packet worktree/index bytes, tracker, candidate authority,
  lifecycle exclusions, active-review absence, and receipt hashes before any
  bridge mutation; an interruption leaves the claim fail-closed
- reconciles only the established bridge fields and resumes through the
  explicit dispatcher Phase B surface without rerunning Phase A or tracked
  setup producers
- preserves ordinary same-config unlocked Phase A retries after a dispatcher
  failure; an existing claimed receipt still refuses re-entry
- fleet cleanup census R3 followed and landed together with its fixture repair
  in PR #1287

### Fresh WorkingRCX Fleet Census R3 and Codex Astra Defaults (Landed)

- landed together with the same-PR fixture repair through PR #1287 at exact
  merge `c209bf29841425305003eeceddfd567a93874742` on 2026-09-11T20:13:36Z

- implements a new read-only CLI and temporary-fixture tests for the direct
  WorkingRCX-prefixed sibling and registered-worktree union, path-preserving
  metadata, dirty counts, missing entries and explicit inspection failures;
  every observation remains `UNCLASSIFIED`
- synchronizes the existing Codex registry selection, fallback and committed
  default expectation to `gpt-6-astra` / `max`, preserving other providers and
  existing all-Codex routing; the migration landed with PR #1287
- the supplied revision environment selects installed Git 2.55.0 at
  `/opt/homebrew/bin/git`, satisfying both required Git capabilities after
  Bridge Round 1's Apple Git 2.24.3 failure; the CLI documents its requirements
  and focused regressions retain explicit errors for both legacy behaviors
- repairs repeated wave evidence after the declared census artifact exists:
  the same regular output may be refreshed for the same fleet root and anchor
  using fresh observations; unrelated files, mismatched inputs, symlinks and
  hard links remain refused, and no prior census observations are reused
- supervisor re-entry reproduced target writes from configured clean/process
  filters, including effective local, included, global and worktree settings
  and submodule inspection; the CLI now skips unsafe dirty probes and records
  explicit unknown dirty status/counts while retaining available Git metadata
- ten disposable filter-trigger regressions now prove no filter execution or
  target byte/mtime changes, including Git indexes and refs; configuration and
  index inspection failures also retain explicit unknown evidence
- original-wave local validation recorded 46 passed and 1 skipped (the
  filesystem rejects the non-UTF-8 pathname fixture); the fresh declared JSON
  artifact records 411 UNCLASSIFIED entries from 296 direct siblings and 337
  worktree registrations with 222 duplicate paths and both sources complete;
  89 missing-path records retain explicit errors; all three declared
  validations, including the census refresh and staged L4 contract, passed locally
- this original ten-path package and the fixture repair below landed in the
  same PR; captured evidence remains preserved and the source census unchanged
- classification is now current, pending its own merge, followed immediately by
  apply and the existing downstream order; all stopped attempts remain
  preserved noncomplete evidence, and the census authorizes no fleet mutation

### Census R3 CI Fixture Isolation on PR #1287 (Landed)

- reproduced all eight fixture failures at reviewed head
  `4658184dd456d48e702176831d43c84fa5b8bfd0` using disposable ambient Git-filter
  configuration; the executable never ran, and unknown dirty observations
  were the production CLI's intended safety behavior
- fixture setup and every census invocation now use temporary home/XDG paths
  and a Git wrapper that disables system configuration at exec; explicit
  fixture home and PATH overrides retain the existing global-filter and
  inspection-error coverage
- six ambient clean/process regressions cover home, XDG and disposable system
  configuration, asserting exact clean/dirty counts, no filter execution and
  unchanged target/configuration bytes and mtimes; all ten existing explicit
  local/include/global/worktree filter and submodule safety cases still pass
- the declared focused tests pass in both ordinary and ambient-filter
  environments: 52 passed, 1 skipped in each (the existing non-UTF-8 pathname
  fixture is unsupported on this filesystem); disposable validation trees
  were removed without adding fixture links to the active scratch baseline
- the original Phase B staged L4 check rejected the empty implementation index;
  the outer executor subsequently completed staging, revalidation, review,
  supervisor gates, pre-push and all seven successful GitHub checks, then
  merged the existing PR at `c209bf29841425305003eeceddfd567a93874742`
- production census code, captured census, Astra/max defaults, original locked
  packet and preserved recovery evidence remained unchanged by the test repair;
  the executor retired the merged R3 carrier after separate verified evidence
  preservation and exited 0; classification is current and apply remains next

### WorkingRCX Fleet Preservation-First Classification R1 (Landed)

- landed through PR #1288 at exact merge
  `23197ef9079ec47a022611dcc90fa848cbf4ee9f` on 2026-09-11T22:15:34Z;
  all seven GitHub checks succeeded and the final focused suite passed 76 tests

- implements `mu/tools/executors/workingrcx_fleet_classification.py`, consuming
  only the landed R3 census with raw SHA-256
  `ac6f61337081c9adb7c100bac061270f6c7864aaed55d48912f50b8473d0cd81`
  and exact comparison commit `c209bf29841425305003eeceddfd567a93874742`
- accounts for all 411 input rows: **4 CONDITIONAL_RETIRE_CANDIDATE and 407
  HOLD**; a finite 14-path policy screens recorded identities, with local
  carrier object queries proving four ancestors, retaining nine unmerged
  heads on HOLD and excluding one standalone repository
- preserves complete source identities, observation/error evidence and all
  89 missing-path records; primary/preservation/audit/admin/carrier and
  canonical queue evidence remain HOLD, including clean preserved attempts
- every conditional candidate retains unmet identity, idle/protection,
  valuable/untracked/ignored evidence and branch/history preservation, safe
  never-behind preparation and exact `execute_terminal_mutation_once`
  prerequisites, including the boundary's fresh fetch and behind-zero check
- 65 disposable focused tests passed, including all 411 remapped recorded rows,
  source binding, local-only Git probes, dirty/unmerged/protected/unknown HOLD,
  target byte/mtime preservation and deterministic no-clobber repeated output;
  the real source was neither regenerated nor used to inspect live targets
- the classifier generated the complete report; after the initial empty-index
  L4 rejection, the outer pipeline completed generated governance, staging,
  revalidation, review and landing
- no fleet or stale-PR mutation occurred. All 407 HOLD obligations remain
  unresolved; bounded apply is current, followed by the retained recovery,
  exact PR1219 and Mu-production order

### Bounded Recoverable WorkingRCX Fleet Apply R1 (Code Landed; Zero Moves)

- landed through PR #1289 at exact merge
  `a9e8d85a3d2f08b1a599c8f8ddecdc23f6ea38ec`; its one postmerge invocation
  exited 3 with **0 MOVED, 3 HOLD, 1 INCOMPLETE** and 407 untouched HOLDs

- implements a finite plan/apply CLI bound to the exact PR #1288 classification
  and raw SHA-256 `19d684abaa8c3062ed7429447382b7ccf1d8df65dc4913a27ad6efe0ed3335cf`;
  its deterministic plan accounts for all 411 rows, four conditional targets
  and 407 untouched HOLDs, without refreshing the census or inspecting targets
- the separate postmerge command in
  `reports/control_plane/workingrcx-fleet-apply-r1-2026-09-11_apply_plan.json`
  requires freshly fetched landed tool/plan authority, exact target identity,
  clean tracked/untracked state, idle process/native evidence and TASKS protection checks
- verified local source/admin archives and a branch-history bundle precede
  strictly fast-forward-only preparation with ignored-file overwrite disabled;
  each whole-worktree move runs inside the existing target-bound one-shot
  callback after its fresh fetch and behind-zero proof
- fixed local intent and per-target receipts preserve ambiguous/incomplete
  outcomes and refuse replay; destinations are new subdirectories outside all
  411 source targets, and private evidence remains local
- 40 disposable focused tests and repeated deterministic plan validation passed;
  the outer pipeline completed staging, governance, review, supervisors and
  seven successful GitHub checks before merge
- three targets stopped at inactive recovery states the tool did not recognize;
  index 292 fast-forwarded to the recorded prepared head, then stopped at lsof.
  The old probe retained no handle or warning detail. All boundary fields are
  null, and no terminal identity, move-started receipt or destination exists
- original receipts, source/admin archives, history and the consumed common-dir
  claim remain immutable; R1 must never be replayed. Cleanup remains incomplete

### Observed Fleet Apply Action Reconciliation R2 (Landed; Live Attempt Consumed)

- landed through PR #1290 at exact merge
  `d6be67a8019c373f961e8c224cd7cb9c0646d746` on 2026-09-12T00:52:55Z

- adds the fixed `--reconcile-r1` planning/apply mode in the existing cleanup
  slot; deterministic planning binds the landed classification and R1 plan
  without inspecting live targets or requiring host-local receipts in CI
- pins eleven R1 metadata hashes, all four no-terminal-action outcomes and the
  original claim; verifies index 292's archives, branch history, fast-forward
  transition and original ignored evidence before adopting its prepared HEAD
- retains original source provenance separately from action-time HEAD, with a
  new one-shot claim and preservation destination; all moves still use the
  existing exact-target callback and its fresh fetch/behind-zero proof
- admits only coherent inactive finished `tier3_exhausted` and
  `tier3_short_circuited` recovery records during reconciliation; live owners,
  children, locks, protection, drift and uncertain process probes remain HOLD
- retains each fresh lsof observation in new local outcomes, including output,
  warnings and timeout evidence; the historical lsof cause remains unknown
- the one-time live follow-up exited 3: index 292 made one recoverable move to
  `292/worktree`; indices 159, 163 and 305 remain INCOMPLETE at their source
  paths after preparation, with no destination or terminal callback
- the recorded lsof observations retain open-file refusals after fast-forward;
  no process was killed or gate relaxed. All 407 original HOLDs remain untouched
- TASKS retains the consumed command, outcome locations and summary SHA-256
  `22a6302ed49034823912b5ffecc7bf233d0b1ecaf6cf81e21a24e26240a6bf80`;
  neither R1 nor R2 may be replayed, and this result is not fleet-wide closure
- recovery R2 is the existing current slot, followed by fresh R3C6-R2 and every
  retained PR1219/Mu obligation, with no additional cleanup queue item

### Private-Review Prepared-Checkpoint Byte-Preserving Resume R2 (PR #1291 Unmerged)

- reconstructed from exact PR #1290 merge; all stopped candidates remain
  preserved noncomplete evidence, with no imported code or review authority
- ordinary and reentry private-attribute remediation retain a non-resumable
  pre-preparation checkpoint, then save distinct prepared pending state after
  successful staging, bound to launch identity, review round, saved findings,
  deferred identity, staged path inventory, index modes and object/blob bytes
- prepared recovery verifies the saved authority and index/worktree equality
  before mutation, then invokes the owed reviewer without preparing, collecting
  L4 evidence, restaging or replaying implementation before that review
- recovered decisions require the retained canonical reviewer envelope and
  exact job/turn/decision identity before continuation; malformed or missing
  material preserves pending state, and valid QUESTION remains terminal
- the declared full `test_phase_b_executor.py` module passed all 693 tests;
  public regressions exercise both recovery paths, preparation crash boundaries,
  authority and byte mismatches, recovered QUESTION material and GO continuation
- original implementation passed first-round Phase A/B, three supervisors and
  pre-push and is committed in open, UNMERGED PR #1291 at
  `571f0999288f6a5c8f4d76bda9aa0c45ddc58ea5`; green-gate run `34668334150`
  attempts 1 and 2 failed on the unchanged census fixture's disappearing
  `maintenance.lock`. The 693-test result covers the private-review module;
  the census fixture repair has its own whole-module evidence below

### PR #1291 Fixture CI Repair R2 — Native Existing-Branch Binding (Phase B)

- prior narrow repair `private-review-r2-ci-fixture-maintenance-2026-09-11`
  passed 40 tests/1 existing skip, first-round Phase A/B and two supervisors,
  then stopped before commit/push because its input omitted the literal
  `existing PR branch` marker and explicit control-surface authorization;
  native commit selected a new branch from origin/dev. This was a branch-binding
  stop, not a test failure; all stopped candidates, indexes and evidence remain
  preserved and supply no fresh approval authority
- corrected wave `private-review-r2-ci-fixture-maintenance-r2-2026-09-11`
  implements exactly the preserved 19-line repair, SHA256
  `74a9c5e0a3abe0affcd9541d8a736cccb8cfc630418dfcbf9dfd6e8aeb9ac33b`:
  fixture Git calls receive `-c maintenance.auto=false`, and a trace regression
  requires a real fixture commit with no Git maintenance/gc child starts
- declared Phase B-local validation
  `PYTHONHASHSEED=0 PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q -p no:cacheprovider mu/tests/tools/test_workingrcx_fleet_census.py --tb=short`
  passed **40 tests with 1 unchanged skip in 44.81s**. Snapshot bytes, mtimes,
  indexes, refs, output-preservation assertions and explicit filter/submodule
  coverage remain unchanged; the prior unsuppressed trace proof is retained
- the fresh locked native packet preserves `existing PR branch` and
  `Authorized control-surface L4_ENABLER`. Read-only evaluation of the native
  Phase B selector resolves exactly
  `jabramsja/phase-b-private-review-byte-preserving-resume-r2-2026-09-11`;
  native staging, indexed packet authorization and commit handoff remain with
  the outer pipeline
- this repair is locally implemented and validated, still uncommitted;
  current-wave Phase B review, supervisors, push, CI and merge remain pending.
  PR #1291 remains unmerged in the same landing slot, with no new PR
- cleanup remains **1 MOVED / 3 INCOMPLETE / 407 prior HOLD**, and both R1/R2
  one-shot operations remain consumed. Fresh R3C6-R2 stays immediate next only
  after actual PR #1291 merge and native closeout, followed by every retained
  PR1219/Mu obligation in its existing order

## 2026-09-10

### Commit-Generated Governance Retry Idempotency R3

- reconstructs the exact useful R2 code/test result after that preserved lane
  passed 33 focused tests and all 258 receipt-chain tests but did not complete
  because malformed reviewer-envelope text failed closed and the documented
  same-config native-stub relaunch was deterministically rejected
- `commit_executor.py` preserves exact failed-attempt retry settlement: Step 5e
  stages one canonical same-wave growth-cap increment and provenance entry, and
  a retry recognizes the recomputed postimage without adding a second increment
  or provenance suffix
- canonical target absence retains the established non-mutating
  `growth_cap_file_absent` outcome only when the target is absent from `HEAD`,
  the stage-0 index, and the worktree; partial absence, tracked deletion,
  index/worktree-only presence, and byte or mode drift remain fail-closed
- focused regressions remain in the existing commit-executor test file, and the
  unchanged complete receipt-chain suite remains the compatibility gate for the
  three canonical-absence regressions that stopped R1
- the separately queued native-stub same-config Phase-B relaunch repair remains
  next before fresh fleet census R3; this wave changes no launcher or fleet code

## 2026-04-04

### Linked Worktree Pre-Commit Gate Truth

- `meta_bridge_supervisor.py` Gate 5 now accepts the shared managed
  `tools/hooks/pre-commit-doc-check` hook when a linked worktree resolves it
  through the common git directory of the primary checkout, instead of falsely
  treating that valid shared-hook install as missing delegation
- `mu/tests/tools/test_meta_bridge_supervisor.py` now locks that behavior with
  a real `git worktree add` regression so routed post-merge review cannot block
  the end-to-end proof on the same false worktree mismatch again

### Post-Commit Round-Trip Follow-On

- `phase_a_executor.py` now gives stub-only Phase A packet rewrites a much
  shorter implementer timeout budget than full implementation work, so a simple
  blank-packet rewrite cannot sit on the full generic 15-minute implementer
  budget before failing stale
- `mu/tests/tools/test_executor_dispatch.py` now locks that stub-rewrite budget
  directly in the existing packet-scope regression, so the shorter timeout
  cannot silently revert
- `reports/control_plane/post_commit_roundtrip_2026-04-04.md` now records that
  the old direct `phase-a --plan-name recovery_live_probe_2026-04-03` shortcut
  is no longer a valid end-to-end proof path under the current bridge review
  contract, and that the next proof must use the real routed post-merge /
  commit path instead

### Executor Fallback Config Truth Sync

- `executor_common.py` fallback executor config now matches the checked-in
  operational `executor_config.json` for Phase B backend/reviewer selection and
  for the long-running Phase A / Phase B / commit timeouts
- this closes the drift where a missing or partial executor config could fall
  back to older short timeout budgets and older Phase B defaults, making the
  routed control-plane behave differently from the repo's live configuration
- `mu/tests/tools/test_executor_dispatch.py` now locks the default-load config
  values directly so fallback config truth cannot silently regress

### Findings Pane Fallback

- `_pane_findings.sh` now renders a plain-English fallback state when there is
  no active Phase A / Phase B bridge round, instead of looping back to a blank
  shell prompt
- that fallback now surfaces the latest meta-review decision and the latest
  commit-path state, so the pane stays useful during supervisor/commit-only
  waves
- `RCX_PANE_ONESHOT=1` now renders the pane once and exits, which gives the
  observability suite a stable non-interactive proof surface
- `mu/tests/tools/test_recovery_gate.py` now locks both the no-bridge fallback
  and the meta-review rendering path directly

### Tracker-Only Handoff Compatibility

- `prepare_handoff_from_routing_record()` now builds a contract-complete
  tracker note for routed `UPDATE_TRACKER_ONLY` handoffs when upstream omitted
  `tracker_note_text`, instead of falling back to the older one-line note that
  `validate_handoff()` now rejects
- `mu/tests/tools/test_executor_dispatch.py` and
  `mu/tests/tools/test_commit_executor_receipt.py` now lock that tracker-only
  fallback path directly by proving the synthesized handoff validates cleanly
  without a pre-populated tracker note

## 2026-04-03

### Meta-Bridge Task-ID Path Safety

- `meta_bridge_supervisor.py` now sanitizes slash-bearing `task_id` values
  before embedding them in pre-commit and post-merge reviewer `job_id` /
  `turn_id` filenames, so exact tracker task IDs like
  `[PIPELINE-RECOVERY/pipeline-monitor-worktree-rebind-2026-04-03]` no longer
  crash prompt/raw-output path creation
- `mu/tests/tools/test_meta_bridge_supervisor.py` now locks slash-bearing task
  IDs for the filename token helper and for both the pre-commit and post-merge
  reviewer launch paths, so the supervisor cannot regress back to raw
  slash-bearing filenames silently

### Hook Audit Env Sanitization

- `mu/tools/hooks/pre-push-fast`, `dev.sh`, `mu/tools/audits/audit_fast.sh`,
  and `mu/tools/audits/audit_all.sh` now clear Git hook-local `GIT_*`
  variables before
  spawning deeper audits, so nested git-aware tests rediscover the worktree
  normally instead of inheriting hook-only state
- `mu/tests/structural/test_subtree_root_guard.py` now locks that hook-env
  sanitization contract without duplicating the new structural checks
- a simulated hook-env proof shows representative untracked-artifact,
  meta-bridge, and ensure_feature_branch tests return to green once the
  inherited hook-local vars are cleared

### Pipeline Monitor Linked-Worktree Rebind

- `pipeline_monitor.sh` now resolves a real linked worktree when launched from
  the bare/common repo path, and the tmux pane commands explicitly `cd` into
  that resolved worktree before starting the watcher, findings, timeline, and
  process panes
- `pipeline_status.sh` now uses the same linked-worktree resolver, so the
  one-shot pipeline summary works from the bare/common repo path instead of
  failing on an empty `git rev-parse --show-toplevel`
- both entrypoints now ignore stale non-final executor state after a bounded
  age window, so ancient root-worktree `post_commit_pending` artifacts stop
  masking the real live pipeline in another linked worktree
- both observability entrypoints now implement the same resolver rules:
  prefer the exact current-branch worktree, then a uniquely active pipeline
  worktree, then a sole linked worktree, then the unique linked `dev`
  worktree, and only then fail closed
- `pipeline_dashboard.py --render-recovery` now shows recent matching recovery
  attempts from `.agent_bus/recovery/recovery_log.json`, giving the tmux
  recovery block loop/outcome detail instead of only a static status snapshot
- `mu/tests/tools/test_recovery_gate.py` now locks the exact linked-worktree
  success path, the stale-branch active-worktree fallback, the sole-linked
  fallback, the unique-`dev` fallback, the quiet-current-root stale-state
  override, and recent-attempt recovery rendering without increasing test-file
  count
- this closes the concrete stale-pane failure mode where tmux started from the
  bare/common path launched `/mu/tools/observability/...` commands or kept
  showing ancient root-worktree state instead of the live recovery-aware pane

### Routed Commit Recovery And Bridge Watchdog Hardening

- `executor_dispatch.py` now routes the modular `commit` surface through the
  same recovery wrapper used by `phase-a` / `phase-b`, derives commit-wave
  identity from the handoff or routing record, and treats structured commit
  `status:error` output as a real failed commit surface instead of a silent
  success
- `bridge_adapters.py` now starts the zero-output watchdog after prompt
  delivery and writes stderr to the raw transcript incrementally with the
  normal `[stderr]` sentinel, so noisy reviewers no longer fail closed with an
  empty raw transcript just because CI process startup consumed the original
  timer budget
- `mu/tests/tools/test_agent_bridge_supervisor.py` now gives the zero-output
  bridge watchdog proof a realistic CI margin and locks the stderr-only raw
  transcript prefix directly
- `mu/tests/tools/test_executor_dispatch.py` now locks commit-surface recovery,
  commit-surface recovery-wrapper routing from `main()`, and structured
  commit-status error classification directly

### Recovery Observability And Watcher-Noise Hardening

- `recovery_gate.py` now writes a structured
  `.agent_bus/recovery/recovery_status.json` file with the current recovery
  tier, failure class, retry target, wave invocation count, tuple attempt
  index, owner PID, live child PID/role, current state, and terminal outcome
- `recovery_gate.py` on current `dev` now also restores live Tier 3 wiring in
  `attempt_recovery()`, so routed dispatcher failures actually enter the
  recovery loop instead of returning `not_implemented`
- `pipeline_dashboard.py` now renders that status into plain-English recovery
  lines for tmux and other text dashboards, and `_pane_processes.sh` now shows
  the recovery section directly by calling the existing dashboard surface
- `_pane_processes.sh`, `pipeline_dashboard.py`,
  `pipeline_dashboard_web.py`, and `pipeline_status.sh` now ignore `tail -f`
  log watchers and other observability helper processes when detecting the
  active pipeline phase, so stale panes no longer report fake live executors
- `pipeline_dashboard_web.py` and `pipeline_status.sh` now surface the same
  live recovery facts directly, including tier, target, loop counter, live
  PIDs, plain-English reason, and terminal outcome
- recovery reason extraction now pulls the embedded executor error from routed
  Phase A JSON output, so the pane shows the actual bridge failure string
  instead of a useless trailing `}` line
- `commit_executor.py` now generates contract-complete tracker notes for ad hoc
  routed commit handoffs by default and rejects incomplete tracker notes during
  input validation, so the commit surface fails early instead of getting all
  the way to pre-push before the L4 tracker-note contract trips
- `commit_executor.py` now gives `pre-push-fast` a longer Step 11 timeout, so
  the real fast-audit path can finish instead of being misreported as a failed
  push gate when the audit is still making forward progress
- `mu/tests/tools/test_executor_dispatch.py` and
  `mu/tests/tools/test_commit_executor_receipt.py` now lock both the stronger
  handoff-note validation and the default note-generation path directly
- `mu/tests/tools/test_executor_dispatch.py` now also locks the extended
  `pre-push-fast` timeout contract directly
- `mu/tests/tools/test_recovery_gate.py` now locks both the recovery-status
  rendering contract and the watcher-noise regression directly, without adding
  new test files

## 2026-03-27

### Pipeline Test Run Review-Cycle Floor, Cleanup Wait, And Post-Commit Follow-Ups

- `commit_executor.py` Step 15 now uses the fresher of the latest
  `@codex review` request and the latest current-head connector review as the
  review-cycle floor, and current-head connector issue-comment clearance uses
  that same floor so older request-era comments or unresolved bot threads
  cannot leak back in after a newer current-head review
- `bridge_adapters.py` stale-timeout cleanup now waits for tracked PIDs to
  disappear, not merely to stop being non-zombie, so zombie descendants are not
  treated as fully cleaned up until they are actually reaped
- `mu/tests/tools/test_executor_dispatch.py` and
  `mu/tests/tools/test_agent_bridge_supervisor.py` now lock the current-head
  review-floor regression and the zombie-presence cleanup regression directly
- `mu/tests/tools/test_executor_dispatch.py` now also marks the direct
  Step 15 issue-comment freshness helper regression with `# ANTICHEAT_OK`, so
  the intentional private-helper proof survives the post-commit anti-cheat scan
- `bridge_adapters.py` stale-timeout cleanup now kills tracked descendants
  before the root process, reaps the root process when possible, and waits only
  on live non-zombie descendants during stale-timeout cleanup
- `mu/tests/tools/test_agent_bridge_supervisor.py` now locks the root-reap and
  live-non-zombie wait semantics for stale-timeout cleanup
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Thirty-Third live stop honestly: head `5989b55` passed CI,
  received a fresh current-head connector review, and then surfaced these two
  remaining control-plane defects
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  also record the Thirty-Fourth live stop honestly: after automated local
  commit `cfe94c6`, the next rerun stopped at Step 10 `pre-push-fast` only
  because the new direct helper regression lacked the required anti-cheat
  annotation
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  also record the Thirty-Fifth live stop honestly: after the anti-cheat
  follow-up landed as `cc67c9a`, the next current-head review narrowed the
  remaining blocker to stale-timeout cleanup waiting on zombie PID presence

### Pipeline Test Run Review-Cycle Truth, Zombie Cleanup, And Canonical Receipt-Proof Paths

- `commit_executor.py` now scopes unresolved bot-thread findings to the active
  review cycle by requesting thread-comment timestamps, falling back to the
  current-head connector review timestamp when needed, and ignoring stale prior
  review-cycle bot threads that remained non-outdated on unchanged lines
- `bridge_adapters.py` stale-timeout cleanup now treats zombie descendants as
  exited instead of using `os.kill(pid, 0)` alone as the liveness probe
- `meta_bridge_supervisor.py`, `bridge_supervisor.py`, and
  `shared_agent_utils.py` now bind the receipt-authority proof contract to the
  canonical live chain in `mu/tools/agents/meta_bridge_supervisor.py`,
  `mu/tools/agents/meta_bridge_client.py`,
  `mu/tools/executors/phase_b_executor.py`, and
  `mu/tools/executors/commit_executor.py`, and explicitly reject legacy
  aliases such as `mu/tools/executors/meta_bridge_client.py` and
  `mu/tools/hooks/pre_commit_receipt.py`
- `mu/tests/tools/test_executor_dispatch.py`,
  `mu/tests/tools/test_agent_bridge_supervisor.py`,
  `mu/tests/tools/test_meta_bridge_supervisor.py`, and
  `mu/tests/tools/test_control_surface_review.py` now lock the active
  review-cycle, zombie-aware cleanup, and canonical proof-path expectations
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Thirty-Second live stop honestly: the fresh per-invocation receipt
  was present, but the next automated commit still failed closed because the
  commit-local supervisor's focused proof script used dead legacy receipt-path
  aliases

### Pipeline Test Run Terminal Decision And Review-Binding Hardening

- `phase_a_executor.py` now recognizes terminal `Decision: STALE|ERROR|SYNTHETIC`
  bridge outputs, prefers the last non-synthetic rendered decision, and fails
  closed when the final reviewer turn ends in one of those terminal outcomes
- `commit_executor.py` now reuses a clear connector issue comment only when the
  continuation record already proves that review request was made for the
  current head SHA, so an older clear comment cannot suppress a required
  current-head review
- `mu/tests/tools/test_executor_dispatch.py` now locks both regressions:
  terminal final bridge decisions fail closed, and stale clear issue comments
  without current-head request binding still trigger a fresh `@codex review`
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Thirtieth live stop honestly: head `0335fe6` passed required CI,
  received a fresh current-head connector review, and the remaining stop was
  these two fail-closed gaps

### Pipeline Test Run Final-Decision Parsing

- `phase_a_executor.py` now takes the last valid `Decision:` line from rendered
  bridge output, so multi-turn transcripts obey the final reviewer turn instead
  of the first reader turn
- `mu/tests/tools/test_executor_dispatch.py` now locks that regression with a
  rendered multi-turn decision fixture where `REQUEST_CHANGES` is followed by
  final `GO`
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Twenty-Ninth live stop honestly: head `a6fb234` passed required
  CI and received a fresh current-head connector review, and the remaining stop
  was the Phase A final-decision parser defect surfaced by that review

### Pipeline Test Run CI Timing Hardening

- `mu/tests/tools/test_executor_dispatch.py` now gives the Phase A
  bridge-turn-budget watchdog regression a wider timing margin, so it still
  proves that the configured bridge-turn budget overrides the smaller stale
  watchdog threshold without flaking on Linux CI process-startup overhead
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Twenty-Eighth live stop honestly: commit `cd33a25` cleared
  supervisor, local commit, pre-push, push, PR reuse, and CI registration, and
  then stopped only because the required `test` workflow exposed that timing
  race while `green-gate` still passed

### Pipeline Test Run Step 15 Review-Thread Truth

- `commit_executor.py` now restores `handoff_sha` before resuming the
  post-commit helper, so bounded continuation checkpointing still works after a
  restart instead of silently no-oping on resumed Steps 11-14
- `commit_executor.py` Step 12 push now uses `git push --no-verify` because the
  executor already ran `pre-push-fast` explicitly in Step 11 for the same head,
  eliminating the duplicate hook rerun during automated pushes
- `mu/tests/tools/test_executor_dispatch.py` now proves resumed post-commit
  state keeps its continuation binding, that non-connector bot reviews cannot
  satisfy current-head freshness, and that the resumed push path uses
  `--no-verify`
- `bridge_adapters.py` stale-timeout cleanup now waits for tracked descendants
  to disappear before returning, while `mu/tests/tools/test_agent_bridge_supervisor.py`
  keeps the separate fast stop-after-envelope contract green
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Twenty-Fourth live stop honestly: the code slice still closes the
  Step 15 review-thread follow-up on `664be57`, but the latest automated rerun
  failed earlier because the bounded supervisor packet did not expose the exact
  implementer-path and no-manual-fallback proof surfaces
- the active proof surface for the rerun now explicitly includes
  `mu/tools/executors/phase_b_implementer.py`, `CLAUDE.md`,
  `mu/tools/checks/check_control_surface_invariants.py`, and
  `mu/tools/agents/templates/meta_bridge_task.txt` so the commit-local
  supervisor can verify those obligations directly within budget
- `CLAUDE.md` now makes the Step 11/Step 12 executor exception explicit: after
  `pre-push-fast` passes on the same local HEAD, automated Step 12 may use
  `git push --no-verify` only to avoid rerunning the same hook
- `mu/tests/tools/test_agent_bridge_supervisor.py` now marks the direct
  `_kill_process_group()` regression with `# ANTICHEAT_OK`, so `pre-push-fast`
  treats that private-helper proof as an explicit allowed exception instead of a
  policy violation
- `commit_executor.py` now checks for an already-valid current-head no-issues
  connector issue comment before posting a fresh `@codex review`, and
  `mu/tests/tools/test_executor_dispatch.py` now proves Step 15 does not
  invalidate its own clear issue-comment outcome

### Pipeline Test Run Post-Commit Checkpointing

- `commit_executor.py` now checkpoints post-commit continuation after
  `run_pre_push_script`, `git_push`, `ensure_pr`, and `wait_ci`, and skips any
  of those steps that are already recorded in the bounded continuation state
- `mu/tests/tools/test_executor_dispatch.py` now covers the resumed
  post-commit boundary directly: if `run_pre_push_script` is already
  checkpointed, the helper must skip rerunning pre-push, attempt `git push`,
  and preserve that new progress even if a later PR step fails
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Twenty-Second live stop honestly: the boring-path run creates the
  new local commit `02fbc4b`, but repeated automated resumes wedge after
  Step 11 unless post-commit continuation becomes step-aware

### Pipeline Test Run Step 15 Commit-Bound Freshness

- `commit_executor.py` Step 15 PR review GraphQL now also requests
  `headRefOid`, asserts the PR head stays on the expected commit while waiting,
  and rejects connector issue-comment clearance if the head drifts
- `mu/tests/tools/test_executor_dispatch.py` now covers commit-bound
  issue-comment acceptance, fail-closed PR-head drift, and the post-commit
  current-head paths that depend on `headRefOid`
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Twenty-First live stop honestly: the boring-path run reaches a
  fresh current-head connector review on `02b41d2`, and the remaining stop is
  the commit-bound Step 15 freshness gap

### Pipeline Test Run Current-Head Review Hardening

- `commit_executor.py` now pins Step 15 freshness, no-issues issue-comment
  clearance, and request-acknowledgement detection to the real
  `chatgpt-codex-connector` identity instead of any generic bot account
- `commit_executor.py` PR review GraphQL now requests `reviewThreads.isOutdated`,
  and tracker-note repair is limited to the active `## Ra` section so archived
  tracker history cannot be rewritten during closeout
- `phase_a_executor.py` now honors the configured bridge-turn budget before its
  stale watchdog fails a live reviewer turn closed
- `bridge_adapters.py` now keys zero-output detection to explicit stdout
  progress instead of inferred raw-file shape, while still failing closed on
  stderr-only hangs
- `reports/control_plane/pipeline_test_run_2026-03-25.md` and `TASKS.md` now
  record the Twentieth live stop honestly: the pipeline now receives a fresh
  current-head connector review and the remaining stop is the review's concrete
  control-plane findings, not review latency

## 2026-03-26

### Pipeline Smoke Truth Sync

- `reports/control_plane/pipeline_test_run_2026-03-25.md` now records the first
  live post-merge routing stop and defines a canonical rollout order for the
  boring-path smoke
- `TASKS.md` now makes `[PIPELINE-TEST-RUN]` the immediate next bounded
  control-plane proof item and explicitly sequences `[COMMIT-EXECUTOR-E2E]`
  after it with refreshed blocker wording
- No runtime/substrate or host-semantics delta

### Pipeline Continuation Hardening

- `commit_executor.py` now persists a bounded post-commit continuation record keyed to the exact handoff, target branch, and local commit, so reruns after step-11+ failures continue honestly without a separate resume flag
- Final merge clearance now waits for a current-head `chatgpt-codex-connector` review before evaluating `reviewDecision` and unresolved review threads
- `commit_executor.py` now also fails closed when the Step 15 PR review GraphQL query times out, returning a structured `ensure_review_clear_and_merge` error instead of crashing the mechanical pipeline
- `meta_bridge_supervisor.py` now rejects stderr-only authoritative envelopes during recovery parsing
- `mu/tools/executors/executor_dispatch.py` now also acts as the thin modular entrypoint for `phase-a`, `phase-b`, `pre-commit-supervisor`, `commit`, and `post-merge-supervisor`
- `mu/tests/tools/test_executor_dispatch.py` now carries a behavioral regression that forces the timed-out review-query path through `_run_post_commit_pipeline()`
- Control-plane packets and TASKS tracker truth updated to reflect bounded continuation, the structured review-timeout follow-on, the modular operator surface, and the remaining simple-route pipeline smoke target
- **L4_ENABLER** wave targeting G8. No runtime/substrate or host-semantics delta.

## 2026-03-19

### Wave W6A: Stage0 VM Trusted Path Optimization

- **Two-function trusted path pattern:** `_stage0_vm_step_trusted` (dispatch body) + `stage0_vm_step` (validate + delegate) in Python; mirrored in JS with `_stage0VmStepTrusted` export
- **Parameterized bounded helper:** `_run_bounded_impl` eliminates loop duplication across match/subst/step dispatch
- **Source-lock gate tests:** 12 tests in `tests/l4_gates/test_stage0_vm_trusted_path_gate.py` — exhaustive grep for trusted function call sites
- **Bundle validation contract:** Callers constructing custom vmConfig MUST call `validateBundle()` before passing to `_stepKernelWithVM`
- Host-semantics delta: 0 (refactor-only, no new host capabilities)
- Total inventory: 309 -> 313 (+4: 2 Python trusted functions, 2 JS trusted path helpers)
- **L4_STRUCTURAL** wave targeting G8. PR #635 merged. Bridge: 2 rounds GO.

## 2026-03-15

### Wave 1: Internal Canonical Step Record

- Retired `_stepKernelCoreNonMeta` from JS kernel.js (deleted)
- `runAlgorithmWithBridge` migrated to `_stepKernelCore` — uses `canonical.output` (already denormalized), removed redundant `denormalize()` call
- `stepKernel(returnMeta=false)` now compatibility shim over `_stepKernelCore` — re-normalizes output for legacy `denormalize()` round-trip, preserves `stalled:false` on max-steps (NB4 public debt deferred)
- NB4/NB7 contained internally: canonical `_stepKernelCore` has correct stall semantics and terminal extraction. Public non-meta adapter preserves legacy behavior.
- Source-lock tests updated for new pipeline.js structure
- **L4_STRUCTURAL** wave. Founder canonical machine direction. Bridge: 1 round GO.

### JS Kernel Cleanup (NB10)

- `_assertVmMatchResult()` added to `_stepKernelWithVM` in kernel.js — fail-closed on undefined `.root` from VM match result (parity with Python KeyError). `null` accepted (valid Mu).
- NB4 (max-steps stall) and NB7 (terminal extraction) documented as DESIGN-GATED — attempted fixes broke 27 parity tests due to caller dependency on current non-meta semantics.
- Total inventory: 310 -> 311 (+1 JS assertion function).
- **L4_STRUCTURAL** wave. Bridge: 2 rounds.

### Agent Execution Capability

- Updated 5 agent prompts (adversary, verifier, expert, structural-proof, grounding) with "Execution Verification" sections
- Added `Bash` to `tools` in all prompt frontmatter
- Updated SDK orchestrator (`run_review.py`) + all individual runners + `agent_runner_common.py`: all agents now consistently have `Bash` tool (infrastructure already granted it; declarations now match reality). Execution behavior guided by prompt instructions, not tool restrictions
- Updated all individual runners and `agent_runner_common.py` defaults
- Regenerated all 9 native subagents via `sync_native_agents.sh`
- Added "Execution-Aware Review" section to `AgentRunbook.v0.md`
- **L4_ENABLER** wave. Agents can now run targeted repro commands during review.

### S1-C: Kernel + Bridge Execution via Stage0 VM

- **Compiled:** kernel.v1 (7 projections) and bootstrap_structural.v1 (5 projections) into Stage0 bundles
- **Wired:** `_step_kernel_with_vm()` now executes ALL 33 projections via Stage0 VM
- **Eliminated:** `_apply_projection_trusted` removed from step_kernel_mu path
- **JS parity:** kernel.js updated with same all-VM execution
- Total inventory: 308 -> 310 (+2 new bundle loaders)
- **L4_STRUCTURAL** wave targeting G8.

### S1-B: VM Cutover Flip (Founder GO)

- **Python:** `_STAGE0_VM_CUTOVER = True`, `_STAGE0_SHADOW_ENABLED = False` in step_mu.py
- **JavaScript:** `_STAGE0_VM_CUTOVER = true`, `_STAGE0_SHADOW_ENABLED = false` in kernel.js
- VM path is now primary for match.v2/subst.v2 in step_kernel_mu; host path (_step_trusted) still used by engine_pipeline and projection_runner
- Shadow mode disabled (dead code under cutover=True, retained for rollback)
- Updated: test_stage0_vm_cutover.py source-lock, test_l4_current_state_truth.py flag assertions, test_performance_canary_gate.py hash_stall monkeypatch, stage0_vm.js header
- P7-d deferred items #1-6 all RESOLVED
- **L4_STRUCTURAL** wave targeting G8. Founder GO 2026-03-15.

### N15: Compiler/Loader Provenance Verification

- `_verify_bundle_provenance()` in `step_mu.py`: verifies compiled bundle source_digest against SEED_CHECKSUMS registry at load time
- `verifyBundleProvenance()` in `main.js`: JS parity implementation
- 5 gate tests in `test_stage0_vm_cutover.py::TestBundleProvenance` (pass, reject wrong digest, missing, unknown)
- Theater allowlist: 4 new entries for no-raise provenance tests
- Total inventory: 306 → 308 (+2 provenance functions), INFRA_CEILING: 123 → 125
- N2/N15 deferred items marked RESOLVED
- **L4_STRUCTURAL** wave targeting G8. Python + JS parity. Fail-closed on mismatch.

### MT2: isinstance Marker-Truth

- 29 unmarked `isinstance` calls in `step_mu.py` annotated with `# AST_OK:infra — type guard`
- INFRA_CEILING/INFRA_CURRENT: 94 → 123 in STATUS.md
- `test_debt_enforcement.py` infra count assertion: 94 → 123
- D4 wave4b (step_mu.py isinstance) + D2 wave4c (projection_runner.py isinstance) marked RESOLVED
- **L4_STRUCTURAL** (annotation-only, FOUNDER_OVERRIDE). No behavioral changes. No phase/debt change.

### S1-A VM Cutover Evidence Package

- **D1:** Performance profiling suite (`test_stage0_vm_performance.py`) — 9 Tier 1 diagnostic + 5 Tier 2 integration workloads (including cutover-mode benchmarks)
- **D2:** Cutover=True path tests (`test_stage0_vm_cutover.py`) — 15 new tests: 10 branch-level (TestCutoverTruePath) + 5 integration-level (TestCutoverIntegration) with no-monolithic-host-path negative control
- **D3:** JS VM bridge parity (`test_js_vm_bridge_parity.py`) — 8 cross-substrate tests (match.v2 + subst.v2 compiled bundle parity)
- **D4:** CONDITIONAL GO memo (`reports/l4_wave_indicators/s1a-vm-evidence-go-nogo.md`) — founder-grade evidence for cutover decision
- Theater allowlist: 5 new entries for observational performance tests
- **L4_ENABLER** wave targeting G8 (Irreducible Primitive Consensus). No runtime changes. No phase/debt change.

## 2026-03-05

### Docs Truth Sync (PR #480)

- README.md: test counts (~5,500+ across 260+), CRITICAL_TEST_FILES (44), projections (143 across 17 seeds), seed table (+5 missing seeds), metabolization status → COMPLETE
- STATUS.md: Python test count (~5,556), Tier 2/3 counts corrected, green gate selection semantics documented, tests/structural (45) and tests/tools (27) counts, CRITICAL_TEST_FILES (44)
- L4ExitChecklist.v0.md: G1 pass condition scoped to Python canonical substrate, G1 proof command fixed, muHash JS label discrepancy documented
- Boot1LoopContract.v0.md: status → COMPLETE (shadow-merge implemented 2026-02-19)
- HemisphereExecutionChecklist.v0.md: KERNEL_RESERVED_FIELDS 24→25 (_boundary_request)
- MAINTENANCE wave. No phase/debt change. Merge commit `3d19180`.

### W3-CRASH Runtime Crash Guards + Collector Hardening (PR #477)

- F-10: `denormalize_from_match` typed-dict and legacy-dict loops now have 3-layer guards (structural, kv shape, kv_tail shape); malformed kv nodes skipped instead of crashing (JS parity)
- F-11: `_match_inner` and `_stage0_match` return NO_MATCH for empty var-name `{"var": ""}` instead of raising ValueError
- F-12: `bindings_to_dict` rejects non-string binding names with diagnostic ValueError (type + repr)
- F-13: `_iter_normalized_dict_pairs` cap raised from hardcoded 100 to `MAX_MU_WIDTH` (1000); JS `iterNormalizedDictPairs` updated to match
- Enforcer: `net_host_semantic_delta` aligned to ratchet-derived delta (runs `check_host_semantics_ratchet.py --json`)
- Collector hardening (#1-6): zero-division guard on speedup ratio, `subprocess.TimeoutExpired` fail-closed on 3 probe functions, `get_changed_files` raises `CollectorError` on git failure, dead code removed (`RUNTIME_DIRS`, `COMMENT_ONLY_PATTERNS`, `get_diff_text`, `is_comment_line`), top-level `import os` replaces inline `__import__("os")`, docstring corrected (timing metrics are environment-dependent, not deterministic)
- 25 gate tests in `test_w3_crash_guards_gate.py` + 6 collector regression tests in `test_l4_governance_contract.py`
- Merge commit `735dfea`. No phase/debt change.

## 2026-03-04

### W2 Enforcer/Theater Hardening (PRs #472, #473)

- PR #472: `is_comment_only_runtime_diff` now accepts `old_ref` parameter (was hardcoded `HEAD`, broke range-based enforcement)
- PR #472: founder override bypass requires explicit wave binding (`override_wave_bound=True`); unbound stale overrides fail-closed
- PR #472: `L4ExecutionContract.v2.md` updated with condition 6 (wave-binding requirement)
- PR #472: `check_test_theater_js.sh` default target changed from single file to `mu/host/js/` directory scan with THEATER_OK suppression
- PR #473: boundary gate malformed-seed tests relocated temp files from `mu/utilities/` to `os.tmpdir()` (eliminates parallel race with `test_seed_counts.py`)
- PR #473: `_derive_old_ref_from_range` normalizes empty endpoints to HEAD (`rev...` → `rev...HEAD`, `..rev` → `HEAD..rev`)
- PR #473: 3 regression tests for empty-endpoint normalization

## 2026-03-03

### W1-GATE: Gate Blindness Remediation (PR #468)

- Green gate now includes parity canary (`test_parity_canary`) for cross-substrate coverage
- JS linters (`contraband_js.sh`, `ast_police_js.sh`) scan full `mu/host/js/` directory by default
- `pytest.fail` replaces `pytest.skip` for missing parity vectors (fail-closed)
- `new Date()` removed from `pipeline.js` (determinism fix)
- Governance fix: root canonical files counted as governed (coverage 28%→31%)
- `FOUNDER_SESSION_BOOTSTRAP.md` tracked and registered

### W2 Docs Truth Alignment (unbound patch)

- NorthStarSemantics.v0.md §B.1: corrected non-linear binding hash from `mu_hash_control_cached` to `mu_hash_cached` (Wave 25 revert was undocumented)
- STATUS.md: JS debt count corrected 19→16 (dashboard grep-token inflation documented)
- STATUS.md: AST_OK:infra references corrected 42→65, ceiling 64→65
- STATUS.md: all LOC/test counts updated (Py ~6250 LOC / ~5458 tests, JS ~4200 core + ~470 tests)
- NorthStarSemantics.v0.md: removed hardcoded "37 tests" gate count (actual is 43; now non-numeric)
- 5 runtime-file findings (F-06, F-31, F-32, F-33, F-34) deferred as POLICY_BOUND (require L4_STRUCTURAL wave)

## 2026-02-17

### Denormalization KeyError Hardening (PR #315)

- Fixed legacy linked-list denormalization paths in `match_mu.py` that used `current["tail"]` (crashes with KeyError on malformed inner nodes missing "tail" key)
- Changed to `.get("tail")` matching the type-tagged paths and JS behavior (2 lines, lines 699 and 726)
- Added 2 regression tests in `test_normalization_roundtrip.py`
- Red-team finding; classify_mu already protects the dict path, but the list path was directly exploitable

### Canonical Docs Drift Sync

- STATUS.md: INFRA_CURRENT 45→42 (reduced by PR #314 archival work)
- STATUS.md: Infra ceiling line corrected (was "38 (current 38)", now "48 (current 42)")
- STATUS.md + README.md: Test count 3,235→3,690
- README.md: Test files 90+→180+
- CHANGELOG.md: Added missing PR #315 entry

## 2026-02-16

### Roadmap Relocation (Visibility + Governance Sync)

- Moved `ROADMAP.md` from `roadmap/ROADMAP.md` to repo root `ROADMAP.md`
- Moved roadmap spec folder from `roadmap/` to root `roadmap/`
- Updated roadmap links across canonical docs (`STATUS.md`, `TASKS.md`, `README.md`) and active specs/tests
- Updated doc governance config:
  - `ROADMAP.md` added to root canonical docs
  - roadmap special-folder path changed to `roadmap/`
  - `docs_registered_subfolders` no longer lists `roadmap`
- Updated pre-commit docs-change detection to include `roadmap/` and `ROADMAP.md`
- Fixed stale archived bytecode doc path references (`archive/archive/docs/bytecode` → `archive/docs/bytecode`)

## 2026-02-15

### Round 24D: Convergence Execution (tools/scripts/tests -> mu/)

- **Physical move**: `tools/`, `scripts/`, `tests/` moved under `mu/` via `git mv` (~340 files)
- **Root symlinks**: `tools -> mu/tools`, `scripts -> mu/scripts`, `tests -> mu/tests` for backward compat (removal planned for 24E)
- **Shell scripts**: 8 scripts converted from `dirname`-based repo root to `git rev-parse --show-toplevel`
- **Python paths**: `.resolve()` removed from 25 REPO_ROOT computations (prevents symlink resolution from breaking parent chains)
- **Git-path configs updated**: `enforce_tracker_sync.sh`, `pre-commit-doc-check`, `docs_registry.json`, `run_review.py`, `run_ci_review.py` — all now use `mu/` prefix for git-reported paths
- **Root layout guard**: Made index-aware (reads staging area, not just HEAD); `tests`/`tools`/`scripts` removed from ALLOWED_ROOT_DIRS
- **Symlink `..` traversal**: Fixed `os.path.join` + `..` patterns that break with symlinks (normalize before use)
- **Tracker sync exclusions**: `mu/tools/`, `mu/scripts/`, `mu/tests/` excluded from core-change detection
- No phase/debt/runtime change

## 2026-02-14

### Documentation Drift Sync (Governance + Schemas)

- Synced Boot1 prerequisite status in governance docs:
  - `_run_engine` reservation (P2) marked resolved (Round 20B)
  - `_tail_call` reservation (P3) marked resolved (Round 20C)
- Updated schema-doc path references to canonical `mu/docs/schemas/*` locations:
  - CLI schema contract examples
  - CLI quickstart schema links
  - world_trace schema markdown/json `schema_doc` alignment
- Corrected stale `rcx_engine.v1.json` projection count in root README (7 → 11)
- Updated STATUS proof block to use `seed_police` authoritative totals (15 seeds, 102 projection IDs, 0 collisions)
- Regenerated `mu/docs/README.md` index to remove stale listing drift

## 2026-02-12

### JS Engine-Hemisphere Parity (L3 Mandatory)

- **4 core functions ported to JS** — `runEnginePipeline()`, `hashTraceForRecurrence()`, `runHemisphereRouting()`, `runEngineWithRouting()` mirror Python implementations in `eval_step.js`
- **rcx_engine.v1.json + recurrence.v2.json loaded in JS** — 9 seeds now verified at startup (was 8); `seedProjectionMap` for boundary `run_algorithm` operations
- **4 JSON API actions added** — `run_engine_pipeline`, `hash_trace`, `run_hemisphere_routing`, `run_engine_with_routing` for cross-substrate testing
- **6 cross-substrate parity tests** — 3 fast (hash_trace, overcap, routing validation) + 3 slow (engine pipeline, hemisphere routing, full pipeline E2E); 36 total parity tests pass
- **Pre-existing parity gap fixed** — `_state_hash` and `_check_hash` added to JS `ALGORITHM_RUNTIME_ALLOWED_UNDERSCORE_FIELDS` (recurrence.v2 fields present in Python but missing from JS)
- **JS debt 13→15** — `runAlgorithmWithBridge` + `runEnginePipeline` added to `@host_iteration` tracking
- **Constants and helpers** — `isTerminalShape()`, `isEngineTerminal()`, `runSubAlgorithm()`, `setsEqual()`, `defaultHemispheres()`, hemisphere/terminal key sets
- **Inline JS tests** — `isEngineTerminal`, `isTerminalShape`, `hashTraceForRecurrence` (simple, cycle, overcap), `defaultHemispheres`/`setsEqual`

## 2026-02-11

### Engine → Hemisphere Integration

- **`run_engine_with_routing()`** — Chains `run_engine_pipeline()` → `run_hemisphere_routing()` with fail-closed input/output validation
- **`hash_trace_for_recurrence` cycle guard** — `id(current)` visited set + 10000 iteration cap, `raise ValueError` (fail-closed)
- **`_default_hemispheres()`** — Canonical empty hemisphere state, single source of truth
- **10 integration tests** — 8 fast (wiring, input/output validation, cycle guard, default consistency) + 2 slow (manual chain equivalence, Paxos closure → r_a E2E proof)
- **Paxos livelock → closure → r_a** proven end-to-end through the full engine + hemisphere pipeline

### CI Green Gate Optimization (28 min → 2 min)

- **Hypothesis fuzzers auto-marked** — `pytest_collection_modifyitems` in `conftest.py` detects `item.obj.is_hypothesis_test` and applies `fuzzer` marker (452 tests deselected from green gate)
- **Slow tests excluded from green gate** — 168 meta-circular, hemisphere, paxos e2e, and engine pipeline tests marked `@pytest.mark.slow`
- **Green gate runs ~2,500 core tests in ~50s on CI** — Total wall time ~2 min (down from ~28 min)
- **4-tier test structure:** audit_fast (local), audit_all (pre-push), CI green gate (push/PR), CI nightly (ci_full)
- **Nightly branch** — `HYPOTHESIS_PROFILE=ci_full` runs everything including fuzzers and slow tests
- **pytest-timeout added to test extras** — `pyproject.toml` now declares `pytest-timeout` for `--timeout=300` in nightly/audit_all
- **Fragile grounding test fixed** — `test_green_gate_check_order` used `}` boundary detection that broke on `${VAR:-}` parameter expansions

### Static Speed Enforcer

- **Created `tools/check_test_speed.sh`** — grep-based static analysis catches test files importing slow kernel functions without `@pytest.mark.slow`
- **Pre-commit integration** — `tools/pre-commit-doc-check` section 4b enforces speed marking on staged test files (~instant)
- **7 unmarked test files fixed** — `test_structural_trace`, `test_self_hosting_v0`, `test_gate4_runtime_hardening`, `test_bootstrap_primitives`, `test_recurrence_parity`, `test_execution_path_verification`, `test_match_bridge_invariants`
- **Slow function set** — `run_mu`, `run_mu_structural`, `run_algorithm_meta_circular`, `run_engine_pipeline`, `run_hemisphere_routing`
- **Whitelist** — `# SPEED_OK: reason` for files that import but don't call slow functions

## 2026-02-10

### Content-Addressed Mu Level 1 IMPLEMENTED: mu_equal Eliminated (5→4 Bootstrap Primitives)

- **`mu_hash_cached()` added to `mu_type.py`** — SHA-256 with canonical-JSON-keyed cache for O(1) amortized equality
- **`mu_equal` eliminated as bootstrap primitive** — All 8 production call sites replaced with `mu_hash_cached()`:
  - `eval_seed.py`: 2 binding conflict detection sites
  - `step_mu.py`: 5 stall detection sites
  - `projection_runner.py`: 1 stall detection site
- **JS parity: `muHashCached()` added to `eval_step.js`** — Map-based cache, 6 JS call sites updated, `muEqual()` delegates to hash comparison
- **`mu_equal` retained as convenience wrapper** — Delegates to `mu_hash_cached(a) == mu_hash_cached(b)`. Marked DEMOTED PRIMITIVE (kept for ~30 test call sites + JS parity).
- **Bootstrap primitive count: 5 → 4** — eval_step, max_steps, stack_guard, projection_loader
- **Paxos end-to-end pipeline test created** — `tests/test_paxos_end_to_end.py` (6 tests): paxos livelock → trace → hash → recurrence.v2 → healer → consensus
- **Design docs updated**: BootstrapPrimitives.v0.md, ContentAddressedMu.md (Level 1 IMPLEMENTED), STATUS.md
- All 1991+ tests pass, JS tests pass, L3 parity intact

### Content-Addressed Mu Design + Recurrence v2 Hash Acceleration

- **Created `roadmap/ContentAddressedMu.md`** — Design doc for Content-Addressed Mu values (hash-identity as substrate property)
- **Key insight: mu_equal elimination (5→4 bootstrap primitives)** — With content-addressing, `mu_equal` is subsumed by non-linear pattern matching on hash strings. `mu_hash` moves from runtime infrastructure to boundary scaffolding (like JSON parsing)
- **Created `mu/closures/recurrence.v2.json`** — 9 hash-accelerated projections for closure detection
  - Pre-computes SHA-256 hashes at boundary; compares 64-char hash strings (O(1)) instead of deep structural match (O(depth))
  - Reduces Paxos 15-step trace from ~6,300 kernel steps to ~420 (theoretical estimate)
- **Created `mu/docs/core/recurrence_v2_design.md`** — Design spec for hash-accelerated closure detection
- **Converted `hash_trace_for_recurrence()` to iterative** — Avoids Python recursion limit on long traces (max_steps=10,000 > Python limit ~1,000)
- **Updated `mu/programs/paxos_demo.v1.json`** — Dependency changed from recurrence.v1 to recurrence.v2
- **Added Content-Addressed Mu to TASKS.md VECTOR** — Promotion criteria: Level 1 promotes to NEXT when recurrence.v2 production tests validate Level 0
- **INFRA_CURRENT: 37→38** — New AST_OK:infra marker for iterative hash_trace_for_recurrence
- Agent review: 3 iterative cycles (8, 12, 16 turns). Final: verifier APPROVE, structural-proof PROVEN

### Seed Integrity Verification Parity + Adversarial Hardening

- **JS substrate now verifies all 7 seeds at load time** — SHA256 checksum, structure validation, projection ID ordering
- Closes L3 parity gap where Python verified seeds but JS loaded blindly
- Python `validate_projection_ids` now enforces exact ordered equality (security-critical for first-match-wins routing)
- JS `classifyLegacyLinkedList` cycle detection activated
- Handler duplication factored in JS substrate
- Deprecated `get_seeds_dir` removed from Python
- 63 hemisphere adversarial tests added

## 2026-02-09

### Mu Hemispheres v0: Native Structural Routing

- **Created `mu/programs/hemispheres.v1.json`** — 8 projections for hemisphere routing (North Star #7)
- Routing state machine: init → classify → add → unwrap (4 kernel steps per decision)
- Three automatic routes: null→r_null, closure→r_a, default→lobes
- Entry schema: `{state: <value>, closure_flag: <bool>, origin: "engine"}`
- Linear-only patterns — runs through core kernel, no bridge needed
- All intermediate state uses `hemi_*` prefix (no underscore fields, passes domain validation)
- **Cross-substrate parity verified**: Python and JS produce identical results
- 27 Python tests in `tests/test_hemisphere_routing.py`
- 7 parity tests in `tests/structural/test_hemisphere_parity.py`
- 6 parity vectors in `tests/fixtures/hemisphere_vectors.json`
- JS JSON API: `run_hemisphere` action in `mu/host/js/eval_step.js`
- Seed registered in `seed_integrity.py` (checksum, projection IDs, location)
- **Answers semantic question**: Yes, routing decisions CAN be expressed purely as Mu projections

### Gate 5 CLOSED: Meta-Circular Parity Verified

- **Gates 1-5 ALL COMPLETE** — hemisphere implementation unblocked
- 56 exit criteria tests pass: 9 gate5 parity + 17 execution path + 30 JS parity
- Structural execution is default; bootstrap is explicit fallback only
- Cross-substrate parity intact (Python + JS, all 47 core projections)
- Updated consistency tests to handle all-gates-complete state

### B-Structural Non-Linear Match

- `match_mu()` now uses match.v2 + bridge projections directly via `projection_runner`
- Non-linear pattern conflict detection: `apply_mu({a:{var:x}, b:{var:x}}, {a:1, b:2})` → NO_MATCH
- `projection_runner.make_projection_runner()` extended with `terminal_field` parameter
- `load_match_with_bridge_projections()` loads and caches 13 combined projections (8 match.v2 + 5 bridge)
- Fail-closed guard: `step_mu()`/`run_mu()` reject non-linear patterns with ValueError
- 18 structural invariant tests + non-linear Hypothesis strategies

### 9-Agent Rigorous Tooling Hardening (PR #219)

- `--rigorous` now overrides depth to "all" (runs all 9 agents, was only running 6)
- Reasoning validation + skeptic always run, even on compliance failures
- `validate_agent_reasoning.py` regex fixed for `### CHECKED` markdown format
- 5 fuzzer test files from agent findings #1017-#1021 (88 property-based tests)
- Shared Hypothesis strategies extracted to `tests/strategies.py`
- Iteration guards in `match_mu.py` (bindings_to_dict, denormalize_from_match)

### Gate 5 Compliance/Severity Split (PR #221)

- JS Gate 5 parity: `runStructural()` routes through `stepKernel(allProjectionsWithBridge)`
- Prototype pollution hardened in JS substrate
- Compliance severity split for agent validation tooling

## 2026-02-08

### Gate 5 Runtime Parity Fix (PR #221)

- `run_mu_structural()` now executes through `step_kernel_mu(..., kernel_mode="bridge")`
- JS parity fix: `runStructural()` routes through `stepKernel(allProjectionsWithBridge)`

## 2026-02-07

### Gate 4: Structural Runtime Cutover + Doc/Parity Sync

- `run_algorithm_meta_circular()` now defaults to structural execution (`step_kernel_mu(..., kernel_mode="bridge", validation_mode="algorithm_runtime")`)
- Bootstrap algorithm execution remains explicit fallback only (`execution_mode="bootstrap"`)
- Promoted recurrence/exhaustion seed metadata to `execution_layer: META_CIRCULAR`
- Updated seed integrity checksums for `recurrence.v1.json` and `exhaustion.v1.json`
- Fixed JS bridge JSON API runtime loop to unwrap kernel result correctly and preserve Python/JS parity
- Synced canonical tracker docs and roadmap timeline to Gate 4 COMPLETE / Gate 5 IN_PROGRESS
- Hardened docs consistency test to use canonical layer lines and tolerate markdown-format marker variants

## 2026-02-06

### Tooling: Canonical Pre-Commit Gate Consolidated

- Removed legacy script: `tools/pre-commit-check.sh`
- Standardized on `tools/pre-commit-doc-check` as the single pre-commit gate
- Added targeted staged-file checks to `tools/pre-commit-doc-check`:
  - `py_compile` for staged Python files
  - bare `except:` detection in staged `rcx_pi/*` files
  - `ast_police.py` on staged `rcx_pi/*` files
  - `seed_police.sh` when staged `mu/*.json` files are present
- Updated docs and grounding tests to reference only the canonical hook path

## 2026-02-03

### rcx_engine.v1.json Test Coverage: 6 Projections Now Tested

**Addressed grounding agent finding:** rcx_engine.v1.json had 6 untested projections.

**Created:**
- `tests/fixtures/rcx_engine_vectors.json` - 7 test vectors covering all engine phases
- `tests/test_rcx_engine_parity.py` - 15 tests verifying engine projection behavior

**Tests cover:**
- `engine.init` - Initialize with default config
- `engine.init_config` - Initialize with custom config
- `engine.trace_done` - Trace complete triggers recurrence
- `engine.recurrence_done` - Recurrence result triggers exhaustion
- `engine.exhaustion_done` - Exhaustion result produces final output
- `engine.unwrap` - Extract final engine result

**Note:** rcx_engine.v1.json has `status: "design_only"` - projections are tested but not yet integrated into production execution.

---

### Agent Validator: Now Verifies TRUTH, Not Just FORMAT

**Problem discovered:** The agent validator only checked FORMAT (FINDING/FILE/LINES/CODE blocks exist) but never verified if cited code actually appears at the claimed location. Agents could produce perfectly formatted fabrications.

**Fix applied:**
- `tools/validate_agent_compliance.py` now reads actual files and compares CODE
- New `--verify-code` flag checks if CODE matches FILE:LINE (anti-fabrication)
- New `--strict` flag enables all verifications (recommended for CI)
- Similarity matching with 80% threshold for formatting differences
- Clear "FABRICATION DETECTED" errors with details

**Agent prompts updated:**
- All 9 agents now warned: "Your citations will be MACHINE-VERIFIED"
- Agents must use Read tool and paste EXACTLY from output
- structural-proof agent must write tests to `tests/agent_verification/`
- grounding agent must write tests to `tests/structural/`

**Hook updated:**
- `.claude/hooks/validate-agent-compliance.sh` now runs with `--strict`
- Fabricated citations are blocked with clear error message

---

### Bootstrap-Structural Bridge: Wiring Verified

**Structural matching with bridge WORKS.** Execution path tests prove bridge projections fire:
- `bridge.var.check_existing` intercepts variable patterns
- `bridge.lookup.not_found` adds new bindings
- `bridge.lookup.found_same` handles non-linear match (same value)
- `bridge.lookup.found_different` detects binding conflicts

**Algorithm execution wiring clarified:**
- `run_algorithm_meta_circular()` uses Python match/substitute for practical execution
- Python match/substitute ALREADY handle non-linear patterns correctly
- The bridge PROVES this CAN be structural (capability demonstration)
- For TRUE meta-circular algorithm execution, algorithm projections would need to work with normalized format

**What's needed for TRUE meta-circular algorithm execution:**
1. Algorithm projections (recurrence.v1, exhaustion.v1) work with linked-list format internally
2. Structural match/subst normalizes everything to linked-list format
3. To wire algorithms through structural match/subst, either:
   - Rewrite algorithm projections to expect fully normalized state, OR
   - Create a normalization-free structural matcher for algorithm use

---

### Execution Path Verification: Tests Verify What Actually Runs (FIXED)

**Problem identified and FIXED:** Tests had verified BEHAVIOR but not EXECUTION PATH. All tests passed because Python's `eval_seed.match()` provides binding conflict detection, but we claimed bootstrap_structural projections were providing it. This was "test theater."

**Solution implemented:**
- Created `tests/test_execution_path_verification.py` with 9 tests
- Tests use tracing to prove WHICH projections fire
- Tests FAIL if bridge projections don't execute (even if behavior is correct)
- Fixed wiring: bridge projections now come BEFORE match.v2 in combined kernel

**Agent guardrails updated:**
- Added "Execution Path Verification" section to `mu/docs/agents/AgentGuardrails.v0.md`
- Agents must now verify execution path, not just behavior
- Claims like "runs through X" require tests that fail if X isn't used

**match.v3 cleanup:**
- Removed all references to match.v3.json (file was incorrectly created)
- We use match.v2.json + bootstrap_structural.v1.json directly
- Updated all tests, docs, and seed_integrity.py

---

### Cleanup: Removed Stale substrates/js/ Directory

**Removed:** `substrates/js/eval_step.js` (stale duplicate)

The canonical JS substrate location is now `mu/host/js/eval_step.js`. The old `substrates/js/eval_step.js` was left behind after the mu/ folder reorganization (2026-02-02) and was 478 bytes behind the canonical version. All tests and documentation already reference the correct path.

---

## 2026-02-02

### Step 7: Bootstrap-Structural Bridge IMPLEMENTED

**Core implementation complete.** Non-linear pattern support via binding conflict detection as structural projections.

**Files created:**
- `mu/bridge/bootstrap_structural.v1.json` - 5 bridge projections for binding lookup
- `tests/test_bootstrap_structural_bridge.py` - 31 tests covering all 22 design vectors

**Architecture note:** We use match.v2 + bootstrap_structural.v1 directly (loaded at runtime)
rather than a combined match.v3 file. This keeps the bridge modular.

**How it works:**
- When pattern has `{"var": "x"}`, bridge checks if `x` is already bound
- If not bound: add new binding (same as match.v2)
- If bound with same value: continue (non-linear pattern OK)
- If bound with different value: NO_MATCH (binding conflict detected)

**Test coverage:**
- Linear parity tests (5): verify bridge matches match.v2 for linear patterns
- Non-linear detection tests (8): verify binding conflict detection works
- Edge cases (4): null values, empty collections, type mismatches
- Security vectors (3): reserved field handling, ordering verification
- Cross-substrate parity (3): unicode, float, deep nesting

**Still pending (Gates 6-7):**
- Update recurrence.v1/exhaustion.v1 to declare META_CIRCULAR
- Port bridge to JavaScript for L3 parity

**Files updated:**
- `rcx_pi/selfhost/seed_integrity.py` - Added checksums for new seeds
- `tools/seed_police.sh` - Added bridge.* to allowed prefixes, v3 version handling
- `mu/docs/core/BootstrapStructuralBridge.v0.md` - Updated status to IMPLEMENTED

---

### Bootstrap-Structural Bridge: Promoted to NEXT (Step 7)

**Promoted from VECTOR** after 9-agent verification review confirmed all fixes applied correctly.

**Final verdicts (verification round):**
| Agent | Verdict |
|-------|---------|
| Verifier | APPROVE |
| Adversary | SECURE |
| Expert | MINIMAL |
| Structural-proof | STRUCTURALLY_SOUND |
| Grounding | ADEQUATELY_GROUNDED |
| Fuzzer | NEEDS_MORE (non-blocking) |
| Translator | MATCHES_INTENT |
| Visualizer | ARCHITECTURALLY_ALIGNED |
| Advisor | READY_FOR_PROMOTION |

**Files updated:**
- `TASKS.md` - Added Step 7 to NEXT section with full implementation plan
- `STATUS.md` - Updated next milestone to Step 7 implementation

**Implementation plan:** 7 gates defined by Advisor agent, ~12 projections total.
See `TASKS.md` Step 7 for details.

---

### Bootstrap-Structural Bridge: 9-Agent Review Complete

**Review completed** for `mu/docs/core/BootstrapStructuralBridge.v0.md` with all 9 agents:
- Verifier: APPROVE (all 15 North Star invariants pass)
- Adversary: NEEDS HARDENING → FIXED
- Expert: MINIMAL
- Structural-proof: DESIGN SOUND
- Grounding: PARTIALLY_GROUNDED → FIXED
- Fuzzer: DESIGN COMPLETE
- Translator: MATCHES_INTENT
- Visualizer: 3 DIAGRAMS
- Advisor: PROMOTE TO NEXT

**Security hardening applied:**
- KERNEL_RESERVED_FIELDS updated from 20 to 24 fields (both Python and JS)
- Added: `_lookup_name`, `_lookup_value`, `_lookup_bindings`, `_original_bindings`
- Test vector table expanded from 6 to 22 vectors

**Files changed:**
- `rcx_pi/selfhost/step_mu.py` - Added 4 bridge reserved fields
- `mu/host/js/eval_step.js` - Added 4 bridge reserved fields (L3 parity)
- `substrates/js/eval_step.js` - Added 4 bridge reserved fields (L3 parity)
- `tests/test_security_boundary_fuzzer.py` - Updated reserved field count (20→24)
- `tests/test_kernel_security_fuzzer.py` - Updated reserved field count (20→24)
- `tests/test_js_parity_automated.py` - Updated reserved field count (20→24)
- `tests/structural/test_step_mu_kernel_integration.py` - Updated expected reserved fields set
- `mu/docs/core/BootstrapStructuralBridge.v0.md` - Expanded test vectors, updated checklist
- `TASKS.md` - Marked 9-agent review complete, design ready for NEXT

---

### mu/ Folder Reorganization

**Problem:** Seeds were all in flat `seeds/` folder. Architecture wasn't visible from file structure. Closure detection seeds (enginenews, exhaust) had confusing names.

**Solution:** Created `mu/` folder structure that makes architecture visible:
- `mu/substrate/` - The VM: kernel.v1, match.v1, match.v2, subst.v1, subst.v2
- `mu/closures/` - Closure detection: recurrence.v1 (renamed from enginenews), exhaustion.v1 (renamed from exhaust)
- `mu/programs/` - Applications: rcx_engine.v1 (new, orchestrates closures)
- `mu/utilities/` - Helpers: classify.v1, eval.v1
- `mu/host/js/` - JavaScript bootstrap: eval_step.js (moved from substrates/js/)
- `mu/host/python/` - Python bootstrap (symlink to rcx_pi/selfhost/)

**Files Changed:**
- All seeds copied to appropriate mu/ subfolders
- `mu/closures/recurrence.v1.json` - renamed from enginenews, projection IDs updated (recurrence.*)
- `mu/closures/exhaustion.v1.json` - renamed from exhaust, projection IDs updated (exhaustion.*)
- `mu/programs/rcx_engine.v1.json` - new main program (6 projections)
- `mu/host/js/eval_step.js` - updated to use mu/ paths, renamed to use recurrence/exhaustion
- `rcx_pi/selfhost/seed_integrity.py` - added new checksums and get_seed_path() helper
- `tests/fixtures/recurrence_vectors.json` - renamed from enginenews_vectors.json
- `STATUS.md` - updated key files section

**Backwards Compatibility:**
- Legacy `seeds/` folder still works
- Python imports unchanged (rcx_pi.selfhost via symlink)
- `get_seed_path()` helper finds seeds in mu/ or falls back to seeds/

---

### Architectural Gap: match.v2 / Non-Linear Pattern Incompatibility

**Problem (discovered in 9-agent review):** match.v2.json states "Linear patterns only (no conflict detection)", but enginenews.v1.json and exhaust.v1.json rely on non-linear patterns (same variable twice for equality). These seeds work via bootstrap (eval_seed) but CANNOT run through the meta-circular kernel.

**Impact:** Seeds could not be declared META_CIRCULAR. Tests passed via bootstrap, hiding architectural incompatibility.

**Solution:**
- Added North Star #14 (execution layer declaration) and #15 (true self-hosting path)
- Added Cross-Seed Compatibility Check to AgentGuardrails.v0.md
- Updated enginenews.v1.json and exhaust.v1.json with `"execution_layer": "BOOTSTRAP"`
- Created VECTOR item for bootstrap_structural bridge (non-linear pattern support)
- Created design doc `mu/docs/core/BootstrapStructuralBridge.v0.md`

**Files:**
- `TASKS.md` - Added North Star #14, #15; added bootstrap_structural to VECTOR
- `mu/docs/agents/AgentGuardrails.v0.md` - Added Cross-Seed Compatibility Check section
- `seeds/enginenews.v1.json` - Added execution_layer, requires_patterns, incompatible_with
- `seeds/exhaust.v1.json` - Added execution_layer, requires_patterns, incompatible_with
- `mu/docs/core/BootstrapStructuralBridge.v0.md` - Design doc for non-linear pattern support

**Lesson Learned:** 9-agent review verified correctness but not architectural fit. New guardrails require verifying execution path matches claims, not just that tests pass.

---

### Step 6: Operator Exhaustion (Rule 3.1) - COMPLETE

**Problem:** Need to detect when an operator has been applied continuously since τ was logged without making progress (Rule 3.1 from RCXEngineNew.pdf).

**Solution:**
- Created `seeds/exhaust.v1.json` with 11 projections
- Three-phase state machine: find_tau → scan → check_frozen → terminal
- Non-linear patterns for equality detection (binding conflict detection)
- First-match-wins ordering (scan_same before scan_different)
- Frozen list as Mu linked-list, NOT Python set

**Projections (exhaust.v1.json):**
- `exhaust.init_null`, `exhaust.init` - Entry points
- `exhaust.find_match`, `exhaust.find_continue`, `exhaust.find_not_found` - Find τ phase
- `exhaust.scan_same`, `exhaust.scan_different`, `exhaust.scan_end` - Scan phase
- `exhaust.frozen_found`, `exhaust.frozen_check_tail`, `exhaust.do_freeze` - Freeze phase

**Testing:**
- 17 parity tests in `tests/test_exhaustion_parity.py`
- 10 fuzzer tests in `tests/test_exhaustion_fuzzer.py`
- 6 test vectors in `tests/fixtures/exhaustion_vectors.json`
- 6 cross-substrate tests (Python and JS produce identical results)

**Security:**
- KERNEL_RESERVED_FIELDS updated to 20 (12 kernel + 4 EngineNews + 4 exhaustion)
- Both Python and JavaScript have identical reserved fields
- Automated parity test at `test_js_parity_automated.py::test_python_js_constants_match`

**Files:**
- `seeds/exhaust.v1.json` - 11 projections
- `tests/test_exhaustion_parity.py` - 17 tests
- `tests/test_exhaustion_fuzzer.py` - 10 tests
- `tests/fixtures/exhaustion_vectors.json` - 6 vectors
- `substrates/js/eval_step.js` - Updated with exhaust.v1.json loading
- `rcx_pi/selfhost/seed_integrity.py` - Added exhaust.v1.json checksum
- `mu/docs/core/OperatorExhaustion.v0.md` - Design doc updated to IMPLEMENTED

## 2026-02-01

### Agent Guardrails (Anti-Hallucination Infrastructure)

**Problem:** LLMs can hallucinate plausible-sounding file paths and code snippets. Previous agent outputs weren't verified for evidence.

**Solution:**
- Created `mu/docs/agents/AgentGuardrails.v0.md` - spec requiring FILE:LINE + code evidence
- Created `tools/validate_agent_compliance.py` - regex-based output validator
- Created `tests/tools/test_validate_agent_compliance.py` - 43 tests for validator
- Created `.claude/hooks/validate-agent-compliance.sh` - automatic SubagentStop hook
- Updated all 9 agent prompts with MANDATORY verification protocol section

**Evidence Format (required for all findings):**
```
FINDING: [description]
FILE: /absolute/path
LINES: start-end
CODE:
    [paste from Read tool output]
VERIFIED: Yes
```

**Validator Features:**
- Line ending normalization (handles Windows/Mac/Unix)
- CODE block validation (accepts tabs OR 2+ spaces)
- Hallucination word detection (13 words blocked)
- STATUS.md check (must be read in first 50 lines)

**Files:**
- `mu/docs/agents/AgentGuardrails.v0.md` - specification
- `tools/validate_agent_compliance.py` - validator script
- `tests/tools/test_validate_agent_compliance.py` - 43 tests
- `.claude/hooks/validate-agent-compliance.sh` - automatic hook
- `.claude/settings.json` - hook configuration
- `tools/agents/archive_pre_guardrails/` - archived old prompts

**Agent Model Updates:**
- Expert upgraded from Sonnet to Opus
- Visualizer upgraded from Haiku to Sonnet
- All agents now use Opus (4) or Sonnet (5) - no Haiku

### Additional Fuzzer Tests (9-agent findings)

- Created `tests/structural/test_entropy_budget_enforcement.py` - EntropyBudget.md grounding
- Created `tests/test_denormalize_type_confusion_fuzzer.py` - type confusion attacks
- Created `tests/test_normalize_malformed_fuzzer.py` - malformed structure handling

### Git Tracking

- `.claude/` directory now tracked (agents, hooks, settings.json) - was previously gitignored
- Enables reproducible agent setup across machines

## 2026-01-31

### Cross-Substrate Parity Verification (9-agent Round 3 Fix)

**Problem (Grounding finding):** Previous JS parity tests were "theater" - they just
parsed strings like "0 failed" from stdout. No test actually ran the same input through
both Python and JavaScript and compared the outputs.

**Fixes:**

- **JS JSON API Mode** (`substrates/js/eval_step.js`)
  - Added `--json-api` command line option for machine-readable output
  - Actions: `run_vector`, `run_all_vectors`, `run_enginenews`, `get_constants`
  - Outputs JSON on single line for easy parsing by Python tests
  - Fixed EngineNews e2e test expectations: stall IS a closure (fixed point)

- **Actual Cross-Substrate Comparison** (`tests/test_js_parity_automated.py`)
  - Added `_normalize_for_cross_substrate()` - handles int/float equivalence (JS doesn't distinguish)
  - Added `_cross_substrate_equal()` - compares normalized outputs
  - New `test_actual_cross_substrate_comparison` - runs SAME 20 parity vectors through BOTH substrates
  - New `test_python_js_constants_match` - verifies MAX_DEPTH=300 and KERNEL_RESERVED_FIELDS match

- **Git Tracking** (`.gitignore`)
  - `substrates/js/eval_step.js` now tracked in git (was previously gitignored)
  - Required for CI to run JS parity tests

**Test Results:**
- 13 JS parity tests: PASSED (including actual comparison)
- 2025 functional tests: PASSED
- Cross-substrate parity is now ACTUALLY VERIFIED, not just claimed

**Known Limitation (documented, not a bug):**
- JavaScript doesn't distinguish between integers and floats (0 === 0.0)
- Cross-substrate comparison normalizes all numbers to float for comparison
- Semantically equivalent; only representation differs

## 2026-01-30

### Step 5: EngineNews Structural Closure Detection (COMPLETE)

**Implementation:**
- Created `seeds/enginenews.v1.json` with 9 projections for Rule 2.2 (Closure-on-Second-Demand)
- Projections: init, end_of_trace, check_state_stall, check_state_maxsteps, check_state,
  found_in_seen, not_in_head, not_found, unwrap
- Non-linear patterns for state equality (same variable `{"var": "state"}` twice)
- Seen-set is Mu linked-list, NOT Python set
- All closure detection logic is in projections (DATA), not Python code

**Key Design Decision: Non-linear Patterns**
- `enginenews.found_in_seen` uses `{"var": "state"}` in both `_state` and `_check_list.head`
- eval_seed.match() binding conflict detection (lines 331-336, 351-355) enforces equality
- This is bootstrap primitive (like Forth's NEXT), not semantic debt
- Both Python and JS substrates handle binding conflicts identically

**Tests:**
- `tests/test_recurrence_parity.py` - 24 parity tests including:
  - TestRecurrenceProjections: seed structure validation
  - TestRecurrenceParity: parity vector tests
  - TestRecurrenceIntegration: integration with run_mu_structural
  - TestRecurrenceSpecCompliance: Rule 2.2 grounding tests
  - TestRecurrenceClosureObjectStructure: exact Omega(tau) structure
  - TestRecurrenceExactProjectionCount: 9 projections exactly
- `tests/test_recurrence_fuzzer.py` - Property-based fuzzer tests:
  - TestRecurrenceDeterminism: same input -> same output
  - TestRecurrenceClosureSemantics: Rule 2.2 semantics
  - TestRecurrenceEdgeCases: numeric, string, null states
  - TestRecurrenceTypeDistinctness: 0 vs false vs null
  - TestRecurrenceTraceFormats: stall, max_steps entries
  - TestRecurrenceComplexStates: nested state equality
- `tests/fixtures/recurrence_vectors.json` - 22 parity vectors

**7-Agent Review (Second Pass):**
| Agent | Verdict | Summary |
|-------|---------|---------|
| Verifier | APPROVE | All 12 North Star invariants maintained |
| Adversary | SECURE | Non-linear pattern concern RESOLVED |
| Expert | MINIMAL | Code appropriately sized |
| Structural-proof | PROVEN | All 4 structural claims verified |
| Grounding | GROUNDED | All claims have executable tests |
| Fuzzer | DESIGN COMPLETE | Comprehensive fuzzer code provided |
| Advisor | RESOLVED | Architecture is sound |

**Documentation:**
- Updated `mu/docs/core/EngineNewsStructural.v0.md` - marked IMPLEMENTED
- Updated `mu/docs/core/SelfHosting.v0.md` - added EngineNews section
- Updated `mu/docs/core/BootstrapPrimitives.v0.md` - added binding conflict note
- Updated `STATUS.md` - Step 5 DONE
- Updated `TASKS.md` - all checkboxes marked complete

### Second 7-Agent Adversarial Review (Complete)

**Verdicts:**
- Verifier: CONDITIONAL_APPROVE (all 12 invariants maintained)
- Adversary: SECURE (11/11 attacks blocked, defensive cache copy verified)
- Expert: COULD_SIMPLIFY (2 trivial import issues in conftest.py)
- Structural-proof: CLAIMS_HONEST (L2 PARTIAL proven with concrete evidence)
- Grounding: GROUNDED (all 4 claims have executable tests)
- Fuzzer: GAPS_EXIST (4 boundary gaps: depth=100, width=900-1000, cache at scale, mixed)
- Advisor: ON_TRACK (Step 5 needs concrete success criteria)

### Security Fixes
- **Cache Mutation Vulnerability** (Adversary finding - CLOSED)
  - `projection_loader.py`: Returns `list(cache[0])` defensive copy
  - `step_mu.py`: Returns `list(_combined_kernel_cache)` defensive copy
  - New test: `test_mutation_does_not_affect_cache()` in test_projection_loader.py
  - Updated caching tests to verify content equality, not object identity

### Code Quality
- **Duplicate Code Consolidated** (Expert finding - CLOSED)
  - `run_until_done()` moved to `tests/conftest.py` as shared utility
  - `test_phase7c_integration.py` now imports from conftest
  - `test_parity_python.py` now imports from conftest
  - Removed ~70 lines of duplicate code

### Testing
- **Dict kv-pair Regression Tests** (Grounding finding - CLOSED)
  - Added `TestDictKvPairFormat` class (4 tests)
  - Tests exact structural format: `{"head": key, "tail": {"head": value, "tail": null}}`
  - Tests sorted key order, nested preservation

- **Malformed Linked List Tests** (Fuzzer finding - CLOSED)
  - Added `TestMalformedLinkedListEdgeCases` class (9 tests)
  - Tests head-only, tail-only, malformed tail types
  - Tests circular reference detection
  - Tests deeply nested and wide dict handling

### Documentation
- **CRITICAL: EngineNews Must Be Structural**
  - Updated TASKS.md Step 5 with concrete success criteria
  - EngineNews rules MUST be Mu projections, NOT Python code
  - Closure detection must be pattern matching on traces
  - This ensures emergence is structural, not "Python did it"
  - Added `enginenews.v1.json` requirements (≥4 projections)

- **STATUS.md**: Added second 7-agent review verdicts table
- **TASKS.md**: Updated Step 5 with structural requirements and success criteria

### Test Count
- 913 tests pass in fast audit
- 1669 tests pass in full suite (2 expected idempotency failures from uncommitted changes)

## 2026-01-29

### Security Hardening (7-agent review)
- **Deprecation Enforcement** (HIGH priority fix)
  - Added `filterwarnings = ["error::DeprecationWarning:rcx_pi.*"]` to pyproject.toml
  - New code using deprecated Kernel class will now FAIL tests (not just warn)
  - Removed `TestKernelIntegration` class (4 tests) - used deprecated Kernel
  - Coverage already exists via test_step_mu_parity.py, test_kernel_projections.py

- **Step Budget Test Coverage** (coverage gap fix)
  - Created `tests/structural/test_step_budget.py` (18 tests)
  - Tests: basics, limits, reset, thread safety, no-deprecation verification
  - Grounds the claim that step budget functions are ACTIVE (not deprecated)

- **Archive Protection** (MEDIUM priority fix)
  - Added `tests/archive/conftest.py` with `pytest_ignore_collect` hook
  - `pytest tests/archive/` now collects 0 tests (was 134)
  - Prevents accidental execution of deprecated tests

- **CI Contraband/AST Police** (MEDIUM priority fix)
  - Added contraband.sh and ast_police.py to `scripts/green_gate.sh`
  - CI now runs [PY 1/4] syntax, [PY 2/4] contraband, [PY 3/4] AST, [PY 4/4] tests
  - Catches host smuggling before merge (was only in local audit_all.sh)

- **Audit Claims Grounding Tests** (grounding agent recommendation)
  - Created `tests/structural/test_audit_claims_grounding.py` (18 tests)
  - Tests verify: archive blocking, deprecation enforcement, audit script structure
  - Tests verify: lambda guardrails exist, step budget coverage exists
  - Fully grounds all audit infrastructure claims

### Architecture Cleanup
- **kernel.py Clarification** (7-agent review)
  - Added architecture comment block explaining two distinct concerns:
    1. ACTIVE: Step budget functions (get_step_budget, etc.) - used by self-hosting
    2. LEGACY: Kernel class - NOT used by self-hosting, only for testing
  - Added deprecation warning to `Kernel` class and `create_kernel()` factory
  - Moved `test_kernel_v0.py` to `tests/archive/legacy/`
  - Created `tests/structural/test_lambda_calculus_guardrails.py` with 11 guardrail tests
  - Updated mu/docs/core/MetaCircularKernel.v0.md with deprecation note and max_steps clarification

- **Documentation: kernel.v1.json as Canonical Kernel**
  - Updated README.md: Core modules table now lists kernel.v1.json as "THE canonical kernel"
  - Updated mu/docs/core/SelfHosting.v0.md: kernel.py noted as "not canonical; see kernel.v1.json"
  - Updated mu/docs/core/RCXKernel.v0.md: Added status column marking kernel.v1.json as canonical
  - Updated mu/docs/audit/MetaCircularReadiness.v1.md: Current status references kernel.v1.json

- **Audit Stack Cleanup**
  - Updated tools/audit_fast.sh: Removed archived test_kernel_v0.py from explicit test list
  - tests/conftest.py already has `"archive"` in collect_ignore (no change needed)
  - Lambda calculus guardrails auto-included via tests/structural/ in audit_fast.sh

### Testing
- **Lambda Calculus Guardrail Tests Migrated** (11 tests)
  - Migrated from test_eval_seed_v0.py to dedicated structural test file
  - Tests prove: no closures, no self-application, no Y-combinator, no higher-order matching
  - These are NORTH STAR invariant enforcement tests

### Documentation
- **STATUS.md**: Fixed @host_recursion count (3 → 2)
- **Added tests for `is_kernel_intermediate()`** (12 tests)
  - Documents key finding: `{"mode": "subst"}` (value) vs `{"subst": ...}` (key)
  - Proves mu_equal stall detection works correctly for unbound variables

### L2 Grounding & Boundary Validation
- **Docstring False Positive Fix**
  - Fixed eval_seed.py:70 docstring being counted as debt by debt_dashboard.sh
  - Was matching `@host_` pattern in docstring text

- **L2 Cursor Grounding Tests** (7 tests)
  - Created `tests/structural/test_l2_cursor_grounding.py`
  - Proves `_remaining` is structural (head/tail), not arithmetic index
  - Tests kernel.wrap creates _remaining from _projs linked list
  - Tests kernel.try consumes head, kernel.match_fail advances to tail

- **Boundary Validation Fuzzer** (27 tests)
  - Created `tests/test_boundary_validation_fuzzer.py`
  - Tests assert_seed_pure with valid/invalid inputs (lambdas, functions, builtins)
  - Tests validate_type_tag whitelist enforcement (list/dict only)
  - Tests get_var_name validation (empty names, non-var sites)

- **Kernel Bridge Fuzzer** (26 tests)
  - Created `tests/test_kernel_bridge_fuzzer.py`
  - Tests list_to_linked (preserves length, order, produces valid Mu)
  - Tests normalize_projection (pattern/body normalization)
  - Integration tests for projection list conversion

- **SelfHosting.v0.md Update**
  - Documented legacy Kernel class deletion (~350 lines removed)
  - Clarified kernel.py now only contains step budget infrastructure

## 2026-01-28

### Testing
- **Fuzzer Configuration Fully Standardized** (3x 9-agent review)
  - Fixed `deadline=None` in test_apply_mu_fuzzer.py (10 tests → `deadline=5000` or `deadline=10000`)
  - Standardized `max_depth=3` default across ALL 6 fuzzer generators:
    - test_bootstrap_fuzzer.py, test_selfhost_fuzzer.py, test_type_tags_fuzzer.py
    - test_apply_mu_fuzzer.py, test_phase8b_fuzzer.py, test_phase7_readiness_fuzzer.py
  - Fixed 29 call site overrides: `max_depth=4` → `max_depth=3` across 4 files
  - Fixed docstring bug in test_apply_mu_fuzzer.py ("default 5" → "default 3")
  - Documentation claims now match reality (STATUS.md is single source of truth)
  - Prevents tests from hanging on pathological inputs
  - All 772 core tests pass

### Self-Hosting
- **Phase 7d-1: Wire step_mu to Structural Kernel** (L2 PARTIAL)
  - `step_mu()` delegates to `step_kernel_mu()` which uses structural kernel
  - Added helpers: `list_to_linked()`, `normalize_projection()`, `load_combined_kernel_projections()`
  - Kernel uses linked-list cursor for projection SELECTION (structural)
  - Projection EXECUTION still uses Python for-loop in `step_kernel_mu`
  - Behavioral change: unbound variables now stall instead of raising KeyError

- **Honest Assessment (7-agent review)**
  - structural-proof agent found: execution loop still Python (lines 229-261)
  - Added `@host_iteration` decorator to `step_kernel_mu()` (honest debt tracking)
  - Debt: 15 → 15 (moved location, not eliminated)
  - L2 PARTIAL: selection structural, execution Python
  - True L2 requires Phase 8 recursive kernel design
  - 7d-2/7d-3 PAUSED pending Phase 8

- **Phase 7a: Kernel Projections Seed**
  - Created `seeds/kernel.v1.json` with 7 kernel projections
  - Projections: kernel.wrap, kernel.stall, kernel.try, kernel.match_success, kernel.match_fail, kernel.subst_success, kernel.unwrap
  - 30 manual trace tests pass (success, failure, empty, fallthrough)
  - Tests in `tests/test_kernel_projections.py`

- **Phase 7b: Match/Subst Context Passthrough**
  - Created `seeds/match.v2.json` with `_match_ctx` passthrough + match.fail catch-all
  - Created `seeds/subst.v2.json` with `_subst_ctx` passthrough
  - Context enables kernel to preserve state across mode transitions

- **Phase 7c: Integration Testing**
  - 20 integration tests: kernel → match → subst → kernel cycles
  - Tests in `tests/test_phase7c_integration.py`
  - Context preservation verified through full cycles
  - Security: domain data can't forge `_mode` (underscore prefix)

### Tests
- **v2 Parity Tests**
  - Created `tests/test_match_v2_parity.py` (19 tests)
  - Created `tests/test_subst_v2_parity.py` (18 tests)
  - 37 tests verify v2 seeds preserve v1 behavior
  - Tests: seed structure compatibility, functional parity, context design

### Debt Tracking
- **Comprehensive Debt Audit**
  - Found and marked 4 @host_iteration markers (step_mu, run_mu, eval_seed.step, projection_runner)
  - Added `# @host_iteration` comment marker for nested function debt
  - Updated `debt_dashboard.sh` to count both decorator and comment markers
  - Debt: 15 (12 tracked + 3 AST_OK)

- **Debt Target Revision**
  - Original target was 9, revised to 12 per structural-proof agent
  - run_mu outer loop stays as L3 boundary (scaffolding, not semantic debt)
  - 7d-1 moved debt from step_mu to step_kernel_mu (net: 15 → 15)
  - True debt reduction (15 → 12) deferred to Phase 8

### Docs
- **Doc Consistency Fixes**
  - All design docs now reference STATUS.md for debt numbers (no hardcoded values)
  - `mu/docs/core/SelfHosting.v0.md`: Removed hardcoded debt breakdown
  - `mu/docs/core/MetaCircularKernel.v0.md`: Updated status VECTOR → NEXT
  - `mu/docs/core/DebtCategories.v0.md`: Removed outdated DEBT_THRESHOLD values

### Security
- **Kernel Projection Order Validation**
  - Added `validate_kernel_projections_first()` call in step_mu() production path
  - Domain projections can no longer run before kernel projections
  - Tests in `tests/structural/test_projection_order_security.py`

### Process
- **7 Agent Review Complete**
  - verifier: APPROVE WITH DOC FIXES
  - adversary: AT_RISK (security concerns documented)
  - expert: MINIMAL (code is clean)
  - structural-proof: PARTIALLY PROVEN (debt 15→9 unrealistic, revised to 15→12)
  - grounding: GROUNDED (all claims backed by tests)
  - fuzzer: GAPS (3 property tests recommended before 7d)
  - advisor: PROCEED NOW (foundation strong)

### Tooling
- **Pre-commit Hook Improvements**
  - Added debt ceiling check to `tools/pre-commit-doc-check`
  - Hook now warns if debt exceeds THRESHOLD from STATUS.md
  - Updated `CLAUDE.md` with clearer workflow documentation
  - Added "Development Workflow" section to `STATUS.md`
  - Two pre-commit scripts documented: `pre-commit-check.sh` (full) vs `pre-commit-doc-check` (hook)

## 2026-01-27

### Agents
- **Advisor Agent** - New strategic advisor for when stuck on design decisions
  - Created `tools/agents/advisor_prompt.md` and `.claude/agents/advisor.md`
  - Provides options, trade-off analysis, creative solutions
  - Verdict types: OPTIONS_PROVIDED / RECOMMENDATION / NEEDS_MORE_CONTEXT
  - Advisor PROPOSES, other agents VALIDATE

- **Agent Documentation Completion**
  - Created 4 missing prompt files in `tools/agents/` (now all 10 agents tracked in git):
    - `grounding_prompt.md`, `fuzzer_prompt.md`, `translator_prompt.md`, `visualizer_prompt.md`
  - All agents now have "STATUS.md wins" override rule
  - structural-proof has exec/non-exec modes (Mode A: run, Mode B: CI verification)

- **Archived**: `tools/verification_checklist.md` → `archive/docs/verification_checklist_v0.md`
  - Superseded by `tools/agents/verifier_prompt.md` (verifier agent)

### Design
- **Phase 7 Design: Meta-Circular Kernel** (PR #168)
  - Created `mu/docs/core/MetaCircularKernel.v0.md` (VECTOR status)
  - Defines how kernel loop becomes structural (projections select projections)
  - Key design: linked-list cursor eliminates arithmetic (head/tail destructuring)
  - Structural-proof agent verified cursor approach is SOUND and STRUCTURAL
  - v0.2 revision addresses agent-identified gaps:
    - Context preservation via `_match_ctx` / `_subst_ctx` fields
    - Structural NO_MATCH: `{"_mode": "match_done", "_status": "no_match"}`
    - Namespace protection: `_` prefix for kernel-internal fields
    - Simplified from 11 to 7 kernel projections
  - Total projections: 7 kernel + 32 existing = 39 for fully self-hosted kernel

### Tooling
- **STATUS.md: Single Source of Truth for Project Phase**
  - Created `STATUS.md` as canonical source for current phase and self-hosting level
  - All agents now read STATUS.md before assessments (MANDATORY)
  - Self-hosting levels: L1 (Algorithmic), L2 (Operational), L3 (Full Bootstrap)
  - Agent Enforcement Guide table: what applies NOW vs LATER
  - When advancing phases: update ONE file, not 8+ agent files

- **Agent Semantic Phase Scope**
  - Updated all 8 agent `.md` files with semantic scope (L1/L2/L3, not phase numbers)
  - Agents reference STATUS.md for current level, not hardcoded version
  - Distinguishes scaffolding debt (acceptable at current L) from semantic debt (must fix)
  - Updated `mu/docs/agents/AgentRig.v0.md` with semantic Phase Scope table
  - Prevents phase drift: agents adapt automatically when STATUS.md updates

### Tests
- **Kernel Loop Fuzzer Tests** (PR #167)
  - 11 property-based tests for apply_mu, step_mu, run_mu
  - TestApplyMuDeterminism: 3 tests (determinism, var pattern, literal match)
  - TestApplyMuParity: 1 test (apply_mu == apply_projection)
  - TestStepMuDeterminism: 3 tests (determinism, empty projections, stall idempotent)
  - TestStepMuParity: 2 tests (step_mu == step, first-match-wins)
  - TestRunMuDeterminism: 2 tests (determinism, immediate stall)
  - 3000+ random examples stress-test kernel loop stability
  - Closes fuzzer gap identified by agents before Phase 7

### Tooling
- **Comprehensive Debt Tracking** (PR #155)
  - Marked ~289 LOC of previously unmarked semantic debt with `@host_*` decorators
  - match_mu.py: 7 decorators (3 `@host_recursion`, 4 `@host_builtin`)
  - subst_mu.py: 2 decorators (`@host_builtin`)
  - Updated DEBT_THRESHOLD: 14 → 23 (17 tracked + 5 AST_OK + 1 review)
  - Updated dashboard ceiling: 9 → 17
  - All semantic debt now fully tracked (was ~289 LOC unmarked)

### Tests
- **Head/Tail Collision Tests** (PR #155)
  - `TestMatchParityHeadTailCollision`: 5 tests verifying dicts with head/tail keys
  - Ensures user data like `{"head": "x", "tail": "y"}` isn't misclassified as linked list

- **Empty Collection Tests** (PR #155)
  - `TestMatchParityEmptyCollections`: 5 tests documenting known difference
  - Documents: `{}` and `[]` both normalize to `null` (intentional structural equivalence)
  - Tests explicitly mark this as "DOCUMENTED DIFFERENCE" vs parity

### Docs
- **Design Decisions Documented** (PR #155)
  - `mu/docs/core/DebtCategories.v0.md`: Added "Known Design Decisions" section
  - Empty collection normalization explained with rationale
  - Head/tail collision handling documented

### Process
- All 6 agents reviewed: verifier, adversary, expert, structural-proof, grounding, fuzzer
- Debt now at ceiling (23/23) with clear path to L2

### Security
- **Seed Integrity Verification** (PR #157)
  - `rcx_pi/selfhost/seed_integrity.py`: SHA256 checksum verification
  - Validates seed structure on load (meta, projections keys required)
  - Verifies expected projection IDs present and wrap is last
  - `match_mu.py` and `subst_mu.py` now use `load_verified_seed()`
  - 27 tests in `tests/test_seed_integrity.py`
  - Closes adversary finding: seeds were loaded without integrity verification

### Self-Hosting
- **Phase 6a: Lookup as Mu Projections** (PR #158)
  - Added `subst.lookup.found` and `subst.lookup.next` projections to subst.v1.json
  - Lookup is now structural: pattern matching with non-linear vars
  - `subst.var` now transitions to `phase: lookup` instead of creating marker
  - `subst.lookup.found`: name matches current binding → return value
  - `subst.lookup.next`: name doesn't match → continue with rest
  - Unbound variables stall (lookup_bindings becomes null, no projection matches)
  - Removed 2 `@host_builtin` decorators from subst_mu.py
  - DEBT_THRESHOLD: 23 → 21 (ratchet tightened)
  - 37 subst parity tests pass

- **Phase 6b: Classification as Mu Projections**
  - Created `seeds/classify.v1.json` with 6 projections for linked list classification
  - Created `rcx_pi/selfhost/classify_mu.py` for projection-based classification
  - `denormalize_from_match()` now uses `classify_linked_list()` instead of `is_dict_linked_list()`
  - `classify.nested_not_kv`: detects when "key" position has head/tail (not a string)
  - `classify.kv_continue`: element is valid kv-pair → continue scanning
  - `classify.not_kv`: element is not kv-pair → classify as list
  - Python pre-check validates: no cycles, all keys are strings (projections can't verify types)
  - Removed 2 `@host_builtin` decorators from match_mu.py
  - DEBT_THRESHOLD: 21 → 19 (ratchet tightened)
  - 26 tests in `tests/test_classify_mu.py`

- **Phase 6c: Normalization as Iterative + Type Tags**
  - `normalize_for_match()`: converted from recursive to iterative using explicit stack
  - `denormalize_from_match()`: converted from recursive to iterative using explicit stack
  - Removed 2 `@host_recursion` decorators from match_mu.py
  - Removed 2 `# AST_OK: bootstrap` comments (recursive comprehensions eliminated)
  - isinstance() checks at Python↔Mu boundary remain as scaffolding (not semantic debt)
  - **Type Tags** resolve list/dict ambiguity (previously `[["a", 1]]` and `{"a": 1}` normalized identically):
    - Lists get `_type: "list"`, dicts get `_type: "dict"` at root node
    - `VALID_TYPE_TAGS` whitelist + `validate_type_tag()` for security
    - New projections: `match.typed.descend`, `subst.typed.{descend,sibling,ascend}`
    - `classify_linked_list()` fast-path for type-tagged structures
  - 24 new property-based fuzzer tests (`tests/test_type_tags_fuzzer.py`)
  - All 1020 self-hosting tests pass
  - Agent review: verifier=APPROVE, adversary=HARDENED, structural-proof=PROVEN

## 2026-01-26

### Runtime
- **Thread-Safe Step Budget** (PR #149)
  - `_ProjectionStepBudget` uses `threading.local()` for thread isolation
  - Each thread gets independent budget tracking for concurrent execution
  - `get_step_budget()` and `reset_step_budget()` API

- **Cycle Detection** (PR #149)
  - `normalize_for_match()` detects circular references (raises ValueError)
  - `denormalize_from_match()` detects circular references (raises ValueError)
  - `is_dict_linked_list()` returns False on cycles instead of infinite loop

- **Resource Exhaustion Guardrails** (PR #149)
  - Global projection step budget: MAX_PROJECTION_STEPS = 50,000
  - Mu depth limit: MAX_MU_DEPTH = 300
  - Mu width limit: MAX_MU_WIDTH = 1,000
  - Empty variable name rejection in match_mu/subst_mu

### Tests
- **Comprehensive Fuzzer Tests** (PR #149)
  - `tests/test_selfhost_fuzzer.py`: 53 tests, 10,000+ random examples
  - `TestMatchMuParity`: match_mu == eval_seed.match (1,000 examples)
  - `TestSubstMuParity`: subst_mu == eval_seed.substitute (1,200 examples)
  - `TestHostileUnicodeHandling`: emoji, RTL, zero-width, homoglyphs
  - `TestNearLimitStress`: width 900-1000, depth 190-200
  - All Hypothesis tests use deadline=5000 (prevents infinite hangs)

- **Adversary Tests** (PR #149)
  - `test_nested_calls_exhaust_budget`: verifies budget limits cascading calls
  - `test_budget_thread_isolation`: verifies no cross-thread contamination
  - `test_circular_in_is_dict_linked_list_returns_false`: cycle safety
  - `test_nested_circular_in_normalize_raises`: nested cycle detection

### Process
- All 6 agents approved: verifier, adversary, expert, structural-proof, grounding, fuzzer
- Coverage rated ROBUST by fuzzer agent

## 2026-01-25

### Tooling
- **Rule Motif Observability v0** (PR #108)
  - `rules --print-rule-motifs` CLI command
  - `rule_motifs_v0()` pure helper returning all 8 rule motifs
  - `emit_rule_loaded_events()` generates v2 JSONL (`rule.loaded` events)
  - `RULE_IDS` canonical list for anti-drift testing
  - 11 subprocess CLI tests

- **Rule Motif Validation Gate v0** (PR #111)
  - `rules --check-rule-motifs` CLI command
  - `rules --check-rule-motifs-from <path>` for custom validation
  - `validate_rule_motifs_v0()` pure helper with validation rules:
    - Structure, id uniqueness, variable binding, host leakage, canonicalization
  - 16 subprocess CLI tests (positive + negative cases)

- **Trace Canon Helper v1** (PR #66)
  - `canon_jsonl()` function for JSONL serialization
  - 7 tests in `test_trace_canon_v1.py`
  - v2 event support (accepts both v1 and v2 events)

### Runtime
- **Second Independent Encounter v0** (NEXT #16)
  - Stall memory tracking: `_stall_memory` maps pattern_id → value_hash
  - Closure signal detection: `_check_second_independent_encounter()`
  - Memory clearing on `execution.fixed`: `_clear_stall_memory_for_value()`
  - Public API: `closure_evidence`, `has_closure` properties
  - `stall()` and `consume_stall()` now return bool (closure detected)
  - 15 tests in `test_second_independent_encounter.py`
  - All 8 pathological scenarios from IndependentEncounter.v0.md tested

### Docs
- Updated `docs/RuleAsMotif.v0.md` to reflect implementation status
- Updated `docs/cli_quickstart.md` with rules commands
- Updated `mu/docs/execution/IndependentEncounter.v0.md` to IMPLEMENTED status

## Unreleased

- Schema-triplet canonicalization: added `rcx_pi/cli_schema_run.py` as the single source of truth and updated CLI smoke + tests to route schema checks through the canonical runner (PRs #59–#62).

## 2026-01-24

### Runtime
- **v2 Execution Semantics (RCX_EXECUTION_V0=1)**
  - ExecutionEngine with stall/fix/fixed state machine
  - Public consume API: `consume_stall`, `consume_fix`, `consume_fixed`
  - Public getter: `current_value_hash` for post-condition assertions
  - `value_hash()` for deterministic value references
  - Record Mode v0: execution → trace for stall/fix events

### Tooling
- **Anti-theater guardrails**
  - `--print-exec-summary` CLI flag for v2 execution summary
  - `execution_summary_v2()` pure helper (derives state from events only)
  - `tools/audit_exec_summary.sh` non-test reality anchor
  - `test_cli_print_exec_summary_end_to_end` subprocess CLI test

### Docs
- `docs/TraceReadingPrimer.v0.md` - Human-readable trace guide
- `docs/Flags.md` - Flag discipline contract
- `archive/docs/MinimalNativeExecutionPrimitive.v0.md` - Boundary question answered
- Removed `NEXT_STEPS.md` (redundant with TASKS.md)

### Tests
- v2 replay validation (`validate_v2_execution_sequence`)
- Record→Replay gate end-to-end determinism test
- Closure-as-termination fixture family (stall_at_end, stall_then_fix_then_end)

### Process
- TASKS.md is now the single canonical task tracker
- All v2 work gated by feature flags (default OFF)

Format:
- Date (YYYY-MM-DD)
- Category: Docs / Schemas / Runtime / Tests / Tooling
- Notes: Must distinguish "frozen contract" vs "future target"

## 2026-01-12

### Tooling
- Kernel step-003/004: stabilize world_trace_cli invocation (script + module); tests now 216 passed, 1 skipped.
- Verified repo green gate (212 passed, 1 skipped).
- Freeze tag created on dev: `rcx-freeze-verified-2026-01-12` → `18c2dad`.
- Quarantine cleanup / ignore rules for accidental CLI-arg files.
- Added world trace CLI (Python).
- Added core MU freezer utility (`rcx_pi_rust/scripts/freeze_core_mu.py`).

## 2026-01-03

### Docs
- Frozen external CLI + JSON contracts in `docs/RCX_OMEGA_CONTRACTS.md`.
  - Notes: This freeze reflects CURRENT runtime behavior. Any future targets (e.g., `kind=omega_summary`) are explicitly marked as future and are NOT required today.

### Schemas
- Published optional JSON Schemas under `schemas/rcx-omega/`:
  - `trace.v1.schema.json`
  - `omega_summary.v1.schema.json`
- Policy: `kind` and `schema_version` are OPTIONAL and MUST remain opt-in + environment-gated. Default runtime output remains byte-for-byte identical.

### Process
- Added staging → stable promotion checklist in `docs/STAGING_TO_STABLE.md`.

### Runtime
- No runtime changes in this entry.

## 2026-01-03

### Runtime
- Added env-gated OPTIONAL schema fields to JSON producers:
  - Set `RCX_OMEGA_ADD_SCHEMA_FIELDS=1` to inject `schema_version` (and `kind` if absent).
  - Default output remains unchanged when the env var is not set.

### Docs
- Updated `docs/RCX_OMEGA_CONTRACTS.md` with a “Runtime Reality Notes” section to reflect current behavior:
  - `kind` may be omitted or may use legacy values (e.g., `omega`).
  - `kind=omega_summary` remains a FUTURE target, not a frozen requirement.
  - `schema_version` is OPTIONAL and opt-in only.

### Tests
- Verified green gate: `python3 -m pytest -q`

## 2026-01-23

### Tests
- Enforced **orbit artifact idempotence** for tracked files.
  - Re-running `scripts/build_orbit_artifacts.sh` no longer dirties the working tree.
- Formalized **orbit provenance semantics**:
  - Provenance entries validated against emitted state transitions.
  - Supports both legacy (`from` / `to`) and current (`pattern` / `template`) schemas.
  - State entries may be strings or structured objects (e.g. `{"i": 0, "mu": "ping"}`).

### Tooling
- Added Graphviz SVG normalization to strip version-specific metadata.
  - SVG fixtures are now stable across Graphviz versions.
- Added `scripts/merge_pr_clean.sh` helper for repositories with auto-merge disabled.
  - Rebase head onto base, safe force-push, gate wait, manual merge, post-merge sync.
  - Convenience script only; repository policy unchanged.

### Process
- Confirmed layered-growth rule enforcement:
  - Kernel remains frozen.
  - All new behavior implemented via tools, fixtures, or validation layers.
- Green gate verified after each change sequence.

Notes:
- No kernel or runtime semantics were modified.
- All changes live strictly outside the frozen RCX-π core.
