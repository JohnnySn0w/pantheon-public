#!/usr/bin/env python3
"""cited_hash_lint — fail on a ticket that CLAIMS a commit landed when no snapshotted origin has it.

WHY (T-2201 -> T-2272). A resolve note that cites a sha is evidence: the reader is
meant to run `git show <sha>` and check the claim. When the sha resolves to nothing
on origin, the note stops being evidence and becomes an assertion. T-2201
hand-audited seven citations and found four unreachable.

⚠️ THE FAILURE IS CREATED BY THE PUSH, WHICH IS WHY THIS IS A SWEEP AND NOT A
PRE-RESOLVE GATE. This repo's pre-push hook rebases onto origin/main before pushing.
A rebase REWRITES commits, so a sha that was correct when the note was written
becomes unknown to origin afterwards. A check that runs before the push passes and
cannot ever see the defect it is looking for. (That is also why `git rev-parse HEAD`
must be read AFTER a push, never before.)

CLONE-INDEPENDENT (T-6034). The verdict never depends on which clone runs it, and
the running clone is NEVER written to: no refs, no config, no objects under its
.git (on the HO seat it is the auto-consumer's working tree). Its tickets/ are only
READ, and its `origin` URL is the one thing taken from it. Every verdict comes from
private snapshots of ORIGINS, each fetched on every run, TREELESS (--filter=tree:0:
commit graph only, no checkout), into its OWN bare repo under
$XDG_CACHE_HOME/pantheon/cited-hash-lint/<repo>.git (default ~/.cache/...; created
on demand with `git init --bare`; refs/cited-hash-lint/{heads,tags,pull}/*, pruned
by the tool) and walked with `git -C` there:
    pantheon-config  heads, tags and GitHub PR heads of the running clone's origin
    echo-prismatic, pantheon-pwa   the same for each SIBLING_REPOS entry (URLs from
                     repos.yaml, also the seats' clones' `git remote get-url origin`)
Treeless fetching into the running clone would make it a partial clone
(repositoryformatversion 1 + a promisor remote) whose ordinary git commands then
call the sibling's origin over the network.
A claim that resolves on ANY snapshotted origin counts as LANDED, as the ruling has
it: a sibling hit is OK for ANY citation, including an unmerged echo PR head.
Clone-local objects and refs never count. Replacement refs are disabled while walking
snapshots, inherited repository/config-selection environment is stripped so `-C`
binds every Git call to the selected repository, and global/system git config is
pointed at /dev/null (origins must be reachable from the repository's OWN config
plus ssh's own ~/.ssh/config Host aliases; global `url.<base>.insteadOf` or
`core.sshCommand` are NOT honoured). Legacy grafts and shallow history are refused.
ONE shared monotonic time budget (FETCH_BUDGET_SECONDS = 720s) covers ALL fetches
and each git fetch gets only the remaining budget as its timeout; a failed, hung or
budget-exhausted fetch of ANY origin is rc 2, loud, never a partial verdict (the
unit's TimeoutStartSec=15min would otherwise SIGTERM the run silently).

UNVERIFIABLE_REPOS (pantheon-bridge, revenue-project): no origin to fetch
(pantheon-bridge is retired with no remote; revenue-project has no remote in
repos.yaml), so a claim about them cannot be checked. It is skipped ONLY when the
repo name immediately qualifies the claim: `<repo> #N`, `<repo> PR #N`,
`<repo>@<sha>`, or `(<repo> ...)` directly after the token. A nearby mention never
exempts a claim. A repo that gains a fetchable origin moves to SIBLING_REPOS. A listed sibling
that cannot be fetched (a seat without its ssh alias) is rc 2.

WHAT FAILS (exit 1), and only this:
    LANDED_CLAIM_MISSING — a token origin's snapshot does not know AND that a
                  resolve / await-merge / note log line cites as LANDED: it follows
                  "merged ... at", "merged @", "merge sha"/"merge_sha=", or
                  "PR #NNNN -> " (not "T-N #3 ->"). Wrapped (indented continuation)
                  lines of an entry are included; "into"/"locally" in the gap and a
                  negation/conditional before "merged" (not, never, would, will,
                  should, to be, cannot), a revert, planned/awaiting/pending/once context and a
                  following "after CI/once/when" are not claims; "merged into main" is. The ticket says "this
                  landed at X"; X is on no snapshotted origin. A false landed claim.
    UNREACHABLE — the commit is on origin but only via a tag or other off-head
                  trusted ref: not main, a current head, or a PR. Stale evidence.

WHAT NEVER FAILS:
    MISSING     — any other token origin does not know. Squash-merge branch shas
                  (approved <sha>, head <sha>, "at exact <sha>", patch-id, branch,
                  base) legitimately vanish from origin once the PR squashes, so a
                  cited-but-unknown token is INFO only unless it is a landed claim.
    UNLANDED    — a real origin commit on a current head or PR head, not on main.
                  Verifiable but not landed; printed, not failing.
A token that resolves to a commit on any snapshotted origin's main, head, tag or PR
head is never a LANDED_CLAIM_MISSING regardless of the words around it. Tokens are
case-normalised (08D426E935 is 08d426e935) before lookup.

A token must also look CITED — inside backticks, or introduced by a word like
"commit"/"landed"/"at" — or be a narrow landed claim, before it is considered at
all. A bare hex string in prose is not a citation.

Usage:
    python3 tools/cited_hash_lint.py                # sweep tickets/, exit 1 on a false landed claim or UNREACHABLE
    python3 tools/cited_hash_lint.py --info         # also list MISSING (informational)
    python3 tools/cited_hash_lint.py --path P ...   # sweep specific files/dirs
"""
from __future__ import annotations

