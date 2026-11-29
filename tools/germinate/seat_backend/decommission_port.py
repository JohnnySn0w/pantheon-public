"""The live seat DECOMMISSION port: observation and quarantine primitives (T-6254, ORG-068 E4). DARK.

Everything for ONE seat, confined to the seat's own home, never following a link. Built on
the T-5859 ``plan_remove`` contract (harness_manager_remove): QUARANTINE, NEVER DELETE. There
is no delete, no truncate, no copy and no cross-filesystem fallback anywhere in this module
(an AST test pins it). What it can do:

* observe: fixed-argv ``systemctl --user show`` and ``tmux`` reads through an INJECTED
  ``CommandRunner`` (no shell, no subprocess import, no default runner), parsed strictly
  (fail closed: a malformed line, a duplicate, a missing property or an unasked-for unit raises);
* classify and digest a tree by ``lstat`` and directory fds opened ``O_NOFOLLOW|O_DIRECTORY``,
  yielding the SAME ``files`` shape the planner digests (``R.tree_digest`` over it reproduces
  the planned digest). A symlink at any depth, or a FIFO, socket or device, is a refusal.
  A secret path (a caller-supplied exact set plus a conservative name pattern) is NEVER
  opened: its entry carries a metadata-only digest;
* quarantine: the run's root is prepared under a private staging name, then atomically published with
  kernel ``renameat2(RENAME_NOREPLACE)`` only after its identity and manifest are durable. A move uses
  that same no-replace primitive on no-follow directory fds. Before it: the ``st_dev`` pre-check, a
  destination-absent lstat and the source re-digest. After it: the destination's (st_dev, st_ino) must
  equal the source's pre-rename identity and both changed directories are fsynced. EXDEV, EEXIST,
  ENOTEMPTY, EISDIR, and an unavailable kernel primitive are typed refusals; there is NO fallback
  (no copy, no remove). The same primitive serves the rename-back;
* write: one new file inside the quarantine tree (``O_EXCL``) and an in-place atomic rewrite of
  the manifest (tmp + fsync + ``os.replace``, the ONE ``os.replace`` call site, on the manifest path).

The libc binding is the already-reviewed public primitive in ``host_control.executor.seat_files``;
this package still has no direct process, socket, or ctypes reach. Unlike that primitive's legacy
caller, decommission never takes its unsupported-kernel fallback: unsupported is a refusal.

A temp file left by a failed write stays where it is, inside the quarantine tree, as inert
evidence (no cleanup call exists here); a retry gets a fresh temp name.

``_DecommissionOps`` holds the operations and has no ``__init__``; ``LiveDecommissionPort`` is the
only production subclass and its constructor is the dark gate (``ports.is_live``; every seat's pin
is False, so it cannot be built). A structural test asserts no other production class subclasses it.
"""

from __future__ import annotations

import errno
import hashlib
import os
import posixpath
import re
import secrets as _token
import stat
from typing import Callable, Final, Iterable, Sequence

from tools._organ_lifecycle import CommandRunner
from tools.germinate.components import harness_manager_remove as R
from tools.germinate.seat_backend import ports as _ports
from tools.germinate.seat_backend.ports import LiveActuationDisabled, SeatPortError
from tools.host_control.executor import seat_files as _seat_files

#: Observation names: the units a decommission may have to look at (a path unit or a socket
#: unit of a mailbox receiver, the runtime scope). Actuation stays .service/.timer (ports.UNIT_RE).
OBSERVE_UNIT_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9@_.:-]{0,127}\.(service|timer|path|socket|scope)")
SHOW_PROPERTIES: Final = (
    "Id", "LoadState", "ActiveState", "SubState", "UnitFileState",
    "ExecStart", "WorkingDirectory", "Unit", "FragmentPath",
)
REQUIRED_PROPERTIES: Final = frozenset({"Id", "LoadState", "ActiveState", "SubState", "UnitFileState"})
TMUX: Final = "/usr/bin/tmux"
#: ``<home>/<this>/<stamp>`` is a run's quarantine root (== harness_manager_remove.quarantine_root).
QUARANTINE_BASE_REL: Final = ".local/state/pantheon/quarantine/decommission"
_TREE_REL = re.compile(rf"{R.STAMP_RE.pattern}/tree/.+")
_MANIFEST_REL = re.compile(rf"{R.STAMP_RE.pattern}/manifest\.json")
_ROOT_REL = re.compile(rf"{R.STAMP_RE.pattern}(/.+)?")
_DIR_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_LIMIT: Final = 8 * 1024 * 1024

