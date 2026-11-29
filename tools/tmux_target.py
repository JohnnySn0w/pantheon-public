"""Exact tmux target builders (T-5804).

tmux resolves a bare session name by exact match, then by PREFIX, then by
fnmatch. With a live session ``X-fallback`` and none called ``X``,
``tmux has-session -t X`` succeeds and ``kill-session -t X`` kills the wrong
seat. A leading ``=`` on the session part makes the match exact (tmux 3.x,
``man tmux`` target-session). Pane commands need ``=S:`` (a bare ``=S`` is not
a pane); id targets (``%pane``, ``$session``, ``@window``) are already exact and
must NOT take the ``=``.

Pure functions, no I/O.
"""

from __future__ import annotations

from typing import Sequence

# Subcommand -> how its ``-t`` operand is resolved.
SESSION = "session"  # target-session: ``=S``
PANE = "pane"        # target-pane / target-window: ``=S:``, ``=S:w``, ``=S:w.p``
NONE = "none"        # no name-matching ``-t`` operand (new-session uses -s)

# CLOSED table (Recovery C1). A subcommand absent here is UNKNOWN: its ``-t`` is left
# unchanged and the caller is told, so it can record evidence. Never raise.
SUBCOMMAND_CLASS: dict[str, str] = {
    "has-session": SESSION,
    "kill-session": SESSION,
    "capture-pane": PANE,
    "display-message": PANE,
    "send-keys": PANE,
    "clear-history": PANE,
    "respawn-pane": PANE,
    "new-window": PANE,
    "pipe-pane": PANE,
    "list-sessions": NONE,
    "new-session": NONE,
}

_ID_PREFIXES = ("%", "$", "@")
def session_target(name: str) -> str:
    """``=name`` for a session-class ``-t``. Idempotent on ``=name``."""
    if not isinstance(name, str) or not name or name == "=":
        raise ValueError("session target must be a non-empty session name")
    if name.startswith("="):
        return name
    if name.startswith(_ID_PREFIXES):
        raise ValueError(f"session target {name!r} is an id, not a name")
    return f"={name}"


def pane_target(target: str) -> str:
    """Exact form of a pane/window ``-t``: ``S`` -> ``=S:``, ``S:w[.p]`` -> ``=S:w[.p]``.

    ids, an existing pane-qualified ``=...:...`` and ``{token}`` targets pass through unchanged.
    """
    if not isinstance(target, str) or not target:
        raise ValueError("pane target must be non-empty")
    if target.startswith("="):
        if target == "=":
            raise ValueError("pane target must name a session")
        return target if ":" in target else f"{target}:"
    if target.startswith(("{", *_ID_PREFIXES)) or target.startswith(":"):
        return target
    return f"={target}" if ":" in target else f"={target}:"


def pane_target_lenient(target: str) -> str:
    """``pane_target`` for chokepoints that must never raise: a value that cannot be
    made exact (empty, non-str) is returned as given and tmux decides."""
    try:
        return pane_target(target)
    except ValueError:
        return target


def subcommand_of(args: Sequence[str]) -> str | None:
    """First non-flag word (``_run_tmux`` args may lead with e.g. ``-N``)."""
    for a in args:
        if not a.startswith("-"):
            return a
    return None


def exact_args(args: Sequence[str]) -> tuple[list[str], str | None]:
    """Rewrite the ``-t`` operand of a tmux argv tail to its exact form.

    Returns ``(args, unknown)``; ``unknown`` is the subcommand when it is not in
    ``SUBCOMMAND_CLASS`` (args are then returned unchanged). Never raises: an
    operand that cannot be made exact is left as given.
    """
    out = list(args)
    sub = subcommand_of(out)
    if sub is None:
        return out, None
    cls = SUBCOMMAND_CLASS.get(sub)
    if cls is None:
        return out, sub
    if cls == NONE:
        return out, None
    start = out.index(sub) + 1
    for i in range(start, len(out) - 1):
        if out[i] == "-t":
            try:
                out[i + 1] = session_target(out[i + 1]) if cls == SESSION else pane_target(out[i + 1])
            except ValueError:
                pass
            break
    return out, None
