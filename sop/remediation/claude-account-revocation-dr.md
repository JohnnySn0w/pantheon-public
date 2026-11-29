# Claude account-revocation disaster recovery

**Status:** Ratified by the operator 2026-11-19 (TG 9775, "I am pretty certain those are all cleared", in reply to the T-6874 numbered list in TG 9774; no earlier ratification record exists, see T-6487), recorded on T-6966. Prior status, kept for the audit chain: Draft, NOT ratified. It pre-authorizes an automatic failover to the Codex runtime. Origin: T-5791 (c8d19f1deb, 2026-11-01); the operator was forewarned of the drill (TG 9153), but no ratification of this SOP is on record (searched for T-6487, 2026-11-12). Submitted to the operator individually under T-6487 (closed; the flip lived only in TG 9416 replies).

**T-6486 amendment status:** The sticky `authentication_loss` recovery/return amendment is ratified by the operator (TG 9510, final workflow; TG 9517, "Make it so"). This does not ratify the unrelated automatic-failover remainder of this draft SOP.

Use this path only for corroborated provider authentication loss: a
line-anchored provider banner (`API Error: 401 ... Invalid authentication
credentials`, `Please run /login`, or an explicit account/organization
suspended/revoked/disabled banner) in the pane's active region, i.e. its last
lines, never scrollback. At launch, two consecutive post-start samples must
carry it. Mid-session, the second hit must be a NEW banner line (a fresh
failed turn); a static pane never escalates. A usage limit remains a
subscription-cap; a launch timeout remains transient.

The runtime controller records `authentication_loss` with no expiry. It does
not retry Claude until an operator completes the OAuth recovery procedure and
explicitly clears that runtime's cooldown. It preserves the existing handoff,
mailbox, and controller state and selects the next viable runtime in manifest
order. The code does not require that runtime to be Codex. On today's
manifests the next viable runtime is the declared Codex fallback; confirm
that for the seat before a drill.

Receiver transfer uses the existing runtime-controller handoff: stop/prove the
Claude receiver absent, start/prove the Codex receiver present, and reject a
second poller. Do not start a receiver manually. Orchestrator retains dispatch
authority; Consultant and Watchman remain the out-of-band operator paths if the
shared provider is unavailable.

## Recovery and return

Follow `sop/remediation/agent-oauth-relogin.md`: the claiming system orchestrator
liaises with the operator and uses HC's existing runtime-swap mechanism to place the
affected seat into Claude for `/login`; HC owns swap exclusivity and rollback.
Never create, copy, reveal, or revoke credentials. Inform and coordinate with
the affected seat; it cooperates but does not own or drive recovery, and no
parallel login launcher is introduced. After the successful login, replacement
credential, and operator-channel delivery are all independently verified, clear
the `authentication_loss` marker with
`tools/harness.py --operator <you> <seat> clear-cooldown claude/<profile> --reason ...`
(it resets the untimed failure class exactly like `runtime_blocked`).
The controller's ordinary fallback-return path then restores Claude. Verify
mailbox continuity, dispatch, and
`tools/verify_startup.sh --agent <seat> --no-dewedge` (rc 0).

## Rehearsal

First use a temporary state root and captured pane fixtures to prove two-hit
classification, permanent exclusion, Codex selection, and single-receiver
handoff. A supervised live drill may inject only the classification outcome;
it must not alter credentials. Stage the cooldown-clear rollback before the
drill and retain the four evidence classes above.
