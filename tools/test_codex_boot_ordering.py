"""Regression coverage for the Codex seat delivery boot transaction (T-6290)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
DELIVERY_TEMPLATE = ROOT / "harness/codex/templates/codex-seat-delivery.service"

DEFAULT_TARGET = """\
[Unit]
Description=T-6290 scratch default target
Requires=basic.target
After=basic.target
AllowIsolate=yes
"""

DAEMON_UNIT = """\
[Unit]
Description=T-6290 scratch Codex daemon
After=default.target

[Service]
Type=simple
ExecStart=/bin/sleep infinity

[Install]
WantedBy=default.target
"""


def _sections(text: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        if current is not None and "=" in line:
            key, value = line.split("=", 1)
            current.setdefault(key.strip(), []).append(value.strip())
    return sections


def _words(section: dict[str, list[str]], directive: str) -> list[str]:
    return [word for value in section.get(directive, []) for word in value.split()]


def _write_graph(root: Path, delivery: str, delivery_attachment: str) -> Path:
    units = root / "units"
    units.mkdir(parents=True)
    (units / "default.target").write_text(DEFAULT_TARGET, encoding="utf-8")
    (units / "codex-daemon.service").write_text(DAEMON_UNIT, encoding="utf-8")
    (units / "codex-seat-delivery.service").write_text(delivery, encoding="utf-8")

    target_wants = units / "default.target.wants"
    target_wants.mkdir()
    (target_wants / "codex-daemon.service").symlink_to("../codex-daemon.service")

    wants_dir = units / f"{delivery_attachment}.wants"
    wants_dir.mkdir(exist_ok=True)
    (wants_dir / "codex-seat-delivery.service").symlink_to(
        "../codex-seat-delivery.service"
    )
    return units


def _verify(units: Path) -> subprocess.CompletedProcess[str]:
    runtime = units.parent / "runtime"
    runtime.mkdir(mode=0o700)
    runtime.chmod(0o700)
    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = str(runtime)
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    env["SYSTEMD_UNIT_PATH"] = f"{units}:"
    return subprocess.run(
        [
            "systemd-analyze",
            "--user",
            "verify",
            str(units / "default.target"),
            str(units / "codex-daemon.service"),
            str(units / "codex-seat-delivery.service"),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


class CodexBootOrderingTests(unittest.TestCase):
    def test_template_attaches_to_daemon_and_orders_daemon_before_delivery(self):
        text = DELIVERY_TEMPLATE.read_text(encoding="utf-8")
        sections = _sections(text)
        unit = sections["Unit"]
        install = sections["Install"]

        self.assertIn("codex-daemon.service", _words(unit, "After"))
        self.assertIn("codex-daemon.service", _words(unit, "Wants"))
        self.assertNotIn("codex-daemon.service", _words(unit, "Before"))
        self.assertEqual(_words(install, "WantedBy"), ["codex-daemon.service"])
        self.assertNotIn("default.target", _words(install, "WantedBy"))
        self.assertIn("--sock %t/codex-appserver/as.sock", text)

    def test_old_ordering_cycle_is_detected_and_current_graph_verifies(self):
        current = DELIVERY_TEMPLATE.read_text(encoding="utf-8")
        old = current.replace(
            "WantedBy=codex-daemon.service", "WantedBy=default.target"
        )
        wanted_by = _words(_sections(current)["Install"], "WantedBy")
        self.assertEqual(len(wanted_by), 1, "delivery must have one boot attachment")

        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            old_result = _verify(_write_graph(scratch / "old", old, "default.target"))
            current_result = _verify(
                _write_graph(scratch / "current", current, wanted_by[0])
            )

        old_output = old_result.stdout + old_result.stderr
        self.assertNotEqual(old_result.returncode, 0)
        self.assertIn("ordering cycle", old_output.lower())
        self.assertIn("transaction order is cyclic", old_output.lower())
        self.assertEqual(
            current_result.returncode,
            0,
            current_result.stdout + current_result.stderr,
        )

    def test_verify_uses_private_runtime_when_inherited_runtime_is_unavailable(self):
        current = DELIVERY_TEMPLATE.read_text(encoding="utf-8")
        old = current.replace(
            "WantedBy=codex-daemon.service", "WantedBy=default.target"
        )
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            old_units = _write_graph(scratch / "old", old, "default.target")
            current_units = _write_graph(
                scratch / "current", current, "codex-daemon.service"
            )
            with mock.patch.dict(
                os.environ,
                {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/not-a-live-user-manager"},
            ):
                os.environ.pop("XDG_RUNTIME_DIR", None)
                old_result = _verify(old_units)
                current_result = _verify(current_units)

            old_output = old_result.stdout + old_result.stderr
            self.assertNotEqual(old_result.returncode, 0)
            self.assertIn("ordering cycle", old_output.lower())
            self.assertIn("transaction order is cyclic", old_output.lower())
            self.assertEqual(
                current_result.returncode,
                0,
                current_result.stdout + current_result.stderr,
            )
            for units in (old_units, current_units):
                runtime = units.parent / "runtime"
                self.assertTrue(runtime.is_dir())
                self.assertEqual(runtime.stat().st_mode & 0o777, 0o700)

        self.assertFalse(scratch.exists(), "fixture owner must clean private runtime")

    def test_reenable_replaces_obsolete_default_target_attachment(self):
        current = DELIVERY_TEMPLATE.read_text(encoding="utf-8")
        old = current.replace(
            "WantedBy=codex-daemon.service", "WantedBy=default.target"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            units = root / "etc/systemd/user"
            units.mkdir(parents=True)
            (units / "codex-daemon.service").write_text(DAEMON_UNIT, encoding="utf-8")
            delivery = units / "codex-seat-delivery.service"
            delivery.write_text(old, encoding="utf-8")

            self._systemctl(root, "enable", "codex-daemon.service")
            self._systemctl(root, "enable", "codex-seat-delivery.service")
            old_link = units / "default.target.wants/codex-seat-delivery.service"
            new_link = units / "codex-daemon.service.wants/codex-seat-delivery.service"
            self.assertTrue(old_link.is_symlink())

            delivery.write_text(current, encoding="utf-8")
            self._systemctl(root, "enable", "codex-seat-delivery.service")
            self.assertTrue(old_link.is_symlink(), "plain enable must leave the stale link")
            self.assertTrue(new_link.is_symlink())

            self._systemctl(root, "reenable", "codex-seat-delivery.service")
            self.assertFalse(old_link.exists())
            self.assertTrue(new_link.is_symlink())

    def _systemctl(self, root: Path, verb: str, unit: str) -> None:
        # --global is systemctl's offline user-unit mode; --user cannot be combined
        # with --root. The alternate root keeps this away from every live manager.
        result = subprocess.run(
            [
                "systemctl",
                "--global",
                f"--root={root}",
                "--no-reload",
                verb,
                unit,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
