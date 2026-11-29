"""D-Bus Properties exporter for component Health1 providers."""

from __future__ import annotations

from typing import Callable, Protocol

from tools.germinate.components.health1_provider import HEALTH1_PROPERTIES, HEALTH1_PROPERTY_SIGNATURES

PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
HEALTH_INTERFACE = "org.pantheon.Health1"

try:
    import dbus
    import dbus.service
    DBUS_AVAILABLE = True
except ImportError:
    DBUS_AVAILABLE = False


class HealthPropertiesProvider(Protocol):
    def properties(self) -> dict[str, object]: ...


class Health1DispatchError(RuntimeError):
    """Dependency-free error carrying the D-Bus error identity for the wrapper."""

    def __init__(self, body: str, *, name: str) -> None:
        super().__init__(body)
        self.body = body
        self.name = name


class ComponentHealth1Core:
    """Authorize and dispatch Health1 property reads without an IPC dependency."""

    def __init__(
        self,
        *,
        provider: HealthPropertiesProvider,
        monitor_uids: frozenset[int],
        unix_user: Callable[[str], int],
    ) -> None:
        if not monitor_uids:
            raise ValueError("health monitor uid set must not be empty")
        self._provider = provider
        self._monitor_uids = frozenset(int(uid) for uid in monitor_uids)
        self._unix_user = unix_user

    def _authorize(self, sender: str | None) -> None:
        if not sender:
            raise Health1DispatchError(
                "access denied", name="org.freedesktop.DBus.Error.AccessDenied"
            )
        try:
            uid = int(self._unix_user(sender))
        except Exception as exc:
            raise Health1DispatchError(
                "access denied", name="org.freedesktop.DBus.Error.AccessDenied"
            ) from exc
        if uid not in self._monitor_uids:
            raise Health1DispatchError(
                "access denied", name="org.freedesktop.DBus.Error.AccessDenied"
            )

    def _payload(self, sender: str | None) -> dict[str, object]:
        self._authorize(sender)
        payload = self._provider.properties()
        if tuple(payload) != HEALTH1_PROPERTIES:
            raise Health1DispatchError(
                "provider returned an invalid Health1 property set",
                name="org.freedesktop.DBus.Error.Failed",
            )
        return payload

    def Get(
        self,
        interface_name: str,
        property_name: str,
        sender: str | None = None,
    ) -> object:
        payload = self._payload(sender)
        if str(interface_name) != HEALTH_INTERFACE:
            raise Health1DispatchError(
                "unknown health interface", name="org.freedesktop.DBus.Error.InvalidArgs"
            )
        name = str(property_name)
        if name not in HEALTH1_PROPERTY_SIGNATURES:
            raise Health1DispatchError(
                "unknown health property", name="org.freedesktop.DBus.Error.InvalidArgs"
            )
        return payload[name]

    def GetAll(
        self,
        interface_name: str,
        sender: str | None = None,
    ) -> dict[str, object]:
        payload = self._payload(sender)
        if str(interface_name) != HEALTH_INTERFACE:
            raise Health1DispatchError(
                "unknown health interface", name="org.freedesktop.DBus.Error.InvalidArgs"
            )
        return payload


def health_interface_xml() -> str:
    lines = [f'  <interface name="{HEALTH_INTERFACE}">']
    for name in HEALTH1_PROPERTIES:
        lines.append(
            f'    <property name="{name}" type="{HEALTH1_PROPERTY_SIGNATURES[name]}" access="read"/>'
        )
    lines.append("  </interface>")
    return "\n".join(lines) + "\n"


if DBUS_AVAILABLE:
    def _error(body: str, name: str) -> "dbus.exceptions.DBusException":
        return dbus.exceptions.DBusException(body, name=name)

    def _marshal_value(name: str, value: object) -> object:
        signature = HEALTH1_PROPERTY_SIGNATURES[name]
        if signature == "s":
            return dbus.String(str(value), variant_level=1)
        if signature == "a{ss}":
            return dbus.Dictionary(value, signature="ss", variant_level=1)
        raise AssertionError(f"unhandled component Health1 signature {signature}")

    def _marshal_properties(payload: dict[str, object]) -> "dbus.Dictionary":
        return dbus.Dictionary(
            {name: _marshal_value(name, payload[name]) for name in HEALTH1_PROPERTIES},
            signature="sv",
        )

    class ComponentHealth1Object(dbus.service.Object):
        def __init__(self, connection, *, object_path: str, provider: HealthPropertiesProvider,
                     monitor_uids: frozenset[int]) -> None:
            super().__init__(connection, object_path)
            self._core = ComponentHealth1Core(
                provider=provider,
                monitor_uids=monitor_uids,
                unix_user=self.connection.get_unix_user,
            )

        @staticmethod
        def _dispatch(operation, *args, **kwargs):
            try:
                return operation(*args, **kwargs)
            except Health1DispatchError as exc:
                raise _error(exc.body, exc.name) from exc

        @dbus.service.method(
            PROPERTIES_INTERFACE,
            in_signature="ss",
            out_signature="v",
            sender_keyword="sender",
        )
        def Get(self, interface_name: str, property_name: str, sender: str | None = None) -> object:
            name = str(property_name)
            value = self._dispatch(
                self._core.Get, interface_name, property_name, sender=sender
            )
            return _marshal_value(name, value)

        @dbus.service.method(
            PROPERTIES_INTERFACE,
            in_signature="s",
            out_signature="a{sv}",
            sender_keyword="sender",
        )
        def GetAll(self, interface_name: str, sender: str | None = None) -> "dbus.Dictionary":
            payload = self._dispatch(self._core.GetAll, interface_name, sender=sender)
            return _marshal_properties(payload)

        def Introspect(self, object_path: str, connection: "dbus.bus.BusConnection") -> str:
            xml = super().Introspect(object_path, connection)
            return xml.replace("</node>", health_interface_xml() + "</node>", 1)