import argparse
import bisect
import os
import pathlib
import pwd
import re
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field

REPO = pathlib.Path(__file__).resolve().parent.parent

# 7-40 hex chars, not part of a longer alphanumeric run. Lower bound 7 because
# that is git's short-sha floor; below it the false-positive rate explodes.
_HEX = r"(?<![0-9a-zA-Z])([0-9a-f]{7,40})(?![0-9a-zA-Z])"

# A token only counts as a CITATION if it is quoted, or introduced by a word that
# means "this is a commit". Everything else is prose that happens to be hex.
_CITED = re.compile(
    "|".join((
        r"`" + _HEX + r"`",                                          # `abc1234`
        r"(?:commit|landed|landing|lands|at|sha|rev|in)\s+" + _HEX,   # landed abc1234
        r"(?:^|\s)@" + _HEX,                                         # @abc1234
    )),
    re.I | re.M,
)

STATUS_OK, STATUS_MISSING = "OK", "MISSING"
STATUS_UNREACHABLE, STATUS_UNLANDED = "UNREACHABLE", "UNLANDED"
STATUS_LANDED_CLAIM_MISSING = "LANDED_CLAIM_MISSING"

# T-6034 (orchestrator ruling b): the ONLY unknown-to-origin tokens that fail are those a
# transition-log resolve / await-merge / note line cites as LANDED. Deliberately
# narrow: squash-merge branch shas ("approved X", "head X", "at exact X") vanish
# from origin by design and stay info-only MISSING.
_LOG_LINE = re.compile(
    r"^\s*-\s+\d{4}-\d\d-\d\dT[\d:.]+Z\s+\[[^\]]+\]\s+"
    r"(?:resolved?|awaiting-merge|await-merge|note)\b(?P<rest>.*)$",
    re.I,
)
_SHA_NAMED = r"(?<![0-9a-zA-Z])(?P<sha>[0-9a-f]{7,40})(?![0-9a-zA-Z])"
_LANDED_CLAIM = tuple(re.compile(p, re.I) for p in (
    # "merged at X" / "merged PR #N at X" / "merged ... at X": the gap may not
    # contain another "at", so "(approved at exact X)" never reaches the token.
    r"\bmerged\b(?P<gap>(?:(?!\bat\b)[^\n.;]){0,60}?)\bat\s+[`@]?" + _SHA_NAMED,
    # "merged @X"
    r"\bmerged\s+@" + _SHA_NAMED,
    # "merge sha X" / "merge_sha=X" (also the gated_merge ledger form)
    r"\bmerge[_ ]sha\b\s*[=:]?\s*[`@]?" + _SHA_NAMED,
    # "#NNNN -> X" PR-merge phrase
    r"#\d+\s*(?:->|\u2192)\s*[`@]?" + _SHA_NAMED,
))
_NOT_LANDED_WORD = re.compile(
    r"\b(?:approved?|head|branch|base|patch-id|exact|locally|revert(?:ed|s)?|rolled back)\b", re.I)
# "merged origin/main into agent/T-1 at X" is a local merge; "merged into main at X"
# and "merged into origin/main at X" are genuine claims.
_INTO_NOT_MAIN = re.compile(r"\binto\b(?!\s+(?:origin/)?main\b)", re.I)
# Future / planned / pending context: "planned: merge sha X after CI",
# "awaiting PR #2001 -> X once green".
_FUTURE_BEFORE = re.compile(
    r"\b(?:plann(?:ed|ing)|awaiting|pending|expected|upcoming|once)\b", re.I)
_FUTURE_AFTER = re.compile(r"^\W{0,3}(?:after\s+CI|once|when|pending)\b", re.I)
# "NOT merged at X", "would be merged at X", "to be merged at X": not a claim.
_NEGATED_BEFORE = re.compile(
    r"\b(?:not|never|would|will|should|to|can't|cannot|can not)\s+(?:be\s+)?"
    r"(?:yet\s+)?$", re.I)
# "T-6034 #3 -> X": the #N is a ticket-scoped item number, not a PR number.
_TICKET_BEFORE = re.compile(r"\bT-\d+\W{0,3}$", re.I)
_NOT_LANDED_BEFORE = re.compile(
    r"\b(?:approved?|head|branch|base|patch-id|at exact)\W*$", re.I)

SNAPSHOT_ROOT = "refs/cited-hash-lint"
SNAPSHOT_HEADS = f"{SNAPSHOT_ROOT}/heads"
SNAPSHOT_TAGS = f"{SNAPSHOT_ROOT}/tags"
SNAPSHOT_PULLS = f"{SNAPSHOT_ROOT}/pull"


