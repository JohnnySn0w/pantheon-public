# T-6837 design note: removing the germinate pin merge-conflict tax

Status: phase-1 design, for Orchestrator's ruling (and Recovery's, under D15, for gated_merge). No production code.
Working file, not hand-curated. Author: project-orchestrator under mason, 2026-11-17.
Arc intent: remove the merge-conflict tax that digest pins put on concurrent component PRs, without weakening
what the pins guarantee. This serves germination-engine throughput (ORG-080) and the gated_merge flow.

## 0. Ground truth (verified at origin/main ba2529f028)

Pins live in three lines per component. Two are adjacent lines in `tools/germinate/components/<id>.yaml`
(`contract_digest`, `handlers_digest`). The third is the row's `contract.digest` in `registry/systems.yaml`.
Some contracts also carry `invariant_list_digest` and `invariant_list_ref`. `git grep` of each live digest
value finds exactly those files and no test file.

The field conflicts are all same-component. None is cross-component:

| pair | component | what actually collided |
|---|---|---|
| T-6076 #2070 / T-5944 #2065 | harness-manager | Pins only. T-5944's real change to `harness-manager_handlers.py` was one docstring line (L1262). T-6076's handler hunks (L1058-1142) merged cleanly beside it. The yaml diff on both sides is exactly the two pin lines. |
| T-6015 #2005 / T-6559 #2004 | host-substrate | Pins. T-6015 repinned host-substrate because of an edit to `harness_manager_root.py`, a helper in host-substrate's handlers closure. |
| T-6735 / T-6091 #2018 | mailbox | Pins, plus one real test-file conflict (the T-6735 log: "conflict resolved to main's test_mailbox_handlers"). |
| T-6011 #2066 / T-6765 #2067 | host-substrate / pantheon-config | No conflict. The T-6011 log says "conflict-free main merge". The two rows' digest lines (systems.yaml L127, L414) are far apart, and git merges distant hunks cleanly. |

So the tax is: two PRs change bytes in the same component's digest closure. Each PR then rewrites the same
pin line to a different value. Git's 3-way merge has to conflict on that line.

## 1. What the pins guarantee today, and to whom

Two separate properties are involved. Only one of them is a pin guarantee.

**G1, run-time integrity (consistency of the bytes on the host). The pins deliver this.**
- At `discover` (`engine/components.py::_verified_handlers_source`), the engine recomputes `contract_digest`
  from the contract module on disk. It refuses unless the result equals the registry row's committed
  `contract.digest`. It then refuses unless the recomputed handlers digest equals the contract's committed
  `handlers_digest`. Only after both checks does it exec the entry file and helpers, from the exact bytes it
  digested (T-5506: a post-discover edit, `.pyc` shadowing or a wrong `--repo-root` cannot substitute code).
- `load_contract` (plan) and `registry validate` (CI) run the same chain. Under ORG-081 D-9, drift is a
  `plan` refusal.
- Beneficiary: the operator, and every run on that host. The committed pin is the reference value that makes
  any uncoordinated edit visible: a hand hotfix on a host checkout, a half-applied pull, or an edit that skipped
  the repin. It does **not** stop a deliberate actor with write access to the checkout, who can run `repin`.
  The pins, the handlers and the registry share one write authority.
- The identity matters downstream. `contract_digest` is written into plan nodes, receipts, grants
  (`manifest_revision`) and dependency standing (T-5954: an install made under another digest reads as stale).
  Because the value is committed, an auditor can map a receipt's digest back to a commit with `git log -S`
  (P4).