#: Names that are secrets by convention: their bytes are never opened, read, hashed or printed.
_SECRET_NAME: Final = re.compile(
    r"(\.env(\..*)?|\.?credentials\.json|.*\.credentials\.json|auth\.json|id_[A-Za-z0-9_]+|.*\.key|.*\.pem)"
)
METADATA_ONLY: Final = "metadata-only"


class DecommissionRefused(SeatPortError):
    """A typed refusal: ``code`` leads the handler's message. Nothing was changed."""

    code = "refused"


class SymlinkRefused(DecommissionRefused):
    code = "symlink"


class DriftRefused(DecommissionRefused):
    code = "drift"


class UnclassifiedRefused(DecommissionRefused):
    code = "unclassified-artifact"


class CrossDeviceRefused(DecommissionRefused):
    code = "exdev"


class NoReplaceUnsupported(DecommissionRefused):
    code = "noreplace-unsupported"


class QuarantineExists(DecommissionRefused):
    code = "quarantine-exists"


class QuarantineMismatch(DecommissionRefused):
    code = "quarantine-identity"


class RenameFailed(DecommissionRefused):
    code = "rename-failed"


class DestinationExists(DecommissionRefused):
    code = "destination-exists"


class AmbiguousObservation(DecommissionRefused):
    code = "unit-state-ambiguous"


# --- argv and parsers (pure) -------------------------------------------------------------


def _check_units(units: Sequence[object]) -> list[str]:
    if isinstance(units, str) or not units:
        raise SeatPortError("expected a non-empty sequence of unit names")
    out = []
    for unit in units:
        if not isinstance(unit, str) or not OBSERVE_UNIT_RE.fullmatch(unit):
            raise SeatPortError(f"unit {unit!r} is not an exact observable unit name")
        out.append(unit)
    if len(set(out)) != len(out):
        raise AmbiguousObservation(f"duplicate unit in {out}")
    return out


def show_argv(uid: int, units: Sequence[str]) -> list[str]:
    return _ports.user_manager_prefix(uid) + ["show", "--property=" + ",".join(SHOW_PROPERTIES), "--", *_check_units(units)]


def daemon_reload_argv(uid: int) -> list[str]:
    return _ports.user_manager_prefix(uid) + ["daemon-reload"]


def tmux_argv(socket: str | None, *args: str) -> list[str]:
    """Match tools/runtime_controller.py ``_run_tmux``: ``tmux [-L socket] -N <subcommand> ...``."""

    return [TMUX, *(["-L", socket] if socket else []), "-N", *args]


def parse_show(stdout: str, units: Sequence[str]) -> dict[str, dict[str, str]]:
    """``systemctl show`` blocks -> {Id: {property: value}}. Strict: each asked unit comes back
    exactly once with every required property, and nothing else."""

    asked = _check_units(units)
    out: dict[str, dict[str, str]] = {}
    for block in stdout.strip("\n").split("\n\n") if stdout.strip() else []:
        props: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if not sep or key not in SHOW_PROPERTIES or key in props:
                raise AmbiguousObservation(f"malformed show line {line!r}")
            props[key] = value
        if not REQUIRED_PROPERTIES <= set(props):
            raise AmbiguousObservation(f"show block lacks {sorted(REQUIRED_PROPERTIES - set(props))}")
        unit = props.pop("Id")
        if unit in out:
            raise AmbiguousObservation(f"show returned {unit} twice")
        out[unit] = props
    if sorted(out) != sorted(asked):
        raise AmbiguousObservation(f"show returned {sorted(out)}, asked for {sorted(asked)}")
    return out


