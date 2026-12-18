"""Protocol integration tests. Every normal invocation creates a private bus."""

import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

try:
    from gi.repository import Gio, GLib
except ImportError:
    raise unittest.SkipTest("需要桌面组件 PyGObject")

from desktop_tray import Tray


WATCHER = "org.kde.StatusNotifierWatcher"
MENU = "com.canonical.dbusmenu"
ITEM = "org.kde.StatusNotifierItem"
WATCHER_XML = """<node><interface name="org.kde.StatusNotifierWatcher">
<method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
</interface></node>"""


def connection():
    return Gio.DBusConnection.new_for_address_sync(
        os.environ["DBUS_SESSION_BUS_ADDRESS"],
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
        None, None,
    )


def until(predicate):
    deadline = time.monotonic() + 4
    context = GLib.MainContext.default()
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for isolated D-Bus operation")
        context.iteration(False)
        time.sleep(0.001)


class IsolatedTrayTests(unittest.TestCase):
    def setUp(self):
        self.server = connection()
        self.client = connection()
        self.watcher = connection()
        self.actions = []
        self.registrations = []
        self.tray = Tray(self.server, self.actions.append)
        interface = Gio.DBusNodeInfo.new_for_xml(WATCHER_XML).interfaces[0]
        self.watcher.register_object(
            "/StatusNotifierWatcher", interface, self.register_item, None, None,
        )

    def tearDown(self):
        self.tray.close()
        for bus in (self.watcher, self.client, self.server):
            bus.close_sync(None)
        context = GLib.MainContext.default()
        while context.pending():
            context.iteration(False)

    def register_item(self, bus, sender, path, interface, method, parameters, invocation):
        self.registrations.append((sender, parameters.unpack()[0]))
        invocation.return_value(GLib.Variant("()", ()))

    def own_watcher(self):
        result = self.watcher.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "RequestName", GLib.Variant("(su)", (WATCHER, 0)), None,
            Gio.DBusCallFlags.NONE, 2000, None,
        )
        self.assertEqual(result.unpack(), (1,))

    def call(self, method, signature, args, interface=MENU, path="/Menu"):
        results = []
        def finished(bus, result, data):
            try:
                results.append(bus.call_finish(result))
            except GLib.Error as error:
                results.append(error)
        self.client.call(
            self.server.get_unique_name(), path, interface, method,
            GLib.Variant(signature, args), None, Gio.DBusCallFlags.NONE,
            2000, None, finished, None,
        )
        until(lambda: results)
        if isinstance(results[0], Exception):
            raise results[0]
        return results[0].unpack()

    def layout(self, depth=-1, names=None):
        return self.call("GetLayout", "(iias)", (0, depth, names or []))

    def test_layout_update_replaces_cached_labels_and_actions(self):
        signals = []
        subscription = self.client.signal_subscribe(
            self.server.get_unique_name(), MENU, "LayoutUpdated", "/Menu", None,
            Gio.DBusSignalFlags.NONE,
            lambda *args: signals.append(args[-2].unpack()), None,
        )
        try:
            # Complete a round trip on the subscribing connection before emitting.
            self.layout()
            self.tray.update([("旧标签", "old"), ("禁用", None), ("", None)])
            revision, root = self.layout()
            until(lambda: signals)
            self.assertEqual(signals[-1], (revision, 0))
            first, disabled, separator = root[2]
            self.assertEqual(first[1]["label"], "旧标签")
            self.assertFalse(disabled[1]["enabled"])
            self.assertEqual(separator[1]["type"], "separator")
            self.call("Event", "(isvu)", (first[0], "clicked", GLib.Variant("s", ""), 0))
            self.call("Event", "(isvu)", (disabled[0], "clicked", GLib.Variant("s", ""), 0))
            self.call("Event", "(isvu)", (separator[0], "clicked", GLib.Variant("s", ""), 0))
            self.assertEqual(self.actions, ["old"])
            self.tray.update([("新标签", "new")])
            new_revision, new_root = self.layout()
            self.assertGreater(new_revision, revision)
            new_item = new_root[2][0]
            self.assertNotEqual(new_item[0], first[0])
            self.assertEqual(new_item[1]["label"], "新标签")
            with self.assertRaises(GLib.Error):
                self.call("Event", "(isvu)", (first[0], "clicked", GLib.Variant("s", ""), 0))
            self.call("Event", "(isvu)", (new_item[0], "clicked", GLib.Variant("s", ""), 0))
            self.assertEqual(self.actions, ["old", "new"])
            self.tray.update([])
            self.assertEqual(self.layout()[1][2], [])
        finally:
            self.client.signal_unsubscribe(subscription)

    def test_gnome_item_properties_and_activation(self):
        properties, = self.call(
            "GetAll", "(s)", (ITEM,), "org.freedesktop.DBus.Properties", "/StatusNotifierItem",
        )
        self.assertEqual(properties["IconName"], "preferences-system-notifications-symbolic")
        self.assertEqual(properties["Menu"], "/Menu")
        self.assertFalse(properties["ItemIsMenu"])
        self.assertEqual(properties["Status"], "Active")
        for method in ("Activate", "SecondaryActivate"):
            self.call(method, "(ii)", (10, 20), ITEM, "/StatusNotifierItem")
        self.call("ContextMenu", "(ii)", (10, 20), ITEM, "/StatusNotifierItem")
        self.call("Scroll", "(is)", (1, "vertical"), ITEM, "/StatusNotifierItem")
        self.assertEqual(self.actions, ["overview", "overview"])

    def test_menu_queries_and_event_groups(self):
        self.tray.update([("配置", "settings"), ("禁用", None), ("", "ignored")])
        children = self.layout()[1][2]
        ids = [child[0] for child in children]
        self.assertEqual(self.layout(0)[1][2], [])
        self.assertEqual(self.layout(1, ["label"])[1][2][0][1], {"label": "配置"})
        self.assertEqual(self.call("GetProperty", "(is)", (ids[0], "label")), ("配置",))
        group, = self.call("GetGroupProperties", "(aias)", (ids + [999], ["label"]))
        self.assertEqual(group, [(ids[0], {"label": "配置"}), (ids[1], {"label": "禁用"}), (ids[2], {})])
        self.assertEqual(len(self.call("GetGroupProperties", "(aias)", ([], []))[0]), 4)
        self.assertEqual(self.call("AboutToShow", "(i)", (0,)), (False,))
        self.assertEqual(self.call("AboutToShowGroup", "(ai)", ([0, *ids, 999],)), ([], [999]))
        data = GLib.Variant("s", "")
        self.assertEqual(self.call("EventGroup", "(a(isvu))", ([
            (ids[0], "hovered", data, 0), (ids[0], "clicked", data, 0),
            (ids[1], "clicked", data, 0), (ids[2], "clicked", data, 0),
            (999, "clicked", data, 0),
        ],)), ([999],))
        self.assertEqual(self.actions, ["settings"])

    def test_watcher_late_start_and_restart(self):
        self.own_watcher()
        until(lambda: len(self.registrations) == 1)
        expected = (self.server.get_unique_name(), "/StatusNotifierItem")
        self.assertEqual(self.registrations, [expected])
        previous_owner = self.watcher.get_unique_name()
        self.watcher.close_sync(None)
        self.watcher = connection()
        interface = Gio.DBusNodeInfo.new_for_xml(WATCHER_XML).interfaces[0]
        self.watcher.register_object(
            "/StatusNotifierWatcher", interface, self.register_item, None, None,
        )
        self.assertNotEqual(self.watcher.get_unique_name(), previous_owner)
        self.own_watcher()
        until(lambda: len(self.registrations) == 2)
        self.assertEqual(self.registrations, [expected, expected])
        self.tray.close()
        self.tray.close()
        with self.assertRaises(RuntimeError):
            self.tray.update([])
        with self.assertRaises(GLib.Error):
            self.layout()

    def test_existing_watcher_and_invalid_update(self):
        self.tray.close()
        self.own_watcher()
        self.tray = Tray(self.server, self.actions.append)
        until(lambda: len(self.registrations) == 1)
        self.tray.update([("保留", "keep")])
        before = self.layout()
        with self.assertRaises(TypeError):
            self.tray.update([("有效", "ok"), ("无效", 42)])
        self.assertEqual(self.layout(), before)


class TestTrayIntegration(unittest.TestCase):
    def test_private_bus(self):
        result = subprocess.run(
            ["dbus-run-session", "--", "/usr/bin/python3", str(Path(__file__).resolve()), "--isolated"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def load_tests(loader, tests, pattern):
    # Test discovery also uses the subprocess wrapper, never the desktop bus.
    return loader.loadTestsFromTestCase(TestTrayIntegration)


if __name__ == "__main__":
    if sys.argv[1:] == ["--isolated"]:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(IsolatedTrayTests)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(not result.wasSuccessful())
    unittest.main()
