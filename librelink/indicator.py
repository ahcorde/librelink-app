"""
GNOME panel widget (app indicator) for LibreLinkUp.

Sits in the top panel / notification area and shows the current glucose value
and trend arrow, with a colour-coded icon. Reuses :mod:`librelink.client` for
the API and :mod:`librelink.config` for stored credentials.

Works in GNOME Flashback and in GNOME Shell with the "AppIndicator and
KStatusNotifier Support" extension enabled.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import gi

gi.require_version("Gtk", "3.0")
try:
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator
except (ValueError, ImportError):  # pragma: no cover - fallback to legacy libindicator
    gi.require_version("AppIndicator3", "0.1")
    from gi.repository import AppIndicator3 as AppIndicator

from gi.repository import Gtk, GLib
import cairo

from .client import (
    LibreLinkUpClient,
    AuthenticationError,
    Connection,
    GlucoseReading,
    LogbookEntry,
    MGDL_PER_MMOL,
    MEASUREMENT_COLORS,
    REGIONS,
    compute_stats,
    is_stale,
    reading_age_minutes,
    recent_delta_mgdl,
)
from .config import load_credentials, save_credentials, get_pref, set_pref
from .notify import AlarmNotifier
from .store import HistoryStore

APP_ID = "librelinkup-widget"
REFRESH_SECONDS = 60
ICON_DIR = Path.home() / ".cache" / "librelinkup" / "icons"
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Selectable auto-refresh intervals (label -> seconds).
INTERVAL_SECONDS = {"30 s": 30, "1 min": 60, "2 min": 120, "5 min": 300, "10 min": 600}
UNIT_MODES = ["Auto", "mg/dL", "mmol/L"]


# --------------------------------------------------------------------------- #
# Icon generation (a filled circle in the reading's colour)
# --------------------------------------------------------------------------- #

def _hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
    hex_color = hex_color.lstrip("#")
    return tuple(int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def generate_icons(size: int = 22) -> dict[str, str]:
    """Draw one circular PNG per measurement colour; return {key: icon_name}."""
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    colors = {
        "unknown": "#607d8b",
        "1": MEASUREMENT_COLORS[1],
        "2": MEASUREMENT_COLORS[2],
        "3": MEASUREMENT_COLORS[3],
        "4": MEASUREMENT_COLORS[4],
    }
    names: dict[str, str] = {}
    for key, hex_color in colors.items():
        name = f"librelinkup-{key}"
        path = ICON_DIR / f"{name}.png"
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
        ctx = cairo.Context(surface)
        r, g, b = _hex_to_rgb(hex_color)
        pad = 2
        ctx.arc(size / 2, size / 2, (size - 2 * pad) / 2, 0, 2 * 3.14159265)
        ctx.set_source_rgb(r, g, b)
        ctx.fill_preserve()
        ctx.set_source_rgba(0, 0, 0, 0.25)
        ctx.set_line_width(1)
        ctx.stroke()
        surface.write_to_png(str(path))
        names[key] = name
    return names


# --------------------------------------------------------------------------- #
# The indicator
# --------------------------------------------------------------------------- #

class LibreLinkUpIndicator:
    def __init__(self) -> None:
        self.client: Optional[LibreLinkUpClient] = None
        self.connections: List[Connection] = []
        self.current: Optional[Connection] = None
        self._poll_source: Optional[int] = None
        self.notifier = AlarmNotifier()
        self.store = HistoryStore()
        self.refresh_seconds = int(get_pref("refresh_seconds", REFRESH_SECONDS))
        self.unit_mode = get_pref("unit_mode", "Auto")
        self._last_reading: Optional[GlucoseReading] = None
        self._last_history: List[GlucoseReading] = []

        self.icons = generate_icons()

        self.indicator = AppIndicator.Indicator.new(
            APP_ID,
            self.icons["unknown"],
            AppIndicator.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_icon_theme_path(str(ICON_DIR))
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.indicator.set_title("LibreLinkUp")
        self.indicator.set_label("…", "000 up")

        self._build_menu()

        # Kick off login once the main loop is running.
        GLib.idle_add(self._startup)

    # -- menu --------------------------------------------------------------- #

    def _build_menu(self) -> None:
        self.menu = Gtk.Menu()

        self.item_name = Gtk.MenuItem(label="Not signed in")
        self.item_name.set_sensitive(False)
        self.menu.append(self.item_name)

        self.item_reading = Gtk.MenuItem(label="—")
        self.item_reading.set_sensitive(False)
        self.menu.append(self.item_reading)

        self.item_updated = Gtk.MenuItem(label="")
        self.item_updated.set_sensitive(False)
        self.menu.append(self.item_updated)

        # Time-in-range / average / GMI over the recent history window.
        self.item_stats = Gtk.MenuItem(label="")
        self.item_stats.set_sensitive(False)
        self.menu.append(self.item_stats)

        # Sensor age / expiry countdown.
        self.item_sensor = Gtk.MenuItem(label="")
        self.item_sensor.set_sensitive(False)
        self.menu.append(self.item_sensor)

        self.menu.append(Gtk.SeparatorMenuItem())

        # Submenu listing followed people (populated after login).
        self.item_following = Gtk.MenuItem(label="Following")
        self.following_submenu = Gtk.Menu()
        self.item_following.set_submenu(self.following_submenu)
        self.item_following.set_sensitive(False)
        self.menu.append(self.item_following)

        # Recent events (logbook) submenu — loaded on demand.
        self.item_events = Gtk.MenuItem(label="Recent events")
        self.events_submenu = Gtk.Menu()
        self.item_events.set_submenu(self.events_submenu)
        self.item_events.set_sensitive(False)
        self.menu.append(self.item_events)

        item_refresh = Gtk.MenuItem(label="Refresh now")
        item_refresh.connect("activate", lambda _w: self.refresh())
        self.menu.append(item_refresh)

        item_dashboard = Gtk.MenuItem(label="Open full dashboard…")
        item_dashboard.connect("activate", lambda _w: self._open_dashboard())
        self.menu.append(item_dashboard)

        self.menu.append(Gtk.SeparatorMenuItem())

        # Units submenu (Auto / mg/dL / mmol/L).
        item_units = Gtk.MenuItem(label="Units")
        units_submenu = Gtk.Menu()
        item_units.set_submenu(units_submenu)
        group: List[Gtk.RadioMenuItem] = []
        for mode in UNIT_MODES:
            radio = Gtk.RadioMenuItem.new_with_label(group, mode)
            group = radio.get_group()
            if mode == self.unit_mode:
                radio.set_active(True)
            radio.connect("toggled", self._on_units_toggled, mode)
            units_submenu.append(radio)
        self.menu.append(item_units)

        # Refresh-interval submenu.
        item_interval = Gtk.MenuItem(label="Refresh interval")
        interval_submenu = Gtk.Menu()
        item_interval.set_submenu(interval_submenu)
        igroup: List[Gtk.RadioMenuItem] = []
        for label, secs in INTERVAL_SECONDS.items():
            radio = Gtk.RadioMenuItem.new_with_label(igroup, label)
            igroup = radio.get_group()
            if secs == self.refresh_seconds:
                radio.set_active(True)
            radio.connect("toggled", self._on_interval_toggled, secs)
            interval_submenu.append(radio)
        self.menu.append(item_interval)

        self.menu.append(Gtk.SeparatorMenuItem())

        item_signout = Gtk.MenuItem(label="Sign out")
        item_signout.connect("activate", lambda _w: self._sign_out())
        self.menu.append(item_signout)

        item_quit = Gtk.MenuItem(label="Quit")
        item_quit.connect("activate", lambda _w: Gtk.main_quit())
        self.menu.append(item_quit)

        self.menu.show_all()
        # Hidden until we have data to put in them.
        self.item_stats.hide()
        self.item_sensor.hide()
        self.indicator.set_menu(self.menu)

    # -- units helper ------------------------------------------------------- #

    def _use_mgdl(self) -> bool:
        if self.unit_mode == "mg/dL":
            return True
        if self.unit_mode == "mmol/L":
            return False
        if self._last_reading is not None:
            return self._last_reading.is_mgdl
        return True

    def _fmt(self, value_mgdl: float) -> str:
        return f"{value_mgdl:.0f}" if self._use_mgdl() else f"{value_mgdl / MGDL_PER_MMOL:.1f}"

    def _unit_label(self) -> str:
        return "mg/dL" if self._use_mgdl() else "mmol/L"

    # -- lifecycle ---------------------------------------------------------- #

    def _startup(self) -> bool:
        creds = load_credentials()
        if not creds["email"] or not creds["password"]:
            creds = self._prompt_login(creds)
            if not creds:
                self.item_name.set_label("Sign-in cancelled")
                return False
        self._connect(creds)
        return False  # run once

    def _connect(self, creds: dict) -> None:
        self.item_name.set_label("Signing in…")
        client = LibreLinkUpClient(creds["email"], creds["password"], region=creds["region"])

        def work() -> None:
            try:
                client.authenticate()
                connections = client.get_connections()
                GLib.idle_add(self._on_connected, client, connections)
            except Exception as exc:  # noqa: BLE001 - surfaced in the menu
                GLib.idle_add(self._on_error, exc)

        threading.Thread(target=work, daemon=True).start()

    def _on_connected(self, client: LibreLinkUpClient, connections: List[Connection]) -> bool:
        self.client = client
        self.connections = connections
        if not connections:
            self.item_name.set_label("No followed connections")
            self.indicator.set_icon_full(self.icons["unknown"], "no data")
            return False

        self._populate_following(connections)
        self.current = connections[0]
        self.item_events.set_sensitive(True)
        self.refresh()
        self._load_logbook()
        self._schedule_poll()
        return False

    def _on_error(self, exc: Exception) -> bool:
        self.indicator.set_label("!", "!")
        self.indicator.set_icon_full(self.icons["4"], "error")
        if isinstance(exc, AuthenticationError):
            self.item_name.set_label("Sign-in failed")
        else:
            self.item_name.set_label("Connection error")
        self.item_reading.set_label(str(exc)[:80])
        return False

    # -- following submenu -------------------------------------------------- #

    def _following_label(self, conn: Connection) -> str:
        """Name plus that person's last-known reading, for the submenu."""
        reading = conn.latest
        if reading is None:
            return conn.full_name
        return f"{conn.full_name} — {self._fmt(reading.value_mgdl)} {reading.trend_arrow}"

    def _populate_following(self, connections: List[Connection]) -> None:
        for child in self.following_submenu.get_children():
            self.following_submenu.remove(child)
        self._following_items: List[tuple[Gtk.RadioMenuItem, Connection]] = []
        group: List[Gtk.RadioMenuItem] = []
        for i, conn in enumerate(connections):
            item = Gtk.RadioMenuItem.new_with_label(group, self._following_label(conn))
            group = item.get_group()
            if i == 0:
                item.set_active(True)
            item.connect("toggled", self._on_select_connection, conn)
            self.following_submenu.append(item)
            self._following_items.append((item, conn))
        self.item_following.set_sensitive(len(connections) > 1)
        self.following_submenu.show_all()

    def _update_following_labels(self) -> None:
        """Refresh the current person's value in the Following submenu."""
        for item, conn in getattr(self, "_following_items", []):
            if conn is self.current:
                item.set_label(self._following_label(conn))

    def _on_select_connection(self, widget: Gtk.RadioMenuItem, conn: Connection) -> None:
        if widget.get_active():
            self.current = conn
            self.refresh()
            self._load_logbook()

    # -- refresh ------------------------------------------------------------ #

    def refresh(self) -> None:
        if not self.client or not self.current:
            return
        patient_id = self.current.patient_id

        def work() -> None:
            try:
                latest, history = self.client.get_graph(patient_id)
                GLib.idle_add(self._update_display, latest, history)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._on_error, exc)

        threading.Thread(target=work, daemon=True).start()

    def _update_display(
        self,
        reading: Optional[GlucoseReading],
        history: Optional[List[GlucoseReading]] = None,
    ) -> bool:
        name = self.current.full_name if self.current else "LibreLinkUp"
        self.item_name.set_label(name)
        self._last_reading = reading
        if history is not None:
            self._last_history = list(history)

        if not reading:
            self.indicator.set_label("-- ", "000")
            self.indicator.set_icon_full(self.icons["unknown"], "no data")
            self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
            self.item_reading.set_label("No recent reading")
            self.item_updated.set_label("")
            self._update_stats_item(None)
            self._update_sensor_item()
            return False

        # Record everything we fetched so long-range history builds up.
        if self.current:
            self.current.latest = reading
            recordable = list(history or [])
            recordable.append(reading)
            self.store.record_many(self.current, recordable)

        unit = self._unit_label()
        value_text = self._fmt(reading.value_mgdl)
        stale = is_stale(reading)
        if stale:
            age = reading_age_minutes(reading)
            mins = int(age) if age is not None else 0
            self.indicator.set_label(f"{value_text}? ", "000")
            self.indicator.set_icon_full(self.icons["unknown"], "stale")
            self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
            self.item_reading.set_label(f"No signal · last seen {mins} min ago")
        else:
            self.indicator.set_label(f"{value_text} {reading.trend_arrow}", "000 up")
            icon_key = str(reading.color) if reading.color in (1, 2, 3, 4) else "unknown"
            self.indicator.set_icon_full(self.icons[icon_key], reading.trend_label)
            # Draw attention (highlight in the panel) when out of range.
            if reading.is_high or reading.is_low:
                self.indicator.set_attention_icon_full(self.icons[icon_key], reading.trend_label)
                self.indicator.set_status(AppIndicator.IndicatorStatus.ATTENTION)
            else:
                self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
            flags = ""
            if reading.is_high:
                flags = "  (HIGH)"
            elif reading.is_low:
                flags = "  (LOW)"
            delta = recent_delta_mgdl(list(history or []) + [reading])
            delta_txt = ""
            if delta is not None:
                sign = "+" if delta >= 0 else "−"
                dval = abs(delta) if self._use_mgdl() else abs(delta) / MGDL_PER_MMOL
                dfmt = f"{dval:.0f}" if self._use_mgdl() else f"{dval:.1f}"
                delta_txt = f"  ·  Δ {sign}{dfmt}"
            self.item_reading.set_label(
                f"{value_text} {unit}  ·  {reading.trend_label}{flags}{delta_txt}"
            )

        if reading.timestamp:
            when = reading.timestamp.strftime("%H:%M")
            self.item_updated.set_label(f"Reading time: {when}")
        else:
            now = datetime.now().strftime("%H:%M:%S")
            self.item_updated.set_label(f"Updated {now}")

        self._update_stats_item(history)
        self._update_sensor_item()
        self._update_following_labels()

        # Fire a desktop notification if we've just crossed into high/low, but
        # never on a stale reading (the value can't be trusted).
        if self.current and not stale:
            self.notifier.evaluate(self.current.patient_id, self.current.full_name, reading)
        return False

    def _update_stats_item(self, history: Optional[List[GlucoseReading]]) -> None:
        low = (self.current.target_low if self.current else None) or 70.0
        high = (self.current.target_high if self.current else None) or 180.0
        stats = compute_stats(history or [], low, high)
        if not stats:
            self.item_stats.set_label("")
            self.item_stats.hide()
            return
        avg_txt = self._fmt(stats.average_mgdl)
        self.item_stats.set_label(
            f"TIR {stats.in_range_pct:.0f}%  ·  avg {avg_txt}  ·  GMI {stats.gmi:.1f}%"
        )
        self.item_stats.show()

    def _update_sensor_item(self) -> None:
        sensor = self.current.sensor if self.current else None
        if sensor and sensor.activation:
            self.item_sensor.set_label(sensor.summary)
            self.item_sensor.show()
        else:
            self.item_sensor.set_label("")
            self.item_sensor.hide()

    # -- logbook (recent events) -------------------------------------------- #

    def _load_logbook(self) -> None:
        if not self.client or not self.current:
            return
        patient_id = self.current.patient_id
        self._set_events(["Loading…"])

        def work() -> None:
            try:
                entries = self.client.get_logbook(patient_id)
                GLib.idle_add(self._populate_events, entries)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._set_events, [f"Could not load: {str(exc)[:40]}"])

        threading.Thread(target=work, daemon=True).start()

    def _populate_events(self, entries: List[LogbookEntry]) -> bool:
        if not entries:
            self._set_events(["No recent events"])
            return False
        lines = []
        for e in entries[:12]:
            when = e.timestamp.strftime("%m-%d %H:%M") if e.timestamp else "—"
            lines.append(f"{when}  ·  {e.label}  ·  {self._fmt(e.reading.value_mgdl)} {self._unit_label()}")
        self._set_events(lines)
        return False

    def _set_events(self, lines: List[str]) -> bool:
        for child in self.events_submenu.get_children():
            self.events_submenu.remove(child)
        for line in lines:
            item = Gtk.MenuItem(label=line)
            item.set_sensitive(False)
            self.events_submenu.append(item)
        self.events_submenu.show_all()
        return False

    # -- preferences -------------------------------------------------------- #

    def _on_units_toggled(self, widget: Gtk.RadioMenuItem, mode: str) -> None:
        if not widget.get_active():
            return
        self.unit_mode = mode
        set_pref("unit_mode", mode)
        # Re-render the current reading in the new unit (reuse cached history).
        if self._last_reading is not None:
            self._update_display(self._last_reading, self._last_history)

    def _on_interval_toggled(self, widget: Gtk.RadioMenuItem, seconds: int) -> None:
        if not widget.get_active():
            return
        self.refresh_seconds = seconds
        set_pref("refresh_seconds", seconds)
        if self._poll_source is not None:
            GLib.source_remove(self._poll_source)
            self._poll_source = None
        self._schedule_poll()

    # -- polling ------------------------------------------------------------ #

    def _schedule_poll(self) -> None:
        if self._poll_source is None:
            self._poll_source = GLib.timeout_add_seconds(self.refresh_seconds, self._poll_tick)

    def _poll_tick(self) -> bool:
        self.refresh()
        return True  # keep repeating

    # -- actions ------------------------------------------------------------ #

    def _open_dashboard(self) -> None:
        try:
            subprocess.Popen(
                [sys.executable, str(PROJECT_ROOT / "main.py")],
                cwd=str(PROJECT_ROOT),
            )
        except OSError as exc:
            self.item_reading.set_label(f"Could not open dashboard: {exc}")

    def _sign_out(self) -> None:
        if self._poll_source is not None:
            GLib.source_remove(self._poll_source)
            self._poll_source = None
        if self.client:
            self.client.logout()
        self.client = None
        self.connections = []
        self.current = None
        self._last_reading = None
        self._last_history = []
        self.notifier.reset()
        creds = load_credentials()
        save_credentials(creds["email"], creds["region"], remember=False)  # drop stored password
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.indicator.set_label("…", "000")
        self.indicator.set_icon_full(self.icons["unknown"], "signed out")
        self.item_name.set_label("Signed out")
        self.item_reading.set_label("—")
        self.item_updated.set_label("")
        self.item_stats.hide()
        self.item_sensor.hide()
        self.item_events.set_sensitive(False)
        GLib.idle_add(self._startup)

    # -- login dialog ------------------------------------------------------- #

    def _prompt_login(self, creds: dict) -> Optional[dict]:
        dialog = Gtk.Dialog(title="LibreLinkUp sign-in", flags=0)
        dialog.add_buttons(
            Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
            Gtk.STOCK_OK, Gtk.ResponseType.OK,
        )
        dialog.set_default_response(Gtk.ResponseType.OK)
        box = dialog.get_content_area()
        box.set_spacing(6)
        box.set_border_width(12)

        grid = Gtk.Grid(column_spacing=8, row_spacing=8)
        box.add(grid)

        grid.attach(Gtk.Label(label="Email", halign=Gtk.Align.END), 0, 0, 1, 1)
        email_entry = Gtk.Entry()
        email_entry.set_text(creds.get("email", ""))
        email_entry.set_width_chars(28)
        grid.attach(email_entry, 1, 0, 1, 1)

        grid.attach(Gtk.Label(label="Password", halign=Gtk.Align.END), 0, 1, 1, 1)
        pw_entry = Gtk.Entry()
        pw_entry.set_visibility(False)
        pw_entry.set_text(creds.get("password", ""))
        pw_entry.set_activates_default(True)
        grid.attach(pw_entry, 1, 1, 1, 1)

        grid.attach(Gtk.Label(label="Region", halign=Gtk.Align.END), 0, 2, 1, 1)
        region_combo = Gtk.ComboBoxText()
        for region in REGIONS:
            region_combo.append_text(region)
        region_combo.set_active(REGIONS.index(creds.get("region", "Auto"))
                                if creds.get("region", "Auto") in REGIONS else 0)
        grid.attach(region_combo, 1, 2, 1, 1)

        remember = Gtk.CheckButton(label="Remember password (stored locally, not encrypted)")
        remember.set_active(True)
        grid.attach(remember, 1, 3, 1, 1)

        dialog.show_all()
        response = dialog.run()
        result = None
        if response == Gtk.ResponseType.OK:
            email = email_entry.get_text().strip()
            password = pw_entry.get_text()
            region = region_combo.get_active_text() or "Auto"
            if email and password:
                save_credentials(email, region, password, remember=remember.get_active())
                result = {"email": email, "password": password, "region": region}
        dialog.destroy()
        return result


def run() -> None:
    # Prevent Ctrl-C from being swallowed by the GTK loop when run in a terminal.
    import signal
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    LibreLinkUpIndicator()
    Gtk.main()