# Sibling repos whose ORIGIN is also fetched (treeless, commits only) into the same
# private store, under refs/cited-hash-lint/<repo>/{heads,tags,pull}/*. A claim
# token that resolves on any of them is LANDED: tickets here routinely cite echo
# merges. URL source: repos.yaml `remotes[role=primary].url` (also the seats'
# existing clones: `git -C ~/echo-prismatic remote get-url origin`). A sibling that
# cannot be fetched is a loud rc-2 failure, never a partial verdict.
SIBLING_REPOS = {
    "echo-prismatic": "git@github-echo-prismatic:example-org/echo-prismatic.git",
    "pantheon-pwa": "git@github-pantheon-pwa:example-org/pantheon-pwa.git",
}

# Where each origin's private treeless bare repo lives (pantheon-config's own
# origin and every sibling). NEVER the running clone: a treeless fetch turns its
# target into a partial clone (repositoryformatversion 1 + a promisor remote), and
# even a plain ref fetch would put private refs and objects into a clone that, on
# the HO seat, is the auto-consumer's working tree. Nothing is ever written under
# the running clone's .git; its tickets/ are only READ. Tests set CACHE_ROOT.
ORIGIN_CACHE_NAME = "pantheon-config"
CACHE_ROOT: pathlib.Path | None = None


def _cache_path(name: str) -> pathlib.Path:
    root = CACHE_ROOT
    if root is None:
        base = os.environ.get("XDG_CACHE_HOME") or str(
            pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache")
        root = pathlib.Path(base) / "pantheon" / "cited-hash-lint"
    return pathlib.Path(root) / f"{name}.git"


def _ensure_cache_bare(name: str) -> pathlib.Path:
    path = _cache_path(name)
    if not (path / "HEAD").is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        r = _git("init", "--bare", "-q", str(path), cwd=path.parent)
        if r.returncode != 0:
            raise TrustedSnapshotError(
                f"cannot create snapshot cache {path}: {r.stderr.strip()}")
    return path


# Repos whose origin cannot be fetched at all, so a claim about them can never be
# verified. pantheon-bridge is RETIRED with no remote; revenue-project has no remote in
# repos.yaml (checked 2026-11-16). pantheon-pwa has a repos.yaml remote and is a
# SIBLING (fetched); only a seat without its ssh alias cannot, and that seat's run
# is rc 2 by design. A claim about an unverifiable repo is skipped ONLY when the
# repo name immediately qualifies it (see _qualified_unverifiable_repo).
UNVERIFIABLE_REPOS = ("pantheon-bridge", "revenue-project")


class TrustedSnapshotError(RuntimeError):
    """Origin's trusted ref snapshot could not be fetched or constructed."""


@dataclass(frozen=True)
class TrustedCommitSnapshot:
    """Commit reachability derived exclusively from fetched origin-owned refs."""

    ref: str
    main_commits: frozenset[str]
    head_pr_commits: frozenset[str]
    all_commits: tuple[str, ...]
    # repo name -> sorted commit ids of that sibling repo's origin heads, tags
    # and PR heads (T-6034 orchestrator ruling). A claim found here counts as LANDED.
    sibling_commits: dict = field(default_factory=dict)


_GIT_REPOSITORY_LOCAL_ENV = frozenset({
    # `git rev-parse --local-env-vars` on the supported Git substrate. Keep the
    # contract test in test_cited_hash_lint.py in sync when Git adds a variable.
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
})
_GIT_CONFIG_INJECTION_ENV = frozenset({
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_SYSTEM",
})
_GIT_REPOSITORY_SELECTION_ENV = frozenset({
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_EXEC_PATH",
    "GIT_NAMESPACE",
})
_GIT_DYNAMIC_CONFIG_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def _sanitized_git_environment() -> dict[str, str]:
    """Preserve auth/transport env while removing repository/config authority."""
    child_env = os.environ.copy()
    blocked = (
        _GIT_REPOSITORY_LOCAL_ENV
        | _GIT_CONFIG_INJECTION_ENV
        | _GIT_REPOSITORY_SELECTION_ENV
    )
    for name in list(child_env):
        if name in blocked or name.startswith(_GIT_DYNAMIC_CONFIG_PREFIXES):
            child_env.pop(name, None)
    # Do not let either caller-selected or runner-global configuration rewrite
    # origin URLs or graph semantics. The repository's own config remains the
    # sole source for remote.origin.*; auth/transport environment is preserved.
    child_env["GIT_CONFIG_GLOBAL"] = os.devnull
    child_env["GIT_CONFIG_SYSTEM"] = os.devnull
    child_env["GIT_CONFIG_NOSYSTEM"] = "1"
    child_env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    child_env.pop("XDG_CONFIG_HOME", None)
    return child_env


# ONE shared monotonic budget for ALL fetches (origin plus every sibling), so a
# slow remote can never run the unit past its TimeoutStartSec=15min and get
# SIGTERMed silently: when the budget is spent the run fails loudly with rc 2. Each
# git fetch is given only the REMAINING budget as its subprocess timeout.
FETCH_BUDGET_SECONDS = 720


def _git(*args, cwd=REPO, input=None, env=None, timeout=None):
    child_env = _sanitized_git_environment()
    if env:
        child_env.update(env)
    return subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, input=input, env=child_env,
                          timeout=timeout)


