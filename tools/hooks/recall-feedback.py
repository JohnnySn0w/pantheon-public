#!/usr/bin/env python3
"""Recall-feedback hook — narrow, high-precision PreToolUse footgun guard (T-1090).

The Upstream recall-hook design (T-0672 / notes/upstream-foundational-wip/recall-hook.md)
DECLINED the broad "every user-turn fuzzy keyword recall" framing as
bloat-positive and lowest-leverage, and locked in ONE narrow slice worth
building: a PreToolUse hook on mutating tools that surfaces ONLY
`feedback`(+`project`)-type memories matched on EXACT, low-false-positive
tokens. The target is the *invisible-unknown* — a footgun memory about a file
or tool the agent is about to touch but has no reason to grep for.

Locked design (from recall-hook.md §"Locked design"):
  * Trigger    : PreToolUse on Edit / Write / MultiEdit / NotebookEdit / Bash.
  * Detection  : each memory declares explicit `triggers:` frontmatter entries
                 (`command:`, `path:`, or `id:`). Bash is parsed into command
                 argv first; quoted prose and heredoc bodies are data, never
                 trigger material. NO free-prose substring mining.
  * Corpus     : `feedback` (+ `project`) memory types only — the footgun class.
                 `reference`/`user` recall is what the agent greps deliberately.
  * Precision  : surface iff a declared trigger matches parsed argv/path/id;
                 cap N per call (default 2); dedup per (memory, risky verb), so
                 an early harmless verb cannot spend a later risky reminder.
  * Injection  : `hookSpecificOutput.additionalContext` (PreToolUse, exit 0),
                 a model-only "recalled feedback (verify it still applies)" nudge.

Design invariants:
  * FAIL-OPEN. Any error, missing field, or unparseable input -> emit nothing,
    exit 0, let the tool run. This hook must NEVER block or break a tool call.
  * Stateless except a short-TTL per-session dedup dir and content-free
    injection telemetry used to measure precision.

Wiring (the interactive step, NOT done by building this file): add to
~/.claude/settings.json as a PreToolUse hook with matcher
"Edit|Write|MultiEdit|NotebookEdit|Bash", AND add this basename to the
HOOK_ALLOWLIST in tools/context_fill_monitor.py (per the wire-hook discipline,
else the T-0536 checker false-flags it as an injected hook).
"""

from __future__ import annotations

import bisect
import fnmatch
import json
import os
import re
import shlex
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

# Tools whose invocation is an "about-to-act" moment worth a footgun check.
MUTATING_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"}

# Memory types that hold invisible-unknown footguns. `reference`/`user` are
# excluded by design — those are what an agent greps for deliberately.
RECALL_TYPES = {"feedback", "project"}

# Max memories surfaced per single tool call (precision cap).
MAX_SURFACED = 2

# Per-session dedup state: (memory, risky-verb) keys, keyed by session id.
SEEN_DIR = Path.home() / ".claude" / "hooks" / ".recall_seen"
SEEN_TTL_SECONDS = 24 * 3600

# Fable audit 2 M-04 baseline: 24 of 58 observed distinct (pin, token)
# matches were specific; the other 34 were prose/home-root/common-command
# noise. The adversarial after-corpus is pinned in test_recall_feedback.py.
AUDIT_BASELINE_PRECISE = 24
AUDIT_BASELINE_MATCHES = 58

_RE_TICKET = re.compile(r"T-\d{4,}\Z", re.IGNORECASE)
_RE_ORG = re.compile(r"ORG-\d{3}\Z", re.IGNORECASE)
_HEREDOC_OP_RE = re.compile(
    r"(?<!<)<<(?!<)(-)?\s*(?:'([^'\n]+)'|\"([^\"\n]+)\"|([A-Za-z_]\w*))"
)
_WRAPPERS = frozenset({"sudo", "env", "time", "nohup", "exec", "command", "xargs", "then", "do"})
_CONTROL = frozenset({"for", "while", "until", "if", "elif", "case", "select", "function"})
_COMMON_COMMAND_TRIGGERS = frozenset({"git log", "git diff", "git add", "gh pr"})
_READONLY_COMMANDS = frozenset({
    "cat", "ls", "ll", "grep", "rg", "egrep", "fgrep", "head", "tail", "find",
    "echo", "wc", "sort", "uniq", "diff", "stat", "which", "file", "less",
    "more", "tree", "pwd", "cd", "date", "whoami", "jq", "du", "df", "ps",
})
_READONLY_RISKY_VERBS = frozenset({
    "git:log", "git:diff", "git:status", "git:show",
    "ticket.py:list", "ticket.py:ready", "gh:pr:list", "gh:pr:view",
})
_BROAD_PATHS = re.compile(
    r"^(?:\.claude|~|\$HOME|/home/[^/]+)(?:/pantheon-config)?/?$", re.IGNORECASE
)


