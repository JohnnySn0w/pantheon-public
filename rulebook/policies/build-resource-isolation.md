# Build resource isolation on the shared VPS

**Status:** Adopted 2026-11-24 by Orchestrator (HO) under msg-3733 principles-as-ratification (below-goal operating policy; it derives from Fable audit 1 F-02/F-18 and ORG-104 and sets no new standing decision of the operator's). Proposed the same day by mason.
**Author:** mason (engineering-orchestrator-1), under T-6417.
**Date:** 2026-11-24
**Re-evaluate:** when T-6911/T-6912 give seats a hvnode build path (see Sunset); when T-7043 (descendant exec mediation) lands; when a seat-pane OOM kill recurs from a command this guard classified as allowed; when the host is resized; or at the next quarterly policy review.
**Justifies via:** P1 (a structural guard that sees the real command shape beats a "please do not build here" rule), D12 (structural correctness over wall-clock). Source: Fable audit 1 F-02/F-18 (`notes/2026-11-fable-audit-1-system-infra.md`), T-6417. Consistent with ORG-104: contain the hog, do not cap the seat. This policy sets no per-seat memory caps.

Pantheon seat panes share an 8 GiB VPS. They are control-plane sessions, not
build runners. Workspace-wide builds and wide test fan-out belong on required CI
or the hvnode CI runner. Narrow, package-scoped work is allowed in a pane, with its
processes marked as the preferred OOM victims.

## What the guard enforces

`tools/oom/heavy_build_guard.py`, called by `tools/oom/pantheon-shell-box.sh`
(the wrapper every seat Bash command runs through), classifies each command
before it starts. It sees both production input shapes, and every claim below
holds for both:

- **Claude Code seats:** one string, `source <snapshot> ... && eval '<user
  command>' < /dev/null && pwd -P >| <cwd file>`. The guard unwraps the `eval`
  operand (single-quote escaping included) and classifies the user command.
- **Codex seats:** the raw command string (the wrapper runs it as `bash -c`).

### Refused (exit 64)

- **Workspace-wide cargo `build`, `test`, `clippy`, `check`, `bench`, `run`,
  `install`, `doc`, `fix`, `package`, `publish`, `rustc`** (also through the aliases
  `t`/`b`/`r`/`c`/`d`): a command with no `-p`/`--package`, or with
  `--workspace`/`--all`, or with the root or a workspace `Cargo.toml` as
  `--manifest-path`;
- **`rustc` with a source operand** (a `*.rs` file or `-`). `rustc --version`,
  `-vV`, `--print`, `--help`, `-C help` and a bare `rustc` are allowed;
- **pytest with more than 2 xdist workers:** `-n 3` or higher, `-n auto`,
  `-n logical`, `--numprocesses`, combined or attached spellings such as `-qn4`
  and `-nauto`, and any of these set through `PYTEST_ADDOPTS` (the last `-n`
  wins). A worker count the guard cannot read statically (`-n $N`, `-n "$N"`) is
  refused too: write the number out.

### Allowed, with `oom_score_adj` 500 (exit 10)

- **Package-scoped cargo**, any subcommand: `-p <crate>`, `--package <crate>`,
  `-p<crate>`, or a non-root package `--manifest-path`, directly or through
  `tools/echo-cargo.sh <subcommand>`. Example: `cargo test -p echo-core`.
  Only options before `--` decide the scope; what follows `--` goes to the test
  binary or run target. So `cargo run -p xtask -- --all` is package-scoped
  (allowed), and `cargo test -- -p foo` is workspace-wide (refused).
- `cargo fmt`, `metadata`, `tree`, `add`, `version`, `deny`, `--version`/`-V` and
  `--help`/`-h` (before `--`) on any subcommand, `cargo install --list`,
  `cargo package --list`, and unknown cargo subcommands;
- **pytest with `-n 0`, `-n 1` or `-n 2`**, and serial pytest.

The adj is `PANTHEON_SHELL_BOX_HEAVY_OOM_SCORE_ADJ` (default 500, clamped to
0..1000; non-numeric falls back to 500), so memory pressure picks these workers
before small control-plane tools. Everything else runs at adj 0. Each command
normally runs inside the wrapper's own 2G memory scope
(`PANTHEON_SHELL_BOX_MEMORY_MAX`). The wrapper fails open, so that scope is not
guaranteed: when the scope (or its start marker) cannot be created, the command
runs unboxed with no memory cap and one line goes to stderr and to
`~/.local/state/pantheon/shell-box-fallback.log`; with no reachable user
manager (no `$XDG_RUNTIME_DIR`, no `systemd/private` socket in it, or no
`systemd-run` on `PATH`), or with `PANTHEON_SHELL_BOX=off`, the command also
runs unboxed, and nothing is logged.

### Named exception: the live-deploy build

`tools/echo-cargo.sh build --release -p echo --bin echo` is the head
orchestrator's live-daemon build (`sop/standard/deploying-the-live-echo-daemon.md`).
It is package-scoped, so the guard allows it with adj 500. A test pins this exact
string.

### Spellings the guard sees through

`;`/`&&`/`||`/pipes and newlines, `if`/`while`/`for`/`{ }`/`!`, `$( )` and
backticks (quoted ones such as `"$(cargo test)"`, and ones inside an array
literal, included), redirect-first forms (`>log cargo test`), `eval`, `bash -c`,
`builtin`, `function f { ...; }`, `env`, `time`, `sudo`, `nice`, `ionice`,
`stdbuf`, `xargs`, `timeout`, `taskset`, `nohup`, `setsid`, `command`, `exec`.
Heredoc bodies (including a heredoc inside a quoted `"$( )"`, the usual
commit-message form), here-strings (`<<<`), comments, array words, case patterns
and `[[ ]]` operands are data and are never classified.

One known over-match: `((cargo test))` and `$((cargo test))` are bash arithmetic,
so cargo never runs, but the guard reads the body as a command and refuses it
(64); `$((cargo + 1))` gets adj 500. This is harmless. Ordinary arithmetic
(`$((1+2))`, `$((1<<n))`) classifies as nothing.

### Failure behaviour

The guard fails open, silently. The wrapper runs it under
`timeout 5` with stderr discarded: a hang or a crash lets the command run
unclassified, at adj 0, with no message.

## Sunset

The package-scoped allowance exists because seats have no other place to run a
narrow build. When T-6911/T-6912 give seats a hvnode build path, package-scoped
cargo moves there and this allowance is re-evaluated (likely narrowed to
`cargo check`/`fmt`).

## What is advisory only

This is an availability guard, not a security boundary:

- **Opaque descendants are not classified.** `make`, `just`, scripts and git
  hooks can launch cargo, rustc, or pytest later, and that child gets no second
  pass. Such launches are still discouraged by this policy but not blocked;
  T-7043 tracks descendant mediation.
- Text the parser cannot read (unbalanced quotes, nesting deeper than 8 levels,
  unknown programs) is allowed, never refused. The wrapper's own `bash -c` and the
  harness `eval` do not count toward the 8 levels.
- A heredoc fed to a shell (`bash <<EOF`) is treated as data, so a body that runs
  cargo is not seen.
- Third-party cargo subcommands and unknown aliases (for example
  `cargo nextest`, `cargo llvm-cov`) are allowed, whatever they compile.
- The memory scope and adj bound a runaway but do not stop it: a package-scoped
  build can still exhaust the 2G scope and be killed there.
- Nothing here caps per-seat memory. ORG-104 rejected per-seat caps (the operator
  TG 12005); the per-command shell-box scope and the ORG-104 killer remain the
  only containment.

## Echo

Echo's pre-push hook (`.githooks/pre-push`) runs actionlint when available,
`cargo fmt --check`, and compile-only checks for the packages that contain pushed
paths. Root Cargo/toolchain inputs, non-build changes, and diffs it cannot
prove compile only on required CI. On the shared target it takes
`.echo-wrapper-lock` first, so a push can wait behind a peer's build. CI is
authoritative for workspace checking, clippy, and tests on the exact pushed SHA.

Bypassing the hook stays prohibited. Moving the expensive proof to CI changes
where it runs, not whether it is required.
