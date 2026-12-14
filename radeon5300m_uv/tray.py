"""Tray icon for the control center (GTK3 + AppIndicator, separate process).

GTK3 and GTK4 cannot share a process, so the GTK4 window starts this helper.
The tray only sends commands to the running app through its exported
Gio actions (``show``, ``quit``, ``apply-preset``) and mirrors the
``current-preset`` action state. It exits when the app's bus name goes away, and
with TRAY_EXIT_UNAVAILABLE when no StatusNotifierWatcher is on the session bus
(GNOME without the AppIndicator extension): libappindicator would then keep an
invisible icon alive, so the app must be told the tray is not usable.
"""

from __future__ import annotations

import argparse
import sys

TRAY_EXIT_UNAVAILABLE = 3
WATCHER_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_GRACE_S = 10.0  # the extension can load after an autostarted tray

PRESET_ORDER: tuple[str, ...] = ("quiet", "balanced", "gaming", "battery")
PRESET_TITLES: dict[str, str] = {
    "quiet": "Quiet",
    "balanced": "Balanced",
    "gaming": "Gaming",
    "battery": "Battery",
}
PRESET_ICONS: dict[str, str] = {
    "quiet": "power-profile-power-saver-symbolic",
    "balanced": "power-profile-balanced-symbolic",
    "gaming": "power-profile-performance-symbolic",
    "battery": "power-profile-power-saver-symbolic",
}
DEFAULT_ICON = "power-profile-balanced-symbolic"


def object_path_for(app_id: str) -> str:
    return "/" + app_id.replace(".", "/")


def icon_for(preset: str | None) -> str:
    return PRESET_ICONS.get(preset or "", DEFAULT_ICON)


def status_text(preset: str | None, busy: bool = False) -> str:
    if busy:
        return "Switching preset..."
    title = PRESET_TITLES.get(preset or "")
    return f"Preset: {title}" if title else "Preset: Custom"


def watcher_decision(
    present: bool, seen_before: bool, elapsed_s: float, grace_s: float = WATCHER_GRACE_S
) -> str:
    """'ok', 'wait' or 'exit' for the StatusNotifierWatcher state."""
    if present:
        return "ok"
    if seen_before:
        return "exit"  # it vanished after working
    return "exit" if elapsed_s >= grace_s else "wait"


