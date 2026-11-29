#!/usr/bin/env python3
"""Plan, install, and safely pre-start the capped pantheon-config VPS runner."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import ContextManager


REPOSITORY_URL = "https://github.com/example-org/pantheon-config"
RUNNER_NAME = "pantheon-config-vps"
WORK_DIR = "_work"
CUSTOM_LABELS = ("vps",)
SERVICE_NAME = "pantheon-config-vps-runner.service"
MIN_FREE_BYTES = 15 * 1024**3
OLD_DIAGNOSTIC_SECONDS = 7 * 24 * 60 * 60
MAX_ARCHIVE_BYTES = 2 * 1024**3
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
SHA256_RE = re.compile(r"[0-9a-fA-F]{64}\Z")
EXPECTED_SERVICE_PROPERTIES = {
    "ActiveState": "active",
    "User": "ci-runner",
    "Group": "ci-runner",
    "Slice": "pantheon-config-vps-runner.slice",
    "Nice": "10",
    "IOSchedulingClass": "idle",
}
EXPECTED_SLICE_PROPERTIES = {
    "MemoryMax": str(2 * 1024**3),
    "CPUWeight": "10",
    "IOWeight": "10",
}


class BundleError(RuntimeError):
    """A fail-closed refusal with no secret-bearing detail."""


@dataclasses.dataclass(frozen=True)
class Layout:
    root: Path
    runner_root: Path
    helper: Path
    service: Path
    slice: Path
    receipt: Path
    cleanup_lock: Path

    @classmethod
    def for_root(cls, root: Path) -> "Layout":
        root = Path(root)
        if not root.is_absolute():
            raise BundleError("layout root must be absolute")

        def rooted(absolute: str) -> Path:
            path = Path(absolute)
            return path if root == Path("/") else root / path.relative_to("/")

        return cls(
            root=root,
            runner_root=rooted("/opt/actions-runner-pantheon-config-vps"),
            helper=rooted("/usr/local/lib/pantheon-ci/vps_ci_runner_bundle.py"),
            service=rooted("/etc/systemd/system/pantheon-config-vps-runner.service"),
            slice=rooted("/etc/systemd/system/pantheon-config-vps-runner.slice"),
            receipt=rooted("/var/lib/pantheon-ci-runner/install-receipt.json"),
            cleanup_lock=rooted("/run/pantheon-ci-runner/prestart.lock"),
        )


@dataclasses.dataclass(frozen=True)
class AccountRecord:
    uid: int
    gid: int
    home: str = "/home/ci-runner"


@dataclasses.dataclass(frozen=True)
class CommandResult:
    returncode: int
    output: str


@dataclasses.dataclass(frozen=True)
class ExecuteDependencies:
    account: Callable[[str], AccountRecord]
    download: Callable[[str, Path], None]
    run: Callable[..., CommandResult]
    chown_tree: Callable[[Path, int, int], None]
    free_bytes: Callable[[Path], int]


@dataclasses.dataclass(frozen=True)
class ServiceState:
    active_state: str
    sub_state: str
    main_pid: int
    control_pid: int


@dataclasses.dataclass(frozen=True)
class ProcessRecord:
    pid: int
    command: str
    executable: str


@dataclasses.dataclass(frozen=True)
class CleanupDependencies:
    service_state: Callable[[], ServiceState]
    processes: Callable[[], tuple[ProcessRecord, ...]]
    free_bytes: Callable[[Path], int]
    lock: Callable[[Path], ContextManager[None]]
    current_pid: Callable[[], int]
    invocation_id: Callable[[], str]


@dataclasses.dataclass(frozen=True)
class ValidatedToken:
    path: Path
    value: str
    device: int
    inode: int


def _validated_version(value: str) -> str:
    if not VERSION_RE.fullmatch(value):
        raise BundleError("runner version must be an explicit numeric X.Y.Z release")
    return value


def _validated_sha256(value: str) -> str:
    if not SHA256_RE.fullmatch(value):
        raise BundleError("runner SHA-256 must contain exactly 64 hexadecimal characters")
    return value.casefold()


def validate_token_file(path: Path) -> ValidatedToken:
    """Consume a safe token inode; a refusal leaves the supplied path untouched."""
    path = Path(path)
    try:
        before = path.lstat()
    except OSError as exc:
        raise BundleError("registration token file is unavailable") from exc
    if not stat.S_ISREG(before.st_mode) or path.is_symlink():
        raise BundleError("registration token must be a regular non-symlink file")
    if stat.S_IMODE(before.st_mode) != 0o600:
        raise BundleError("registration token file mode must be exactly 0600")
    if before.st_nlink != 1:
        raise BundleError("registration token file must have exactly one link")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise BundleError("registration token file could not be opened safely") from exc
    try:
        after = os.fstat(fd)
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            raise BundleError("registration token inode changed during validation")
        if not stat.S_ISREG(after.st_mode) or stat.S_IMODE(after.st_mode) != 0o600:
            raise BundleError("registration token mode/type changed during validation")
        if after.st_size > 4096:
            raise BundleError("registration token file is unexpectedly large")
        raw = os.read(fd, 4097)
        if len(raw) > 4096:
            raise BundleError("registration token file grew beyond the safety limit")
    finally:
        os.close(fd)

    try:
        value = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise BundleError("registration token file is not UTF-8 text") from exc
    if not value or any(character.isspace() for character in value):
        raise BundleError("registration token file must contain one non-empty value")
    return ValidatedToken(path, value, after.st_dev, after.st_ino)


def _remove_consumed_token(token: ValidatedToken) -> None:
    """Remove only the exact inode consumed; never delete a swapped replacement."""
    try:
        current = token.path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        return
    if (current.st_dev, current.st_ino) != (token.device, token.inode):
        return
    if stat.S_ISREG(current.st_mode) and not token.path.is_symlink():
        # This runs after the final external registration call.  A cleanup fault
        # must not turn a successful registration into a false failed install.
        with contextlib.suppress(OSError):
            token.path.unlink()


def registration_command(runner_root: Path, labels: Sequence[str]) -> tuple[str, ...]:
    labels = tuple(labels)
    if labels != CUSTOM_LABELS:
        raise BundleError("initial registration must use only the vps canary label")
    return (
        str(Path(runner_root) / "config.sh"),
        "--unattended",
        "--url", REPOSITORY_URL,
        "--name", RUNNER_NAME,
        "--work", WORK_DIR,
        "--labels", ",".join(labels),
    )


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def _archive_url(version: str) -> str:
    return (
        "https://github.com/actions/runner/releases/download/"
        f"v{version}/actions-runner-linux-x64-{version}.tar.gz"
    )


def _check_archive_digest(path: Path, expected: str) -> None:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise BundleError("runner archive SHA-256 does not match the explicit digest")


def _safe_extract(archive: Path, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    total = 0
    seen: set[str] = set()
    try:
        tf = tarfile.open(archive, mode="r:gz")
    except (OSError, tarfile.TarError) as exc:
        raise BundleError("runner archive is not a readable gzip tar archive") from exc
    with tf:
        members = tf.getmembers()
        for member in members:
            pure = Path(member.name)
            if not member.name or pure.is_absolute() or ".." in pure.parts:
                raise BundleError("runner archive contains an unsafe path")
            if member.name in seen:
                raise BundleError("runner archive contains a duplicate path")
            seen.add(member.name)
            if not (member.isdir() or member.isreg()):
                raise BundleError("runner archive contains a link or special file")
            total += member.size
            if total > MAX_ARCHIVE_BYTES:
                raise BundleError("runner archive expands beyond the safety limit")

        for member in members:
            target = destination / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if member.isdir():
                target.mkdir(exist_ok=True)
                target.chmod(member.mode & 0o777)
                continue
            source = tf.extractfile(member)
            if source is None:
                raise BundleError("runner archive member could not be read")
            with source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(member.mode & 0o777)

    for required in ("config.sh", "runsvc.sh", "bin/Runner.Listener"):
        target = destination / required
        if not target.is_file() or target.is_symlink():
            raise BundleError(f"runner archive is missing required member {required}")


def _atomic_copy(source: Path, destination: Path, mode: int) -> None:
    if not source.is_file() or source.is_symlink():
        raise BundleError(f"reviewed source is missing: {source.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp-{os.getpid()}")
    try:
        with source.open("rb") as incoming, temporary.open("xb") as outgoing:
            shutil.copyfileobj(incoming, outgoing)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        temporary.chmod(mode)
        os.replace(temporary, destination)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def _atomic_json(destination: Path, payload: Mapping) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = destination.with_name(f".{destination.name}.tmp-{os.getpid()}")
    encoded = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode()
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _install_surface(layout: Layout) -> tuple[Path, ...]:
    return (layout.runner_root, layout.helper, layout.service, layout.slice, layout.receipt)


def _rollback_install_surface(layout: Layout, deps: ExecuteDependencies) -> None:
    failures = []
    for path in reversed(_install_surface(layout)):
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
        except OSError as exc:
            failures.append(f"{path.name}: {exc.__class__.__name__}")
    reload_result = deps.run(("/bin/systemctl", "daemon-reload"), env=None, cwd=None)
    if reload_result.returncode != 0:
        failures.append("systemd daemon-reload")
    if failures:
        raise BundleError("runner bundle rollback was incomplete: " + ", ".join(failures))


def _service_state_text(deps: ExecuteDependencies, verb: str) -> str:
    result = deps.run(("/bin/systemctl", verb, SERVICE_NAME), env=None, cwd=None)
    return result.output.strip().casefold()


def _assert_service_dark(deps: ExecuteDependencies) -> None:
    if _service_state_text(deps, "is-active") in {"active", "activating", "reloading"}:
        raise BundleError("runner service is already active")
    if _service_state_text(deps, "is-enabled") in {"enabled", "enabled-runtime", "linked", "linked-runtime"}:
        raise BundleError("runner service must remain disabled")


def execute_bundle(
    version: str,
    sha256: str,
    token_path: Path,
    layout: Layout,
    deps: ExecuteDependencies,
) -> dict:
    version = _validated_version(version)
    sha256 = _validated_sha256(sha256)
    token = validate_token_file(Path(token_path))
    surface_dirty = False
    try:
        _assert_service_dark(deps)
        existing = [
            path for path in _install_surface(layout)
            if path.exists() or path.is_symlink()
        ]
        if existing:
            raise BundleError("install surface is not empty; refusing to replace an existing listener")
        account = deps.account("ci-runner")
        if deps.free_bytes(_nearest_existing(layout.runner_root.parent)) < MIN_FREE_BYTES:
            raise BundleError("at least 15 GiB free is required before installation")

        layout.runner_root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".pantheon-vps-runner-", dir=layout.runner_root.parent) as raw_temp:
            temp = Path(raw_temp)
            archive = temp / "runner.tar.gz"
            extracted = temp / "extracted"
            deps.download(_archive_url(version), archive)
            _check_archive_digest(archive, sha256)
            _safe_extract(archive, extracted)
            deps.chown_tree(extracted, account.uid, account.gid)
            surface_dirty = True
            os.replace(extracted, layout.runner_root)

        source_dir = Path(__file__).resolve().parent
        _atomic_copy(Path(__file__).resolve(), layout.helper, 0o755)
        _atomic_copy(source_dir / "systemd" / "system" / SERVICE_NAME, layout.service, 0o644)
        _atomic_copy(
            source_dir / "systemd" / "system" / "pantheon-config-vps-runner.slice",
            layout.slice,
            0o644,
        )
        reload_result = deps.run(("/bin/systemctl", "daemon-reload"), env=None, cwd=None)
        if reload_result.returncode != 0:
            raise BundleError("systemd unit reload failed")

        registration_contract = json.dumps({
            "repository": REPOSITORY_URL,
            "runner": RUNNER_NAME,
            "work": WORK_DIR,
            "labels": CUSTOM_LABELS,
        }, sort_keys=True).encode()
        receipt = {
            "schema_version": 1,
            "runner_version": version,
            "archive_sha256": sha256,
            "helper_sha256": _file_sha256(layout.helper),
            "service_sha256": _file_sha256(layout.service),
            "slice_sha256": _file_sha256(layout.slice),
            "registration_contract_sha256": hashlib.sha256(registration_contract).hexdigest(),
        }
        _assert_service_dark(deps)
        _atomic_json(layout.receipt, receipt)

        # Registration is deliberately the final fallible operation.  Every local
        # artifact and its receipt already exists, and success returns immediately;
        # any ordinary registration failure takes the transactional rollback below.
        command = (
            "/usr/sbin/runuser", "--preserve-environment", "-u", "ci-runner", "--",
            *registration_command(layout.runner_root, CUSTOM_LABELS),
        )
        environment = {
            "ACTIONS_RUNNER_INPUT_TOKEN": token.value,
            "HOME": account.home,
            "USER": "ci-runner",
            "LOGNAME": "ci-runner",
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": "C.UTF-8",
        }
        result = deps.run(command, env=environment, cwd=layout.runner_root)
        safe_output = result.output.replace(token.value, "[REDACTED]")
        if result.returncode != 0:
            raise BundleError(f"runner configuration failed: {safe_output[:2000]}")
        return receipt
    except (BundleError, OSError) as exc:
        if surface_dirty:
            try:
                _rollback_install_surface(layout, deps)
            except BundleError as rollback_exc:
                raise rollback_exc from exc
        if isinstance(exc, BundleError):
            raise
        raise BundleError("runner bundle installation failed") from exc
    finally:
        _remove_consumed_token(token)


def _properties(run: Callable[..., CommandResult], unit: str, names: Sequence[str]) -> dict[str, str]:
    argv = ("/bin/systemctl", "show", unit, "--no-pager", *(f"--property={name}" for name in names))
    result = run(argv, env=None, cwd=None)
    if result.returncode != 0:
        raise BundleError(f"effective properties for {unit} could not be read")
    observed = {}
    for line in result.output.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            observed[key] = value
    if set(observed) != set(names):
        raise BundleError(f"effective properties for {unit} were incomplete")
    return observed


def _quota_seconds(value: str) -> float:
    units = (("us", 0.000001), ("ms", 0.001), ("min", 60.0), ("s", 1.0))
    for suffix, multiplier in units:
        if value.endswith(suffix):
            try:
                return float(value[:-len(suffix)]) * multiplier
            except ValueError as exc:
                raise BundleError("effective CPU quota was malformed") from exc
    raise BundleError("effective CPU quota had an unknown unit")


def verify_runtime(run: Callable[..., CommandResult]) -> dict[str, dict[str, str]]:
    service = _properties(run, SERVICE_NAME, tuple(EXPECTED_SERVICE_PROPERTIES))
    resource_slice = _properties(
        run,
        "pantheon-config-vps-runner.slice",
        ("CPUQuotaPerSecUSec", *EXPECTED_SLICE_PROPERTIES),
    )
    if service != EXPECTED_SERVICE_PROPERTIES:
        raise BundleError("effective service identity or scheduling boundary is wrong")
    if (
        resource_slice.get("MemoryMax") != EXPECTED_SLICE_PROPERTIES["MemoryMax"]
        or resource_slice.get("CPUWeight") != EXPECTED_SLICE_PROPERTIES["CPUWeight"]
        or resource_slice.get("IOWeight") != EXPECTED_SLICE_PROPERTIES["IOWeight"]
        or abs(_quota_seconds(resource_slice.get("CPUQuotaPerSecUSec", "")) - 1.5) > 0.000001
    ):
        raise BundleError("effective resource boundary is wrong")
    return {"service": service, "slice": resource_slice}


def _host_sample() -> dict[str, object]:
    try:
        load1 = float(Path("/proc/loadavg").read_text(encoding="ascii").split()[0])
        meminfo = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, value = line.split(":", 1)
            fields = value.split()
            if fields and fields[0].isdigit():
                meminfo[key] = int(fields[0]) * (1024 if len(fields) > 1 and fields[1] == "kB" else 1)
        pressure = {}
        for resource in ("cpu", "memory", "io"):
            rows = {}
            for line in Path(f"/proc/pressure/{resource}").read_text(encoding="ascii").splitlines():
                fields = line.split()
                rows[fields[0]] = {
                    item.split("=", 1)[0]: float(item.split("=", 1)[1])
                    for item in fields[1:] if "=" in item and not item.startswith("total=")
                }
            pressure[resource] = rows
    except (OSError, ValueError, IndexError) as exc:
        raise BundleError("host impact metrics could not be read") from exc
    try:
        available = meminfo["MemAvailable"]
        swap_free = meminfo["SwapFree"]
    except KeyError as exc:
        raise BundleError("host memory impact metrics were incomplete") from exc
    return {
        "monotonic_seconds": time.monotonic(),
        "load1": load1,
        "mem_available_bytes": available,
        "swap_free_bytes": swap_free,
        "pressure": pressure,
    }


def measure_command(command: Sequence[str], output: Path, *, sample_interval: float = 1.0) -> dict:
    command = tuple(command)
    output = Path(output)
    if not command:
        raise BundleError("measurement requires a command")
    if not output.is_absolute():
        raise BundleError("measurement output must be an absolute path")
    if sample_interval <= 0:
        raise BundleError("measurement interval must be positive")

    started_wall = time.time()
    started = time.monotonic()
    samples = [_host_sample()]
    try:
        process = subprocess.Popen(command)
    except OSError as exc:
        raise BundleError("measurement command could not be started") from exc
    try:
        while process.poll() is None:
            time.sleep(sample_interval)
            samples.append(_host_sample())
        samples.append(_host_sample())
    except BaseException:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        raise
    returncode = int(process.returncode)

    pressure_maxima = {}
    for resource in ("cpu", "memory", "io"):
        pressure_maxima[resource] = {}
        scopes = set().union(*(sample["pressure"][resource] for sample in samples))
        for scope in scopes:
            pressure_maxima[resource][scope] = max(
                sample["pressure"][resource].get(scope, {}).get("avg10", 0.0)
                for sample in samples
            )
    receipt = {
        "schema_version": 1,
        "started_unix_seconds": started_wall,
        "elapsed_seconds": round(time.monotonic() - started, 6),
        "returncode": returncode,
        "sample_count": len(samples),
        "command": {
            "executable": command[0],
            "argument_count": len(command),
            "sha256": hashlib.sha256(b"\0".join(os.fsencode(item) for item in command)).hexdigest(),
        },
        "impact": {
            "maximum_load1": max(sample["load1"] for sample in samples),
            "minimum_mem_available_bytes": min(sample["mem_available_bytes"] for sample in samples),
            "minimum_swap_free_bytes": min(sample["swap_free_bytes"] for sample in samples),
            "maximum_pressure_avg10": pressure_maxima,
        },
    }
    _atomic_json(output, receipt)
    return receipt


def _assert_no_symlink_path(root: Path, target: Path) -> None:
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise BundleError("cleanup target escaped the runner root") from exc
    current = root
    for part in (Path("."), *relative.parts):
        if part != Path("."):
            current /= part
        if current.exists() or current.is_symlink():
            if current.is_symlink():
                raise BundleError("cleanup target contains a symlink")


def _clear_contents(directory: Path) -> None:
    if not directory.exists():
        return
    if not directory.is_dir() or directory.is_symlink():
        raise BundleError("cleanup target is not a plain directory")
    for child in directory.iterdir():
        if child.is_symlink() or not child.is_dir():
            child.unlink()
        else:
            shutil.rmtree(child)


def _prune_old_diagnostics(directory: Path) -> None:
    if not directory.exists():
        return
    cutoff = time.time() - OLD_DIAGNOSTIC_SECONDS
    for child in directory.iterdir():
        if child.is_symlink() or not child.is_file():
            continue
        if child.stat().st_mtime < cutoff:
            child.unlink()


def _runner_processes(records: Sequence[ProcessRecord], runner_root: Path, own_pid: int) -> list[ProcessRecord]:
    root_text = str(runner_root)
    markers = ("Runner.Listener", "Runner.Worker", "runsvc.sh", root_text)
    return [
        record for record in records
        if record.pid != own_pid and any(marker in f"{record.command}\n{record.executable}" for marker in markers)
    ]


def cleanup_runner(layout: Layout, from_systemd: bool, deps: CleanupDependencies) -> None:
    state = deps.service_state()
    own_pid = deps.current_pid()
    if from_systemd:
        if not deps.invocation_id():
            raise BundleError("systemd invocation identity is absent")
        if (
            state.active_state != "activating"
            or state.sub_state != "start-pre"
            or state.main_pid != 0
            or state.control_pid != own_pid
        ):
            raise BundleError("service pre-start identity could not be proven")
    else:
        if state.active_state in {"active", "activating", "reloading"}:
            raise BundleError("manual cleanup refuses while the service is active or activating")
        if state.active_state not in {"inactive", "failed"}:
            raise BundleError("manual cleanup requires a known inactive service state")

    with deps.lock(layout.cleanup_lock):
        if _runner_processes(deps.processes(), layout.runner_root, own_pid):
            raise BundleError("a runner listener, worker, or tree process is still live")
        workspace = layout.runner_root / "_work" / "pantheon-config"
        temp = layout.runner_root / "_work" / "_temp"
        diagnostics = layout.runner_root / "_diag"
        for target in (workspace, temp, diagnostics):
            _assert_no_symlink_path(layout.runner_root, target)
        _clear_contents(workspace)
        _clear_contents(temp)
        _prune_old_diagnostics(diagnostics)
        if deps.free_bytes(_nearest_existing(layout.runner_root)) < MIN_FREE_BYTES:
            raise BundleError("runner start refused: less than 15 GiB free after cleanup")


def _plan(version: str, sha256: str) -> dict:
    version = _validated_version(version)
    sha256 = _validated_sha256(sha256)
    layout = Layout.for_root(Path("/"))
    return {
        "runner_version": version,
        "runner_sha256": sha256,
        "repository_url": REPOSITORY_URL,
        "runner_name": RUNNER_NAME,
        "work_dir": WORK_DIR,
        "custom_labels": list(CUSTOM_LABELS),
        "install_surface": [
            str(layout.runner_root), str(layout.helper), str(layout.service),
            str(layout.slice), str(layout.receipt),
        ],
        "activation": "disabled-inactive",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="print the deterministic install plan")
    plan.add_argument("--runner-version", required=True)
    plan.add_argument("--runner-sha256", required=True)

    execute = commands.add_parser("execute", help="perform an explicitly gated live install")
    execute.add_argument("--runner-version", required=True)
    execute.add_argument("--runner-sha256", required=True)
    execute.add_argument("--token-file", required=True, type=Path)
    execute.add_argument("--live-root", required=True)

    cleanup = commands.add_parser("cleanup", help="clean a stopped runner's bounded workspace")
    cleanup.add_argument("--live-root", required=True)

    prestart = commands.add_parser("pre-start", help="systemd-only pre-start cleanup")
    prestart.add_argument("--from-systemd", action="store_true", required=True)

    commands.add_parser("verify-runtime", help="verify effective live systemd resource values")

    measure = commands.add_parser("measure", help="run one command while recording host impact")
    measure.add_argument("--output", required=True, type=Path)
    measure.add_argument("command_argv", nargs=argparse.REMAINDER)
    return parser


def _download(url: str, destination: Path) -> None:
    try:
        with urllib.request.urlopen(url, timeout=60) as response, destination.open("xb") as output:
            copied = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > MAX_ARCHIVE_BYTES:
                    raise BundleError("runner archive download exceeds the safety limit")
                output.write(chunk)
    except BundleError:
        raise
    except OSError as exc:
        raise BundleError("runner archive download failed") from exc


def _run(argv, *, env=None, cwd=None) -> CommandResult:
    try:
        completed = subprocess.run(
            tuple(str(value) for value in argv),
            env=env,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=600,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BundleError("required command could not be completed") from exc
    return CommandResult(completed.returncode, completed.stdout or "")


def _account(name: str) -> AccountRecord:
    try:
        record = pwd.getpwnam(name)
    except KeyError as exc:
        raise BundleError("required ci-runner account is absent") from exc
    return AccountRecord(record.pw_uid, record.pw_gid, record.pw_dir)


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    os.chown(root, uid, gid, follow_symlinks=False)
    for directory, names, files in os.walk(root, followlinks=False):
        for name in (*names, *files):
            os.chown(Path(directory) / name, uid, gid, follow_symlinks=False)


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(_nearest_existing(path)).free


def _execute_dependencies() -> ExecuteDependencies:
    return ExecuteDependencies(_account, _download, _run, _chown_tree, _free_bytes)


def _service_state() -> ServiceState:
    result = _run((
        "/bin/systemctl", "show", SERVICE_NAME, "--no-pager",
        "--property=ActiveState", "--property=SubState",
        "--property=MainPID", "--property=ControlPID",
    ))
    values = {}
    for line in result.output.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    try:
        return ServiceState(
            values["ActiveState"], values["SubState"],
            int(values["MainPID"]), int(values["ControlPID"]),
        )
    except (KeyError, ValueError) as exc:
        raise BundleError("runner service state could not be proven") from exc


def _processes() -> tuple[ProcessRecord, ...]:
    records = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            executable = os.readlink(entry / "exe")
        except OSError:
            continue
        records.append(ProcessRecord(int(entry.name), command, executable))
    return tuple(records)


@contextlib.contextmanager
def _cleanup_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise BundleError("cleanup lock could not be opened safely") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BundleError("cleanup lock is held") from exc
        yield
    finally:
        os.close(fd)


def _cleanup_dependencies() -> CleanupDependencies:
    return CleanupDependencies(
        _service_state,
        _processes,
        _free_bytes,
        _cleanup_lock,
        os.getpid,
        lambda: os.environ.get("INVOCATION_ID", ""),
    )


def _require_live_root(value: str) -> None:
    if value != "/":
        raise BundleError("--live-root must be the literal path /")
    if os.geteuid() != 0:
        raise BundleError("live execution requires root")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "plan":
            print(json.dumps(_plan(args.runner_version, args.runner_sha256), sort_keys=True))
        elif args.command == "execute":
            _require_live_root(args.live_root)
            receipt = execute_bundle(
                args.runner_version, args.runner_sha256, args.token_file,
                Layout.for_root(Path("/")), _execute_dependencies(),
            )
            print(json.dumps(receipt, sort_keys=True))
        elif args.command == "cleanup":
            _require_live_root(args.live_root)
            cleanup_runner(Layout.for_root(Path("/")), False, _cleanup_dependencies())
        elif args.command == "pre-start":
            cleanup_runner(Layout.for_root(Path("/")), True, _cleanup_dependencies())
        elif args.command == "verify-runtime":
            print(json.dumps(verify_runtime(_run), sort_keys=True))
        elif args.command == "measure":
            command = tuple(args.command_argv)
            if command[:1] == ("--",):
                command = command[1:]
            receipt = measure_command(command, args.output)
            print(json.dumps(receipt, sort_keys=True))
            return int(receipt["returncode"])
        else:  # argparse makes this unreachable.
            raise BundleError("unknown command")
        return 0
    except BundleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError:
        print("error: runner bundle operation failed closed", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
