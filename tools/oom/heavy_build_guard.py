#!/usr/bin/env python3
"""Classify shell-box command lines for heavy workloads (T-6417).

Exit 0 means an ordinary command, 10 means a cargo/rustc/pytest worker that
should receive a high oom_score_adj, and 64 means a prohibited heavy build or
parallel pytest invocation. The shell-box owns the user-facing message.

Two production input shapes reach this classifier:

* Codex seats pass the raw command (shell-box wraps it as ``bash -c CMD``).
* Claude Code seats pass ONE string, an envelope of the form
  ``source <snapshot> ... && eval '<USER COMMAND>' < /dev/null && pwd -P >| cwd``.
  The user command lives inside the quoted ``eval`` operand, so ``eval`` is
  unwrapped like any other exec-through wrapper (bounded recursion depth).

Anything the parser cannot read (unbalanced quotes, depth exhausted, unknown
program) is allowed: this is an advisory resource guard that fails open. It
cannot observe child execs performed later by opaque programs/scripts (make,
just, git hooks, wrapper scripts); that boundary is documented in the policy.
"""
from __future__ import annotations

import os
import re
import shlex
import sys

HEAVY = 10
PROHIBITED = 64
_MAX_DEPTH = 8
_CARGO_BUILD_SUBCOMMANDS = {
    "bench", "build", "clippy", "doc", "fix", "install", "package", "publish", "run", "rustc", "test",
}
# Cargo options that take a separate value and may precede the subcommand.
_CARGO_VALUE_OPTS = {
    "-Z", "-C", "--config", "--color", "--manifest-path", "--target-dir", "--target",
    "--package", "-p", "--profile", "--features", "-F", "-j", "--jobs", "--message-format",
}
_SEPARATOR_CHARS = set(";&|()")
# Shell reserved words that may precede a command in a segment.
_LEADING_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "}", "fi",
                     "done", "esac"}
# Compound-command headers whose segment holds no command of its own.
_HEADER_KEYWORDS = {"for", "select", "case", "function"}
_PYTEST_SHORT_VALUE_FLAGS = set("kmpcoWr")
_HEREDOC_RE = re.compile(r"<<(-?)[ \t]*")
_FD_DUP_RE = re.compile(r"\d*[<>]&(?:\d+|-)")
_COMMENT_PREV = " \t\n;&|("


def _read_heredoc_word(command: str, j: int) -> tuple[str, int] | None:
    """Parse the delimiter word after ``<<``; None when it is not a heredoc."""
    if j >= len(command):
        return None
    if command[j] in "'\"":
        end = command.find(command[j], j + 1)
        if end < 0:
            return None
        return command[j + 1:end], end + 1
    m = re.match(r"\\?[A-Za-z_][A-Za-z0-9_.-]*", command[j:])
    if not m:
        return None  # numeric/arithmetic shift (`1<<3`), not a heredoc
    return m.group(0).lstrip("\\"), j + m.end()


def _heredoc_at(command: str, i: int) -> tuple[str, bool, int] | None:
    """(delimiter, strip_tabs, index after the word) for a `<<WORD` at i."""
    if not command.startswith("<<", i) or command.startswith("<<<", i) or command[i - 1:i] == "<":
        return None  # `<<<` is a here-string at any offset, never a heredoc
    m = _HEREDOC_RE.match(command, i)
    parsed = _read_heredoc_word(command, m.end()) if m else None
    return (parsed[0], bool(m.group(1)), parsed[1]) if parsed else None


def _skip_heredoc_bodies(command: str, i: int, pending: list[tuple[str, bool]]) -> int:
    """i is just past a newline; skip each pending heredoc body, return new i."""
    n = len(command)
    for delim, strip_tabs in pending:
        while i < n:
            eol = command.find("\n", i)
            line = command[i:] if eol < 0 else command[i:eol]
            i = n if eol < 0 else eol + 1
            if (line.lstrip("\t") if strip_tabs else line) == delim:
                break
    return i


def _find_backtick(command: str, i: int) -> int:
    while i < len(command):
        if command[i] == "\\":
            i += 2
        elif command[i] == "`":
            return i
        else:
            i += 1
    return -1


