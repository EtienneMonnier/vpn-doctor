"""Tray icon: a StatusNotifierItem with its menu, over D-Bus.

GTK 4 has no tray API. KDE, most other desktops and the GNOME AppIndicator
extension read the `org.kde.StatusNotifierItem` and `com.canonical.dbusmenu`
interfaces, so VPN Doctor exports them with Gio, without any new dependency.

The item owns its own bus name while it is shown: releasing that name is what
removes the icon, because the protocol has no "unregister" call.

Gio is imported lazily, like in main_window. The menu model is plain Python.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass

LOGGER = logging.getLogger(__name__)

WATCHER_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
ITEM_INTERFACE = "org.kde.StatusNotifierItem"
ITEM_PATH = "/StatusNotifierItem"
MENU_INTERFACE = "com.canonical.dbusmenu"
MENU_PATH = "/StatusNotifierMenu"

ITEM_XML = f"""
<node><interface name="{ITEM_INTERFACE}">
  <property name="Category" type="s" access="read"/>
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="WindowId" type="i" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="IconThemePath" type="s" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
  <method name="ProvideXdgActivationToken"><arg type="s" direction="in"/></method>
  <signal name="NewToolTip"/>
</interface></node>
"""

MENU_XML = f"""
<node><interface name="{MENU_INTERFACE}">
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <method name="GetLayout">
    <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
    <arg type="u" direction="out"/><arg type="(ia{{sv}}av)" direction="out"/>
  </method>
  <method name="GetGroupProperties">
    <arg type="ai" direction="in"/><arg type="as" direction="in"/>
    <arg type="a(ia{{sv}})" direction="out"/>
  </method>
  <method name="GetProperty">
    <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/>
  </method>
  <method name="Event">
    <arg type="i" direction="in"/><arg type="s" direction="in"/>
    <arg type="v" direction="in"/><arg type="u" direction="in"/>
  </method>
  <method name="EventGroup">
    <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
  </method>
  <method name="AboutToShow">
    <arg type="i" direction="in"/><arg type="b" direction="out"/>
  </method>
  <method name="AboutToShowGroup">
    <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
  </method>
  <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
