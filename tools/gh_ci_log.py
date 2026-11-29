#!/usr/bin/env python3
"""Read a failed GitHub Actions job log through the credential proxy (T-7197).

Orchestrator seats merge their own approved branches (T-6412) and need to read their own red CI
runs without asking a seat that has `gh` auth. The proxy grant `cred:github/engineer` allows GET on
`/repos/<owner>/<repo>/actions/jobs` and `/check-runs`. GitHub answers a job-log request with a 302
to a short-lived signed URL on its log storage. This tool follows that redirect itself, WITHOUT any
credential, and only to GitHub's own log-storage hosts.

    python3 tools/gh_ci_log.py --repo pantheon-config --run 45394699058      # every failed job in the run
    python3 tools/gh_ci_log.py --repo pantheon-config --job 138447243205     # one job
    ... --tail 80     # also print the last N lines (default 40)

Run it under `sg pantheon-credproxy-clients -c '...'` if the session predates the group grant.
"""

from __future__ import annotations

import argparse
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import gated_merge as gm  # noqa: E402  (proxy grant, owner, repos, JSON helper)

#: Hosts GitHub redirects job logs to. Exact suffix match on a dot boundary, https only.
#: `*.blob.core.windows.net` is any Azure storage account, not only GitHub's. That is acceptable because the
#: Location comes from api.github.com through the proxy and the follow-up GET carries no credential at all.
REDIRECT_HOST_SUFFIXES = (".actions.githubusercontent.com", ".blob.core.windows.net")
FAILURE_RE = re.compile(r"(^FAILED |^ERROR |^E\s{2,}|##\[error\]|Traceback \(most recent call last\)|\berror(\[E\d+\])?:)")
_TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT[0-9:.]+Z ")
MAX_LOG_BYTES = 64 * 1024 * 1024


def parse_response(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    m = re.match(rb"HTTP/1\.[01] ([0-9]{3})", lines[0] if lines else b"")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        k, sep, v = line.partition(b":")
        if sep:
            headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()
    return (int(m.group(1)) if m else 0), headers, body


def redirect_allowed(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host.endswith(s) and len(host) > len(s) for s in REDIRECT_HOST_SUFFIXES)


def failure_lines(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        line = _TS_RE.sub("", line)
        if FAILURE_RE.search(line):
            out.append(line)
    return out


def failed_steps(text: str) -> list[list[str]]:
    """Each step that ended in ``##[error]``: from its ``##[group]Run`` header to the error line, timestamps stripped.
    This is what a human reads first; marker matching alone misses checks that print a plain sentence."""
    steps, current = [], []
    for raw in text.splitlines():
        line = _TS_RE.sub("", raw)
        if line.startswith("##[group]Run "):
            current = [line]
        elif current:
            current.append(line)
            if line.startswith("##[error]"):
                steps.append([ln for ln in current if ln != "##[endgroup]"])
                current = []
    return steps


STEP_WINDOW = 60


def render_failed_step(step: list[str]) -> str:
    """Header plus the last STEP_WINDOW lines; failure markers from the cut middle are kept, marked as such."""
    if len(step) <= STEP_WINDOW + 1:
        return "\n".join(step)
    head, middle, tail = step[:1], step[1:-STEP_WINDOW], step[-STEP_WINDOW:]
    kept = failure_lines("\n".join(middle))
    out = head + ([f"... ({len(middle)} lines cut; failure markers from them:)"] + kept if kept else [f"... ({len(middle)} lines cut)"])
    return "\n".join(out + tail)


def _proxy_get_raw(path: str) -> tuple[int, dict[str, str], bytes]:
    """GET through the proxy data plane, keeping the response headers (the redirect lives there)."""
    sock_path = gm._proxy_socket()
    gm._ensure_grant(sock_path)
    head = (
        f"GET {path} HTTP/1.1\r\nHost: {gm.PROXY_HOST}\r\nConnection: close\r\n"
        f"X-Pantheon-Cred: {gm.PROXY_CRED}\r\nUser-Agent: Pantheon-gh-ci-log/1.0\r\n\r\n"
    )
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(30)
    chunks = []
    try:
        s.connect(sock_path)
        s.sendall(head.encode())
        while True:
            c = s.recv(65536)
            if not c:
                break
            chunks.append(c)
    finally:
        s.close()
    return parse_response(b"".join(chunks))


def job_log(repo: str, job_id: int) -> str:
    status, headers, body = _proxy_get_raw(f"/repos/{gm.OWNER}/{repo}/actions/jobs/{int(job_id)}/logs")
    if status == 200:
        return body.decode("utf-8", "replace")
    if status not in (301, 302, 303, 307, 308):
        raise SystemExit(f"job {job_id}: proxy returned HTTP {status} {gm._proxy_error(body)}")
    url = headers.get("location", "")
    if not redirect_allowed(url):
        raise SystemExit(f"job {job_id}: refusing redirect to an unexpected host ({urllib.parse.urlsplit(url).hostname!r})")
    return _fetch_signed(url)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The signed storage URL must answer directly: a further redirect is refused, so the GET only ever goes to
    the one allowlisted host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(req.full_url, code, f"refusing a second redirect to {newurl!r}", headers, fp)


def _fetch_signed(url: str) -> str:
    """Unauthenticated GET of the signed log URL: no Authorization, no proxy header, no cookies."""
    req = urllib.request.Request(url, headers={"User-Agent": "Pantheon-gh-ci-log/1.0"})
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(req, timeout=60) as resp:
        return resp.read(MAX_LOG_BYTES).decode("utf-8", "replace")


def failed_jobs(repo: str, run_id: int) -> list[tuple[int, str]]:
    doc = gm.gh_api("GET", f"/repos/{gm.OWNER}/{repo}/actions/runs/{int(run_id)}/jobs?per_page=100")
    return [(j["id"], j["name"]) for j in doc.get("jobs", []) if j.get("conclusion") == "failure"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", required=True, type=gm._repo_arg)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", type=int, help="print every failed job in this workflow run")
    g.add_argument("--job", type=int, help="print one job")
    ap.add_argument("--tail", type=int, default=0, help="also print the last N log lines (default 0: the failed step is printed)")
    a = ap.parse_args(argv)
    gm._set_proxy_context(ticket=None, repo=a.repo, pr="ci-log", merger="gh_ci_log")
    jobs = [(a.job, f"job {a.job}")] if a.job else failed_jobs(a.repo, a.run)
    if not jobs:
        print(f"run {a.run}: no failed jobs")
        return 0
    for job_id, name in jobs:
        text = job_log(a.repo, job_id)
        print(f"=== {name} (job {job_id}) ===")
        steps = failed_steps(text)
        for step in steps:
            print(render_failed_step(step))
        marks = failure_lines(text)
        if marks and not steps:
            print("\n".join(marks))
        if not steps and not marks:
            print("(no failed step or failure markers matched)")
        if a.tail > 0:
            print(f"--- last {a.tail} lines ---")
            print("\n".join(_TS_RE.sub("", ln) for ln in text.splitlines()[-a.tail:]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