def tmux_no_server(detail: str) -> bool:
    """tools/runtime_controller.py ``_tmux_no_server``: absence only on tmux's two "no server" texts;
    any other socket error (permission denied, ...) is NOT absence."""

    detail = detail.strip().lower()
    return detail.startswith("no server running on ") or (
        detail.startswith("error connecting to ") and "no such file or directory" in detail
    )


def parse_sessions(stdout: str) -> list[str]:
    names = [line for line in stdout.splitlines() if line.strip()]
    if any(line != line.strip() or "\t" in line for line in names) or len(set(names)) != len(names):
        raise SeatPortError("tmux list-sessions returned a malformed or duplicate session name")
    return names


def parse_panes(stdout: str) -> list[tuple[str, int, str]]:
    panes = []
    for line in stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or not fields[0] or not fields[1].isdigit() or not fields[2].startswith("/"):
            raise SeatPortError(f"tmux list-panes returned a malformed line {line!r}")
        panes.append((fields[0], int(fields[1]), posixpath.normpath(fields[2])))
    return panes


def is_secret_name(path: str) -> bool:
    return _SECRET_NAME.fullmatch(posixpath.basename(path)) is not None and not path.endswith(".pub")


def metadata_digest(st: os.stat_result) -> str:
    """sha256 of the canonical {size, mode, ino, mtime_ns}: stable across a same-filesystem rename."""

    meta = {"size": st.st_size, "mode": st.st_mode, "ino": st.st_ino, "mtime_ns": st.st_mtime_ns}
    return hashlib.sha256(R.canonical(meta).encode("utf-8")).hexdigest()