def cited_tokens(text: str) -> list[str]:
    """Distinct hex tokens that appear in a citation position, in order."""
    out, seen = [], set()
    for m in _CITED.finditer(text):
        tok = next((g for g in m.groups() if g), None)
        tok = tok.lower() if tok else tok
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _qualified_unverifiable_repo(rest: str, m) -> bool:
    """True when an UNVERIFIABLE repo name IMMEDIATELY qualifies this claim.

    Only these forms (a nearby mention does not count):
      `<repo> #N` / `<repo> PR #N` directly before the claim phrase or inside it
      (`revenue-project #43 merged @sha`, `merged revenue-project PR #9 at sha`,
      `revenue-project #60 -> sha`), `<repo>@<sha>`, or a parenthetical directly after
      the token that is exactly `(<repo>` then `,` or `)` or ` PR`.
    """
    pre = rest[:m.start()]
    inside = rest[m.start():m.start("sha")]
    after = rest[m.end("sha"):]
    for repo in UNVERIFIABLE_REPOS:
        r = re.escape(repo)
        if (re.search(rf"\b{r}\s+(?:PR\s+)?#\d+\W{{0,2}}$", pre, re.I)
                or (inside.startswith("#")
                    and re.search(rf"\b{r}\s+(?:PR\s+)?$", pre, re.I))
                or re.search(rf"\b{r}\s+(?:PR\s+)?#\d+", inside, re.I)
                or re.search(rf"\b{r}@$", rest[:m.start("sha")], re.I)
                or re.match(rf"\s*\(\s*{r}(?=\s*[,)]|\s+PR\b)", after, re.I)):
            return True
    return False


def landed_claim_tokens(text: str) -> list[str]:
    """Lowercased tokens a resolve/await-merge/note log entry cites as LANDED.

    Narrow by design (see _LANDED_CLAIM); claims immediately qualified by an
    UNVERIFIABLE_REPOS name are skipped. Only transition-log entries (first line plus
    indented continuation lines) of those three kinds are read; the same phrase in
    a ticket body or any other entry is ignored.
    """
    out, seen = [], set()
    for rest in _qualifying_entries(text):
        for pat in _LANDED_CLAIM:
            for m in pat.finditer(rest):
                gap = m.groupdict().get("gap") or ""
                clause = re.split(r"[;.]", rest[:m.start()])[-1]
                if _NOT_LANDED_WORD.search(gap) or _INTO_NOT_MAIN.search(gap) or \
                        _FUTURE_BEFORE.search(clause) or \
                        _FUTURE_AFTER.search(rest[m.end("sha"):]) or \
                        _NOT_LANDED_BEFORE.search(rest[:m.start()]) or \
                        _NEGATED_BEFORE.search(rest[:m.start()]) or \
                        (m.group(0).lstrip().startswith("#")
                         and _TICKET_BEFORE.search(rest[:m.start()])) or \
                        _qualified_unverifiable_repo(rest, m):
                    continue
                tok = m.group("sha").lower()
                if tok not in seen:
                    seen.add(tok)
                    out.append(tok)
    return out


_ENTRY_START = re.compile(r"^\s*-\s+\d{4}-\d\d-\d\dT[\d:.]+Z\s+\[")


def _qualifying_entries(text: str) -> list[str]:
    """Bodies of resolve / await-merge / note log entries, wrapped lines joined.

    An entry runs from its "- <ts> [who] <verb>" line through the indented
    continuation lines that follow, up to the next entry, a blank line or an
    unindented line."""
    entries: list[list[str]] = []
    cur: list[str] | None = None
    for line in text.splitlines():
        if _ENTRY_START.match(line):
            head = _LOG_LINE.match(line)
            cur = [head.group("rest")] if head else None
            if cur is not None:
                entries.append(cur)
        elif cur is not None and line[:1] in (" ", "\t") and line.strip():
            cur.append(line.strip())
        else:
            cur = None
    return [" ".join(e) for e in entries]


def classify(token: str, *, snapshot: TrustedCommitSnapshot) -> str:
    """OK / MISSING / UNLANDED / UNREACHABLE for one token.

    ⚠️ THE UNLANDED SPLIT CAME OUT OF THE LINT'S OWN FIRST RUN and it matters for
    the reason this ticket exists at all — a noisy gate gets ignored. Of the first
    19 hits, `2e876bb5f` turned out to be a REAL commit sitting on
    origin/agent/T-2261: a reader CAN verify it, it simply has not landed. That is
    a different and much weaker finding than an origin-authenticated commit that
    is no longer carried by main, a current head, or a PR. Collapsing the two
    would put in-flight citations in the off-head bucket and make the gate cry
    wolf on every active branch reference.

    T-4537: a PR head (fetched by main) counts as a ref here too. The
    fleet squash-merges and deletes agent/<ticket> branches, which orphaned every
    review-time citation of a branch head (157 NEW on 2026-10-04). GitHub keeps
    refs/pull/<N>/head forever, so the reader can still verify them via the PR.
    """
    return classify_many([token], snapshot=snapshot)[token]


