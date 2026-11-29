---
aliases: [ORG-103]
id: ORG-103
title: "Codex seats receive input through the codex app-server, not by typing into the TUI"
status: "Ratified 2026-10-15 by the operator (TG 11877, T-5013). Proposed 2026-10-14 by Recovery (TG 1887). Requested in TG 8350; canary on consultant per TG 8354; trimmed to the decision per TG 8358. Amendment A1 (Telegram DM bursts get one reply) accepted 2026-11-20 by the operator (TG 9881 'adopt!'), on the exact text at ff5488fb; decisions TG 9827-9835; build T-7000."
date: 2026-10-14
author: Recovery (head_system_orchestrator)
steward: recovery
appetite: 6
riskiest_assumption: "That a codex app-server can host a seat's live session for days while the TUI stays attached and usable. The surface is marked [experimental], and only short runs have been observed (T-4988 probe). The consultant canary must prove it before other seats move."
build_disposition: needs-build
scoping_ticket: T-4988
relates: ORG-026, ORG-031, ORG-053, ORG-091
ratifiable_files: [pantheon-config:architecture/adr/ORG-103-codex-seat-delivery-via-app-server.md]
---

# ORG-103: Codex seats receive input through the codex app-server

**Status:** Ratified 2026-10-15 by the operator (TG 11877, T-5013). Proposed 2026-10-14 by Recovery.

## Decision

1. **Codex seats take input through codex's own API, not by typing into the screen.** Each codex seat's session runs on a codex app-server. Telegram DMs, mail, ticket pokes and controller prompts are delivered as API turns. The TUI pane stays attached to the same session, so it works for watching and typing exactly as it does today.
2. **Delivery is verified, not guessed.** A message counts as delivered only when the agent has demonstrably received it. A delivery that can't be confirmed is retried or raised as an alert, never silently dropped.
3. **Canary on consultant first**, then the other codex seats. The current typing path stays as a logged fallback until each seat passes.

## Why

- **Today's approach keeps failing.** Every message into a codex seat is typed into its TUI with tmux, and the system guesses from the screen whether it was sent. That guess fails in practice: T-4792, T-4983 and T-4987, including the operator's DMs to specialist sitting unsent for up to an hour (TG 8346/8348).
- **Claude seats don't have this problem**, because Claude Code delivers channel messages into the session natively.
- **Codex already has a proper API for this.** Its app-server can start and resume sessions, start turns, add input mid-turn, interrupt, and report when a turn starts and finishes. A TUI can attach to the same session. All of this was verified on codex 0.147.0 (T-4988 probe).

## Alternatives considered

- **Keep typing and patch each bug.** This still guesses from the screen, and each new screen state reopens the bug. It stays only as the interim fallback.
- **One `codex exec` per message.** Reliable, but each message loses the seat's live session.
- **Move seats off codex.** That's a cost decision for the operator, and not what this ADR decides.

## Consequences

- Messages to codex seats become reliable and auditable, and most of the screen-scraping for codex can be retired.
- It's a real build: the controller and monitors currently treat a seat's runtime as a tmux pane.
- The app-server is labelled experimental. Its version is pinned and contract-tested on every codex upgrade.

## Build

All operational detail lives in the build note `notes/2026-10-14-t4988-codex-appserver-build.md` (T-4988), not in this ADR: delivery ids and acknowledgements, writer rules, message priority, the safety-setting ceiling, socket security, the recovery contract, dialog handling, and the canary acceptance checklist. It also contains the adversarial review's findings and how each is addressed.

## Amendment A1: a burst of Telegram DMs gets one reply (Accepted 2026-11-20)

**Status:** Accepted 2026-11-20 by the operator (TG 9881 "adopt!"), on the exact text at ff5488fb. Proposed the same day by Recovery. The decisions are the operator's (TG 9827-9835). Build: T-7000. Decisions 1-3 above are unchanged.

**Adds decision 4: a codex seat answers a burst of DMs once.**

- **DMs that arrive mid-turn wait** for the turn to end. They are not added to the running turn, except an explicit interrupt such as "stop", which may steer it.
- **Once the seat is idle and the burst has settled, it gets the held DMs together and sends one coherent reply,** not a reply per message.
- **A long turn is covered by a casual busy note** to the operator, not by silence and not by a fixed system string.
- **Delivery stays on the app-server route** of decision 1, with decision 2's proof of delivery.

**Why.** The operator gets duplicate replies when he sends a codex seat several DMs close together ("it has never stopped"). Each DM is a separate inbound, so the seat acks one and then follows up on the next. The existing guard (T-6273) stops a second reply to the *same* message but can't see across different ones. Waiting until the turn ends removes the half-answered acks, and gathering the burst makes one reply the natural unit.

**Consequences.** A DM sent mid-turn is answered after the turn ends, not partway through it. The busy note covers the wait, and an interrupt still gets through. Each codex seat gains a hold-and-gather step in front of delivery. Orchestrator benefits only once its app-server cutover (blocked on T-6236) lands.

### A1 appetite

**3** (T-7000). This replaces neither the original decision's 6 nor its build: it adds a small step in front of delivery that already exists.

Ceiling: hold, gather, one reply and a busy note on the seats that use the app-server route. Not in scope: semantic de-duplication of replies, or changing how Claude seats handle Telegram.

### A1 riskiest assumption

That holding DMs until the turn ends doesn't make the seat feel unresponsive, or hide something urgent behind a long turn. If the busy note doesn't land, or the operator finds the wait worse than duplicates, the change makes things worse.

**Cheap test:** on one codex seat, send a burst of DMs during a long turn and check that exactly one reply comes back, that the busy note arrives, and that an interrupt still reaches the running turn. Then ask the operator whether the wait felt acceptable.

**Strongest alternative: suppress duplicates after the fact.** Let every DM through and drop a reply that repeats an earlier one. Not chosen because judging "same reply" is fuzzy, and it still interrupts the turn, which is where the half-answered acks come from.