def _skip_dq(command: str, i: int) -> int:
    """i is just past an opening double quote; return the index past its close."""
    n = len(command)
    while i < n:
        c = command[i]
        if c == "\\":
            i += 2
        elif c == '"':
            return i + 1
        elif c == "$" and command.startswith("$(", i):
            i = _scan_subst(command, i + 2)[0]
        elif c == "`":
            end = _find_backtick(command, i + 1)
            i = n if end < 0 else end + 1
        else:
            i += 1
    return n


def _scan_subst(command: str, i: int) -> tuple[int, bool]:
    """i is just past ``$(``; return (index past the matching ``)``, matched).

    Understands quotes, nested substitutions, comments and heredocs, so a quote
    inside a heredoc body or inner string never ends the surrounding string.
    """
    n, depth = len(command), 1
    pending: list[tuple[str, bool]] = []
    while i < n:
        c = command[i]
        if c == "\\":
            i += 2
        elif c == "'":
            end = command.find("'", i + 1)
            i = n if end < 0 else end + 1
        elif c == '"':
            i = _skip_dq(command, i + 1)
        elif c == "`":
            end = _find_backtick(command, i + 1)
            i = n if end < 0 else end + 1
        elif c == "(":
            depth += 1
            i += 1
        elif c == ")":
            depth -= 1
            i += 1
            if depth == 0:
                return i, True
        elif c == "#" and (i == 0 or command[i - 1] in _COMMENT_PREV):
            while i < n and command[i] != "\n":
                i += 1
        elif c == "<" and (hd := _heredoc_at(command, i)):
            pending.append(hd[:2])
            i = hd[2]
        elif c == "\n" and pending:
            i = _skip_heredoc_bodies(command, i + 1, pending)
            pending = []
        else:
            i += 1
    return n, False


def _flatten(command: str) -> str:
    """Make the command one line of ``;``-separated simple commands.

    Unquoted newlines become ``;``, heredoc bodies and comments are dropped
    (they are data, not commands), line continuations join, and backtick and
    ``$( )`` substitutions (also inside double quotes) are hoisted out as extra
    commands so their body is seen. fd duplications (``2>&1``) become one
    attached ``>_`` redirect word so they do not read as a ``&`` separator.
    """
    out: list[str] = []
    hoisted: list[str] = []
    pending: list[tuple[str, bool]] = []
    single = double = False
    backtick = False
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if single:
            out.append(c)
            single = c != "'"
            i += 1
            continue
        if double:
            if c == "\\" and i + 1 < n:
                out.append(command[i:i + 2])
                i += 2
            elif c == "$" and command.startswith("$(", i):
                end, matched = _scan_subst(command, i + 2)
                hoisted.append(command[i + 2:end - 1 if matched else end])
                i = end
            elif c == "`":
                end = _find_backtick(command, i + 1)
                hoisted.append(command[i + 1:] if end < 0 else command[i + 1:end])
                i = n if end < 0 else end + 1
            else:
                out.append(c)
                double = c != '"'
                i += 1
            continue
        if c == "\\" and i + 1 < n:
            out.append(" " if command[i + 1] == "\n" else command[i:i + 2])
            i += 2
            continue
        if c == "'":
            single = True
        elif c == '"':
            double = True
        elif c == "`":
            out.append(" ) " if backtick else " $( ")
            backtick = not backtick
            i += 1
            continue
        elif c == "#" and (i == 0 or command[i - 1] in _COMMENT_PREV):
            while i < n and command[i] != "\n":
                i += 1
            continue
        elif c == "$" and command.startswith("$((", i):
            end = _scan_subst(command, i + 2)[0]  # arithmetic: copy raw, no heredoc reading
            out.append(command[i:end])
            i = end
            continue
        elif ((c in "<>" or (c.isdigit() and (i == 0 or command[i - 1] in " \t\n;&|(")))
              and (dup := _FD_DUP_RE.match(command, i))):
            out.append(" >_ ")
            i = dup.end()
            continue
        elif c == ">" and command.startswith(">|", i):
            out.append(">")
            i += 2
            continue
        elif c == "<" and (hd := _heredoc_at(command, i)):
            pending.append(hd[:2])
            out.append(" << _ ")
            i = hd[2]
            continue
        elif c == "\n":
            i = _skip_heredoc_bodies(command, i + 1, pending)
            pending = []
            out.append(";")
            continue
        out.append(c)
        i += 1
    flat = "".join(out)
    for body in hoisted:
        flat += " ; " + _flatten(body)
    return flat


