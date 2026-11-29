---
aliases: [ORG-109]
id: ORG-109
title: "Continuation promotion gate — cheap capture is not execution authority"
status: "Ratified 2026-11-12 by the operator via Telegram 2385, after the exact amended surface was summarized in Telegram 2384."
date: 2026-11-10
author: Consultant
steward: orchestrator
supersedes: none
relates: ORG-089, ORG-021, ORG-065, ORG-034, D1, P1, P7
build_disposition: needs-build
scoping_ticket: T-6508
registers_components: []
appetite: 5
elements:
  - {id: E0, text: "ADR as a whole: Continuation promotion gate — whole-document element for build/ratify tickets (ORG-065 pass-2 policy, T-3205; T-6604)"}
---

# ORG-109 — Continuation promotion gate: cheap capture is not execution authority

**Status:** **RATIFIED** 2026-11-12 by the operator via Telegram 2385, after the exact
amended surface was summarized in Telegram 2384. The operator identified the
motivating tendency in Telegram 2320–2329 and refined the decision rule in
Telegram 2335–2341: normal promotion
should use cross-model challenge and explicit heuristics to weigh a Pareto set,
not require routine human approval. He further directed in Telegram 2362–2366
that unresolved cases must not create a larger notification queue and that the
rule must be foregrounded in every agent session. His Telegram 2374 amendment
set the Opus- or Astra-class-or-higher challenger floor and automatic invocation
through the shared admission path; the exact amended bytes landed before his
ratification.

**Related:** [[ORG-089]] (viability pass, appetite and dropped bets), [[ORG-021]]
(three ticket directories and frontmatter substates), [[ORG-065]] (typed lineage),
[[ORG-034]] (intent-first justification), D1 (operator bandwidth), P1
(structural enforcement) and P7 (cheap capture).

## Appetite

**Score: 5/10** (value 5 / strategic alignment 5 / reversibility 6, average 5).
The decision is worth recording because agent-generated follow-ups can turn one
useful observation into an unbounded program before the existing appetite
breaker fires. It is not worth another planning role, another scoring engine,
or a second portfolio system.

The ceiling is one ADR, one linked mechanism note, one ratification surface and,
only after ratification, one scoped build plan that reuses the ticket system's
existing lineage, appetite, substate and transition surfaces. If implementation
requires a new service, standing role, scalar value engine or parallel work
registry, the design has exceeded its appetite and must return for re-decision.

## Riskiest assumption

**That a bounded cross-model challenge can reproduce enough of a human's
multi-value judgment to stop weak continuation without disguising correlated
model output or a hidden scalar as independent wisdom.** The cheap test is to
shadow-adjudicate the first ten agent-generated expansions after ratification:
record the preserved Pareto set; whether the disposition was automatic,
deferred or explicitly overridden; and a later human comparison. If the gate
routinely hides trade-offs, invents false
independence, defers everything, or disagrees materially with the human
comparison, narrow or retire it rather than automate the ritual.

## Context

Pantheon already has two useful controls. ORG-089 requires an appetite and a
strong alternative when shaping bets, and its circuit breaker can force a
re-decision after calibrated spend overrun. ORG-021 gives that re-decision a
structural ticket substate. Those controls answer whether one named bet has
overrun its allowance.

They do not answer a different question: whether a cheap observation or a small
ticket still earns authority to become a larger executable arc after it creates
children, prerequisites, review rounds, new components or scarce-resource work.
Filing is intentionally cheap under P7, so file-time rigor cannot carry that
burden. The missing boundary is between **capturing work** and **authorizing its
continuation into execution**.

The motivating case was T-2955 → T-6089 → T-6499. A non-enforcing baseline
generated a substantial orchestration helper, a production adapter extension,
multiple review rounds and a long serialized runner campaign despite no current
decision waiting on the measurement. A manual whole-arc review stopped both
follow-ups. This ADR generalizes that boundary; it does not reopen that chain.

## Decision

### 1. Cheap capture and execution authority are separate

Agents may continue to file observations and follow-ups cheaply. Filing records
the idea, its provenance and its relationship to an arc; it does not by itself
authorize claiming, dispatching or building agent-generated expansion.

An agent-generated follow-up must cross a **continuation promotion gate** before
its first executable transition. The gate re-decides the expanded arc, not just
the leaf ticket. A directly requested the operator action or a mandatory obligation
already authorized by a ratified artifact does not need a redundant promotion
for its stated scope. Any agent-added scope beyond that authority does.

### 2. Promotion uses a whole-arc, cross-model Pareto judgment

