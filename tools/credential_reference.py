"""ORG-051 credential reference contract (T-6597).

Names and validates a credential REFERENCE (metadata only): the identifier
grammar, and a host-file reference with the ownership/mode it must have.
Stdlib only, no I/O: nothing here opens a path or holds a secret byte. The
reader that honours a reference lives with its consumer (for the Telegram
approval ingress: ``tools.host_control.telegram_ingress.token_file``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

IDENTIFIER_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9_.:@-]{0,62}[A-Za-z0-9])?"
    r"(?:/[A-Za-z0-9](?:[A-Za-z0-9_.:@-]{0,62}[A-Za-z0-9])?)*$"
)
MAX_IDENTIFIER_LENGTH = 128

HOST_FILE_PROVIDER = "host-file"


def validate_identifier(label: str, value: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string identifier")
    if len(value) > MAX_IDENTIFIER_LENGTH or not IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{label} must be a bounded non-secret identifier")


def _validate_mode(label: str, mode: int) -> None:
    if mode < 0 or mode > 0o777:
        raise ValueError(f"{label} must be a Unix permission mode")


@dataclass(frozen=True)
class HostFileConstraints:
    parent_dir: Path
    parent_owner_uid: int
    parent_owner_gid: int
    parent_mode: int = 0o700

    def __post_init__(self) -> None:
        if not isinstance(self.parent_dir, Path):
            object.__setattr__(self, "parent_dir", Path(self.parent_dir))
        _validate_mode("parent_mode", self.parent_mode)


@dataclass(frozen=True)
class CredentialRef:
    credential_id: str
    kind: str
    provider: str
    location: Path
    owner_uid: int
    owner_gid: int
    mode: int = 0o600
    host_file: HostFileConstraints | None = None
    expires_at: float | None = None

    def __post_init__(self) -> None:
        validate_identifier("credential_id", self.credential_id)
        validate_identifier("kind", self.kind)
        validate_identifier("provider", self.provider)
        if not isinstance(self.location, Path):
            object.__setattr__(self, "location", Path(self.location))
        _validate_mode("mode", self.mode)
        if self.provider == HOST_FILE_PROVIDER:
            if self.host_file is None:
                raise ValueError("host-file credentials require host_file constraints")
            if self.location.parent != self.host_file.parent_dir:
                raise ValueError("host-file parent constraint must match location")
