"""Gio StatusNotifierItem and DBusMenu adapter for a running GLib main loop.

Construct Tray on the thread running that loop and keep it alive until close().
Importing this module does not connect to a bus or register a tray item.
"""

import logging
from collections.abc import Callable

from gi.repository import Gio, GLib


_ITEM_INTERFACE = "org.kde.StatusNotifierItem"
_MENU_INTERFACE = "com.canonical.dbusmenu"
_WATCHER = "org.kde.StatusNotifierWatcher"
_ITEM_PATH = "/StatusNotifierItem"
_MENU_PATH = "/Menu"
_ICON = "preferences-system-notifications-symbolic"

_ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="u" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg type="s"/></signal>
  </interface>
</node>
"""

_MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/>
      <arg type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="in"/><arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
    </method>
    <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="a(ias)"/></signal>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
    <signal name="ItemActivationRequested"><arg type="i"/><arg type="u"/></signal>
  </interface>
</node>
"""


class Tray:
    """Export a tray item on connection and dispatch menu actions as strings.

    update() replaces the entire menu. None actions are disabled entries and
    empty labels are separators. All methods must run on the GLib loop thread.
    The caller owns the connection, which close() leaves open.
    """

    def __init__(self, connection: Gio.DBusConnection, on_action: Callable[[str], None]):
        self.connection = connection
        self.on_action = on_action
        self._items = {}
        self._next_id = 1
        self._revision = 0
        self._registrations = []
        self._watch_id = 0
        self._closed = False
        self._cancellable = Gio.Cancellable()
        try:
            for path, xml in ((_ITEM_PATH, _ITEM_XML), (_MENU_PATH, _MENU_XML)):
                interface = Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0]
                self._registrations.append(connection.register_object(
                    path, interface, self._method_call, self._get_property, None,
                ))
            self._watch_id = Gio.bus_watch_name_on_connection(
                connection, _WATCHER, Gio.BusNameWatcherFlags.NONE,
                self._watcher_appeared, self._watcher_vanished,
            )
        except Exception:
            self.close()
            raise

    def update(self, items: list[tuple[str, str | None]]):
        """Replace the menu and notify hosts to fetch a fresh layout."""
        if self._closed:
            raise RuntimeError("Tray is closed")
        replacement = {}
        next_id = self._next_id
        for label, action in items:
            if not isinstance(label, str) or (action is not None and not isinstance(action, str)):
                raise TypeError("Menu entries require a string label and a string or None action")
            replacement[next_id] = (label, action)
            next_id += 1
        # Fresh IDs prevent cached events from invoking a different, newer action.
        self._items = replacement
        self._next_id = next_id
        self._revision = (self._revision + 1) % (2 ** 32)
        self.connection.emit_signal(
            None, _MENU_PATH, _MENU_INTERFACE, "LayoutUpdated",
            GLib.Variant("(ui)", (self._revision, 0)),
        )

    def close(self):
        """Unexport this item and stop watching the host. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        self._cancellable.cancel()
        if self._watch_id:
            Gio.bus_unwatch_name(self._watch_id)
            self._watch_id = 0
        for registration in self._registrations:
            self.connection.unregister_object(registration)
        self._registrations.clear()

    def _watcher_appeared(self, connection, name, owner):
        if not self._closed:
            # Address this owner so a reply from an old watcher cannot affect
            # the replacement watcher during a restart.
            connection.call(
                owner, "/StatusNotifierWatcher", _WATCHER,
                "RegisterStatusNotifierItem", GLib.Variant("(s)", (_ITEM_PATH,)),
                None, Gio.DBusCallFlags.NONE, 5000, self._cancellable,
                self._registration_finished, None,
            )

    def _watcher_vanished(self, connection, name):
        pass

    def _registration_finished(self, connection, result, user_data):
        try:
            connection.call_finish(result)
        except GLib.Error as error:
            if not self._closed:
                logging.getLogger(__name__).warning("Tray registration failed: %s", error.message)

    def _get_property(self, connection, sender, path, interface, name):
        if interface == _ITEM_INTERFACE:
            properties = {
                "Category": GLib.Variant("s", "ApplicationStatus"),
                "Id": GLib.Variant("s", "ai-task-notify"),
                "Title": GLib.Variant("s", "AI 任务通知"),
                "Status": GLib.Variant("s", "Active"),
                "WindowId": GLib.Variant("u", 0),
                "IconName": GLib.Variant("s", _ICON),
                "IconPixmap": GLib.Variant("a(iiay)", []),
                "OverlayIconName": GLib.Variant("s", ""),
                "OverlayIconPixmap": GLib.Variant("a(iiay)", []),
                "AttentionIconName": GLib.Variant("s", ""),
                "AttentionIconPixmap": GLib.Variant("a(iiay)", []),
                "AttentionMovieName": GLib.Variant("s", ""),
                "ToolTip": GLib.Variant("(sa(iiay)ss)", (_ICON, [], "AI 任务通知", "")),
                "ItemIsMenu": GLib.Variant("b", False),
                "Menu": GLib.Variant("o", _MENU_PATH),
            }
        else:
            properties = {
                "Version": GLib.Variant("u", 3),
                "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal"),
                "IconThemePath": GLib.Variant("as", []),
            }
        return properties.get(name)

    def _menu_properties(self, item_id, names):
        if item_id == 0:
            properties = {"children-display": GLib.Variant("s", "submenu")}
        else:
            label, action = self._items[item_id]
            if not label:
                properties = {"type": GLib.Variant("s", "separator")}
            else:
                properties = {
                    "label": GLib.Variant("s", label),
                    "enabled": GLib.Variant("b", action is not None),
                    "visible": GLib.Variant("b", True),
                }
        return {key: value for key, value in properties.items() if not names or key in names}

    def _layout(self, item_id, depth, names):
        properties = self._menu_properties(item_id, names)
        children = []
        if item_id == 0 and depth != 0:
            children = [
                GLib.Variant("(ia{sv}av)", self._layout(child_id, depth - 1, names))
                for child_id in self._items
            ]
        return item_id, properties, children

    def _event(self, item_id, event):
        if item_id == 0:
            return
        label, action = self._items[item_id]
        if event == "clicked" and label and action is not None:
            self.on_action(action)

    def _method_call(self, connection, sender, path, interface, method, parameters, invocation):
        args = parameters.unpack()
        try:
            if interface == _ITEM_INTERFACE:
                if method in ("Activate", "SecondaryActivate"):
                    self.on_action("overview")
                invocation.return_value(GLib.Variant("()", ()))
                return
            if method == "GetLayout":
                item_id, depth, names = args
                value = GLib.Variant("(u(ia{sv}av))", (self._revision, self._layout(item_id, depth, names)))
            elif method == "GetGroupProperties":
                ids, names = args
                value = GLib.Variant("(a(ia{sv}))", ([
                    (item_id, self._menu_properties(item_id, names))
                    for item_id in (ids or [0, *self._items])
                    if item_id == 0 or item_id in self._items
                ],))
            elif method == "GetProperty":
                item_id, name = args
                value = GLib.Variant("(v)", (self._menu_properties(item_id, [name])[name],))
            elif method == "Event":
                self._event(args[0], args[1])
                value = GLib.Variant("()", ())
            elif method == "EventGroup":
                errors = []
                for item_id, event, data, timestamp in args[0]:
                    if item_id != 0 and item_id not in self._items:
                        errors.append(item_id)
                    else:
                        self._event(item_id, event)
                value = GLib.Variant("(ai)", (errors,))
            elif method == "AboutToShow":
                self._menu_properties(args[0], [])
                value = GLib.Variant("(b)", (False,))
            elif method == "AboutToShowGroup":
                errors = [item_id for item_id in args[0] if item_id != 0 and item_id not in self._items]
                value = GLib.Variant("(aiai)", ([], errors))
            else:
                invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", "Unknown method")
                return
            invocation.return_value(value)
        except KeyError:
            invocation.return_dbus_error("com.canonical.dbusmenu.Error.InvalidMenuItem", "Unknown item or property")
        except Exception:
            logging.getLogger(__name__).exception("Tray action failed")
            invocation.return_dbus_error("org.freedesktop.DBus.Error.Failed", "Tray action failed")