Promotion records a durable continuation receipt for the relevant parent arc.
The receipt binds a proposer and a qualifying, materially distinct cross-model
challenger to the same frozen decision object and canonical whole-lineage
evidence. That evidence includes open and terminal descendants, appetite
distribution, observed spend signals, review rebounds, dependencies, touched
components, scarce or heavy execution, and the authority carried by the root.

The proposer must state the available continuations, including a genuine stop or
defer option, and preserve their trade-offs across at least decision usefulness,
strategic fit, reversibility, resource cost, risk and opportunity cost. Appetite
and those dimensions remain ordinal or partially ordered evidence. They are
**never summed, weighted into a total, or turned into a hidden ranking**.

The challenger must be provisioned at no lower than Opus- or Astra-class
reasoning capability, or a documented successor or equivalent that is at least
as capable for this judgment. It independently looks for missing alternatives
or dimensions, unsupported evidence, invalid options and incorrect dominance
claims. Capability does not substitute for independence: a same-model or
shared-context restatement by the proposer does not qualify as independent
challenge.

Automatic continuation is permitted only when deterministic constraints and
explicit noncompensatory and robustness tests leave exactly one robust survivor,
and the qualifying challenger assents without an unresolved evidence dispute.
Multiple non-dominated survivors, ambiguity, disagreement or an unavailable
qualifying challenge default to **defer without human notification**. The
mechanism may narrow a Pareto set; it must not invent a scalar tie-breaker to
make incomparable values look settled or turn uncertainty into an approval
queue.

### 3. Promotion authority is bound to the graph that earned it

The receipt identifies the lineage snapshot and scope on which the judgment was
made. A new descendant, a material scope expansion, a new component, a new
dependency surface or work beyond the recorded ceiling makes that authority
stale.

Staleness does not delete the newly captured observation. It prevents the next
executable transition until the arc is promoted again against its new shape.
This ADR does not claim that ticketing can interrupt a worker in the middle of a
turn; the enforceable boundary is the next claim, dispatch, build or equivalent
admission point.

### 4. Executable entrances fail closed; capture fails open

Every supported entrance from recorded work into execution must require a
current continuation receipt when the work is in scope. Missing, stale,
malformed or lineage-mismatched authority refuses that executable transition
with a clear reason. Filing and reading remain available.

When an in-scope entrance lacks current authority, the shared admission path
must automatically request the qualifying challenge against the frozen arc
evidence. Agent memory, a manual worker ping or a human notification is not the
invocation mechanism. The attempted transition remains refused until a valid
receipt returns; an unavailable or unqualified challenger silently defers the
work.

The present ticket substrate does not yet provide this invariant uniformly. In
particular, the current manual claim path does not enforce every existing
appetite-overrun condition. That is a requirement/design-line tension with
disposition **push-to-code / implementation-deferred**, not a claim that the
current system already satisfies this ADR.

### 5. Human overrides are explicit, durable and exceptional

An unresolved automatic judgment does not itself create a human ask. It records
a deferred disposition and remains non-executable. Human review occurs only
when an authorized owner explicitly requests an override or asks to proceed with
an unusually high-impact expansion; those requests should use the existing
review cadence rather than immediate notification by default.

The operator or an explicitly authorized human delegate may grant that bounded
exception. The record preserves the pre-override alternatives, evidence and
challenge, plus who decided, the bounded scope, the reason and what comparison
changed. It does not silently bless future descendants.

### 6. The design extends existing ticket architecture

The promotion gate uses ORG-021's frontmatter-substate direction, ORG-065's
lineage, ORG-089's appetite and re-decision concepts, and the existing ticket
transition/audit surfaces. It creates no fourth ticket directory and no standing
role, service or scalar value scorer.

The capture-versus-execution boundary and silent-defer default are standing
agent orientation, loaded at session start for every Pantheon agent. Focused
guidance must also appear when an agent considers claiming, dispatching or
materially expanding generated work. Orientation supports the invariant;
mechanical admission checks remain authoritative.

The build-tier state model, receipt identity, graph binding, concurrency rules,
transition inventory and presentation behavior are relocated to
[`notes/2026-11-10-continuation-promotion-gate-mechanism.md`](../../notes/2026-11-10-continuation-promotion-gate-mechanism.md).
That note is implementation guidance, not part of the ratifiable decision.

## Consequences

**Positive:**

- Cheap observations remain cheap, while execution gains an explicit value
  boundary.
- Parent-arc expansion becomes visible before more machinery is built.
- Bounded cross-model challenge can authorize a clear survivor without making
  the operator the routine approval queue.
