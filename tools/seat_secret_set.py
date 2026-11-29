#!/usr/bin/env python3
"""Set or remove the DeepSeek proxy credential without echo or value output."""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import stat
import sys
from pathlib import Path, PurePosixPath
from typing import Callable, TextIO


ACCOUNT = "deepseek-fallback"
KEY_NAME = "DEEPSEEK_API_KEY"
SECRET_PATH = "etc/pantheon/deepseek-egress/provider-key"
_MAX_SECRET = 8192
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


class SecretError(RuntimeError):
    """A value-free credential transaction refusal."""


def _scope(account: str, key_name: str) -> None:
    if account != ACCOUNT or key_name != KEY_NAME:
        raise SecretError("credential scope refused")


def _root_fd(root: Path) -> int:
    root = Path(root)
    if root == Path("/") and os.geteuid() != 0:
        raise SecretError("live credential write requires root")
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC)
    except OSError as exc:
        raise SecretError(f"credential root unavailable:{type(exc).__name__}") from None
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
        os.close(fd)
        raise SecretError("credential root metadata refused")
    return fd


def _parent(root_fd: int, *, create: bool, created: list[str] | None = None) -> tuple[int, str]:
    parts = PurePosixPath(SECRET_PATH).parts
    current = os.dup(root_fd)
    walked: list[str] = []
    try:
        for part in parts[:-1]:
            walked.append(part)
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                                dir_fd=current)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o755, dir_fd=current)
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                                dir_fd=current)
                os.fchmod(child, 0o755)
                if created is not None:
                    created.append("/".join(walked))
            except OSError as exc:
                raise SecretError(f"credential parent refused:{type(exc).__name__}") from None
            info = os.fstat(child)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o022):
                os.close(child)
                raise SecretError("credential parent metadata refused")
            os.close(current)
            current = child
        return current, parts[-1]
    except Exception:
        os.close(current)
        raise


def _cleanup_created(root_fd: int, created: list[str]) -> None:
    for relative in reversed(created):
        parts = PurePosixPath(relative).parts
        current = os.dup(root_fd)
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                                dir_fd=current)
                os.close(current); current = child
            os.rmdir(parts[-1], dir_fd=current)
        except OSError:
            pass
        finally:
            os.close(current)


def _existing(parent: int, leaf: str) -> bytes | None:
    try:
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC, dir_fd=parent)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SecretError(f"credential target refused:{type(exc).__name__}") from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_gid != os.getegid() or stat.S_IMODE(info.st_mode) != 0o400
                or info.st_size > _MAX_SECRET + 1):
            raise SecretError("credential target metadata refused")
        chunks: list[bytes] = []
        total = 0
        while total <= _MAX_SECRET:
            try:
                chunk = os.read(fd, _MAX_SECRET + 1 - total)
            except InterruptedError:
                continue
            if not chunk:
                break
            chunks.append(chunk); total += len(chunk)
        if total > _MAX_SECRET:
            raise SecretError("credential target metadata refused")
        return b"".join(chunks)
    finally:
        os.close(fd)


def set_secret(root: Path, account: str, key_name: str, *,
               prompt: Callable[[str], str] = getpass.getpass,
               fail_before_replace: bool = False) -> str:
    _scope(account, key_name)
    # Refuse an unauthorized/unavailable live root before asking the operator to
    # type a value. The transaction reopens it no-follow after confirmation.
    preflight_fd = _root_fd(Path(root))
    os.close(preflight_fd)
    first = prompt("Provider credential: ")
    second = prompt("Repeat provider credential: ")
    if not first or first != second:
        raise SecretError("credential confirmation refused")
    try:
        raw = first.encode("utf-8")
    except UnicodeEncodeError:
        raise SecretError("credential encoding refused") from None
    if len(raw) > _MAX_SECRET or b"\n" in raw or b"\r" in raw or b"\0" in raw:
        raise SecretError("credential shape refused")
    data = raw + b"\n"
    fd_root = _root_fd(Path(root))
    created: list[str] = []
    try:
        parent, leaf = _parent(fd_root, create=True, created=created)
        try:
            prior = _existing(parent, leaf)
            if prior == data:
                return "SECRET_UNCHANGED"
            tmp = f".{leaf}.{secrets.token_hex(12)}.tmp"
            fd = -1
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                             0o400, dir_fd=parent)
                os.fchmod(fd, 0o400)
                os.fchown(fd, os.geteuid(), os.getegid())
                offset = 0
                while offset < len(data):
                    try:
                        wrote = os.write(fd, data[offset:])
                    except InterruptedError:
                        continue
                    if wrote <= 0:
                        raise OSError("short write")
                    offset += wrote
                os.fsync(fd); os.close(fd); fd = -1
                if fail_before_replace:
                    raise OSError("injected fault")
                os.replace(tmp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            except OSError:
                raise SecretError("credential transaction refused") from None
            finally:
                if fd >= 0:
                    os.close(fd)
                try:
                    os.unlink(tmp, dir_fd=parent)
                except FileNotFoundError:
                    pass
            return "SECRET_INSTALLED"
        except Exception:
            _cleanup_created(fd_root, created)
            raise
        finally:
            os.close(parent)
    finally:
        os.close(fd_root)


def remove_secret(root: Path, account: str, key_name: str) -> str:
    _scope(account, key_name)
    fd_root = _root_fd(Path(root))
    try:
        try:
            parent, leaf = _parent(fd_root, create=False)
        except FileNotFoundError:
            return "SECRET_ABSENT"
        try:
            prior = _existing(parent, leaf)
            if prior is None:
                return "SECRET_ABSENT"
            try:
                os.unlink(leaf, dir_fd=parent); os.fsync(parent)
            except OSError:
                raise SecretError("credential transaction refused") from None
            return "SECRET_REMOVED"
        finally:
            os.close(parent)
    finally:
        os.close(fd_root)


def main(argv: list[str] | None = None, *, stdin: TextIO = sys.stdin,
         stdout: TextIO = sys.stdout, stderr: TextIO = sys.stderr) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account", nargs="?")
    parser.add_argument("key_name", nargs="?")
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--target-root", type=Path, default=Path("/"))
    args = parser.parse_args(argv)
    if args.account is None or args.key_name is None:
        return 64
    if args.target_root == Path("/") and not args.remove and not stdin.isatty():
        print("SECRET_REFUSED", file=stderr)
        return 2
    try:
        result = (remove_secret(args.target_root, args.account, args.key_name) if args.remove
                  else set_secret(args.target_root, args.account, args.key_name,
                                  prompt=getpass.getpass))
    except (SecretError, OSError):
        print("SECRET_REFUSED", file=stderr)
        return 2
    print(result, file=stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