def _default_rename(src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> None:
    """Atomically rename without replacement on held directory fds; never take a fallback."""

    try:
        moved = _seat_files.rename_noreplace_at(src_name, dst_name, src_fd, dst_fd)
    except _seat_files.SeatPathRefused as exc:
        raise FileExistsError(errno.EEXIST, "destination exists") from exc
    if not moved:
        raise OSError(errno.ENOSYS, "renameat2 RENAME_NOREPLACE is unavailable")


# --- operations ----------------------------------------------------------------------------


class _DecommissionOps:
    """The port's operations. No ``__init__``: ``LiveDecommissionPort`` calls ``_wire`` behind its
    dark gate (tests call it on a test-only subclass with a fake runner and a tmp home)."""

    _runner: CommandRunner
    _uid: int
    _account: str
    _home: str
    _tmux_socket: str | None
    _secret_paths: frozenset[str]
    _rename_prim: Callable[[int, str, int, str], None]
    _publish_prim: Callable[[int, str, int, str], None]

    def _wire(self, runner: CommandRunner, *, uid: int, account: str, home_root: str = "/home",
              tmux_socket: str | None = None, secret_paths: Iterable[str] = (),
              rename: Callable[[int, str, int, str], None] | None = None, owner_uid: int | None = None) -> None:
        if runner is None:
            raise LiveActuationDisabled("an explicit CommandRunner is required")
        self._runner = runner
        self._uid = _ports._uid(uid)
        self._owner_uid = self._uid if owner_uid is None else owner_uid
        if not isinstance(account, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", account):
            raise SeatPortError(f"account {account!r} is not a plain account name")
        self._account = account
        root = posixpath.normpath(str(home_root))
        if not os.path.isabs(root):
            raise SeatPortError("the home root is not an absolute path")
        self._home = f"{root.rstrip('/')}/{account}"
        self._tmux_socket = tmux_socket
        self._secret_paths = frozenset(secret_paths)
        self._rename_prim = rename or _default_rename
        self._publish_prim = _default_rename

    @property
    def account(self) -> str:
        return self._account

    @property
    def uid(self) -> int:
        return self._uid

    @property
    def secret_paths(self) -> frozenset[str]:
        return self._secret_paths

    @property
    def home(self) -> str:
        return self._home

    # --- commands (fixed argv, injected runner) ---

    def _run(self, argv: Sequence[str]) -> str:
        result = self._runner.run(list(argv))
        if result.returncode != 0:
            raise SeatPortError(f"{' '.join(argv[4:6])} exited {result.returncode}: {result.stderr.strip()[:200]}")
        return result.stdout

    def show_units(self, units: Sequence[str]) -> dict[str, dict[str, str]]:
        return parse_show(self._run(show_argv(self._uid, units)), list(units))

    def daemon_reload(self) -> None:
        self._run(daemon_reload_argv(self._uid))

    def disable_now(self, unit: str) -> None:
        self._run(_ports.disable_now_argv(self._uid, unit))

    def enable_now(self, unit: str) -> None:
        self._run(_ports.enable_now_argv(self._uid, unit))

    def reset_failed(self, units: Sequence[str]) -> None:
        self._run(_ports.reset_failed_argv(self._uid, units))

    def tmux_state(self) -> tuple[list[str], list[tuple[str, int, str]]]:
        """(session names, panes). tmux's "no server" texts alone count as zero sessions; any other
        failure is could-not-ask (a ``SeatPortError``)."""

        result = self._runner.run(tmux_argv(self._tmux_socket, "list-sessions", "-F", "#{session_name}"))
        if result.returncode != 0:
            if tmux_no_server(result.stderr or result.stdout):
                return [], []
            raise SeatPortError(f"tmux list-sessions exited {result.returncode}: {result.stderr.strip()[:200]}")
        sessions = parse_sessions(result.stdout)
        panes_out = self._runner.run(tmux_argv(
            self._tmux_socket, "list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}\t#{pane_current_path}"))
        if panes_out.returncode != 0:
            raise SeatPortError(f"tmux list-panes exited {panes_out.returncode}: {panes_out.stderr.strip()[:200]}")
        return sessions, parse_panes(panes_out.stdout)

    # --- confinement ---

    def confine(self, path: object) -> str:
        """A normalized absolute path strictly under the seat's home."""

        text = path if isinstance(path, str) else ""
        if not os.path.isabs(text) or posixpath.normpath(text) != text:
            raise SeatPortError(f"{path!r} is not a normalized absolute path")
        if not R.under(text, self._home) or text == self._home:
            raise SeatPortError(f"{text} is not strictly under the seat home {self._home}")
        return text

    def _parts(self, path: str) -> list[str]:
        return self.confine(path)[len(self._home) + 1:].split("/")

    @property
    def quarantine_base(self) -> str:
        return f"{self._home}/{QUARANTINE_BASE_REL}"

    def _quarantine_rel(self, path: str, pattern: re.Pattern) -> None:
        base = self.quarantine_base
        if not R.under(path, base) or path == base or not pattern.fullmatch(path[len(base) + 1:]):
            raise SeatPortError(f"{path} is not an allowed path inside {base}")

    def in_quarantine(self, path: str) -> bool:
        return R.under(path, self.quarantine_base) and path != self.quarantine_base

    # --- no-follow descent ---

    def _open_home(self) -> int:
        try:
            return os.open(self._home, _DIR_FLAGS)
        except OSError as exc:
            raise SeatPortError(f"{self._home}: cannot open the seat home: {exc}") from exc

    @staticmethod
    def _classify_failure(parent_fd: int, name: str, shown: str) -> DecommissionRefused:
        try:
            mode = os.lstat(name, dir_fd=parent_fd).st_mode
        except OSError as exc:
            return DecommissionRefused(f"{shown}: cannot classify: {exc}")
        if stat.S_ISLNK(mode):
            return SymlinkRefused(f"{shown} is a symlink; never followed")
        return UnclassifiedRefused(f"{shown} is not a directory")

    def _descend(self, fd: int, name: str, shown: str) -> int:
        """Open ``name`` below ``fd`` as a directory, no-follow. ENOENT propagates."""

        try:
            return os.open(name, _DIR_FLAGS, dir_fd=fd)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise self._classify_failure(fd, name, shown) from exc

    def _open_dir(self, parts: Sequence[str], *, create: bool = False) -> int:
        """The directory below the home named by ``parts``; every step no-follow. ``create`` makes
        missing steps with ``mkdir`` only (mode 0700)."""

        fd = self._open_home()
        shown = self._home
        try:
            for part in parts:
                shown = f"{shown}/{part}"
                try:
                    child = self._descend(fd, part, shown)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, 0o700, dir_fd=fd)
                    os.fsync(fd)
                    child = self._descend(fd, part, shown)
                os.close(fd)
                fd = child
        except BaseException:
            os.close(fd)
            raise
        return fd

    # --- classify and digest ---

    def entry_kind(self, path: str) -> str | None:
        """None when absent; else file | dir | symlink | other. A symlink in an ANCESTOR raises."""

        parts = self._parts(path)
        try:
            parent = self._open_dir(parts[:-1])
        except FileNotFoundError:
            return None
        try:
            try:
                mode = os.lstat(parts[-1], dir_fd=parent).st_mode
            except FileNotFoundError:
                return None
        finally:
            os.close(parent)
        if stat.S_ISREG(mode):
            return "file"
        if stat.S_ISDIR(mode):
            return "dir"
        return "symlink" if stat.S_ISLNK(mode) else "other"

    def _secret(self, path: str, extra: frozenset[str]) -> bool:
        return path in self._secret_paths or path in extra or is_secret_name(path)

    def observe_tree(self, path: str, secrets: Iterable[str] = ()) -> dict[str, dict]:
        """{abs path: {"kind": "file"|"dir", "sha256", "size"}} for ``path`` and everything below it
        (the planner's ``files`` shape); {} when ``path`` is absent. Raises on a symlink at any depth or
        in an ancestor, and on anything that is not a regular file or directory."""

        parts = self._parts(path)
        extra = frozenset(secrets)
        try:
            parent = self._open_dir(parts[:-1])
        except FileNotFoundError:
            return {}
        files: dict[str, dict] = {}
        try:
            try:
                self._visit(parent, parts[-1], path, files, extra)
            except FileNotFoundError:
                return {}
        finally:
            os.close(parent)
        return files

    def _visit(self, parent_fd: int, name: str, abs_path: str, files: dict, extra: frozenset[str]) -> None:
        st = os.lstat(name, dir_fd=parent_fd)
        if stat.S_ISLNK(st.st_mode):
            raise SymlinkRefused(f"{abs_path} is a symlink; never followed")
        if stat.S_ISDIR(st.st_mode):
            files[abs_path] = {"kind": "dir"}
            fd = self._descend(parent_fd, name, abs_path)
            try:
                for child in sorted(os.listdir(fd)):
                    self._visit(fd, child, f"{abs_path}/{child}", files, extra)
            finally:
                os.close(fd)
        elif stat.S_ISREG(st.st_mode):
            if self._secret(abs_path, extra):  # never opened: metadata only
                files[abs_path] = {"kind": "file", "sha256": metadata_digest(st), "size": st.st_size,
                                   "digest": METADATA_ONLY}
                return
            files[abs_path] = self._digest_file(parent_fd, name, abs_path)
        else:
            raise UnclassifiedRefused(f"{abs_path} is not a regular file or directory (special file)")

    @staticmethod
    def _digest_file(parent_fd: int, name: str, abs_path: str) -> dict:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SymlinkRefused(f"{abs_path} is a symlink; never followed") from exc
            raise DecommissionRefused(f"{abs_path}: cannot open: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise UnclassifiedRefused(f"{abs_path} is not a regular file")
            digest = hashlib.sha256()
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
        finally:
            os.close(fd)
        return {"kind": "file", "sha256": digest.hexdigest(), "size": st.st_size}

    # --- quarantine rename (same filesystem, no replace, no fallback) ---

    def _st_dev_entry(self, dir_fd: int, name: str) -> int:
        return os.lstat(name, dir_fd=dir_fd).st_dev

    def _st_dev_dir(self, dir_fd: int) -> int:
        return os.fstat(dir_fd).st_dev

    def quarantine(self, source: str, destination: str, *, expected_digest: str | None = None,
                   secrets: Iterable[str] = ()) -> None:
        """Move ``source`` (outside the quarantine) to ``destination`` (inside ``<stamp>/tree/``).
        ``expected_digest`` (the planned tree digest) is re-checked immediately before the rename."""

        self._quarantine_rel(self.confine(destination), _TREE_REL)
        if self.in_quarantine(self.confine(source)):
            raise SeatPortError(f"{source} is already inside the quarantine")
        self._swap(source, destination, create_destination_parents=True, expected_digest=expected_digest,
                   secrets=secrets)

    def restore(self, quarantined: str, original: str, *, expected_digests: Sequence[str] = (),
                secrets: Iterable[str] = ()) -> None:
        """Rename-back of a rollback: the same primitive, the other direction. The quarantined tree's
        digest must be one of ``expected_digests`` (when given) immediately before the rename."""

        self._quarantine_rel(self.confine(quarantined), _TREE_REL)
        if self.in_quarantine(self.confine(original)):
            raise SeatPortError(f"{original} is inside the quarantine")
        self._swap(quarantined, original, create_destination_parents=False,
                   expected_digest=tuple(d for d in expected_digests if d) or None, secrets=secrets)

    def _swap(self, source: str, destination: str, *, create_destination_parents: bool,
              expected_digest: str | tuple[str, ...] | None, secrets: Iterable[str]) -> None:
        src_parts, dst_parts = self._parts(source), self._parts(destination)
        src_dir = dst_dir = -1
        try:
            try:
                src_dir = self._open_dir(src_parts[:-1])
            except FileNotFoundError:
                raise SeatPortError(f"{source} does not exist") from None
            try:
                mode = os.lstat(src_parts[-1], dir_fd=src_dir).st_mode
            except FileNotFoundError:
                raise SeatPortError(f"{source} does not exist") from None
            if stat.S_ISLNK(mode):
                raise SymlinkRefused(f"{source} is a symlink; never followed")
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise UnclassifiedRefused(f"{source} is not a regular file or directory")
            try:  # only now, with a sound source, may the destination parents be made (mkdir only)
                dst_dir = self._open_dir(dst_parts[:-1], create=create_destination_parents)
            except FileNotFoundError:
                raise SeatPortError(f"the parent of {destination} does not exist") from None
            if self._st_dev_entry(src_dir, src_parts[-1]) != self._st_dev_dir(dst_dir):
                raise CrossDeviceRefused(f"{source} and {destination} are on different filesystems; no copy fallback")
            try:  # cheap early refusal; the kernel primitive below is the atomic no-replace authority
                os.stat(dst_parts[-1], dir_fd=dst_dir, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise DestinationExists(f"{destination} exists; nothing is overwritten")
            if expected_digest is not None:  # the source re-digest, immediately before the rename
                want = (expected_digest,) if isinstance(expected_digest, str) else expected_digest
                got = R.tree_digest(self.observe_tree(source, secrets), source)
                if got not in want:
                    raise DriftRefused(f"{source} digest {str(got)[:12]} moved from the plan just before the rename")
            before = os.lstat(src_parts[-1], dir_fd=src_dir)
            try:
                self._rename_prim(src_dir, src_parts[-1], dst_dir, dst_parts[-1])
            except OSError as exc:
                if exc.errno == errno.EXDEV:
                    raise CrossDeviceRefused(f"{source} -> {destination}: EXDEV; no copy fallback") from exc
                if exc.errno in (errno.ENOSYS, errno.EINVAL):
                    raise NoReplaceUnsupported(f"{source} -> {destination}: kernel no-replace rename unavailable") from exc
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR):
                    raise DestinationExists(f"{destination} exists; nothing is overwritten") from exc
                raise RenameFailed(f"{source} -> {destination}: {exc}") from exc
            try:
                after = os.lstat(dst_parts[-1], dir_fd=dst_dir)
            except FileNotFoundError:
                after = None
            if after is None or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
                raise DriftRefused(f"{destination} is not the entry that was at {source} (inode identity changed "
                                   "across the rename)")
            os.fsync(dst_dir)
            if (os.fstat(src_dir).st_dev, os.fstat(src_dir).st_ino) != \
                    (os.fstat(dst_dir).st_dev, os.fstat(dst_dir).st_ino):
                os.fsync(src_dir)
        finally:
            for fd in (src_dir, dst_dir):
                if fd >= 0:
                    os.close(fd)

    # --- files inside the quarantine tree ---

    def read_quarantine_file(self, path: str) -> bytes | None:
        """The bytes of a regular file inside the quarantine, or None when absent."""

        self._quarantine_rel(self.confine(path), _ROOT_REL)
        parts = self._parts(path)
        try:
            parent = self._open_dir(parts[:-1])
        except FileNotFoundError:
            return None
        try:
            try:
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
            except FileNotFoundError:
                return None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise SymlinkRefused(f"{path} is a symlink; never followed") from exc
                raise SeatPortError(f"{path}: cannot open: {exc}") from exc
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > _READ_LIMIT:
                    raise UnclassifiedRefused(f"{path} is not a regular file within the read limit")
                data = b""
                while True:
                    chunk = os.read(fd, 1 << 20)
                    if not chunk:
                        return data
                    data += chunk
            finally:
                os.close(fd)
        finally:
            os.close(parent)

    def create_quarantine_root(self, root: str) -> tuple[int, int]:
        """Create this run's quarantine root EXCLUSIVELY (``os.mkdir`` mode 0700) and return its
        (st_dev, st_ino). The shared ancestors are made mkdir-only, no-follow, and may pre-exist; the stamp
        directory itself must not exist in any form (dir, file or symlink): that is ``quarantine-exists``."""

        self._quarantine_rel(self.confine(root), re.compile(R.STAMP_RE.pattern))
        parts = self._parts(root)
        base = self._open_dir(parts[:-1], create=True)
        try:
            try:
                os.mkdir(parts[-1], 0o700, dir_fd=base)
            except FileExistsError as exc:
                raise QuarantineExists(f"{root} already exists; choose a fresh stamp") from exc
            fd = self._descend(base, parts[-1], root)
            try:
                st = os.fstat(fd)
            finally:
                os.close(fd)
        finally:
            os.close(base)
        return st.st_dev, st.st_ino

    def publish_quarantine_record(self, root: str, manifest: bytes, identity_name: str) -> tuple[int, int]:
        """Durably prepare identity + manifest, then atomically publish ``root`` with NOREPLACE.

        A crash before publication leaves only an inert private staging directory. A crash after
        publication can never expose a final run root without both files, and replay sees the
        complete staged manifest.
        """

        self._quarantine_rel(self.confine(root), re.compile(R.STAMP_RE.pattern))
        parts = self._parts(root)
        base = self._open_dir(parts[:-1], create=True)
        stage = f".{parts[-1]}.stage-{os.getpid()}-{_token.token_hex(8)}"
        try:
            try:
                os.mkdir(stage, 0o700, dir_fd=base)
            except FileExistsError as exc:  # practically impossible; still fail closed
                raise QuarantineExists(f"private staging root {stage} already exists") from exc
            staged = self._descend(base, stage, f"{root} (private staging)")
            try:
                st = os.fstat(staged)
                identity = R.canonical({"dev": st.st_dev, "ino": st.st_ino}).encode("utf-8")
                self._write_new_at(staged, identity_name, identity)
                self._write_new_at(staged, "manifest.json", manifest)
                os.fsync(staged)
            finally:
                os.close(staged)
            try:
                self._publish_prim(base, stage, base, parts[-1])
            except OSError as exc:
                if exc.errno in (errno.ENOSYS, errno.EINVAL):
                    raise NoReplaceUnsupported(f"{root}: kernel no-replace rename unavailable") from exc
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR):
                    raise QuarantineExists(f"{root} already exists; choose a fresh stamp") from exc
                raise RenameFailed(f"cannot publish {root}: {exc}") from exc
            os.fsync(base)
            return st.st_dev, st.st_ino
        finally:
            os.close(base)

    def verify_root(self, root: str, identity: tuple[int, int] | None = None) -> tuple[int, int]:
        """The root is, by no-follow lstat, a real directory, mode 0700, owned by the seat uid, and (when
        ``identity`` is given) the very (st_dev, st_ino) the record op recorded. Otherwise refuse."""

        self._quarantine_rel(self.confine(root), re.compile(R.STAMP_RE.pattern))
        parts = self._parts(root)
        try:
            base = self._open_dir(parts[:-1])
        except FileNotFoundError:
            raise QuarantineMismatch(f"{root} does not exist") from None
        try:
            try:
                st = os.lstat(parts[-1], dir_fd=base)
            except FileNotFoundError:
                raise QuarantineMismatch(f"{root} does not exist") from None
        finally:
            os.close(base)
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise QuarantineMismatch(f"{root} is not a real directory")
        if st.st_mode & 0o777 != 0o700 or st.st_uid != self._owner_uid:
            raise QuarantineMismatch(f"{root} is not mode 0700 owned by the seat")
        if identity is not None and (st.st_dev, st.st_ino) != tuple(identity):
            raise QuarantineMismatch(f"{root} is not the directory the record op created (identity changed)")
        return st.st_dev, st.st_ino

    def write_new(self, path: str, data: bytes) -> None:
        """Create ``path`` (inside the quarantine) with ``O_EXCL``: an existing entry is a refusal,
        nothing is overwritten. A failed write leaves its partial file as evidence."""

        self._quarantine_rel(self.confine(path), _ROOT_REL)
        parts = self._parts(path)
        parent = self._open_dir(parts[:-1], create=True)
        try:
            self._write_new_at(parent, parts[-1], data, shown=path)
            os.fsync(parent)
        finally:
            os.close(parent)

    def _write_new_at(self, parent: int, name: str, data: bytes, *, shown: str | None = None) -> None:
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                         dir_fd=parent)
        except FileExistsError as exc:
            raise DestinationExists(f"{shown or name} exists; nothing is overwritten") from exc
        try:
            self._write_all(fd, data)
        finally:
            os.close(fd)

    def rewrite_manifest(self, path: str, data: bytes) -> None:
        """Atomically replace the manifest's bytes in place (tmp + fsync + ``os.replace``), the
        manifest path ONLY. The manifest is never taken away; this is how its status moves."""

        self._quarantine_rel(self.confine(path), _MANIFEST_REL)
        parts = self._parts(path)
        parent = self._open_dir(parts[:-1])
        try:
            try:
                mode = os.lstat(parts[-1], dir_fd=parent).st_mode
            except FileNotFoundError:
                raise SeatPortError(f"{path} does not exist") from None
            if not stat.S_ISREG(mode):
                raise UnclassifiedRefused(f"{path} is not a regular file")
            tmp = f".{parts[-1]}.tmp-{os.getpid()}-{_token.token_hex(4)}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
            try:
                self._write_all(fd, data)
            finally:
                os.close(fd)
            os.replace(tmp, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)

    @staticmethod
    def _write_all(fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)


class LiveDecommissionPort(_DecommissionOps):
    """The live decommission port for ONE seat. DARK: refuses to construct while that seat's pin is off."""

    def __init__(self, persona: str, runner: CommandRunner, *, account: str, uid: int, home_root: str = "/home",
                 tmux_socket: str | None = None, secret_paths: Iterable[str] = ()) -> None:
        if not _ports.is_live(persona):
            raise LiveActuationDisabled(
                f"live seat decommission is disabled for {persona!r} (T-6254 lands dark; a per-seat reviewed "
                "flip of LIVE_ACTUATION_ENABLED at a supervised first fire)"
            )
        self.persona = persona  # pragma: no cover - unreachable while dark
        self._wire(runner, uid=uid, account=account, home_root=home_root, tmux_socket=tmux_socket,  # pragma: no cover
                   secret_paths=secret_paths)