- Sunk effort no longer serves as implicit authority to continue.
- A stop decision is first-class evidence rather than an embarrassing failure.

**Negative:**

- Agent-generated work has one more admission decision before execution.
- A qualifying challenger consumes model capacity, and silent deferral may leave
  worthwhile but incomparable work parked until someone explicitly reopens it.
- Lineage and scope must be good enough to bind a receipt; malformed graphs will
  block execution until corrected.
- Some already-open work will need a migration rule when implementation lands.

**Limits:**

- This does not rank the global portfolio, choose product goals, or replace the
  weekly reconciliation process.
- This does not convert ordinal appetite into arithmetic spend.
- This does not interrupt already-running turns.
- This does not claim that two correlated model calls constitute independent
  judgment or that a Pareto frontier always contains one winner.

## Alternatives considered

### A. Keep only ORG-089's appetite-overrun breaker

This is the strongest alternative because it already provides re-earn and drop
verbs without a new decision surface. Rejected: it acts on one ticket after
calibrated overrun, while the observed failure is pre-execution arc expansion
across multiple individually-plausible tickets. It also remains generate-only
until calibration and explicitly does not solve focus or prioritization.

### B. Make ticket filing expensive

Rejected: this would suppress useful observations and violate P7's cost
asymmetry. Capture is not the harmful act; uncontrolled promotion is.

### C. Compute an aggregate value or risk score

Rejected: appetite is ordinal, context matters, and a formula would create a
false authority that can be gamed by ticket splitting. Partial-order comparison,
explicit vetoes and preserved incomparability are the intended division.

### D. Advisory-only review

Rejected: the motivating failure is continuation bias. A reminder read by the
same actor while continuing is weaker than an admission boundary.

### E. Require a human for every continuation

Rejected: it preserves human judgment by turning the operator into a routine approval
queue. A materially distinct model challenge with explicit, inspectable
heuristics can resolve the clear cases; unresolved cases defer silently. Humans
see only explicit override requests or requests to proceed with unusually
high-impact expansion.

## Re-evaluate when

- The first ten adjudicated expansions—including promoted, deferred, stopped or
  explicitly overridden outcomes—have been observed: if the gate changes no
  decision, catches no scope growth, or disagrees materially with shadow human
  adjudication, narrow or retire it.
- Agents routinely split work to avoid material-expansion detection: strengthen
  the lineage/scope identity rather than add scoring.
- Challenger identity or context is routinely correlated with the proposer:
  strengthen qualification rather than add more same-family votes.
- Most cases preserve multiple incomparable survivors or exhaust the bounded
  challenge loop: revisit the heuristics rather than widen human review load.
- The gate blocks direct operator asks or already-authorized obligations without
  agent-added scope: the exemption boundary is too narrow.
- A required executable entrance cannot enforce the receipt without a new
  service or role: return to the appetite decision before adding machinery.

## DECISIONS

- **D-A — Separate capture from execution authority.** Intent: preserve cheap
  observation while preventing cheap filing from silently authorizing an arc.
  Justified-via P1, P7, D1 and ORG-089.
- **D-B — Judge the whole arc through a cross-model Pareto comparison, never a
  summed appetite or value score.** Intent: expose cumulative scope and preserve
  genuine trade-offs while allowing a materially distinct, Opus- or Astra-class
  or higher challenger to catch missing options, evidence and dominance errors.
  Justified-via P2, P3, P4, P6 and ORG-034.
- **D-C — Bind promotion to a lineage snapshot and stale it on expansion.**
  Intent: make authority no broader than the evidence that earned it.
  Justified-via P1, P3, P4 and ORG-065.
- **D-D — Fail closed at executable entrances and keep filing available.**
  Intent: place enforcement at the consequential boundary instead of taxing
  capture, and make that boundary automatically invoke the challenge rather
  than depend on agent memory or a human ping. Justified-via P1, P7, D1, D7 and
  ORG-021.
- **D-E — Authorize only a sole robust survivor with qualifying cross-model
  assent; silently defer unresolved cases.** Intent: approximate human
  multi-value judgment without mandatory human approval, same-actor self-review,
  a hidden scalar tie-breaker or a new the operator notification queue. Justified-via
  P1, P3, P4, P5, P6, D1 and D3.
- **D-F — Load the boundary as standing agent orientation and reinforce it at
  continuation decisions.** Intent: make the rule present in every session while
  keeping mechanical admission, not memory, as the authority. Justified-via P1,
  P4, D1 and D5.