def _origin_branch(ref: str) -> str:
    if ref.startswith("origin/"):
        branch = ref[len("origin/"):]
    elif ref.startswith("refs/heads/"):
        branch = ref[len("refs/heads/"):]
    elif ref == "HEAD" or ref.startswith("refs/"):
        raise TrustedSnapshotError(
            f"--ref {ref!r} is not an origin head; use origin/<branch>"
        )
    else:
        branch = ref
    if not branch or branch.startswith("-") or ".." in branch:
        raise TrustedSnapshotError(f"invalid origin branch in --ref {ref!r}")
    return branch


_NO_REPLACE_ENV = {"GIT_NO_REPLACE_OBJECTS": "1"}


def _repository_metadata_path(name: str, *, cwd=REPO) -> pathlib.Path:
    r = _git(
        "rev-parse", "--path-format=absolute", "--git-path", name,
        cwd=cwd, env=_NO_REPLACE_ENV,
    )
    if r.returncode != 0 or not r.stdout.strip():
        raise TrustedSnapshotError(
            f"cannot locate repository metadata {name}: {r.stderr.strip()}"
        )
    return pathlib.Path(r.stdout.strip())


def _reject_incomplete_or_grafted_history(*, cwd=REPO) -> None:
    for name, reason in (
        ("info/grafts", "clone-local grafts rewrite trusted history"),
        ("shallow", "shallow history is incomplete"),
    ):
        path = _repository_metadata_path(name, cwd=cwd)
        try:
            observed = path.lstat()
            present = (
                not stat.S_ISREG(observed.st_mode)
                or observed.st_size > 0
            )
        except FileNotFoundError:
            present = False
        except OSError as exc:
            raise TrustedSnapshotError(
                f"cannot inspect repository metadata {path}: {exc}"
            ) from exc
        if present:
            raise TrustedSnapshotError(f"{reason}; refusing trusted snapshot ({path})")


def _commit_refs(prefix: str, *, cwd=REPO) -> list[str]:
    r = _git(
        "for-each-ref", "--format=%(refname)%00%(objecttype)%00%(*objecttype)",
        prefix, cwd=cwd, env=_NO_REPLACE_ENV,
    )
    if r.returncode != 0:
        raise TrustedSnapshotError(
            f"cannot enumerate trusted refs {prefix}: {r.stderr.strip()}"
        )
    refs = []
    for line in r.stdout.splitlines():
        parts = line.split("\0")
        if len(parts) == 3 and (parts[1] == "commit" or parts[2] == "commit"):
            refs.append(parts[0])
    return refs


def _strict_rev_set(revs: list[str], *, cwd=REPO) -> set[str]:
    if not revs:
        return set()
    r = _git("rev-list", *revs, cwd=cwd, env=_NO_REPLACE_ENV)
    if r.returncode != 0:
        raise TrustedSnapshotError(
            f"cannot walk trusted refs: {r.stderr.strip()}"
        )
    return set(r.stdout.split())


def _snapshot_from_refs(*, cwd=REPO, ref: str = "origin/main") -> TrustedCommitSnapshot:
    _reject_incomplete_or_grafted_history(cwd=cwd)
    branch = _origin_branch(ref)
    main_ref = f"{SNAPSHOT_HEADS}/{branch}"
    heads = _commit_refs(SNAPSHOT_HEADS, cwd=cwd)
    pulls = _commit_refs(SNAPSHOT_PULLS, cwd=cwd)
    tags = _commit_refs(SNAPSHOT_TAGS, cwd=cwd)
    if main_ref not in heads:
        raise TrustedSnapshotError(
            f"trusted origin snapshot has no head for {ref!r}"
        )
    main_commits = _strict_rev_set([main_ref], cwd=cwd)
    head_pr_commits = _strict_rev_set(heads + pulls, cwd=cwd)
    all_commits = _strict_rev_set(heads + pulls + tags, cwd=cwd)
    siblings = {}
    for name in SIBLING_REPOS:
        bare = _cache_path(name)
        _reject_incomplete_or_grafted_history(cwd=bare)
        refs = _commit_refs(SNAPSHOT_ROOT, cwd=bare)
        if not refs:
            raise TrustedSnapshotError(
                f"trusted snapshot of sibling repo {name} has no commit refs")
        siblings[name] = tuple(sorted(_strict_rev_set(refs, cwd=bare)))
    return TrustedCommitSnapshot(
        ref=ref,
        main_commits=frozenset(main_commits),
        head_pr_commits=frozenset(head_pr_commits),
        all_commits=tuple(sorted(all_commits)),
        sibling_commits=siblings,
    )


def _fetch_refs(remote: str, prefix: str, *, cwd, label: str, deadline: float,
                filter_spec: str | None = None) -> None:
    refspecs = (
        f"+refs/heads/*:{prefix}/heads/*",
        f"+refs/tags/*:{prefix}/tags/*",
        f"+refs/pull/*/head:{prefix}/pull/*",
    )
    extra = (f"--filter={filter_spec}",) if filter_spec else ()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TrustedSnapshotError(
            f"cannot fetch trusted {label} snapshot: shared fetch budget of "
            f"{FETCH_BUDGET_SECONDS}s exhausted")
    try:
        r = _git(
            "fetch", "-q", "--no-tags", "--prune", *extra, remote, *refspecs,
            cwd=cwd, env=_NO_REPLACE_ENV, timeout=remaining,
        )
    except subprocess.TimeoutExpired as exc:
        raise TrustedSnapshotError(
            f"cannot fetch trusted {label} snapshot: git fetch exceeded the "
            f"shared {FETCH_BUDGET_SECONDS}s timeout budget"
        ) from exc
    if r.returncode != 0:
        detail = r.stderr.strip() or r.stdout.strip() or "unknown git fetch error"
        raise TrustedSnapshotError(f"cannot fetch trusted {label} snapshot: {detail}")


