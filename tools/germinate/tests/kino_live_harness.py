"""Test harness for the live kino handler (T-6587 PR-2, plan G5). Not a test module.

``World`` is a self-contained tmp universe for the REAL handler code path: a real local git repo
(with a bare ``origin``) standing in for the claude-owned checkout, a tmp deployment dir, state
dir, lockfile and stage root, and a ``SandboxRunner`` that the real ``AutodeployPort`` runs
every command through.

How the sandbox keeps production out of reach (all of it is asserted, not assumed):

* ``SandboxRunner`` accepts ONLY argv of the exact shape ``["sudo","-nu","claude","bash","-c",inner]``
  (it strips the sudo prefix and runs ``["bash","-c",inner]``) and the ``systemctl`` argv forms the
  port issues (routed to an in-Python ``FakeServiceController``, never spawned). Anything else raises.
* Children get ``PATH=<tmp>/shim:/usr/bin:/bin``. The ``sudo`` and ``systemctl`` shims ALWAYS write the
  sentinel and exit non-zero. ``bun`` is a fake that only writes under the tmp root. ``git``, ``rsync``,
  ``tar``, ``rm``, ``mkdir``, ``df`` and ``stat`` are GUARDED shims: they exec the real binary ONLY if
  ``pwd -P`` and ``realpath -m`` of EVERY non-empty argument (and, for a ``-x=value`` / ``--opt=value``
  argument, of the value after the first ``=``) are under the tmp root's realpath; a relative argument is
  resolved against the cwd. So an absolute path outside, ``../ESCAPED``, a symlink under tmp that points
  out and ``--git-dir=/outside`` all write the sentinel and exit 97 (``test_kino_live_harness.py`` pins
  each). NOT guarded: a path hidden inside one argument (``"a b"``, ``--opt a:/outside``), a command read
  from stdin, an env var or a config file naming a path, and any binary outside the six shims.
* Every test asserts the sentinel is ABSENT afterwards (``World.assert_clean``).
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

from tools._organ_lifecycle import CommandResult
from tools.persona_installer import InstallOperation

REPO_ROOT = Path(__file__).resolve().parents[3]
A_LABEL, B_LABEL, C_LABEL = "A", "B", "C"
UNIT = (
    "[Service]\nWorkingDirectory=/opt/pantheon-pwa\n"
    "ExecStart=/home/claude/.bun/bin/bun run src/daemon/main.ts\nUser=kino\n"
)
_GUARDED = ("git", "rsync", "tar", "rm", "mkdir", "df", "stat")
_VIOLATION = "echo \"$(basename \"$0\") $*\" >> \"$sentinel\""

_GUARD_TEMPLATE = """#!/bin/bash
root="${{KINO_TEST_ROOT:?}}"; sentinel="${{KINO_SENTINEL:?}}"
root=$({realpath} -m -- "$root")
inside() {{ case "$1/" in "$root"/*) return 0;; esac; return 1; }}
inside "$(pwd -P)" || {{ {violation}; exit 97; }}
for a in "$@"; do
  [ -n "$a" ] || continue
  cands=("$a")
  case "$a" in -*=*) cands+=("${{a#*=}}");; esac
  for c in "${{cands[@]}}"; do
    [ -n "$c" ] || continue
    r=$({realpath} -m -- "$c") || {{ {violation}; exit 97; }}
    inside "$r" || {{ {violation}; exit 97; }}
  done
done
exec {real} "$@"
"""

_DEAD_TEMPLATE = """#!/bin/bash
sentinel="${KINO_SENTINEL:?}"
echo "$(basename "$0") $*" >> "$sentinel"
exit 99
"""

_BUN = """#!/bin/bash
root="${KINO_TEST_ROOT:?}"; sentinel="${KINO_SENTINEL:?}"
case "$PWD/" in "$root"/*) ;; *) echo "bun $*" >> "$sentinel"; exit 97;; esac
if [ "$1" = "install" ]; then
  [ "$2" = "--frozen-lockfile" ] || { echo "fake bun: install must be --frozen-lockfile" >&2; exit 2; }
  name=install
elif [ "$1 $2" = "run build:web" ]; then name=build
elif [ "$1 $2" = "run smoke:build" ]; then name=smoke
else echo "fake bun: unsupported: $*" >&2; exit 2; fi
cnt="$root/.bun-count-$name"; n=$(( $(cat "$cnt" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$cnt"
echo "$name $n $PWD" >> "$root/.bun-log"
if grep -qx "$name=$n" "$root/.bun-plan" 2>/dev/null; then echo "fake bun: injected $name failure #$n" >&2; exit 1; fi
case $name in
  install) [ -f bun.lock ] || { echo "fake bun: bun.lock missing in $PWD" >&2; exit 1; }
           mkdir -p node_modules; echo ok > node_modules/.installed ;;
  build) mkdir -p build/web; v=$(cat VERSION 2>/dev/null || echo none)
         for f in index.html manifest.webmanifest sw.js; do echo "built $v" > "build/web/$f"; done ;;
  smoke) for f in index.html manifest.webmanifest sw.js; do
           [ -f "build/web/$f" ] || { echo "smoke: missing build/web/$f" >&2; exit 1; }; done ;;
esac
exit 0
"""


#: Each revision's files carry ONE distinct whole-second mtime: the commit time (``git archive`` stamps it) and,
#: after a checkout, the same value (``World.stamp_revision``). Production rsync is ``-a`` (quick check: skip when
#: size AND mtime match) and the fixture VERSION files are one letter, so equal mtimes across revisions let a fast
#: runner skip the copy and keep the old version deployed (T-6587 PR-2 CI flake: deployed 'A', wanted 'C').
REVISION_EPOCH = 1_000_000_000
REVISION_STEP = 1000


class SandboxViolation(AssertionError):
    """The code under test issued a command the sandbox does not model."""


class FakeServiceController:
    """The kino unit, in Python. ``restart_fails``: 1-based restart call numbers that fail."""

    def __init__(self, unit_text: str = UNIT) -> None:
        self.unit_text = unit_text
        self.active = True
        self.restarts = 0
        self.restart_calls = 0
        self.restart_fails: set[int] = set()
        self.calls: list[tuple[str, ...]] = []

    def handle(self, argv: list[str]) -> CommandResult:
        self.calls.append(tuple(argv))
        verb = argv[-2]
        if verb == "restart":
            self.restart_calls += 1
            if self.restart_calls in self.restart_fails:
                self.active = False
                return CommandResult(1, "", "Failed to restart kino.service")
            self.restarts += 1
            self.active = True
            return CommandResult(0, "", "")
        if verb == "is-active":
            return CommandResult(0 if self.active else 3, "active\n" if self.active else "failed\n", "")
        if verb == "cat":
            return CommandResult(0, self.unit_text, "")
        raise SandboxViolation(f"unmodelled systemctl argv {argv}")


class SandboxRunner:
    """A ``CommandRunner`` that can only run the exact shapes the port issues, inside the tmp root."""

    def __init__(self, root: Path, service: FakeServiceController) -> None:
        self.root = Path(os.path.realpath(root))
        self.service = service
        self.shim = self.root / "shim"
        self.sentinel = self.root / "SENTINEL"
        self.calls: list[list[str]] = []
        self.inner_calls: list[str] = []
        self.on_inner = None  # callback(inner) just before an inner shell runs
        self.faults: list[dict] = []  # {"startswith": str, "nth": int, "rc": int, "stderr": str, "seen": int}
        self.timeouts: list[float | None] = []
        self._shims()

    def _shims(self) -> None:
        self.shim.mkdir()
        realpath = shutil.which("realpath")
        assert realpath and not realpath.startswith(str(self.shim))
        for name in _GUARDED:
            real = shutil.which(name)
            assert real and not real.startswith(str(self.shim)), name
            self._write(name, _GUARD_TEMPLATE.format(violation=_VIOLATION, real=real, realpath=realpath))
        for name in ("sudo", "systemctl"):
            self._write(name, _DEAD_TEMPLATE)
        self._write("bun", _BUN)

    def _write(self, name: str, body: str) -> None:
        path = self.shim / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    # --- scripted failures -------------------------------------------------------

    def fail_command(self, startswith: str, nth: int = 1, rc: int = 23, stderr: str = "injected failure") -> None:
        """Make the nth inner command starting with ``startswith`` fail (it is not run)."""
        self.faults.append({"startswith": startswith, "nth": nth, "rc": rc, "stderr": stderr, "seen": 0})

    def fail_bun(self, stage: str, nth: int = 1) -> None:
        with open(self.root / ".bun-plan", "a", encoding="utf-8") as plan:
            plan.write(f"{stage}={nth}\n")

    def bun_log(self) -> list[str]:
        path = self.root / ".bun-log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    # --- CommandRunner -----------------------------------------------------------

    def run(self, argv, *, env=None, timeout=None, pass_fds=()):
        argv = list(argv)
        self.calls.append(argv)
        self.timeouts.append(timeout)
        if argv[:5] == ["sudo", "-nu", "claude", "bash", "-c"] and len(argv) == 6:
            return self._bash(argv[5], timeout)
        if argv in (["sudo", "systemctl", "restart", "kino"], ["sudo", "systemctl", "is-active", "kino"]):
            return self.service.handle(argv)
        if argv in (["systemctl", "is-active", "kino"], ["systemctl", "cat", "kino"]):
            return self.service.handle(argv)
        raise SandboxViolation(f"the sandbox does not run {argv!r}")

    def _bash(self, inner: str, timeout) -> CommandResult:
        if self.on_inner is not None:
            self.on_inner(inner)
        self.inner_calls.append(inner)
        for fault in self.faults:
            if inner.startswith(fault["startswith"]):
                fault["seen"] += 1
                if fault["seen"] == fault["nth"]:
                    return CommandResult(fault["rc"], "", fault["stderr"])
        env = {
            "PATH": f"{self.shim}:/usr/bin:/bin",
            "HOME": str(self.root),
            "LC_ALL": "C",
            "KINO_TEST_ROOT": str(self.root),
            "KINO_SENTINEL": str(self.sentinel),
        }
        done = subprocess.run(
            ["bash", "-c", inner], cwd=self.root, env=env, capture_output=True, text=True, check=False, timeout=timeout
        )
        return CommandResult(done.returncode, done.stdout, done.stderr)


def _git(cwd: Path, *args: str, when: int | None = None) -> str:
    env = {
        "PATH": "/usr/bin:/bin", "HOME": str(cwd), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1",
    }
    if when is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"{when} +0000"
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return done.stdout.strip()


class FakeAdapter:
    """A stand-in for the T-3936 reconcile channel's ``consume``: ff-advance the tmp checkout, one shot."""

    def __init__(self, runner: SandboxRunner) -> None:
        self.runner = runner
        self.authorized: str | None = None
        self.consumed = False
        self.calls: list[tuple[str, str]] = []
        self.refuse: str | None = None
        self.stamp = None  # World wires (target, sha) -> None: the checkout gets its revision's mtime

    def __call__(self, target: Path, sha: str) -> tuple[bool, str]:
        self.calls.append((str(target), sha))
        if self.refuse:
            return False, self.refuse
        res = self.runner.run(["sudo", "-nu", "claude", "bash", "-c", f"git -C {target} checkout --quiet {sha}"])
        if res.returncode != 0:
            return False, res.stderr
        if self.stamp is not None:
            self.stamp(Path(target), sha)
        self.consumed = True
        return True, "advanced"

    def state(self) -> dict:
        return {"authorized_sha": self.authorized, "consumed": self.consumed}


def install_op(raw: dict) -> InstallOperation:
    """A planner op dict as the backend sees it (installer privilege ``unprivileged`` for registry ``seat``)."""

    return InstallOperation(
        operation_id=raw["operation_id"], layer=raw["layer"], kind=raw["kind"], target=raw["target"],
        precondition=dict(raw["precondition"]), desired=dict(raw["desired"]),
        inverse=None if raw["inverse"] is None else dict(raw["inverse"]),
        privilege="unprivileged", owner=raw["owner"], provenance=dict(raw["provenance"]),
    )


def tree_digest(root: Path) -> dict[str, str]:
    """Relative path -> content, for the files under ``root`` (a deployment-tree snapshot)."""
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out[str(path.relative_to(root))] = path.read_text(encoding="utf-8")
    return out


class World:
    """The tmp universe. ``shas`` = (A, B, C): three real commits, each with its own VERSION."""

    def __init__(self, tmp: Path, monkeypatch, *, min_free_bytes: int = 1) -> None:
        from tools import kino_pwa_autodeploy as ad
        from tools.germinate.kino_live import AutodeployPort, JsonStore, KinoOrganLive

        self.ad = ad
        Path(tmp).mkdir(parents=True, exist_ok=True)
        self.root = Path(os.path.realpath(tmp))
        self.repo = self.root / "checkout"
        self.origin = self.root / "origin.git"
        self.opt = self.root / "opt"
        self.state_dir = self.root / "state"
        self.lockfile = self.root / "deploy.lock"
        self.stage_root = self.root / "stage-root"
        monkeypatch.setenv("PANTHEON_STATE_DIR", str(self.state_dir))
        monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", str(self.lockfile))
        for name in ("PANTHEON_REPO_RECONCILE_AUTHORIZATION", "PANTHEON_REPO_RECONCILE_RECEIPT_OUT", "PANTHEON_PWA_AUTODEPLOY_ENABLED"):
            monkeypatch.delenv(name, raising=False)
        self.shas = self._make_repo()
        self.service = FakeServiceController()
        self.runner = SandboxRunner(self.root, self.service)
        self.adapter = FakeAdapter(self.runner)
        self.adapter.stamp = self.stamp_revision
        self.clock = {"t": 1000.0}
        self.naps: list[float] = []
        self.port = AutodeployPort(
            self.runner, lockfile=str(self.lockfile), source_dir=str(self.repo), deploy_dir=str(self.opt),
            stage_root=str(self.stage_root), bun_path=str(self.runner.shim), min_free_bytes=min_free_bytes,
            reconcile_adapter=self.adapter, reconcile_state=self.adapter.state,
            now=lambda: self.clock["t"], sleep=self._sleep, nonce=lambda: "feedc0de",
        )
        self.store_path = self.root / "organ-state.json"
        self.handler = KinoOrganLive(self.port, JsonStore(self.store_path))
        self._seed_deployment(self.shas[0])

    def _sleep(self, seconds: float) -> None:
        self.naps.append(seconds)
        self.clock["t"] += seconds

    def _make_repo(self) -> tuple[str, str, str]:
        _git(self.root, "init", "--quiet", "--bare", str(self.origin))
        self.repo.mkdir()
        _git(self.repo, "init", "--quiet", "-b", "main")
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        shas = []
        for index, label in enumerate((A_LABEL, B_LABEL, C_LABEL)):
            (self.repo / "VERSION").write_text(label + "\n", encoding="utf-8")
            for rel in ("package.json", "bun.lock", "web/package.json", "web/bun.lock"):
                (self.repo / rel).parent.mkdir(exist_ok=True)
                (self.repo / rel).write_text(f"{rel} at {label}\n", encoding="utf-8")
            _git(self.repo, "add", "-A")
            _git(self.repo, "commit", "--quiet", "-m", label, when=REVISION_EPOCH + REVISION_STEP * index)
            shas.append(_git(self.repo, "rev-parse", "HEAD"))
        _git(self.repo, "push", "--quiet", "origin", "main")
        _git(self.repo, "checkout", "--quiet", shas[0])  # the deployed revision is A
        self.shas = tuple(shas)
        self.stamp_revision(self.repo, shas[0])
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "dep").write_text("dep\n", encoding="utf-8")
        return shas[0], shas[1], shas[2]

    def stamp_revision(self, tree: Path, sha: str) -> None:
        """Give every file in ``tree`` (not .git / node_modules) the mtime of revision ``sha`` (its commit time)."""
        mtime = REVISION_EPOCH + REVISION_STEP * self.shas.index(sha)
        for dirpath, dirnames, filenames in os.walk(tree):
            dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules")]
            for name in filenames:
                path = os.path.join(dirpath, name)
                if not os.path.islink(path):
                    os.utime(path, (mtime, mtime))

    def _seed_deployment(self, sha: str) -> None:
        self.opt.mkdir()
        archive = subprocess.run(["git", "-C", str(self.repo), "archive", sha], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(self.opt)], input=archive, check=True)
        (self.opt / "build" / "web").mkdir(parents=True)
        for name in ("index.html", "manifest.webmanifest", "sw.js"):
            (self.opt / "build" / "web" / name).write_text(f"built {A_LABEL}\n", encoding="utf-8")
        self.state_dir.mkdir()
        (self.state_dir / "kino_pwa_autodeploy_last_sha.txt").write_text(sha + "\n", encoding="utf-8")

    # --- views ------------------------------------------------------------------------

    @property
    def marker_path(self) -> Path:
        return self.state_dir / "kino_pwa_autodeploy_rolled_back_from.txt"

    def marker(self) -> str | None:
        return self.marker_path.read_text(encoding="utf-8") if self.marker_path.exists() else None

    def last_sha(self) -> str | None:
        path = self.state_dir / "kino_pwa_autodeploy_last_sha.txt"
        return path.read_text(encoding="utf-8").strip() if path.exists() else None

    def deployed_version(self) -> str:
        return (self.opt / "VERSION").read_text(encoding="utf-8").strip()

    def head(self) -> str:
        return _git(self.repo, "rev-parse", "HEAD")

    def stage_dirs(self) -> list[str]:
        return sorted(p.name for p in self.stage_root.iterdir()) if self.stage_root.exists() else []

    def snapshot(self) -> dict:
        return {
            "opt": tree_digest(self.opt), "restarts": self.service.restarts, "restart_calls": self.service.restart_calls,
            "last_sha": self.last_sha(),
        }

    def assert_clean(self) -> None:
        sentinel = self.runner.sentinel
        assert not sentinel.exists(), f"the sandbox sentinel was written: {sentinel.read_text(encoding='utf-8')!r}"

    # --- the engine route ----------------------------------------------------------------------

    def live_engine(self, monkeypatch, *, echo=None):
        """The real Engine over the real ``KinoOperatorBackend`` (the dark pin flipped in-process, test only)."""

        from types import SimpleNamespace

        import tools.germinate.kino_live as kl
        from tools.germinate.engine.context import InvocationContext
        from tools.germinate.engine.executor import Engine
        from tools.germinate.planner_sandbox.postboot import marker

        monkeypatch.setattr(kl, "KINO_LIVE_ENABLED", True)
        home = self.root / "home"
        (home / ".local" / "state" / "pantheon").mkdir(parents=True, exist_ok=True)
        boot_id = self.root / "boot-id"
        marker_path = self.root / "postboot.marker"
        if not boot_id.exists():  # idempotent: one World may build several engines (one per operator invocation)
            fd = os.open(boot_id, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write("00000000-0000-4000-8000-000000000001\n")
            marker.write_marker(marker.current_boot_id(boot_id), marker_path)
        options = dict(
            source_dir=str(self.repo), deploy_dir=str(self.opt), stage_root=str(self.stage_root), bun_path=str(self.runner.shim),
            min_free_bytes=1, reconcile_adapter=self.adapter, reconcile_state=self.adapter.state,
            now=lambda: self.clock["t"], sleep=self._sleep, nonce=lambda: "feedc0de",
        )
        factory = kl.kino_operator_factory(
            self.runner, live=False, getuid=lambda: 4242,
            getpwuid=lambda _uid: SimpleNamespace(pw_name="agent-recovery", pw_dir=str(home)),
            port_options=options, postboot_marker_path=marker_path, boot_id_path=boot_id,
        )
        return Engine.from_checkout(
            None, repo_root=REPO_ROOT, instance="kino-live", echo=echo, backend_factory=factory,
            context=InvocationContext(kind="operator", account=kl.ACCOUNT),
        )

    # --- planning ------------------------------------------------------------------------

    def observed(self, frm: str, to: str, *, hold=None, authorized=None) -> dict:
        """A synthetic ``kino-organ`` observation (independent of the handler's own observe)."""

        return {
            "kino-organ": {
                "service": {"active": True},
                "deploy": {"present": True, "sha": frm, "tree": frm},
                "checkout": {"head": frm},
                "reconcile": {"authorized_sha": to if authorized is None else authorized, "consumed": False},
                "known_shas": list(self.shas),
                "rollback_hold": hold,
                "evidence": {
                    "service": "active", "deploy_dir": "present", "unit_sha256": "u", "working_directory": "/opt/pantheon-pwa",
                    "exec_start": "bun", "user": "kino", "environment_sha256": "e",
                },
                "attestation": None,
                "problems": [],
                "lock": {"held": False, "lockfile": str(self.lockfile)},
            }
        }

    def update_ops(self, frm: str, to: str, **kw) -> list[InstallOperation]:
        from tools.germinate.components import kino as planner

        self.adapter.authorized = to  # the supervisor's exact-sha authorization for this update (K3)
        raw = planner.plan_update({"source_rev_from": frm, "source_rev_to": to, "observed": self.observed(frm, to, **kw)})
        return [install_op(op) for op in raw]

    def run_update(self, ops: list[InstallOperation]):
        """Execute advance, gate, deploy in order; returns the deploy op's write-ahead mutation."""

        mutation = None
        for op in ops:
            assert self.handler.preflight(op).ok, self.handler.preflight(op).detail
            mutation = self.handler.rollback_intent(op)
            self.handler.execute(op)
        return mutation

    def run_update_until_deploy_fails(self, ops: list[InstallOperation]):
        """advance + gate execute; the deploy op's execute is expected to raise. Returns (op, mutation)."""

        advance, gate, deploy = ops
        for op in (advance, gate):
            assert self.handler.preflight(op).ok, self.handler.preflight(op).detail
            self.handler.execute(op)
        assert self.handler.preflight(deploy).ok, self.handler.preflight(deploy).detail
        mutation = self.handler.rollback_intent(deploy)
        try:
            self.handler.execute(deploy)
        except RuntimeError as exc:
            return deploy, mutation, exc
        raise AssertionError("the deploy was expected to fail")


