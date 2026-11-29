"""Read the bot token from its ORG-051 host-file reference (T-6597).

Ported from the retired broker's host-file provider, minus the lease. The
checks are exact (Recovery D15):

- parent opened ``O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC`` then ``fstat``: a
  directory, owner uid and gid as referenced, mode exactly the referenced
  0700;
- token opened ``openat(parent_fd, name, O_RDONLY|O_NOFOLLOW|O_CLOEXEC)``
  then ``fstat``: a regular file, uid and gid as referenced, mode exactly
  the referenced 0600 (so no group/other bits);
- read bounded to ``MAX_TOKEN_BYTES + 1`` bytes (oversize is refused);
- every fd closed in a ``finally``.

Errors carry a fixed code only. No path, errno text or byte of the token
ever enters an exception.
"""

from __future__ import annotations

import errno
import os
import stat

from tools.credential_reference import CredentialRef

MAX_TOKEN_BYTES = 256

# Codes that mean "the file content is unusable" (main maps these to
# credential_invalid); every other code maps to credential_unavailable.
INVALID_CODES = frozenset({"token_oversize", "token_empty"})
ERROR_CODES = frozenset(
    {
        "parent_unavailable",
        "parent_symlink",
        "parent_not_directory",
        "parent_owner",
        "parent_mode",
        "token_unavailable",
        "token_symlink",
        "token_not_regular",
        "token_owner",
        "token_mode",
        "token_read_failed",
        "reference_invalid",
    }
    | INVALID_CODES
)


class TokenFileError(Exception):
    """A refusal with a fixed code; the code is the whole message."""

    def __init__(self, code: str) -> None:
        if code not in ERROR_CODES:
            raise ValueError("unknown token file error code")
        self.code = code
        super().__init__(code)

    def __repr__(self) -> str:
        return f"TokenFileError({self.code!r})"


def _flags(*extra: int) -> int:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    for bit in extra:
        flags |= bit
    return flags


def _open_parent(ref: CredentialRef) -> int:
    constraints = ref.host_file
    if constraints is None or ref.location.parent != constraints.parent_dir:
        raise TokenFileError("reference_invalid")
    try:
        fd = os.open(constraints.parent_dir, _flags(os.O_DIRECTORY))
    except OSError as exc:
        # O_DIRECTORY|O_NOFOLLOW on a symlink reports ENOTDIR on Linux
        # (ELOOP elsewhere); lstat only classifies the refusal code.
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            try:
                is_link = stat.S_ISLNK(os.lstat(constraints.parent_dir).st_mode)
            except OSError:
                is_link = False
            raise TokenFileError(
                "parent_symlink" if is_link else "parent_not_directory"
            ) from None
        raise TokenFileError("parent_unavailable") from None
    try:
        try:
            parent = os.fstat(fd)
        except OSError:
            raise TokenFileError("parent_unavailable") from None
        if not stat.S_ISDIR(parent.st_mode):
            raise TokenFileError("parent_not_directory")
        if (
            parent.st_uid != constraints.parent_owner_uid
            or parent.st_gid != constraints.parent_owner_gid
        ):
            raise TokenFileError("parent_owner")
        if stat.S_IMODE(parent.st_mode) != constraints.parent_mode:
            raise TokenFileError("parent_mode")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_token(parent_fd: int, ref: CredentialRef) -> int:
    try:
        # O_NONBLOCK only so a FIFO planted at the path cannot hang the
        # open; it is a no-op for the regular file the fstat then requires.
        # O_NOCTTY: a planted tty node can never become the controlling tty.
        return os.open(
            ref.location.name,
            _flags(os.O_NONBLOCK, os.O_NOCTTY),
            dir_fd=parent_fd,
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise TokenFileError("token_symlink") from None
        raise TokenFileError("token_unavailable") from None


def _check_token_fd(fd: int, ref: CredentialRef) -> None:
    try:
        opened = os.fstat(fd)
    except OSError:
        raise TokenFileError("token_unavailable") from None
    if not stat.S_ISREG(opened.st_mode):
        raise TokenFileError("token_not_regular")
    if opened.st_uid != ref.owner_uid or opened.st_gid != ref.owner_gid:
        raise TokenFileError("token_owner")
    mode = stat.S_IMODE(opened.st_mode)
    if mode != ref.mode or mode & 0o077:
        raise TokenFileError("token_mode")


def _bounded_read(fd: int) -> bytes:
    limit = MAX_TOKEN_BYTES + 1
    chunks: list[bytes] = []
    total = 0
    try:
        while total < limit:
            chunk = os.read(fd, limit - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    except OSError:
        raise TokenFileError("token_read_failed") from None
    if total > MAX_TOKEN_BYTES:
        raise TokenFileError("token_oversize")
    return b"".join(chunks)


def read_token_file(ref: CredentialRef) -> bytes:
    """Return the stripped token bytes, or raise ``TokenFileError``."""

    parent_fd = _open_parent(ref)
    try:
        fd = _open_token(parent_fd, ref)
        try:
            _check_token_fd(fd, ref)
            token = _bounded_read(fd).strip()
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)
    if not token:
        raise TokenFileError("token_empty")
    return token
