# Writing corrections and supersede trails

**Status:** Drafted 2026-11-23 by Orchestrator (HO) for T-6484; awaiting the operator ratification.
**Scope:** Fleet-wide writing convention for factual corrections and changed conclusions in Pantheon knowledge artifacts.
**Origin:** The operator TG 4184 (2026-10-07): “you don't need to mark lines as corrected, you just need to correct them.”

## Procedure

1. **Fix factual lines in place.** When a living document contains an incorrect fact, path, name, date, status, or command, edit the line to the verified value. Do not add inline `Correction (...)`, `Corrected:`, or similar markers. The commit, ticket, and normal history carry the audit trail; the document should present the current fact plainly.
2. **Preserve historical reversals.** If the artifact is an ORG-012 historical-tier item (rulebook, ADR, SOP, lesson, bug, or incident) and its *conclusion* is overturned rather than merely fact-corrected, retain the artifact and add the required plain `Superseded:` or `Retracted:` pointer. Do not rewrite history to make the old conclusion disappear.
3. **Separate the cases.** A status note explaining why a factual line changed is not itself a supersede trail. Remove stale explanatory parentheticals when the underlying line is corrected. Keep a supersede/retract pointer only when a reader must know that the prior conclusion no longer governs.
4. **Verify before committing.** Check the owning source and current policy/ADR, make the smallest in-place edit, and run the relevant link/format checks. Cite the ticket or source in the commit and transition log, not as correction prose embedded in the living sentence.

## Examples

- **In place:** a withdrawn policy name in an ADR's explanatory sentence is removed or replaced with the current source; no `Correction (Recovery)` label is added.
- **Historical conclusion:** a lesson found false is retained with `Retracted: <reason>`; an ADR or SOP replaced by a later artifact gets `Superseded by <id>`.
- **Not allowed:** leaving the old factual claim in the main sentence and appending a correction marker that makes readers reconcile two versions.

## Boundaries

This convention does not weaken ORG-012's append-only historical discipline. It distinguishes factual maintenance of a living sentence from an overturned conclusion that needs a visible historical pointer. When uncertain, preserve the pointer and route the classification through the owning artifact's review.

## Re-evaluate when

Re-evaluate when the repository gains a structural correction-history renderer or when ORG-012 changes its historical-tier rules.