def _origin_url(cwd) -> str:
    r = _git("remote", "get-url", "origin", cwd=cwd, env=_NO_REPLACE_ENV)
    url = r.stdout.strip()
    if r.returncode != 0 or not url:
        raise TrustedSnapshotError(
            f"cannot read the running clone's origin url: {r.stderr.strip()}")
    if "://" not in url and not re.match(r"^[\w.-]+@[\w.-]+:", url):
        # A local-path origin: make it absolute and a file:// URI (a treeless fetch
        # from a bare path is refused: "promisor remote name cannot begin with '/'").
        local = pathlib.Path(url)
        if not local.is_absolute():
            local = (pathlib.Path(cwd) / url)
        if local.exists():
            url = local.resolve().as_uri()
    return url


def _fetch_trusted_origin_snapshot(
    *, cwd=REPO, ref: str = "origin/main",
) -> TrustedCommitSnapshot:
    """Fetch every origin into its OWN bare cache repo and build the snapshot.

    The running clone `cwd` contributes only its origin URL (read-only). All
    fetches are treeless (commit graph only, no checkout)."""
    url = _origin_url(cwd)
    origin_bare = _ensure_cache_bare(ORIGIN_CACHE_NAME)
    _reject_incomplete_or_grafted_history(cwd=origin_bare)
    deadline = time.monotonic() + FETCH_BUDGET_SECONDS
    _fetch_refs(url, SNAPSHOT_ROOT, cwd=origin_bare, label="origin",
                deadline=deadline, filter_spec="tree:0")
    for name, sibling_url in SIBLING_REPOS.items():
        _fetch_refs(sibling_url, SNAPSHOT_ROOT, cwd=_ensure_cache_bare(name),
                    label=f"sibling {name}", deadline=deadline,
                    filter_spec="tree:0")
    return _snapshot_from_refs(cwd=origin_bare, ref=ref)


def _resolve_trusted_prefix(token: str, snapshot: TrustedCommitSnapshot) -> str | None:
    commits = snapshot.all_commits
    index = bisect.bisect_left(commits, token)
    if index == len(commits) or not commits[index].startswith(token):
        return None
    if index + 1 < len(commits) and commits[index + 1].startswith(token):
        return None
    return commits[index]


def _on_a_sibling_origin(token: str, snapshot: TrustedCommitSnapshot) -> bool:
    """Token is a unique commit prefix on a sibling repo's origin snapshot."""
    token = token.lower()
    for commits in snapshot.sibling_commits.values():
        i = bisect.bisect_left(commits, token)
        if i < len(commits) and commits[i].startswith(token) and not (
                i + 1 < len(commits) and commits[i + 1].startswith(token)):
            return True
    return False


def classify_many(tokens, *, snapshot: TrustedCommitSnapshot) -> dict[str, str]:
    """Classify tokens against one explicit, origin-authenticated snapshot.

    T-4529 batching is preserved: the snapshot is built in a constant number of
    git calls, and every token is resolved by binary search over its sorted commit
    IDs. No token is ever resolved through the runner clone's whole object DB.
    """
    tokens = list(dict.fromkeys(tokens))
    if not tokens:
        return {}
    out = {}
    for token in tokens:
        commit = _resolve_trusted_prefix(token.lower(), snapshot)
        if commit is None:
            out[token] = (STATUS_OK if _on_a_sibling_origin(token, snapshot)
                          else STATUS_MISSING)
        elif commit in snapshot.main_commits:
            out[token] = STATUS_OK
        elif commit in snapshot.head_pr_commits:
            out[token] = STATUS_UNLANDED
        else:
            out[token] = STATUS_UNREACHABLE
    return out


# ---------------------------------------------------------------------------
# T-2401: standing vs NEW findings.
#
# The weekly unit exits 1 whenever any failing citation exists (a false landed
# claim or an UNREACHABLE one), and the standing set does not shrink: T-2347
# audited it and REFUSED to rewrite append-only transition logs to make a lint go
# green, which is the correct call. So the number reads the same every week — and
# under T-2237(a) the unit-failure path is classified URGENT. A weekly urgent page
# for a static number teaches the reader to skip urgent pages, which un-earns
# exactly the attention T-2237 bought. The T-2360 stamper fix means NEW stale
# citations should now be rare, so new-vs-standing is precisely where the signal is.
#
# Visibility is not the problem; PAGING is. The standing set still prints in
# full on every run — it is only removed from the exit code.
BASELINE_PATH = REPO / "tools" / "cited_hash_lint_baseline.txt"