def _skip_array(tokens: list[str], i: int, segs: list[tuple[list[str], str]]) -> int:
    """Skip an array literal ``name=( ... )`` starting at the ``(`` token i.

    Plain words are data and are dropped; the bodies of ``$( )`` substitutions
    inside it are kept as commands. Returns the index of the closing token.
    """
    depth, capture, sub = 1, None, []
    j = i + 1
    while j < len(tokens) and depth > 0:
        tok = tokens[j]
        if set(tok) <= _SEPARATOR_CHARS:
            for ch in tok:
                if ch == "(":
                    depth += 1
                    if capture is None and tokens[j - 1].endswith("$"):
                        capture, sub = depth, []
                elif ch == ")":
                    if capture == depth:
                        capture = None
                    depth -= 1
                    if sub:
                        segs.append((sub, ";"))
                        sub = []
                    if depth == 0:
                        break
                elif sub:
                    segs.append((sub, ";"))
                    sub = []
        elif capture is not None:
            sub.append(tok)
        j += 1
    return j - 1


def _segments(command: str) -> list[list[str]]:
    try:
        lexer = shlex.shlex(_flatten(command), posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return []
    segs: list[tuple[list[str], str]] = []  # (tokens, separator char before it)
    cur: list[str] = []
    cur_sep = ";"
    last_sep = ";"
    depth = 0
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "[[" and all(t in _LEADING_KEYWORDS for t in cur):
            while i < len(tokens) and tokens[i] != "]]":  # conditional: operands are data
                i += 1
            i += 1
            continue
        if not set(tok) <= _SEPARATOR_CHARS:
            if not cur:
                cur_sep = last_sep
            cur.append(tok)
            i += 1
            continue
        if tok == "(":  # case arm `(a|b) body`: the pattern is data, not commands
            arm = (cur[-1:] == ["in"]
                   or (i and tokens[i - 1] == ";;")
                   or (i and tokens[i - 1] == ";" and not cur and segs and segs[-1][0][-1:] == ["in"]))
            j = i + 1
            while arm and j < len(tokens) and tokens[j] != ")" and (
                    tokens[j] == "|" or not set(tokens[j]) <= _SEPARATOR_CHARS):
                j += 1
            if arm and j < len(tokens) and tokens[j] == ")":
                if cur:
                    segs.append((cur, cur_sep))
                    cur = []
                last_sep = ")"
                i = j + 1
                continue
        for ch in tok:
            if ch == "(" and cur and cur[-1].endswith("=") and tok == "(":
                i = _skip_array(tokens, i, segs)  # words are data; $( ) bodies are not
                break
            if ch == ")" and depth == 0:  # case-pattern terminator: `a|b)` is not a command
                chain = cur_sep == "|"
                cur = []
                while chain and segs:
                    _, sep = segs.pop()
                    chain = sep == "|"
                last_sep = ch
                continue
            if cur:
                segs.append((cur, cur_sep))
                cur = []
            last_sep = ch
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
        i += 1
    if cur:
        segs.append((cur, cur_sep))
    return [s for s, _ in segs]


def _shell_command(args: list[str]) -> str | None:
    """Return a shell -c payload, stopping when shell option parsing ends."""
    i = 0
    takes_value = {"-O", "+O", "-o", "+o", "--init-file", "--rcfile"}
    while i < len(args):
        arg = args[i]
        if arg == "--" or not arg.startswith(("-", "+")) or arg in {"-", "+"}:
            return None  # the next/current argument is a script, not a shell option
        if arg in takes_value:
            i += 2
            continue
        if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
            return args[i + 1] if i + 1 < len(args) else None
        i += 1
    return None


def _python_module(args: list[str]) -> tuple[str, list[str]] | None:
    """Return Python's selected -m module/tail, never scanning payload argv."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in {"-m", "-c", "--", "-"} or not arg.startswith("-"):
            if arg == "-m":
                return (args[i + 1], args[i + 2:]) if i + 1 < len(args) else None
            return None  # code, stdin, or a script owns every remaining argument
        if arg.startswith("--"):
            i += 2 if arg == "--check-hash-based-pycs" else 1
            continue
        for pos, ch in enumerate(arg[1:], start=1):  # short cluster: -Im, -mpytest, -Wignore
            if ch == "c":
                return None
            if ch == "m":
                rest = arg[pos + 1:]
                if rest:
                    return rest, args[i + 1:]
                return (args[i + 1], args[i + 2:]) if i + 1 < len(args) else None
            if ch in "WX":
                i += 0 if arg[pos + 1:] else 1  # value is the rest, else the next arg
                break
        i += 1
    return None


def _pytest_workers(tokens: list[str]) -> str | None:
    """Last xdist worker count named in pytest argv (later options win)."""
    workers: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok in {"--numprocesses", "--numprocesses=", "-n"}:
            workers = tokens[i + 1] if i + 1 < len(tokens) else "auto"
            i += 2
            continue
        if tok.startswith("--numprocesses="):
            workers = tok.split("=", 1)[1]
        elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            for pos, ch in enumerate(tok[1:], start=1):
                if ch == "n":
                    rest = tok[pos + 1:].lstrip("=")
                    if rest:
                        workers = rest
                    else:
                        workers = tokens[i + 1] if i + 1 < len(tokens) else "auto"
                        i += 1
                    break
                if ch in _PYTEST_SHORT_VALUE_FLAGS:
                    break  # the rest of the cluster is that option's value
        i += 1
    return workers


def _pytest_is_parallel(addopts: str, args: list[str]) -> bool:
    try:
        tokens = shlex.split(addopts) + args
    except ValueError:
        tokens = args
    workers = _pytest_workers(tokens)
    if workers is None or not workers.strip():
        return False
    try:
        return int(workers) > _PYTEST_MAX_WORKERS
    except ValueError:
        return True  # auto / logical / anything non-numeric fans out to every core


def _skip_options(args: list[str], with_value: set[str]) -> int:
    """Index of the first operand after leading options (value-taking aware)."""
    j = 0
    while j < len(args) and args[j].startswith("-") and args[j] != "--":
        j += 2 if args[j] in with_value and j + 1 < len(args) else 1
    if j < len(args) and args[j] == "--":
        j += 1
    return j


def _cargo_subcommand(args: list[str]) -> str:
    j = 0
    while j < len(args):
        arg = args[j]
        if arg.startswith("+"):
            j += 1
        elif arg.startswith("-"):
            j += 2 if arg in _CARGO_VALUE_OPTS else 1
        else:
            return arg
    return ""


def _manifest_is_root(path: str) -> bool:
    """True for a root/workspace manifest, which a check covers workspace-wide."""
    if os.path.dirname(os.path.normpath(path)) in {"", "."}:
        return True
    try:
        if not os.path.isfile(path):  # never open a FIFO/device named by the command
            return False
        with open(path, encoding="utf-8") as fh:
            return bool(re.search(r"^\[workspace\]", fh.read(1_000_000), re.M))
    except (OSError, UnicodeDecodeError):
        return False


def _cargo_workspace_wide(args: list[str]) -> bool:
    """True when the cargo command covers the whole workspace (no package scope)."""
    manifest = None
    scoped_package = False
    if "--" in args:  # everything after the first `--` belongs to the test binary / run target
        args = args[:args.index("--")]
    for k, arg in enumerate(args):
        if arg == "--manifest-path" and k + 1 < len(args):
            manifest = args[k + 1]
        elif arg.startswith("--manifest-path="):
            manifest = arg.split("=", 1)[1]
        elif arg in {"-p", "--package"} or arg.startswith("--package=") or (
                arg.startswith("-p") and not arg.startswith("--")):  # also attached: -pecho-core
            scoped_package = True
    if "--workspace" in args or "--all" in args:
        return True
    if scoped_package:
        return False
    return manifest is None or _manifest_is_root(manifest)


def _merge(code: int, nested: int) -> int:
    return PROHIBITED if PROHIBITED in (code, nested) else max(code, nested)


_PYTEST_MAX_WORKERS = 2  # -n 0/1/2 are allowed; more fans out beyond what the host can take
_CARGO_ALIASES = {"t": "test", "b": "build", "r": "run", "c": "check", "d": "doc"}
_REDIR_RE = re.compile(r"(?:\d*|&)(?:>>?|<<?|<>)(\S*)")


class _Ctx:
    """Per-command-line state shared across segments and nested payloads."""

    def __init__(self) -> None:
        self.addopts = ""
        # The shell-box's own `bash -c` and the harness `eval '...'` envelope are
        # unwrapped once each without spending depth, so Codex and Claude Code
        # strings get the same effective nesting budget.
        self.free = {"shell", "eval"}

    def enter(self, kind: str, depth: int) -> int:
        if kind in self.free:
            self.free.discard(kind)
            return depth
        return depth + 1


def _classify_string(command: str, ctx: _Ctx, depth: int) -> int:
    if depth > _MAX_DEPTH:
        return 0  # fail open: advisory guard, never a false block on deep nesting
    result = 0
    for tokens in _segments(command):
        result = _merge(result, _classify_tokens(tokens, ctx, depth))
        if result == PROHIBITED:
            return result
    return result


def _assignment(token: str) -> tuple[str, str] | None:
    m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", token, re.S)
    return (m.group(1), m.group(2)) if m else None


def _classify_cargo(args: list[str]) -> int:
    subcommand = _CARGO_ALIASES.get(sub := _cargo_subcommand(args), sub)
    before_dd = args[:args.index("--")] if "--" in args else args
    if any(a in {"--help", "-h", "--version", "-V"} for a in before_dd) or (
            subcommand in {"install", "package"} and "--list" in before_dd):
        return HEAVY  # informational: builds nothing
    if subcommand in _CARGO_BUILD_SUBCOMMANDS | {"check"} and _cargo_workspace_wide(args):
        return PROHIBITED  # only package-scoped cargo is allowed in a seat pane
    return HEAVY  # package-scoped build/test/..., fmt, metadata, add, ...: a preferred OOM victim


def _classify_rustc(args: list[str]) -> int:
    source = any(a == "-" or a.endswith(".rs") for a in args)  # only compiling a source is heavy
    return PROHIBITED if source else HEAVY


def _drop_redirects(args: list[str]) -> list[str]:
    """Remove redirection operators (and their bare targets) from an argument list."""
    out: list[str] = []
    i = 0
    while i < len(args):
        if (m := _REDIR_RE.fullmatch(args[i])):
            i += 1 if m.group(1) else 2
        else:
            out.append(args[i])
            i += 1
    return out


def _strip_leading(tokens: list[str], addopts: str | None) -> tuple[list[str], str | None, bool]:
    """Drop leading redirects and VAR=value words; report PYTEST_ADDOPTS seen."""
    i = 0
    while i < len(tokens):
        if (m := _REDIR_RE.fullmatch(tokens[i])):
            i += 1 if m.group(1) else 2
        elif (pair := _assignment(tokens[i])):
            if pair[0] == "PYTEST_ADDOPTS":
                addopts = pair[1]
            i += 1
        else:
            break
    return tokens[i:], addopts, i > 0


def _classify_tokens(tokens: list[str], ctx: _Ctx, depth: int,
                     addopts: str | None = None) -> int:
    """Classify one simple command given as tokens (``addopts`` = env override)."""
    if depth > _MAX_DEPTH:
        return 0
    i = 0
    while i < len(tokens) and tokens[i] in _LEADING_KEYWORDS:
        i += 1
    tokens = tokens[i:]
    if tokens and tokens[0] == "function":  # `function name { body; }`
        tokens = tokens[2:]
        while tokens and tokens[0] in _LEADING_KEYWORDS:
            tokens = tokens[1:]
    if not tokens or tokens[0] in _HEADER_KEYWORDS:
        return 0
    n_before = len(tokens)
    tokens, addopts, _ = _strip_leading(tokens, addopts)
    if not tokens:  # bare assignment/redirect: sets the shell variable for later commands
        if addopts is not None:
            ctx.addopts = addopts
        return 0
    exe = os.path.basename(tokens[0])
    raw_args = tokens[1:]
    args = _drop_redirects(raw_args)

    if exe in {"export", "declare", "typeset", "readonly", "local"}:
        for arg in args:
            if (pair := _assignment(arg)) and pair[0] == "PYTEST_ADDOPTS":
                ctx.addopts = pair[1]
        return 0
    if exe == "env":
        return _classify_env(args, ctx, depth + 1, addopts)
    if exe == "eval":
        cut = next((k for k, a in enumerate(raw_args) if k and re.match(r"\d*[<>]", a)), len(raw_args))
        return _classify_string(" ".join(raw_args[:cut]), ctx, ctx.enter("eval", depth))  # eval joins operands
    if exe in {"bash", "sh", "zsh", "dash", "ksh"}:
        payload = _shell_command(raw_args)
        return _classify_string(payload, ctx, ctx.enter("shell", depth)) if payload is not None else 0

    runner = _runner_tail(exe, args)
    if runner is not None:
        return _classify_tokens(runner, ctx, depth + 1, addopts) if runner else 0

    if exe == "echo-cargo.sh":  # the fleet's sanctioned cargo entry: `echo-cargo.sh <cargo args>`
        return _classify_cargo(args[1:] if args[:1] == ["cargo"] else args)
    if re.fullmatch(r"python(?:3(?:\.\d+)*)?", exe):
        module = _python_module(args)
        if module is None or module[0] != "pytest":
            return 0
        exe, args = "pytest", module[1]
    if exe == "rustc":
        return _classify_rustc(args)
    if exe in {"pytest", "py.test"}:
        effective = addopts if addopts is not None else ctx.addopts
        return PROHIBITED if _pytest_is_parallel(effective, args) else HEAVY
    if exe == "cargo":
        return _classify_cargo(args)
    if exe.startswith("cargo-") and exe.removeprefix("cargo-") in _CARGO_BUILD_SUBCOMMANDS | {"check"}:
        return _classify_cargo([exe.removeprefix("cargo-"), *args])
    return 0


def _classify_env(args: list[str], ctx: _Ctx, depth: int, addopts: str | None) -> int:
    i = 0
    while i < len(args):
        tok = args[i]
        split_value = None
        if tok in {"-S", "--split-string"} and i + 1 < len(args):
            split_value, i = args[i + 1], i + 2
        elif tok.startswith("--split-string="):
            split_value, i = tok.split("=", 1)[1], i + 1
        if split_value is not None:
            try:
                expanded = shlex.split(split_value) + args[i:]
            except ValueError:
                return 0
            return _classify_tokens(expanded, ctx, depth, addopts)
        if tok in {"-u", "--unset", "-C", "--chdir"} and i + 1 < len(args):
            i += 2
        elif tok.startswith("-"):
            i += 1
        elif (pair := _assignment(tok)):
            if pair[0] == "PYTEST_ADDOPTS":
                addopts = pair[1]
            i += 1
        else:
            break
    return _classify_tokens(args[i:], ctx, depth, addopts) if i < len(args) else 0


def _runner_tail(exe: str, args: list[str]) -> list[str] | None:
    """Tokens of the command a prefix runner execs; None if exe is not a runner."""
    if exe in {"command", "exec", "nohup", "setsid", "builtin"}:
        if exe == "command" and any(a in {"-v", "-V"} for a in args):
            return []
        return args[_skip_options(args, {"-a"} if exe == "exec" else set()):]
    if exe in {"time", "sudo", "nice", "ionice", "stdbuf", "xargs", "timeout", "taskset"}:
        with_value = {
            "time": {"-f", "--format", "-o", "--output"},
            "sudo": {"-C", "--close-from", "-D", "--chdir", "-g", "--group", "-h", "--host",
                     "-p", "--prompt", "-R", "--chroot", "-T", "--command-timeout", "-u", "--user"},
            "nice": {"-n", "--adjustment"},
            "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid",
                       "-u", "--uid"},
            "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
            "xargs": {"-a", "--arg-file", "-d", "--delimiter", "-E", "-e", "-I", "-i", "-L", "-l",
                      "-n", "--max-args", "-P", "--max-procs", "-s", "--max-chars", "--process-slot-var"},
            "timeout": {"-k", "--kill-after", "-s", "--signal"},
            "taskset": {"-c", "--cpu-list"},
        }[exe]
        j = _skip_options(args, with_value)
        if exe == "timeout":
            j += 1  # the duration operand
        elif exe == "taskset" and not any(a in {"-c", "--cpu-list"} for a in args[:j]):
            j += 1  # mask form: taskset MASK COMMAND...
        return args[j:]
    return None


def classify_argv(argv: list[str]) -> int:
    if not argv:
        return 0
    ctx = _Ctx()
    if len(argv) > 1:
        return _classify_tokens(list(argv), ctx, 0)
    return _classify_string(argv[0], ctx, 0)


def main(argv: list[str] | None = None) -> int:
    return classify_argv(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    raise SystemExit(main())
