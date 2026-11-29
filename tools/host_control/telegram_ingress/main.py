"""Entry point of the Telegram human-approval ingress (T-2919).

``python3 -m tools.host_control.telegram_ingress --config <path>``

argv carries ONLY the config path (gate 21: no token, nonce, digest, or
payload ever appears in argv). Startup, in order, each step fail-closed:

1. load the root-owned config (trust-checked);
2. refuse unless running as the configured dedicated ingress uid;
3. read the bot token once from its ORG-051 host-file reference (no
   symlink follow, owner/mode validated on the open fds, bounded read);
4. learn the bot's OWN user id via ``getMe`` (the Bot API does not
   document the token's numeric prefix as the bot id) and require
   ``is_bot`` true;
5. open the private state, connect the system bus, export ``Present``,
   recover pending intents, poll.

The token is never read from the environment.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Callable

from tools.credential_reference import CredentialRef, HostFileConstraints
from tools.host_control.telegram_ingress.bot_api import (
    TELEGRAM_API_BASE,
    BotApiClient,
    BotApiError,
)
from tools.host_control.telegram_ingress.config import (
    IngressConfig,
    IngressConfigError,
    load_ingress_config,
)
from tools.host_control.telegram_ingress.core import IngressCore, IngressLog
from tools.host_control.telegram_ingress.token_file import (
    INVALID_CODES,
    TokenFileError,
    read_token_file,
)

AUDIT_FILE = "credential-audit.jsonl"
AUDIT_FAILED_MESSAGE = (
    "telegram-ingress event=api_error detail=credential_audit_write_failed"
)


class StartupRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def credential_ref(config: IngressConfig) -> CredentialRef:
    return CredentialRef(
        credential_id=config.credential_id,
        kind="bearer-token",
        provider="host-file",
        location=config.credential_location,
        owner_uid=config.ingress_uid,
        owner_gid=config.credential_owner_gid,
        mode=0o600,
        host_file=HostFileConstraints(
            parent_dir=config.credential_location.parent,
            parent_owner_uid=config.ingress_uid,
            parent_owner_gid=config.credential_owner_gid,
            parent_mode=0o700,
        ),
    )


def _audit_read(config: IngressConfig, outcome: str, ts: float) -> None:
    """One metadata-only record per read. Fails OPEN: a failed audit write
    never blocks (or alters) the read; stderr gets one fixed message."""

    try:
        record = {
            "ts": ts,
            "event": "read",
            "credential_id": config.credential_id,
            "outcome": outcome,
        }
        config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # O_NONBLOCK so a FIFO planted at the audit path cannot hang the
        # open; the fstat below then refuses anything but a regular file.
        fd = os.open(
            config.state_dir / AUDIT_FILE,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | os.O_CLOEXEC
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
            0o600,
        )
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("audit target is not a regular file")
            os.fchmod(fd, 0o600)
            payload = (
                json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
        finally:
            os.close(fd)
    except Exception:
        # The audit must never block the read: even a failing stderr
        # (closed pipe, closed file object) is swallowed (Recovery D15: advisory
        # paths fail open fully).
        try:
            print(AUDIT_FAILED_MESSAGE, file=sys.stderr, flush=True)
        except Exception:
            pass


def read_bot_token(
    config: IngressConfig,
    *,
    caller_uid: Callable[[], int] = os.geteuid,
    clock: Callable[[], float] = time.time,
) -> bytes:
    """Read the bot token once from its ORG-051 host-file reference."""

    ts = clock()
    code = "credential_unavailable"
    try:
        if caller_uid() != config.ingress_uid:
            raise StartupRefused("credential_unavailable")
        token = read_token_file(credential_ref(config))
    except TokenFileError as exc:
        if exc.code in INVALID_CODES:
            code = "credential_invalid"
        _audit_read(config, code, ts)
        raise StartupRefused(code) from None
    except StartupRefused:
        _audit_read(config, code, ts)
        raise
    except (OSError, ValueError):
        _audit_read(config, code, ts)
        raise StartupRefused(code) from None
    _audit_read(config, "ok", ts)
    return token


def learn_bot_user_id(api: BotApiClient) -> int:
    try:
        me = api.get_me()
    except BotApiError:
        raise StartupRefused("get_me_failed") from None
    bot_id = me.get("id")
    if (
        not isinstance(bot_id, int)
        or isinstance(bot_id, bool)
        or me.get("is_bot") is not True
    ):
        raise StartupRefused("get_me_not_a_bot")
    return bot_id


def build_core(
    config: IngressConfig,
    *,
    decider: object,
    log: IngressLog,
    caller_uid: Callable[[], int] = os.geteuid,
    api_base: str = TELEGRAM_API_BASE,
) -> IngressCore:
    """Steps 2-4 + state. ``api_base`` exists for the loopback test
    driver only; ``main`` never passes it (the production base is the
    compiled constant)."""

    from tools.host_control.telegram_ingress.state import IngressState

    if caller_uid() != config.ingress_uid:
        raise StartupRefused("wrong_uid")
    token = read_bot_token(config, caller_uid=caller_uid)
    api = BotApiClient(token, base_url=api_base)
    del token
    bot_user_id = learn_bot_user_id(api)
    state = IngressState.open(config.state_dir)
    return IngressCore(
        state=state,
        api=api,
        decider=decider,  # type: ignore[arg-type]
        bot_user_id=bot_user_id,
        allow_user_id=config.allow_user_id,
        allow_chat_id=config.allow_chat_id,
        card_ttl_max_seconds=config.card_ttl_max_seconds,
        log=log,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pantheon-host-approval-telegram-ingress")
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    log = IngressLog(sys.stderr)
    try:
        config = load_ingress_config(Path(args.config), expected_owner_uid=0)
    except IngressConfigError as exc:
        log.event("api_error", detail="config_refused")
        del exc
        return 78
    try:
        import dbus
        import dbus.mainloop.glib

        from tools.host_control.telegram_ingress.dbus_service import (
            DbusHumanDecider,
            run_ingress,
        )
    except ImportError:
        log.event("api_error", detail="dbus_unavailable")
        return 69
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    connection = dbus.SystemBus()
    decider = DbusHumanDecider(lambda: connection)
    try:
        core = build_core(config, decider=decider, log=log)
    except StartupRefused as exc:
        log.event("api_error", detail=exc.code)
        return 77
    return run_ingress(
        core,
        connection,
        approval_uid=config.approval_uid,
        poll_timeout_seconds=config.poll_timeout_seconds,
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
