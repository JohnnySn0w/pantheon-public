---
aliases: [ORG-111]
id: ORG-111
title: "Immutable harness release authority and bounded seat adoption"
status: "Proposed 2026-11-23 by Orchestrator (head_engineering_orchestrator); pending the operator ratification."
date: 2026-11-23
author: Orchestrator (head_engineering_orchestrator)
steward: orchestrator
appetite: 5
riskiest_assumption: "That every installed production entrypoint supplied by pantheon-config can execute entirely from one frozen, measured release while reading mutable instance and seat state only through explicit external seams."
build_disposition: needs-build
scoping_ticket: T-6442
relates: [ORG-068, ORG-080, ORG-081, ORG-084, ORG-089, ORG-091]
registers_components: []
ratifiable_files: [pantheon-config:architecture/adr/ORG-111-immutable-harness-release-authority.md]
elements:
  - {id: E0, text: "ADR as a whole: Immutable harness release authority and bounded seat adoption — whole-document element for build and ratify tickets (ORG-065 pass-2 policy, T-3205; T-6604)"}
---

# ORG-111: Immutable harness release authority and bounded seat adoption

**Status:** Proposed 2026-11-23 by Orchestrator — pending the operator ratification.

## Context

Pantheon's mutable `pantheon-config` checkout currently serves three incompatible
purposes at once: it is an authoring tree for tickets and ledger records, the
import and script root for long-lived controllers and recurring one-shots, and
the deployment channel advanced by each seat's inbox consumer. A pull can
therefore change later invocations while an already-running controller retains
older imported code. The fleet has source hashes, dirty-tree checks, equivalence
rules and drift records to detect parts of that mixed-revision state, but no
deployment boundary that prevents it.

[[ORG-091]] made `pantheon-config/harness/` the canonical source topology.
[[ORG-080]] and [[ORG-081]] define the lifecycle composer and system registry.
They do not make a mutable clone a safe executable release or define when a seat
adopts new harness bytes. This ADR adds that missing authority boundary without
changing those owners.

## Decision

### 1. Executable authority is an immutable harness release

Every installed seat production entrypoint whose executable code is supplied by
`pantheon-config` runs that code from an immutable, versioned and content-bound
release. The mutable checkout remains the source for authoring, review, fetch
and release construction; it is not an executable import root or runtime script
root. An excluded entrypoint must have its own explicit lifecycle and release
authority and must not import code governed by this release.

A release identity covers the complete executable closure used by every
governed production entrypoint, the applicable instance-manifest identity, and
the selected native runtime CLI identity. A release may bind provider-specific
executable forms without requiring Claude, Codex and Hermes to use one
packaging mechanism.

For the lifetime of an adopted release, each native runtime launch resolves to
an immutable CLI object matching the bound identity. A mutable alias may be
consulted while constructing or adopting a release, but it is never an
unverified launch target; an identity mismatch refuses adoption or launch.

Instance authoring authority, credentials by reference, mailboxes, transcripts,
mutable seat state and operational receipts remain outside the immutable
release. Runtime configuration is consumed through the manifest identity bound
at adoption; later checkout movement cannot silently substitute another
manifest. The selected projection is execution evidence, not a second authoring
authority. Secret values and mutable user data are never copied into it.

### 2. Construction, installation and adoption are separate acts

Building or staging a release does not change a running seat. A seat adopts a
release only through an explicit lifecycle transition admitted by the existing
[[ORG-080]] lifecycle plan and gate authority. Release manifests and receipts
are evidence, never authorization. Each production invocation uses one selected
release for its whole lifetime; advancing a checkout or staging another release
cannot change its imports or scripts mid-run.

Adoption must preserve a complete old-or-new boundary across every governed
production entrypoint. No governed entrypoints may observe incompatible release
generations during a transition.

### 3. Adoption is canaryable and rollbackable

A candidate admitted through the existing lifecycle plan and gate authority can
be adopted by one seat before broader rollout. Adoption retains a proven prior
release and enough durable evidence to restore it without reconstructing bytes
from the mutable checkout.

The adoption plan must preserve backward-compatible external state or carry a
receipt-owned inverse or explicitly authorized compensation that lets the prior
release resume and pass readiness. If it cannot prove that recovery property,
adoption refuses and makes no rollback claim.

Failure to construct, verify, install or adopt a candidate release leaves the
currently proven release authoritative. Uncertain transition state fails closed
for further rollout and is surfaced for reconciliation; it is not represented
as a successful upgrade.