def load_baseline(path=None) -> set[tuple[str, str]]:
    """{(token, path)} accepted as standing, unfixable history.

    Keyed on the PAIR, matching cited_ticket_lint_baseline's reasoning: an
    exemption must name the exact citation it excuses. The same bad hash cited
    somewhere new is a new finding, and a file that moves loses its exemption
    and re-reports — the safe direction, since it fails toward showing a finding
    rather than toward hiding one.
    """
    p = pathlib.Path(path or BASELINE_PATH)
    out: set[tuple[str, str]] = set()
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return out  # absent baseline == nothing exempt, i.e. today's behaviour
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            out.add((parts[0], parts[1]))
    return out


def partition_baseline(findings, baseline):
    """(new, standing, stale_rows) — what fails, what only prints, what to prune.

    stale_rows are baseline entries NOT observed in this sweep: the citation was
    repaired, or the file moved. They are reported because a dead exemption is a
    loaded gun — it silently pre-authorises whatever later reoccupies that exact
    (token, path) pair. Reported, never fatal: pruning is housekeeping, and
    failing the weekly run over it would recreate the noise this ticket removes.

    T-4537: pairs compare with the ticket STATE dir folded out
    (tickets/{inbox,active,done}/T-N.md). A ticket changing state is the same
    document, so a baselined citation in an open ticket must not re-page when it
    resolves. A genuine move (any other path change) still loses its exemption.
    """
    def key(tok, path):
        return tok, _STATE_DIR.sub(r"\1*/", path)

    exempt = {key(tok, path) for tok, path in baseline}
    observed = {key(tok, path) for path, tok in findings}
    new = [(path, tok) for path, tok in findings if key(tok, path) not in exempt]
    standing = [(path, tok) for path, tok in findings if key(tok, path) in exempt]
    stale_rows = sorted(row for row in baseline if key(*row) not in observed)
    return new, standing, stale_rows


_STATE_DIR = re.compile(r"^(tickets/)(?:inbox|active|done)/")


def _write_baseline(path, findings) -> None:
    """Rewrite the baseline. Only ever from an explicit --update-baseline run.

    `findings` is the failing set: LANDED_CLAIM_MISSING plus UNREACHABLE rows."""
    header = (
        "# cited_hash_lint baseline — failing citations accepted as standing.\n"
        "#\n"
        "# Two failing classes land here, both judged against origin's own snapshot\n"
        "# (never the running clone's objects): LANDED_CLAIM_MISSING (a resolve /\n"
        "# await-merge / note line says a sha landed, 'merged at' / 'merge sha' /\n"
        "# '#NNNN -> sha', and origin has no such commit) and UNREACHABLE (on origin\n"
        "# only via a tag or off-head ref). Info-only MISSING tokens are never listed.\n"
        "# They are listed here because the surfaces carrying them are append-only:\n"
        "# T-2347 audited the original set and REFUSED to rewrite transition logs to\n"
        "# make a lint go green, and that refusal stands. The T-6034 re-baseline rows\n"
        "# are claims whose sha is on none of the snapshotted origins (pantheon-config,\n"
        "# echo-prismatic, pantheon-pwa); claims about UNVERIFIABLE repos\n"
        "# (pantheon-bridge, revenue-project) are skipped only when the repo name\n"
        "# immediately qualifies them, so they are not listed. Without\n"
        "# this file the weekly sweep pages URGENT on the same unchanging number\n"
        "# forever (T-2237(a) classifies unit-failure as urgent), which teaches the\n"
        "# reader to skip urgent pages.\n"
        "#\n"
        "# A row does NOT declare a citation correct. It records that the citation\n"
        "# is wrong and unfixable in place, and removes it from the EXIT CODE only —\n"
        "# every row still prints in full on every run.\n"
        "#\n"
        "# DO NOT add rows to silence a NEW finding. A new failing hash means a\n"
        "# citation was written without re-reading the landed sha after the push;\n"
        "# fix the citation. Since the T-2360 stamper fix these should be rare, and\n"
        "# rarity is the whole signal this file protects.\n"
        "#\n"
        "# Keyed on (token, path): an exemption names the exact citation it excuses,\n"
        "# so the same bad hash cited somewhere new still reports, and a moved file\n"
        "# loses its exemption and re-reports.\n"
        "#\n"
        "# format: <token> <path>\n\n"
    )
    body = "".join(f"{tok} {path}\n" for path, tok in sorted(findings))
    pathlib.Path(path).write_text(header + body, encoding="utf-8")


def sweep(paths, *, snapshot: TrustedCommitSnapshot, cwd=REPO) -> dict:
    files: list[pathlib.Path] = []
    for p in paths:
        p = pathlib.Path(p)
        files.extend(sorted(p.rglob("*.md")) if p.is_dir() else [p])
    findings = {STATUS_MISSING: [], STATUS_UNREACHABLE: [], STATUS_UNLANDED: [],
                STATUS_LANDED_CLAIM_MISSING: []}
    cited: list[tuple[pathlib.Path, list[str], set[str]]] = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        landed = landed_claim_tokens(text)
        toks = list(dict.fromkeys(cited_tokens(text) + landed))
        cited.append((f, toks, set(landed)))
    status = classify_many(
        [t for _, toks, _ in cited for t in toks], snapshot=snapshot,
    )
    for f, toks, landed in cited:
        for tok in toks:
            st = status[tok]
            if st == STATUS_MISSING and tok in landed:
                st = STATUS_LANDED_CLAIM_MISSING
            if st != STATUS_OK:
                findings[st].append((str(f.relative_to(cwd) if cwd in f.parents
                                         else f), tok))
    findings["files_scanned"] = len(files)
    return findings