**G2, review gate ("a reviewer approved these exact bytes"). The pins do not deliver this.**
That property belongs to gated_merge gate (a), head == `--approved-sha`, plus the squash with the `sha=` guard.
The pins only add salience: every change to a component's executed bytes shows up as a pin diff next to the
code diff, and the handlers_digest docstring leans on that ("left to the reviewer of the pinned diff, which
every handler change must carry"). What a reviewer approves is the PR head, not the merged result.
gated_merge already squashes unreviewed clean 3-way combinations for every other file in the repo, including
the engine's own `executor.py`. PR CI ran on the merge ref at sync time, and since T-5001 there is no
push-to-main CI.

**G2', incidental composition review.** When two same-component PRs collide, the pin conflict forces a
merge-main, a repin and a merge-only delta review. T-6076's reviewer checked that "the 4 auto-merged files
compose correctly". That review exists only because a pin line collided. The rule is inconsistent:
- it fires when the two PRs touched different files in one closure, as T-5944's docstring line did;
- it fires on pin-only collisions;
- it never fires for overlapping edits to shared `tools.*` code, or to any non-component code.

No ADR or SOP names it as a guarantee.

**G3, main never holds a stale pin. An emergent invariant, and incomplete today.**
Committed pins plus the conflict are what stop a stale pin from landing (there is no push CI). If main repins
X, a PR that also repins X conflicts, and gated_merge gate (c) refuses. **Hole (analytical, not yet
reproduced):** suppose PR A adds `from tools.germinate.components import foo` to X's handlers, which grows X's
closure, and pins X over foo v0. PR B edits `foo.py`. If foo was in no closure on B's side, B repins nothing.
The two merges are clean, and main ends up with X pinned over foo v0 while holding foo v1. The engine then
refuses X on main, and nothing gates it until the next PR CI or the nightly run.

**The bar any option must clear (P1):** keep G1 byte-for-byte (refuse-on-drift at discover, plan and validate,
with a committed reference value), keep the digest identity G1 hands downstream, and do not lose G3. G2 is
gated_merge's job and must not get weaker. G2' is a policy question (§5, Q1). It is not a pin property.

## 2. Options

### (d) Derive pins at CI time; commit none for internal components
- Conflict behaviour: the conflict surface is gone. Nothing derived is committed.
- Guarantee: **G1 is lost unless the reference is replaced.** If nothing is committed, the run-time check
  compares the tree with itself, which is a tautology. The only honest replacement is to bind to git: at
  discover, compare each closure file's blob hash with `git ls-tree HEAD` and record HEAD in receipts. That is
  stronger in principle. In practice it puts git in the engine's trust path, and a root system-scope run on a
  checkout owned by another user hits `safe.directory` "dubious ownership" refusals. Reading pack objects in
  Python instead would be a new parser in the trust path. The identity survives (computed), but the
  `git log -S` audit link is lost.
- Ratified-text cost: ORG-080's contract fields (`contract_digest` is listed as a contract field, "verification
  at plan ... written != recomputed is a refusal") and ORG-081 D-9 (the row "holds `contract.digest`") would
  both need amending. **Goal-level ADRs, so a D3 hard gate (the operator review).**
- Migration: contract schema, validate, repin, the engine's components and contract modules, receipts, and
  every fixture carrying the fields. External rows (the echo pin, T-6577) must stay committed, so the code
  ends up with two regimes.
- Failure modes: the git-binding replacement fails closed on ownership or packing quirks and wedges discover on
  live hosts, or it is skipped and G1 quietly disappears.
- G3: trivially solved, since there is no stale pin to land. This is (d)'s real strength.

### (d') Per-component pin files
- Conflict behaviour: **does not address the observed conflicts.** All the field collisions are same-component
  (§0), and cross-component rows already merge cleanly because git does not conflict on distant hunks. Moving
  pins into `pins/<id>.yaml` relocates the same-line collision without removing it.
- Guarantee: G1 unchanged. Moving the field out of the contract amends ORG-080's field list (D3 gate).
- Verdict: rejected on the evidence.

### (f) Drop the registry row's digest for internal rows (one pin location)
- For an internal row, the row digest is a second copy of the module's own `contract_digest`: same repo, same
  commit, no independent trust. Removing it takes systems.yaml out of the conflict set, but the component yaml
  still conflicts. That halves the files involved and removes none of the stops.
- It amends ORG-081 D-9 (D3 gate) and changes G1's chain: discover would trust the contract's self-declared
  digest.
- Verdict: not worth an ADR amendment on its own. Moot if (c') lands.

### (c) gated_merge auto-repin on a provably pin-only conflict, as refined to (c')
Orchestrator's open questions were what "provably pin-only" means and who reviews the result. Answer: make the
merge commit a **pure function of (approved head, main)** that anyone can recompute. Then no reviewer
judgment is needed beyond what gated_merge already accepts for any clean merge.

**Definition (mask-merge).** Let A be the approved sha, B the main tip, and O = merge-base(A, B).
1. Pin lines use the exact grammar `repin.py` already rewrites: `contract_digest`, `handlers_digest`,
   `invariant_list_digest` and `invariant_list_ref` in contract modules named by internal registry rows, plus
   the `contract.digest` line under an internal row's `module:` in `registry/systems.yaml`. Only the value
   token matching `sha256:<64 hex>` (or `<list-id>@sha256:<64 hex>`) is a pin. The key, the indentation and
   any comment are content. **External-row digests are never pins**: they are human-reviewed cross-repo pins.
2. mask(file) replaces each pin value with a fixed sentinel. The input is refused if the sentinel already
   appears anywhere in O, A or B.
3. **The conflict is pin-only iff** (i) `git merge-tree --write-tree B A` reports conflicts only in pin-bearing
   files, and (ii) for each of those files, the 3-way merge of mask(O), mask(A) and mask(B)
   (`git merge-file`) is clean.
4. The resolved commit M has parents (A, B). Every non-pin-bearing path equals git's clean merge. Every
   pin-bearing file equals the masked merge with the sentinels replaced by values that `repin` computes over
   M's tree, for **every** pinned component, not just the conflicted ones.
5. **Verifier V(M; A, B)** checks all of this from git objects:
   - M's parents are exactly (A, B);
   - M's tree, outside pin files, equals the clean merge;
   - mask(M's pin files) equals the masked merge;
   - `repin --check --repo-root <M's tree extracted with git archive>` exits 0;
   - no path in the change set has a mode change, type change (symlink) or rename on a pin-bearing file.

What this guarantees: the only bytes in M that no reviewer saw are (a) git's clean merge of non-pin bytes,
which is exactly what gated_merge squashes today for every clean PR, and (b) pin values that are a pure
function of (a). **A smuggled handler change cannot hide behind a pin-only claim.** Handler and helper `.py`
files are never masked, so any byte difference from the mechanical merge fails V, and pins are recomputed,
never taken from either side.

**Trust in the verifier itself.** V and repin must run from the merging seat's trusted main checkout, never
from the PR's tree, because a PR could rewrite the verifier. The pins over M must be computed by the oracle
M will run, so V refuses the auto path whenever O..A or O..B touches an oracle file:
- `engine/handlers_digest.py`
- `engine/invariant_digest.py`
- `registry/contract_digest.py`
- `registry/repin.py`
- `registry/load.py`
- `registry/schema.py`
- the new `registry/pin_merge.py`

In that case it falls back to a human merge-main and review. With that rule, main's oracle equals M's oracle.

**Who creates M.** Two variants:
- **(c'1) The author seat creates it.** It runs a new `python3 -m tools.germinate registry merge-main`
  (mask-merge, repin, commit M with parents (A, B), print the proof) and pushes. gated_merge gate (a) is
  widened: head == approved, **or** head is an M that V proves is a pin-only merge child of the approved sha.
  gated_merge stays read-only toward branches and only gains a verifier call. The reviewer round trip is gone;
  one command, one push and a CI run remain.
- **(c'2) gated_merge creates and pushes M itself.** This also removes the push and the CI-wait handoff, but it
  is a new write authority in a shared tool, and it pushes onto an approved branch.

Both need Recovery under D15. (c'1) is the smaller authority change.

**Closing the G3 hole (independent of conflicts).** Add a gate (c+) to gated_merge for pantheon-config: run
`repin --check` over the tree `git merge-tree --write-tree origin/main <head>` produces, extracted with
`git archive` and checked by main's code. A stale pin can then never land, conflict or not. It is cheap
(10 components, under a second) and catches the closure-growth case in §1.

- Ratified-text cost: none expected. Pins stay committed, D-9 and ORG-080 are untouched, and only gated_merge
  and the merging SOP change. Orchestrator to confirm; the SOP is hand-curated, so Orchestrator writes it.
- Migration: additive, in a new module. Nothing existing changes shape.
- Failure modes: (1) a mask-grammar gap lets a content change pass as a pin. Mitigation: mask only
  value tokens matched by `repin`'s own regexes, plus the mask-equality check in V. (2) The verifier runs from
  a PR tree. Mitigation: it runs from the seat's main checkout, and the oracle-touch rule applies. (3) main
  moves again between M and the merge. Mitigation: gate (c) re-runs, a fresh conflict means another bounded
  merge-main, and gate (c+) still catches staleness. (4) Composition bugs in auto-merged handler code go
  unreviewed. This is the deliberate G2' change, and Q1 decides it.

## 3. Lean: (c'1) plus gate (c+), with (d) explicitly not taken. Confidence: medium-high (about 0.7)

Why:
- It keeps G1 exactly: committed reference, refuse-on-drift, audit-greppable identity (P1, P4).
- It keeps G2 exactly, and adds a mechanical proof for the one new commit shape.
- It closes a G3 hole that exists today.
- It needs no amendment to the goal-level ORG-080/081 bundle (D3 respected; D1 spares the operator a review).
- For the canonical case, T-5944 on T-6076, it turns "merge main, repin, Opus merge-only review, resend"
  into one command and a CI run, with no reviewer.
- (d) buys a cleaner end state by spending G1 or adding git to the engine's trust path, which is a new
  dependency surface on live hosts.

**Counter-case (the strongest one for (d)).** Orchestrator's P1 instinct is that a value which is a pure function of
the tree should not be committed at all; automating around a self-inflicted conflict is policy-shaped code
compensating for a design choice. (c') adds about 300 LoC of merge logic to a shared gate, and the
correctness argument rests on a mask grammar staying in step with repin's grammar. A git-HEAD binding at
discover would give a *stronger* G1 (bytes == the merged commit's blobs, which is exactly what gated_merge
approved), would close G3 by construction, and would retire repin entirely.

If Recovery judges the root/`safe.directory` and pack-reading costs tractable, and the operator is willing to review an
ORG-080/081 amendment, (d) with git binding is the better long-term structure, and (c') becomes throwaway.
What would flip the lean: the D3 amendment cost turning out cheap, or a cheap trustworthy git-blob read in the
engine. Note that (c'1) and (d) are not exclusive: (c'1) can ship now and be deleted by a later (d).

## 4. Build plan for the lean (on Orchestrator's ruling)

Units, each gated `depends_on` at file time:

**U1, `tools/germinate/registry/pin_merge.py` plus the CLI. Germinate-owned; no D15.**
- `mask(text, grammar)`, `pin_bearing_paths(registry)`, `mask_merge(O, A, B) -> MergeResult | Refusal`,
  `verify(M, A, B, clone) -> Verdict`, and `registry merge-main` / `registry verify-pin-merge --approved A
  --head M`.
- Factor the pin-line regexes out of `repin.py` into a shared grammar (one source; repin's behaviour is
  unchanged and its tests stay green).
- Extract trees with `git archive` into a mkdtemp directory, removed with a guarded `shutil.rmtree` on that
  exact path.

**U2, gated_merge. Shared; Recovery D15.**
- Gate (a) widened to accept a V-proven pin-only child of `--approved-sha`.
- New gate (c+) runs `repin --check` over the merge-tree result (pantheon-config only).
- Merge-log entry carries `approved_sha`, `head_sha`, `pin_merge: {main_base, verdict}`.
- V and repin are invoked from the seat's main clone (`--clone`), never from the fetched PR tree.

**U3 (optional, after U2 has bedded in): (c'2) auto-create inside gated_merge.** Separate Recovery D15 ruling.

**SOP:** Orchestrator drafts the merging-an-agent-branch-pr delta (pin-only merge child needs no re-approval when V
passes). D2: draft only.

Brief-named tests (U1 / U2):
- `test_mask_merge_pin_only_conflict_resolves`: a replay of the T-5944/T-6076 shape (two pin-line collisions,
  a docstring hunk beside non-overlapping handler hunks) yields M with `repin --check` rc 0.
- `test_verify_refuses_smuggled_handler_byte`: M's handler differs from the mechanical merge by one byte, with
  pins recomputed to match. V refuses.
- `test_verify_refuses_content_on_pin_line`: M alters a pin line's key, indentation or comment. Mask-equality
  fails, and V refuses.
- `test_verify_refuses_stale_pin_taken_from_one_side`: M keeps A's pin. The repin check fails.
- `test_external_row_digest_is_not_masked`: a conflicting echo-row digest is not pin-only, so the merge is
  refused.
- `test_real_handler_conflict_not_pin_only`: both sides edit the same handler line. Refused.
- `test_oracle_file_touched_refuses_auto_path`: either side edits `handlers_digest.py` or `repin.py`. Refused.
- `test_sentinel_in_input_refused`, `test_pin_file_symlink_or_mode_change_refused`, `test_rename_refused`.
- `test_verify_uses_main_checkout_not_pr_tree`: a PR that edits `pin_merge.py` to always pass does not change
  the verdict.
- `test_gate_c_plus_catches_closure_growth_stale_pin`: the §1 G3 hole reproduced (A adds a helper import, B
  edits the helper; the clean merge has a stale pin). Gate (c+) refuses. This test first proves the hole is
  real.
- `test_gated_merge_head_is_verified_pin_child_passes_gate_a` and
  `test_gated_merge_head_unverified_child_refused`.
- `test_merge_log_records_pin_merge_provenance`.

Recovery D15 surface: gated_merge gate (a) semantics (an accepted head that is not the approved sha), the new gate
(c+), the verifier-from-main-checkout trust rule, and (for U3 only) gated_merge writing to approved branches.
No live seat substrate is touched; this is repo tooling.

Appetite: two implementer units (U1 about 300 LoC plus tests; U2 about 80 LoC plus tests), each with a reviewer
pass. U3 is deferred.

## 5. Questions for Orchestrator / Recovery

- **Q1 (Orchestrator).** Is same-component composition review (G2') a property we want? If **no** (lean): (c') drops
  it, matching the repo-wide baseline. If **yes**: make it an explicit gated_merge rule. Example: re-review
  only when O..A and O..B both changed non-pin bytes in one component's *handler closure*, which mask-merge can
  compute. Don't keep it as a side effect of pin collisions. Either way, T-5944's docstring-only case would no
  longer need a reviewer.
- **Q2 (Orchestrator).** (c'1) plus (c+) now, or go straight to (d) with git binding (ADR amendment, the operator review)?
- **Q3 (Recovery, D15).** Accept gate (a) widening to a V-proven child of the approved sha, and the new gate (c+)?
  Is the "verifier and oracle run from the seat's main checkout, auto path refused if an oracle file is
  touched" rule sufficient?
- **Q4 (Recovery, D15, later).** (c'2): may gated_merge push to an approved agent branch?
- **Q5 (Orchestrator).** Should the G3 hole get its own ticket now, independent of this ruling? Gate (c+) is useful
  under any option except (d).

## 6. As built (T-6837 build, 2026-11-17; U1 + U2; U3/(c'2) not built per Recovery Q4)

Rulings applied: Orchestrator Q1 (no composition review), Q2 ((c'1) + (c+); T1-T6), Recovery D15 W1-W6. Gate (c+) is T-6843's, reused unchanged.

**Modules (all in gated_merge.PIN_TRUST_BASE; the closure test pins the union of what `repin --check` and `verify-pin-merge` load, plus gated_merge.py):**
- `registry/pin_grammar.py`: the one pin-line grammar (repin binds it back under its old private names; repin behaviour unchanged) and the SENTINEL (a well-formed sha256 of a fixed label; its presence in any input is refused).
- `registry/pin_positions.py`: the closed (file, key path) list per INTERNAL pinned row: systems.yaml `contract.digest`; contract `component.contract_digest`, `component.handlers_digest`, and if declared `component.invariant_list_digest` and the sha256 tail of `legs.verify` / `emitter` `invariant_list_ref`. Masking is checked structurally: the set of masked spans must EQUAL the set of value spans of plain single-line scalar nodes at allowed paths (each holding the sentinel once); anchors, aliases, tags and merge keys are refused; contract seen positions == positions the parsed doc has; positions, files and rows identical across O, A, B, M; CR/BOM/tab/non-UTF-8 refused; duplicate row ids refused across all rows.
- `registry/pin_merge_git.py`: git-object plumbing (GIT_NO_REPLACE_OBJECTS=1 on every call).
- `registry/pin_merge.py`: V and the author-side builder. CLI: `registry verify-pin-merge --git-dir --approved --head --main` (one JSON verdict line; rc 0 verified / 1 refused / 2 error) and `registry merge-main [--main-ref] [--worktree]` (build, verify, then fast-forward; any refusal moves nothing; refuses on a HEAD that is already a pin child).

**V's check order:** shas/commit types -> parents exactly (A, B), B == --main -> trust base untouched on O..A and O..B -> pin files are 100644 blobs, only modified (no add/delete/rename/mode/type change) -> byte hygiene + positions (W1) -> build E (merge-tree B A for non-pin paths; masked merge-file for conflicted pin files; main's repin over E) -> verify M: M's commit bytes are exactly tree/parent A/parent B/author/committer headers plus the canonical message (byte-exact; author/committer lines well-formed with no NUL/CR; V compares M's author name and email to A's; it does not compare timestamps or the committer); THE gate is M^{tree} oid == the expected final tree written by `git write-tree` from E with recomputed pins (a malformed tree, duplicate entry or empty-tree entry cannot hash equal); the following per-path checks are diagnostics: tree == E outside pin files, mask(M) == mask(E) byte-exact, main's repin over M's own tree drift-free and byte-identical, each pin == V's computed value (W2).

**gated_merge (U2):** opt-in `--pin-merge-head M` (pantheon-config only; 64 if malformed or == approved). Gate (a) binds PR head == M; CI, merge-tree and the PUT `sha=` use M; A stays the approval record. New gate `pinchild` (after mergeable, before pins): verify_trust_base, then V from a `git archive <main_sha>` of exactly PIN_TRUST_BASE (-E -s -B); pass only on rc 0 + one JSON line + ok + verdict echoing A, M, main_sha, parents [A, main_sha]. Before the PUT: race_recheck + M's parents re-read. Merge log `pin_merge` record (kind verified-child, A, M, main, parents, pins old->new, verifier version + code_sha); LEDGER ` verified_child=<M>` only when pinchild passed (` pin_child_refused=<M>` otherwise). (c+) still grades merge-tree(main, M). gated_merge never writes a branch.

**Known limits / notes (not gaps):**
- The trust base is the whole repin import closure (~50 files incl. tools/ticket.py); per the rulings either side touching it refuses. On main ~2 merges/day touch it, so many pin-only cases will still fall back to the manual merge-main + re-review. Possible relaxation for Orchestrator/Recovery: refuse only on O..A (V already runs main's code).
- Refused input forms (by design, fail-safe): quoted or flow-style pins, trailing comments on pin lines, anchors/aliases/tags in pin files, component add/remove or first pinning in either side (positions must be identical across O/A/B/M). These fall back to the manual path.
- `.gitattributes` export-ignore/export-subst on pin files can make E vs M extraction differ; that fails closed (a refusal), a liveness note only. Replace refs in the gate clone are neutralised by GIT_NO_REPLACE_OBJECTS.
- The gate set gained `pinchild` (additive; "n/a" without the flag).
- `merge-main` refuses when HEAD is already a pin child (detected by V over HEAD's own parents), with a message to reset to the reviewer-approved sha (normally HEAD^1). An approved head that is an ordinary merge of main still works. If the detection V errors, merge-main proceeds, and the child it builds is still verified; gated_merge then requires parents == [approved A, main] exactly, so a nested child never merges against the reviewer-approved sha.
- LEDGER `verified_child=<M>` means "V verified M at gate pinchild", not "merged"; the `outcome` field on the same line carries the merge result.
- Reviews: Opus adversarial U1 round REBOUND (balanced-carrier sentinel smuggle; fixed by the span check), final whole-arc Opus APPROVE at 35e13a1469, delta Opus APPROVE at c90096040b. Recovery D15 and Fable review happen at MR via Orchestrator.
- Fable review (PR #2098 at b394d13a2c) REBOUND, fixed in 3659553abe: (F1/F2) the gate became tree-OID equality, closing duplicate-entry and empty-tree-entry forgeries that an ls-tree dict comparison could not see; (F3a) V checks M's commit headers and canonical message byte-exact; (F3b) on the pin-child path gated_merge pins the squash commit_title (PR title + " (#N)") and a deterministic commit_message naming A, M and main, so M's message never reaches main.
- Cost (measured, load ~12, one core): one verify() is ~10-12s CPU (112 YAML parses, ~5.7s of it parsing; the rest repin and git). A per-call parse memo cut verify CPU only ~20% and was reverted (d445cadc0f). Under heavy contention V's wall time can approach gated_merge's PIN_TIMEOUT=300; that is a scheduling item (timeout or priority), and the real speed lever is a C-parser loader for load.py (a separate ORG-080-touching ticket).
- Fable delta round 2 (bc9676cbd1): amended F3a ruling (Orchestrator): "V compares M's author name and email to A's; it does not compare timestamps or the committer." merge-main builds M with A's author name/email (author date = now). Author/committer lines may not contain NUL or CR. Forged-object tests use canonical commit bytes and per-layer needles; mutation runs show each layer (tree-oid gate, duplicate-entry check, commit-bytes check, author check) has tests that fail when only it is removed.