@dataclass(frozen=True)
class Invocation:
    argv: tuple[str, ...]
    risky_verb: str
    paths: tuple[str, ...] = ()
    quoted: tuple[bool, ...] = ()


@dataclass(frozen=True)
class CallSurface:
    tool: str
    invocations: tuple[Invocation, ...]


@dataclass(frozen=True)
class Trigger:
    kind: str
    pattern: str
    words: tuple[str, ...] = ()

    @property
    def canonical(self) -> str:
        return f"{self.kind}:{self.pattern}"


def _strip_heredoc_bodies(command: str) -> str:
    """Remove real heredoc bodies while keeping operator/terminator-adjacent commands.

    This is the proven indexed shape from mcp-list-guard (T-3193): a missing
    terminator is not treated as a heredoc, and stacked heredocs consume bodies
    in declaration order. Recall is fail-open, so parse uncertainty merely
    yields fewer triggers; it never blocks the Bash call.
    """
    if "<<" not in command:
        return command
    n = len(command)
    exact: dict[str, list[int]] = defaultdict(list)
    stripped: dict[str, list[int]] = defaultdict(list)
    start = 0
    while start <= n:
        nl = command.find("\n", start)
        end = nl if nl != -1 else n
        line = command[start:end]
        exact[line].append(start)
        stripped[line.lstrip("\t")].append(start)
        if nl == -1:
            break
        start = nl + 1

    out: list[str] = []
    pos = 0
    while pos < n:
        match = _HEREDOC_OP_RE.search(command, pos)
        if match is None:
            out.append(command[pos:])
            break
        line_end = command.find("\n", match.end())
        if line_end == -1:
            out.append(command[pos:])
            break
        tags: list[tuple[str, bool]] = []
        scan = match.start()
        while True:
            candidate = _HEREDOC_OP_RE.search(command, scan, line_end)
            if candidate is None:
                break
            tags.append((candidate.group(2) or candidate.group(3) or candidate.group(4), bool(candidate.group(1))))
            scan = candidate.end()
        out.append(command[pos:line_end + 1])
        body_pos = line_end + 1
        for tag, dash in tags:
            offsets = stripped[tag] if dash else exact[tag]
            index = bisect.bisect_left(offsets, body_pos)
            if index == len(offsets):
                continue
            terminator = offsets[index]
            term_nl = command.find("\n", terminator)
            body_pos = term_nl + 1 if term_nl != -1 else n
        pos = body_pos
    return "".join(out)


def _separate_unquoted_newlines(command: str) -> str:
    """Turn shell newlines into separators without touching quoted newlines."""
    out: list[str] = []
    quote = ""
    escaped = False
    for char in command:
        if escaped:
            out.append(char)
            escaped = False
            continue
        if char == "\\":
            out.append(char)
            escaped = True
            continue
        if quote:
            out.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "'\"":
            quote = char
            out.append(char)
        else:
            out.append(";" if char == "\n" else char)
    return "".join(out)


def _shell_segments(command: str) -> list[list[tuple[str, bool]]]:
    """Tokenize shell lists while retaining which argv values were quoted data."""
    lexer = shlex.shlex(
        _separate_unquoted_newlines(command), posix=False,
        punctuation_chars=";&|",
    )
    lexer.whitespace_split = True
    lexer.commenters = "#"
    segments: list[list[tuple[str, bool]]] = []
    current: list[tuple[str, bool]] = []
    for raw in lexer:
        if raw and set(raw) <= set(";&|"):
            if current:
                segments.append(current)
                current = []
            continue
        quoted = len(raw) >= 2 and raw[0] in "'\"" and raw[-1] == raw[0]
        value = raw[1:-1] if quoted else raw
        current.append((value, quoted))
    if current:
        segments.append(current)
    return segments