def main(argv=None, *, cwd=REPO) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--path", action="append", default=None,
                    help="file or dir to sweep (repeatable; default tickets/)")
    ap.add_argument("--info", action="store_true",
                    help="also list MISSING tokens (informational, never fails)")
    ap.add_argument(
        "--ref", default="origin/main",
        help="trusted origin head to compare against (default origin/main; "
             "local refs such as HEAD are refused)",
    )
    ap.add_argument("--baseline", default=None,
                    help=f"baseline file (default {BASELINE_PATH.name})")
    ap.add_argument("--update-baseline", action="store_true",
                    help="rewrite the baseline from this run's failing findings "
                         "(LANDED_CLAIM_MISSING + UNREACHABLE, judged against "
                         "origin's snapshot). NEVER "
                         "wire this into the scheduled unit — a finding that "
                         "can become 'standing' without a reviewable commit is "
                         "the suppress-by-default failure this baseline exists "
                         "to avoid.")
    args = ap.parse_args(argv)

    paths = args.path or [pathlib.Path(cwd) / "tickets"]
    # Build origin authority before reading or writing baseline state. A failed
    # fetch/ref snapshot is not a partial verdict and must not rewrite evidence.
    try:
        snapshot = _fetch_trusted_origin_snapshot(cwd=cwd, ref=args.ref)
    except TrustedSnapshotError as exc:
        print(f"[cited_hash_lint] trusted origin snapshot failed: {exc}", file=sys.stderr)
        return 2
    f = sweep(paths, snapshot=snapshot, cwd=cwd)

    unreachable, missing = f[STATUS_UNREACHABLE], f[STATUS_MISSING]
    unlanded = f[STATUS_UNLANDED]
    landed_missing = f.get(STATUS_LANDED_CLAIM_MISSING, [])
    failing = sorted(landed_missing + unreachable)
    print(f"[cited_hash_lint] {f['files_scanned']} file(s); "
          f"{len(landed_missing)} LANDED_CLAIM_MISSING, "
          f"{len(unreachable)} UNREACHABLE, {len(unlanded)} UNLANDED, "
          f"{len(missing)} MISSING (info)")
    if unlanded:
        print(f"  ⚠️ UNLANDED — a trusted origin commit on a current head or PR head, NOT on {args.ref}. "
              f"Verifiable, but do not describe it as landed:")
        for path, tok in unlanded:
            print(f"    {tok}  {path}")
    if args.info and missing:
        print("  MISSING (no unique commit in the trusted origin snapshot — "
              "usually noise or a clone-local/unpublished commit; informational):")
        for path, tok in missing:
            print(f"    {tok}  {path}")
    baseline = load_baseline(args.baseline)
    new, standing, stale_rows = partition_baseline(failing, baseline)

    if standing:
        print(f"  ({len(standing)} STANDING — false landed claims / off-head "
              f"citations, in the baseline, NOT failing this run. Defects in "
              f"append-only history that T-2347 refused to rewrite; see "
              f"cited_hash_lint_baseline.txt)")
        for path, tok in standing:
            print(f"    {tok}  {path}")
    if stale_rows:
        # Not fatal — see partition_baseline. Surfaced because an exemption that
        # outlives its finding pre-authorises whatever next occupies that pair.
        print(f"  ({len(stale_rows)} baseline row(s) no longer observed — the "
              f"citation was repaired or the file moved. Prune them:)")
        for tok, path in stale_rows:
            print(f"    {tok}  {path}")

    if args.update_baseline:
        _write_baseline(args.baseline or BASELINE_PATH, failing)
        print(f"  wrote {len(failing)} row(s) to "
              f"{args.baseline or BASELINE_PATH}. This is a DELIBERATE act: "
              f"review the diff and commit it, so nothing becomes 'standing' "
              f"without a reviewable change.")
        return 0

    if not new:
        print(f"  clean — no NEW false landed claims or unreachable citations "
              f"({len(standing)} standing, unchanged)")
        return 0
    print(f"  ⛔ {len(new)} NEW failing citation(s): either a resolve/await-merge/"
          f"note line claims a sha LANDED ('merged at' / 'merge sha' / '#NNNN -> ') "
          f"that no snapshotted origin (pantheon-config, echo-prismatic, pantheon-pwa) has, or an origin commit is carried only by a "
          f"tag/off-head ref, not by {args.ref}, a current origin head, or a PR head:")
    for path, tok in new:
        print(f"    {tok}  {path}")
    print("  Fix by re-reading the LANDED hash (`git rev-parse HEAD` AFTER the "
          "push — this repo's pre-push hook rebases and rewrites it) and "
          "correcting the citation.")
    print("  Do NOT baseline a new finding to silence it: the baseline records "
          "unfixable published history, not inconvenient results.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