</interface></node>
"""


@dataclass(frozen=True)
class MenuItem:
    """One line of the tray menu; without a label it is a separator."""

    label: str = ""
    action: Callable[[], None] | None = None

    def properties(self) -> dict[str, str | bool]:
        """dbusmenu properties; only the values that differ from the defaults."""
        if not self.label:
            return {"type": "separator"}
        # "_" marks a keyboard mnemonic: double it, connection names may have one.
        properties: dict[str, str | bool] = {"label": self.label.replace("_", "__")}
        if self.action is None:
            properties["enabled"] = False
        return properties


class TrayIcon:
    """The tray icon of the application, shown on demand."""

    def __init__(
        self,
        item_id: str,
        title: str,
        icon_name: str,
        icon_theme_path: str,
        on_activate: Callable[[str | None], None],
    ) -> None:
        from gi.repository import Gio  # type: ignore

        self.item_id = item_id
        self.title = title
        self.icon_name = icon_name
        self.icon_theme_path = icon_theme_path
        self.on_activate = on_activate
        self.tooltip = ""
        self.menu: list[MenuItem] = []
        self.revision = 1
        self.activation_token: str | None = None
        self.available = False

        self.bus = None
        self.bus_name = f"{ITEM_INTERFACE}-{os.getpid()}-1"
        self.owner_id = 0
        self.name_acquired = False
        self.object_ids: list[int] = []
        # Also follows a tray that comes back, e.g. after unlocking the screen.
        Gio.bus_watch_name(
            Gio.BusType.SESSION,
            WATCHER_NAME,
            Gio.BusNameWatcherFlags.NONE,
            self._on_watcher_appeared,
            self._on_watcher_vanished,
        )

    @property
    def shown(self) -> bool:
        return self.owner_id != 0

    def show(self) -> None:
        """Export the item, then register it once its name is acquired."""
        from gi.repository import Gio, GLib  # type: ignore

        if self.shown or self.bus is None:
            return
        try:
            for path, xml in ((ITEM_PATH, ITEM_XML), (MENU_PATH, MENU_XML)):
                interface = Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0]
                self.object_ids.append(
                    self.bus.register_object(
                        path, interface, self._on_method_call, self._on_get_property, None
                    )
                )
        except GLib.Error as exc:
            LOGGER.warning("Cannot export the tray icon: %s", exc.message)
            self.hide()
            return
        self.owner_id = Gio.bus_own_name_on_connection(
            self.bus,
            self.bus_name,
            Gio.BusNameOwnerFlags.NONE,
            self._on_name_acquired,
            self._on_name_lost,
        )

    def hide(self) -> None:
        from gi.repository import Gio  # type: ignore

        for object_id in self.object_ids:
            self.bus.unregister_object(object_id)
        self.object_ids = []
        if self.owner_id:
            Gio.bus_unown_name(self.owner_id)
        self.owner_id = 0
        self.name_acquired = False

    def update(self, tooltip: str, menu: list[MenuItem]) -> None:
        """Change the texts; hosts are told only when something changed."""
        from gi.repository import GLib  # type: ignore

        changed = tooltip != self.tooltip or [i.label for i in menu] != [i.label for i in self.menu]
        self.tooltip, self.menu = tooltip, menu
        if changed:
            self.revision += 1
            if self.shown:
                self.bus.emit_signal(None, ITEM_PATH, ITEM_INTERFACE, "NewToolTip", None)
                layout = GLib.Variant("(ui)", (self.revision, 0))
                self.bus.emit_signal(None, MENU_PATH, MENU_INTERFACE, "LayoutUpdated", layout)

    # -- registration ----------------------------------------------------------

    def _on_watcher_appeared(self, bus, _name, _owner) -> None:
        self.bus = bus
        self.available = True
        self._register()

    def _on_watcher_vanished(self, _bus, _name) -> None:
        self.available = False

    def _on_name_acquired(self, _bus, _name) -> None:
        self.name_acquired = True
        self._register()

    def _on_name_lost(self, _bus, name) -> None:
        self.name_acquired = False
        LOGGER.warning("Cannot own the bus name %s", name)

    def _register(self) -> None:
        from gi.repository import Gio, GLib  # type: ignore

        if not (self.available and self.name_acquired):
            return

        def done(bus, result) -> None:
            try:
                bus.call_finish(result)
            except GLib.Error as exc:
                LOGGER.warning("The tray refused the icon: %s", exc.message)

        self.bus.call(
            WATCHER_NAME,
            WATCHER_PATH,
            WATCHER_NAME,
            "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (self.bus_name,)),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            done,
        )

    # -- D-Bus objects ---------------------------------------------------------

    def _on_get_property(self, _bus, _sender, _path, interface, name):
        from gi.repository import GLib  # type: ignore

        if interface == MENU_INTERFACE:
            values = {
                "Version": ("u", 3),
                "TextDirection": ("s", "ltr"),
                "Status": ("s", "normal"),
                "IconThemePath": ("as", []),
            }
        else:
            values = {
                "Category": ("s", "ApplicationStatus"),
                "Id": ("s", self.item_id),
                "Title": ("s", self.title),
                "Status": ("s", "Active"),
                "WindowId": ("i", 0),
                "IconName": ("s", self.icon_name),
                "IconThemePath": ("s", self.icon_theme_path),
                "ToolTip": ("(sa(iiay)ss)", (self.icon_name, [], self.title, self.tooltip)),
                "ItemIsMenu": ("b", False),
                "Menu": ("o", MENU_PATH),
            }
        return GLib.Variant(*values[name])

    def _on_method_call(self, _bus, _sender, _path, interface, method, params, invocation) -> None:
        from gi.repository import Gio, GLib  # type: ignore

        try:
            handler = self._menu_call if interface == MENU_INTERFACE else self._item_call
            invocation.return_value(handler(method, params.unpack()))
        except (IndexError, KeyError) as exc:
            invocation.return_error_literal(
                Gio.dbus_error_quark(), Gio.DBusError.INVALID_ARGS, f"{method}: {exc}"
            )
        except GLib.Error as exc:
            LOGGER.warning("Tray call %s failed: %s", method, exc.message)

    def _item_call(self, method: str, args: tuple):
        if method == "ProvideXdgActivationToken":
            self.activation_token = args[0]
        elif method in {"Activate", "SecondaryActivate"}:
            self._later(lambda: self.on_activate(self.take_token()))

    def take_token(self) -> str | None:
        """Activation token of the last click, which lets the window take the focus."""
        token, self.activation_token = self.activation_token, None
        return token

    def _menu_call(self, method: str, args: tuple):
        from gi.repository import GLib  # type: ignore

        if method == "GetLayout":
            parent, depth, _names = args
            children = []
            if parent == 0 and depth != 0:
                children = [
                    GLib.Variant("(ia{sv}av)", (item_id, self._variants(item_id), []))
                    for item_id in range(1, len(self.menu) + 1)
                ]
            layout = (parent, self._variants(parent), children)
            return GLib.Variant("(u(ia{sv}av))", (self.revision, layout))
        if method == "GetGroupProperties":
            ids = args[0] or range(len(self.menu) + 1)
            known = [i for i in ids if 0 <= i <= len(self.menu)]
            return GLib.Variant("(a(ia{sv}))", ([(i, self._variants(i)) for i in known],))
        if method == "GetProperty":
            return GLib.Variant("(v)", (self._variants(args[0])[args[1]],))
        if method == "Event":
            self._menu_event(args[0], args[1])
            return None
        if method == "EventGroup":
            for item_id, event, _data, _time in args[0]:
                self._menu_event(item_id, event)
            return GLib.Variant("(ai)", ([],))
        if method == "AboutToShow":
            return GLib.Variant("(b)", (False,))
        return GLib.Variant("(aiai)", ([], []))  # AboutToShowGroup

    def _variants(self, item_id: int) -> dict:
        from gi.repository import GLib  # type: ignore

        if item_id == 0:
            properties: dict[str, str | bool] = {"children-display": "submenu"}
        elif 1 <= item_id <= len(self.menu):
            properties = self.menu[item_id - 1].properties()
        else:
            raise KeyError(item_id)
        return {
            key: GLib.Variant("b" if isinstance(value, bool) else "s", value)
            for key, value in properties.items()
        }

    def _menu_event(self, item_id: int, event: str) -> None:
        if event == "clicked" and 1 <= item_id <= len(self.menu):
            action = self.menu[item_id - 1].action
            if action is not None:
                self._later(action)

    @staticmethod
    def _later(callback: Callable[[], None]) -> None:
        """Answer the D-Bus call first: the callback may remove the icon."""
        from gi.repository import GLib  # type: ignore

        GLib.idle_add(lambda: callback() or GLib.SOURCE_REMOVE)