def _logical_argv(tokens: list[tuple[str, bool]]) -> tuple[tuple[str, ...], tuple[bool, ...]]:
    """Normalize wrappers/interpreters into the command argv a pin can name."""
    while tokens and (tokens[0][0] in _WRAPPERS or "=" in tokens[0][0]):
        tokens.pop(0)
    while tokens and tokens[0][0].startswith("-"):
        tokens.pop(0)
    if not tokens or tokens[0][0].lower() in _CONTROL:
        return (), ()
    command = Path(tokens[0][0]).name.lower()
    args = tokens[1:]
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", command):
        script_at = next((i for i, (value, _quoted) in enumerate(args) if value.endswith(".py")), None)
        if script_at is not None:
            script, script_quoted = args[script_at]
            rest = args[script_at + 1:]
            return (
                (Path(script).name.lower(), *(value for value, _quoted in rest)),
                (script_quoted, *(_quoted for _value, _quoted in rest)),
            )
    if command == "git":
        # Normalize the common global -C/--git-dir/--work-tree options away so
        # a trigger names the actual git verb, not an incidental checkout path.
        while args and args[0][0].startswith("-"):
            option, _quoted = args.pop(0)
            if option in {"-C", "--git-dir", "--work-tree"} and args:
                args.pop(0)
    return (
        (command, *(value for value, _quoted in args)),
        (False, *(_quoted for _value, _quoted in args)),
    )


def _risk_verb(argv: tuple[str, ...]) -> str:
    if not argv:
        return ""
    command = argv[0]
    args = [arg.lower() for arg in argv[1:] if not arg.startswith("-")]
    if command == "gh" and len(args) >= 2:
        return f"gh:{args[0]}:{args[1]}"
    return f"{command}:{args[0]}" if args and command in {"git", "gh", "ticket.py", "systemctl"} else command