### 4. Fleet currency means bounded adoption, not pull-as-deploy

Pantheon still requires seats to converge on candidates admitted through the
existing lifecycle authority within a bounded operational window. Currency is
measured against the release a seat has adopted, not the commit currently
checked out in its authoring clone.

Detection and a maximum-staleness backstop may request adoption, but they do not
authorize unreviewed bytes or bypass the adoption boundary. Routine source pulls
may continue for authoring and release construction without silently deploying
the result.

### 5. Existing lifecycle and source authorities remain intact

[[ORG-080]] and [[ORG-081]] remain authoritative for lifecycle composition and
registry evidence. [[ORG-091]] remains authoritative for canonical harness
source layout. This ADR neither adopts nor ratifies [[ORG-084]]'s pending
refresh; any derived runtime-contract trace remains read-only and cannot select
or authorize a release. This ADR adds release authority and adoption semantics;
it does not create a parallel installer, registry, package manager or
configuration source.

The build should reuse the existing pinned-source archive, release-root,
receipt, rollback, PersonaInstaller and Germination Engine seams where they
satisfy this decision.

## Appetite

**5/10.** The structural fault is fleet-wide and repeatedly produces recovery
work, but the solution should be a narrow release and adoption layer over the
existing lifecycle substrate. A general package manager, a second fleet
registry, or a rewrite of Germination exceeds this appetite and requires a new
decision.

## Riskiest assumption

The riskiest assumption is that every installed production entrypoint supplied
by `pantheon-config` can execute wholly from one frozen release while reading
mutable instance configuration and seat state only through explicit external
seams. Hidden repository-relative imports, helpers or data reads could make a
declared closure incomplete.

The cheapest falsifier is a disposable-root experiment: run a controller path
and a representative one-shot from release A, advance or alter the source
checkout, and prove their loaded bytes and release identity remain A; then
adopt release B and restore A through the same selection and receipt boundary.
If that cannot be achieved without copying mutable instance data into releases
or broadening the system into a package manager, this design must return for
re-decision.

## Consequences

**Positive:**

- A reviewed commit no longer reaches every seat merely because a consumer
  pulled the mutable checkout.
- Controller and one-shot provenance becomes one release identity instead of a
  best-effort comparison of selected files.
- Canary rollout and rollback become ordinary lifecycle operations rather than
  emergency git manipulation.
- Ticket and ledger work can continue in a mutable clone without making a dead
  seat unrecoverable or changing running code.

**Negative:**

- Releases must be built, retained, verified and garbage-collected.
- Seats may intentionally lag the newest source commit while a release is under
  review or while adoption is blocked.
- Existing unit paths and compensating provenance machinery need a staged
  migration rather than an in-place switch.

**Limits:**

- This ADR does not choose archive formats, directories, receipt fields,
  retention counts, restart cadence or exact systemd wiring.
- It does not authorize a live fleet migration or the retirement of provenance
  checks before replacement evidence exists.
- It does not make native provider binaries identical; it requires their
  selected identity to be bound and auditable.

## Alternatives considered

### Keep the mutable checkout and improve drift detection

Rejected. More hashes and equivalence rules can diagnose mixed revisions but do
not prevent a pull from changing later invocations while a controller keeps old
imports.

### Restart every controller after each pull

Rejected. This bounds some staleness but still treats unreviewed checkout
movement as deployment, cannot make lazy imports atomic, and gives rollback no
immutable prior artifact.

### Package every provider and all mutable state into one release

Rejected. It would collapse configuration, credential and user-data authorities
into the deployment artifact and impose one packaging design on heterogeneous
runtime providers.

## Build disposition

`needs-build`; T-6442 is the scoping ticket. Build mechanics and the existing
ticket map are in
[`notes/2026-11-23-org111-immutable-harness-release-build-detail.md`](../../notes/2026-11-23-org111-immutable-harness-release-build-detail.md).
No build or fleet migration is authorized until this ADR is ratified and the
build layers are separately admitted.

## DECISIONS

- **P1 / P3 / D4:** executable truth comes from one immutable release identity,
  not the incidental state of a mutable checkout.
- **D3 / D6:** separate staging from explicit adoption, preserve a canary and a
  proven prior release, and fail closed on uncertain transition state.
- **P7 / D10:** extend existing archive, receipt, rollback, installer and
  lifecycle seams before adding substrate.