class Tray:
    def __init__(self, app_id: str) -> None:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3, Gio, GLib, Gtk

        self.Gtk = Gtk
        self.GLib = GLib
        self._syncing = False
        self._current: str | None = None
        self._raw_state = "unknown"
        self._watcher_seen = False
        self._started = GLib.get_monotonic_time() / 1e6
        self.exit_code = 0

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.group = Gio.DBusActionGroup.get(bus, app_id, object_path_for(app_id))
        self.group.connect("action-added", self._on_action_added)
        self.group.connect("action-state-changed", self._on_state_changed)

        self.indicator = AppIndicator3.Indicator.new(
            "radeon5300m-uv",
            DEFAULT_ICON,
            AppIndicator3.IndicatorCategory.HARDWARE,
        )
        self.indicator.set_title('MacBook Pro 16" Control Center')
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)

        menu = Gtk.Menu()
        item_open = Gtk.MenuItem(label="Open Control Center")
        item_open.connect("activate", lambda _i: self._activate("show"))
        menu.append(item_open)
        menu.append(Gtk.SeparatorMenuItem())

        self.status_item = Gtk.MenuItem(label=status_text(None))
        self.status_item.set_sensitive(False)
        menu.append(self.status_item)
        self.preset_items: dict[str, object] = {}
        for key in PRESET_ORDER:
            item = Gtk.CheckMenuItem(label=PRESET_TITLES[key])
            item.set_draw_as_radio(True)
            item.connect("toggled", self._on_preset_toggled, key)
            menu.append(item)
            self.preset_items[key] = item
        menu.append(Gtk.SeparatorMenuItem())

        item_quit = Gtk.MenuItem(label="Quit")
        item_quit.connect("activate", lambda _i: self._activate("quit"))
        menu.append(item_quit)
        menu.show_all()
        self.indicator.set_menu(menu)
        self.indicator.set_secondary_activate_target(item_open)

        Gio.bus_watch_name_on_connection(
            bus, app_id, Gio.BusNameWatcherFlags.NONE, None, lambda *_a: Gtk.main_quit()
        )
        Gio.bus_watch_name_on_connection(
            bus,
            WATCHER_NAME,
            Gio.BusNameWatcherFlags.NONE,
            self._on_watcher_appeared,
            self._on_watcher_vanished,
        )
        GLib.timeout_add(int(WATCHER_GRACE_S * 1000), self._on_grace_expired)
        # Ask for the action list so action-added (and the initial state) arrive.
        self.group.list_actions()

    def _elapsed(self) -> float:
        return self.GLib.get_monotonic_time() / 1e6 - self._started

    def _on_watcher_appeared(self, *_a) -> None:
        self._watcher_seen = True

    def _on_watcher_vanished(self, *_a) -> None:
        if watcher_decision(False, self._watcher_seen, self._elapsed()) == "exit":
            self._quit_unavailable("StatusNotifierWatcher vanished")

    def _on_grace_expired(self) -> bool:
        if watcher_decision(self._watcher_seen, self._watcher_seen, self._elapsed()) == "exit":
            self._quit_unavailable(f"no {WATCHER_NAME} on the session bus")
        return False

    def _quit_unavailable(self, why: str) -> None:
        print(f"Tray unavailable: {why}", file=sys.stderr)
        self.exit_code = TRAY_EXIT_UNAVAILABLE
        self.Gtk.main_quit()

    def _activate(self, name: str, param=None) -> None:
        self.group.activate_action(name, param)

    def _on_action_added(self, group, name: str) -> None:
        if name == "current-preset":
            state = group.get_action_state(name)
            if state is not None:
                self._show_state(state.get_string())

    def _on_state_changed(self, _group, name: str, value) -> None:
        if name == "current-preset":
            self._show_state(value.get_string())

    def _show_state(self, raw: str) -> None:
        self._raw_state = raw
        busy = raw.startswith("busy")
        preset = raw.split(":", 1)[1] if busy and ":" in raw else (None if busy else raw)
        self._current = preset if preset in PRESET_TITLES else None
        self._syncing = True
        try:
            for key, item in self.preset_items.items():
                item.set_active(key == self._current)
                item.set_sensitive(not busy)
        finally:
            self._syncing = False
        self.status_item.set_label(status_text(self._current, busy))
        self.indicator.set_icon_full(icon_for(self._current), status_text(self._current, busy))

    def _on_preset_toggled(self, item, key: str) -> None:
        if self._syncing:
            return
        if not item.get_active():
            # Clicking the active preset again keeps it checked; apply nothing.
            if key == self._current:
                self._syncing = True
                item.set_active(True)
                self._syncing = False
            return
        self._activate("apply-preset", self.GLib.Variant("s", key))
        # A refused switch sends no state change (value unchanged), which would leave
        # this item checked. Re-show the last known state shortly; a real switch has
        # published busy:<preset> by then and is left alone.
        self.GLib.timeout_add(600, self._resync)

    def _resync(self) -> bool:
        if not self._raw_state.startswith("busy"):
            self._show_state(self._raw_state)
        return False

    def run(self) -> None:
        self.Gtk.main()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tray icon for radeon5300m-uv.")
    parser.add_argument("--app-id", default="local.radeon5300m.uv")
    args = parser.parse_args(argv)
    try:
        tray = Tray(args.app_id)
    except (ImportError, ValueError) as exc:
        print(f"Tray unavailable: {exc}", file=sys.stderr)
        return TRAY_EXIT_UNAVAILABLE
    tray.run()
    return tray.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