def _paths(argv: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(arg for arg in argv[1:] if "/" in arg or arg.startswith((".", "~", "$HOME")))


def build_surface(tool_name: str, tool_input: dict) -> CallSurface:
    """Build the only matching surface: parsed command argv or an edit path."""
    if tool_name != "Bash":
        value = next((tool_input.get(key) for key in ("file_path", "notebook_path", "path") if tool_input.get(key)), None)
        if not value:
            return CallSurface(tool_name, ())
        path = str(value)
        return CallSurface(tool_name, (Invocation((path,), tool_name.lower(), (path,), (False,)),))

    command = str(tool_input.get("command", ""))
    invocations: list[Invocation] = []
    try:
        segments = _shell_segments(_strip_heredoc_bodies(command))
    except ValueError:
        segments = []
    for tokens in segments:
        argv, quoted = _logical_argv(tokens)
        if argv:
            risky_verb = _risk_verb(argv)
            if argv[0] in _READONLY_COMMANDS or risky_verb in _READONLY_RISKY_VERBS:
                continue
            invocations.append(Invocation(argv, risky_verb, _paths(argv), quoted))
    return CallSurface(tool_name, tuple(invocations))


def _unquote_pair(value: str) -> str:
    """Strip exactly one matching pair of surrounding quotes; else leave as-is."""
    if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
        return value[1:-1].strip()
    return value


def parse_trigger(raw: str) -> Trigger | None:
    """Validate one explicit `kind: pattern` trigger; reject broad/common pins."""
    if ":" not in raw:
        return None
    kind, pattern = (part.strip() for part in raw.split(":", 1))
    kind = kind.lower()
    pattern = _unquote_pair(pattern)
    if not pattern or kind not in {"command", "path", "id"}:
        return None
    if kind == "id":
        canonical = pattern.upper()
        return Trigger(kind, canonical) if _RE_TICKET.fullmatch(canonical) or _RE_ORG.fullmatch(canonical) else None
    if kind == "path":
        normalized = pattern.replace("\\", "/").rstrip("/")
        if _BROAD_PATHS.fullmatch(normalized) or not ("/" in normalized or "*" in normalized or "." in normalized):
            return None
        return Trigger(kind, normalized)
    try:
        words = tuple(part.lower() for part in shlex.split(pattern, posix=True))
    except ValueError:
        return None
    normalized = " ".join(words)
    if len(words) < 2 or normalized in _COMMON_COMMAND_TRIGGERS:
        return None
    return Trigger(kind, normalized, words)


def _memory_dir() -> Path:
    """Resolve the memory corpus dir (overridable for tests)."""
    env = os.environ.get("RECALL_MEMORY_DIR")
    if env:
        return Path(env)
    # Recovery's canonical memory dir. Falls back to a glob if the slug differs.
    default = Path.home() / ".claude" / "projects" / "-home-agent-recovery" / "memory"
    if default.is_dir():
        return default
    matches = sorted(Path.home().glob(".claude/projects/*/memory"))
    return matches[0] if matches else default


def _parse_memory(path: Path) -> tuple[str, str, tuple[Trigger, ...]] | None:
    """Return memory type, description, and validated explicit triggers."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    mem_type = ""
    description = ""
    trigger_lines: list[str] = []
    in_triggers = False
    for line in text.splitlines()[:40]:
        s = line.strip()
        if s.startswith("type:") and not s.startswith("node_type:"):
            mem_type = s.split(":", 1)[1].strip()
        elif s.startswith("description:"):
            description = s.split(":", 1)[1].strip()
        elif s == "triggers:":
            in_triggers = True
        elif in_triggers and s.startswith("-"):
            trigger_lines.append(_unquote_pair(s[1:].strip()))
        elif in_triggers and s and not line.startswith((" ", "\t")):
            in_triggers = False
    if not mem_type:
        mem_type = path.name.split("_", 1)[0]
    triggers = tuple(
        trigger for raw in trigger_lines
        if (trigger := parse_trigger(raw)) is not None
    )
    return mem_type, description, triggers


def _path_matches(path: str, pattern: str) -> bool:
    normalized = path.replace("\\", "/").lstrip("./")
    pattern = pattern.lstrip("./")
    return (
        fnmatch.fnmatchcase(normalized, pattern)
        or fnmatch.fnmatchcase(normalized, f"*/{pattern}")
    )


def _trigger_match(trigger: Trigger, surface: CallSurface) -> str | None:
    for invocation in surface.invocations:
        if trigger.kind == "command":
            words = tuple(word.lower() for word in invocation.argv)
            if len(words) >= len(trigger.words) and all(
                fnmatch.fnmatchcase(actual, expected)
                for actual, expected in zip(words, trigger.words)
            ):
                return invocation.risky_verb
        elif trigger.kind == "path" and any(
            _path_matches(path, trigger.pattern) for path in invocation.paths
        ):
            return invocation.risky_verb
        elif trigger.kind == "id" and any(
            not invocation.quoted[index] and arg.upper() == trigger.pattern
            for index, arg in enumerate(invocation.argv)
        ):
            return invocation.risky_verb
    return None


def _trigger_rank(trigger: Trigger) -> tuple[int, int]:
    return ({"id": 3, "path": 2, "command": 1}[trigger.kind], len(trigger.pattern))


def match_memories(surface: CallSurface, memory_dir: Path) -> list[tuple[str, str, str, str]]:
    """Match explicit pin triggers against parsed argv/path/id surfaces only."""
    if not surface.invocations or not memory_dir.is_dir():
        return []
    matches: list[tuple[str, str, str, str, tuple[int, int]]] = []
    for path in sorted(memory_dir.glob("*.md")):
        if path.name == "MEMORY.md":
            continue
        parsed = _parse_memory(path)
        if parsed is None:
            continue
        mem_type, description, triggers = parsed
        if mem_type not in RECALL_TYPES:
            continue
        hits = [(trigger, _trigger_match(trigger, surface)) for trigger in triggers]
        hits = [(trigger, verb) for trigger, verb in hits if verb is not None]
        if hits:
            trigger, verb = max(hits, key=lambda row: _trigger_rank(row[0]))
            matches.append((
                path.stem, trigger.canonical, description, verb,
                _trigger_rank(trigger),
            ))
    matches.sort(key=lambda row: row[4], reverse=True)
    return [row[:4] for row in matches]


def _load_seen(session_id: str) -> tuple[Path | None, set[str]]:
    """Load per-session `(pin, risky-verb)` keys (legacy pin-only rows ignored)."""
    if not session_id:
        return None, set()
    try:
        SEEN_DIR.mkdir(parents=True, exist_ok=True)
        _prune_seen()
    except OSError:
        return None, set()
    f = SEEN_DIR / f"{re.sub(r'[^A-Za-z0-9_-]', '_', session_id)}.json"
    seen: set[str] = set()
    if f.is_file():
        try:
            seen = set(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            seen = set()
    return f, seen


def _prune_seen() -> None:
    now = time.time()
    for old in SEEN_DIR.glob("*.json"):
        try:
            if now - old.stat().st_mtime > SEEN_TTL_SECONDS:
                old.unlink()
        except OSError:
            pass


def _save_seen(f: Path | None, seen: set[str]) -> None:
    if f is None:
        return
    try:
        f.write_text(json.dumps(sorted(seen)), encoding="utf-8")
    except OSError:
        pass


def _log_injections(surfaced: list[tuple[str, str, str, str]], tool_name: str) -> None:
    """Append content-free measurement rows; telemetry failure never affects the hook."""
    path = Path(os.environ.get(
        "RECALL_TELEMETRY_PATH",
        str(Path.home() / ".local" / "state" / "recall-feedback" / "injections.jsonl"),
    ))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for name, trigger, _description, risky_verb in surfaced:
                handle.write(json.dumps({
                    "ts": time.time(), "pin": name, "trigger": trigger,
                    "tool": tool_name, "risky_verb": risky_verb,
                }, sort_keys=True) + "\n")
    except OSError:
        pass


def build_context(surfaced: list[tuple[str, str, str, str]]) -> str:
    """Render the model-only additionalContext nudge."""
    lines = [
        "🧠 Recalled feedback (verify it still applies — these reflect "
        "when-written state; confirm the named file/tool/id still exists):"
    ]
    for name, trigger, desc, _risky_verb in surfaced:
        suffix = f" — {desc}" if desc else ""
        lines.append(f"• [[{name}]] (matched `{trigger}`){suffix}")
    return "\n".join(lines)


def _emit(context: str) -> None:
    """Emit a non-blocking PreToolUse context injection and exit 0.

    No permissionDecision (T-4650): additionalContext alone reaches Claude and the call
    continues through the normal permission flow. An "allow" here approved whichever
    tool call the nudge happened to land on, past the permission prompt and, in auto
    mode, the classifier, and how it combines with another hook's deny is undocumented."""
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": context,
        }
    }))
    sys.exit(0)


def _allow() -> None:
    """No output -> defer to normal flow (tool runs)."""
    sys.exit(0)


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        _allow()
        return

    tool_name = data.get("tool_name", "")
    if tool_name not in MUTATING_TOOLS:
        _allow()
        return

    tool_input = data.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        _allow()
        return

    try:
        surface = build_surface(tool_name, tool_input)
        if not surface.invocations:
            _allow()
            return
        candidates = match_memories(surface, _memory_dir())
        if not candidates:
            _allow()
            return

        session_id = str(data.get("session_id", ""))
        seen_file, seen = _load_seen(session_id)
        fresh = [
            match for match in candidates
            if f"{match[0]}|{match[3]}" not in seen
        ][:MAX_SURFACED]
        if not fresh:
            _allow()
            return

        for name, _trigger, _desc, risky_verb in fresh:
            seen.add(f"{name}|{risky_verb}")
        _save_seen(seen_file, seen)
        _log_injections(fresh, tool_name)
        _emit(build_context(fresh))
    except Exception:
        # FAIL-OPEN — never let recall break a tool call.
        _allow()


if __name__ == "__main__":
    main()
