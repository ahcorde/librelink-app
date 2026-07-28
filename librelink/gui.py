"""
Tkinter desktop GUI for LibreLinkUp.

A small dashboard that logs into LibreLinkUp, lets you pick which followed
person to view, and shows their current glucose reading plus a live-updating
history graph.
"""

from __future__ import annotations

import queue
import shutil
import threading
from datetime import datetime, timedelta
from typing import Callable, List, Optional

import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import matplotlib
matplotlib.use("TkAgg")
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
import matplotlib.dates as mdates

from .client import (
    LibreLinkUpClient,
    LibreLinkUpError,
    AuthenticationError,
    Connection,
    GlucoseReading,
    LogbookEntry,
    REGIONS,
    MGDL_PER_MMOL,
    compute_stats,
    is_stale,
    reading_age_minutes,
    rate_of_change,
    projected_mgdl,
    recent_delta_mgdl,
)
from . import analytics
from .config import (
    load_credentials,
    save_credentials,
    get_pref,
    set_pref,
)
from .notify import AlarmNotifier
from .store import HistoryStore

REFRESH_SECONDS = 60

# Selectable graph time windows -> hours. Windows up to 12h come from the live
# API graph; longer windows are read from the local history store.
WINDOW_HOURS = {"3h": 3, "6h": 6, "12h": 12, "24h": 24, "7d": 168, "30d": 720}

# Selectable auto-refresh intervals -> seconds.
INTERVAL_SECONDS = {"30s": 30, "1 min": 60, "2 min": 120, "5 min": 300, "10 min": 600}
UNIT_MODES = ["Auto", "mg/dL", "mmol/L"]

# AGP-report look-back windows -> days (read from the local history store).
AGP_PERIOD_DAYS = {"7 days": 7, "14 days": 14, "30 days": 30, "90 days": 90}


# --------------------------------------------------------------------------- #
# Main application
# --------------------------------------------------------------------------- #

class LibreLinkUpApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("LibreLinkUp Desktop")
        self.geometry("820x680")
        self.minsize(680, 560)

        self.client: Optional[LibreLinkUpClient] = None
        self.connections: List[Connection] = []
        self.current: Optional[Connection] = None
        self.notifier = AlarmNotifier()
        self.store = HistoryStore()

        # Most recent fetch, cached so unit/window changes re-render without a
        # network round-trip.
        self._last_latest: Optional[GlucoseReading] = None
        self._last_history: List[GlucoseReading] = []

        # Preferences (persisted).
        self.refresh_seconds = int(get_pref("refresh_seconds", REFRESH_SECONDS))

        # Cross-thread result delivery.
        self._results: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self._refresh_job: Optional[str] = None

        self._build_style()
        self._build_login_frame()
        self._build_dashboard_frame()

        self._show_login()
        self.after(100, self._poll_results)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ #
    # Styling
    # ------------------------------------------------------------------ #

    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        self.configure(bg="#f4f6f8")
        style.configure("TFrame", background="#f4f6f8")
        style.configure("TLabel", background="#f4f6f8", font=("Segoe UI", 11))
        style.configure("Header.TLabel", font=("Segoe UI", 16, "bold"))
        style.configure("Hint.TLabel", foreground="#607d8b", font=("Segoe UI", 9))
        style.configure("TButton", font=("Segoe UI", 11), padding=6)
        style.configure("Accent.TButton", font=("Segoe UI", 11, "bold"))

    # ------------------------------------------------------------------ #
    # Login screen
    # ------------------------------------------------------------------ #

    def _build_login_frame(self) -> None:
        self.login_frame = ttk.Frame(self, padding=30)

        ttk.Label(self.login_frame, text="LibreLinkUp Desktop", style="Header.TLabel").grid(
            row=0, column=0, columnspan=2, pady=(10, 4), sticky="w"
        )
        ttk.Label(
            self.login_frame,
            text="Sign in with your LibreLinkUp (LibreView) follower account.",
            style="Hint.TLabel",
        ).grid(row=1, column=0, columnspan=2, pady=(0, 20), sticky="w")

        creds = load_credentials()

        ttk.Label(self.login_frame, text="Email").grid(row=2, column=0, sticky="w", pady=6)
        self.email_var = tk.StringVar(value=creds.get("email", ""))
        ttk.Entry(self.login_frame, textvariable=self.email_var, width=34).grid(
            row=2, column=1, sticky="ew", pady=6
        )

        ttk.Label(self.login_frame, text="Password").grid(row=3, column=0, sticky="w", pady=6)
        self.password_var = tk.StringVar(value=creds.get("password", ""))
        self.password_entry = ttk.Entry(
            self.login_frame, textvariable=self.password_var, show="•", width=34
        )
        self.password_entry.grid(row=3, column=1, sticky="ew", pady=6)

        ttk.Label(self.login_frame, text="Region").grid(row=4, column=0, sticky="w", pady=6)
        self.region_var = tk.StringVar(value=creds.get("region", "Auto"))
        ttk.Combobox(
            self.login_frame,
            textvariable=self.region_var,
            values=REGIONS,
            state="readonly",
            width=31,
        ).grid(row=4, column=1, sticky="ew", pady=6)

        self.remember_var = tk.BooleanVar(value=bool(creds.get("password")))
        ttk.Checkbutton(
            self.login_frame,
            text="Remember password (stored locally, not encrypted)",
            variable=self.remember_var,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 4))

        self.login_button = ttk.Button(
            self.login_frame, text="Sign in", style="Accent.TButton", command=self._on_login
        )
        self.login_button.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(16, 6))

        self.login_status = ttk.Label(self.login_frame, text="", style="Hint.TLabel")
        self.login_status.grid(row=7, column=0, columnspan=2, sticky="w")

        self.login_frame.columnconfigure(1, weight=1)

        # Enter key submits.
        self.password_entry.bind("<Return>", lambda _e: self._on_login())

    # ------------------------------------------------------------------ #
    # Dashboard screen
    # ------------------------------------------------------------------ #

    def _build_dashboard_frame(self) -> None:
        self.dashboard_frame = ttk.Frame(self, padding=16)

        # Top bar: connection selector + controls.
        top = ttk.Frame(self.dashboard_frame)
        top.pack(fill="x", pady=(0, 10))

        ttk.Label(top, text="Following:").pack(side="left")
        self.connection_var = tk.StringVar()
        self.connection_combo = ttk.Combobox(
            top, textvariable=self.connection_var, state="readonly", width=28
        )
        self.connection_combo.pack(side="left", padx=(6, 12))
        self.connection_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_select_connection())

        self.refresh_button = ttk.Button(top, text="↻ Refresh", command=self.refresh_data)
        self.refresh_button.pack(side="left")

        self.auto_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            top, text="Auto-refresh", variable=self.auto_var, command=self._reschedule
        ).pack(side="left", padx=(12, 0))

        ttk.Button(top, text="Sign out", command=self._on_logout).pack(side="right")
        ttk.Button(top, text="Overview", command=self._open_overview).pack(side="right", padx=(0, 8))
        ttk.Button(top, text="Logbook", command=self._open_logbook).pack(side="right", padx=(0, 8))

        # Second controls row: units, graph window, refresh interval, export.
        controls = ttk.Frame(self.dashboard_frame)
        controls.pack(fill="x", pady=(0, 10))

        ttk.Label(controls, text="Units:").pack(side="left")
        self.unit_mode_var = tk.StringVar(value=get_pref("unit_mode", "Auto"))
        unit_combo = ttk.Combobox(controls, textvariable=self.unit_mode_var,
                                  values=UNIT_MODES, state="readonly", width=8)
        unit_combo.pack(side="left", padx=(6, 12))
        unit_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_unit_change())

        ttk.Label(controls, text="Window:").pack(side="left")
        self.window_var = tk.StringVar(value=get_pref("window", "12h"))
        window_combo = ttk.Combobox(controls, textvariable=self.window_var,
                                    values=list(WINDOW_HOURS), state="readonly", width=6)
        window_combo.pack(side="left", padx=(6, 12))
        window_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_window_change())

        ttk.Label(controls, text="Every:").pack(side="left")
        self.interval_var = tk.StringVar(value=self._interval_label(self.refresh_seconds))
        interval_combo = ttk.Combobox(controls, textvariable=self.interval_var,
                                      values=list(INTERVAL_SECONDS), state="readonly", width=7)
        interval_combo.pack(side="left", padx=(6, 12))
        interval_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_interval_change())

        ttk.Button(controls, text="Export CSV", command=self._export_csv).pack(side="right")
        ttk.Button(controls, text="Save graph", command=self._export_graph).pack(
            side="right", padx=(0, 8))

        # Tabs: the live reading/graph, and the multi-day AGP report.
        self.notebook = ttk.Notebook(self.dashboard_frame)
        self.notebook.pack(fill="both", expand=True)
        self.live_tab = ttk.Frame(self.notebook, padding=(0, 8))
        self.agp_tab = ttk.Frame(self.notebook, padding=(0, 8))
        self.notebook.add(self.live_tab, text="Live")
        self.notebook.add(self.agp_tab, text="AGP report")
        self.notebook.bind("<<NotebookTabChanged>>", lambda _e: self._maybe_refresh_agp())

        # Current reading panel.
        self.reading_card = tk.Frame(self.live_tab, bg="#ffffff", bd=0,
                                     highlightthickness=1, highlightbackground="#dfe4e8")
        self.reading_card.pack(fill="x", pady=(0, 12))

        self.value_label = tk.Label(
            self.reading_card, text="--", font=("Segoe UI", 54, "bold"),
            bg="#ffffff", fg="#455a64",
        )
        self.value_label.grid(row=0, column=0, rowspan=2, padx=(24, 12), pady=16, sticky="w")

        self.trend_label = tk.Label(
            self.reading_card, text="", font=("Segoe UI", 40),
            bg="#ffffff", fg="#455a64",
        )
        self.trend_label.grid(row=0, column=1, rowspan=2, padx=(0, 20), sticky="w")

        self.unit_label = tk.Label(
            self.reading_card, text="", font=("Segoe UI", 13),
            bg="#ffffff", fg="#607d8b",
        )
        self.unit_label.grid(row=0, column=2, sticky="sw", pady=(24, 0))

        self.delta_label = tk.Label(
            self.reading_card, text="", font=("Segoe UI", 11),
            bg="#ffffff", fg="#607d8b",
        )
        self.delta_label.grid(row=0, column=3, sticky="se", padx=(0, 24), pady=(24, 0))

        self.status_label = tk.Label(
            self.reading_card, text="", font=("Segoe UI", 10),
            bg="#ffffff", fg="#90a4ae",
        )
        self.status_label.grid(row=1, column=2, sticky="nw")
        self.reading_card.columnconfigure(2, weight=1)

        # Stats strip: average, time-in-range, estimated A1C, variability.
        stats = ttk.Frame(self.live_tab)
        stats.pack(fill="x", pady=(0, 10))
        self._stat_vars: dict[str, tk.StringVar] = {}
        tiles = [
            ("avg", "Average"),
            ("tir", "Time in range"),
            ("gmi", "Est. A1C (GMI)"),
            ("cv", "Variability (CV)"),
        ]
        for i, (key, caption) in enumerate(tiles):
            tile = tk.Frame(stats, bg="#ffffff", highlightthickness=1,
                            highlightbackground="#dfe4e8")
            tile.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            stats.columnconfigure(i, weight=1)
            var = tk.StringVar(value="—")
            self._stat_vars[key] = var
            tk.Label(tile, textvariable=var, font=("Segoe UI", 18, "bold"),
                     bg="#ffffff", fg="#37474f").pack(pady=(10, 0))
            tk.Label(tile, text=caption, font=("Segoe UI", 9),
                     bg="#ffffff", fg="#90a4ae").pack(pady=(0, 10))

        # Sensor age / expiry line.
        self.sensor_var = tk.StringVar(value="")
        ttk.Label(self.live_tab, textvariable=self.sensor_var,
                  style="Hint.TLabel").pack(fill="x", pady=(0, 8))

        # History graph.
        graph_wrap = ttk.Frame(self.live_tab)
        graph_wrap.pack(fill="both", expand=True)

        self.figure = Figure(figsize=(7, 3.2), dpi=100)
        self.axes = self.figure.add_subplot(111)
        self.canvas = FigureCanvasTkAgg(self.figure, master=graph_wrap)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self._reset_graph()

        # Build the AGP report tab (populated on demand from the history store).
        self._build_agp_tab()

    # ------------------------------------------------------------------ #
    # Frame switching
    # ------------------------------------------------------------------ #

    def _show_login(self) -> None:
        self.dashboard_frame.pack_forget()
        self.login_frame.pack(fill="both", expand=True)

    def _show_dashboard(self) -> None:
        self.login_frame.pack_forget()
        self.dashboard_frame.pack(fill="both", expand=True)

    # ------------------------------------------------------------------ #
    # Actions (run network work in background threads)
    # ------------------------------------------------------------------ #

    def _run_async(self, tag: str, func: Callable[[], object]) -> None:
        def worker() -> None:
            try:
                self._results.put((tag, func()))
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                self._results.put((f"{tag}:error", exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_login(self) -> None:
        email = self.email_var.get().strip()
        password = self.password_var.get()
        region = self.region_var.get()
        if not email or not password:
            self.login_status.configure(text="Please enter your email and password.", foreground="#c62828")
            return

        self.login_button.configure(state="disabled")
        self.login_status.configure(text="Signing in…", foreground="#607d8b")

        client = LibreLinkUpClient(email, password, region=region)

        def do_login() -> List[Connection]:
            client.authenticate()
            return client.get_connections()

        self.client = client
        self._run_async("login", do_login)

    def _on_logout(self) -> None:
        self._cancel_refresh()
        if self.client:
            self.client.logout()
        self.client = None
        self.connections = []
        self.current = None
        self.notifier.reset()
        self.login_button.configure(state="normal")
        self.login_status.configure(text="")
        self._show_login()

    def _on_select_connection(self) -> None:
        idx = self.connection_combo.current()
        if 0 <= idx < len(self.connections):
            self.current = self.connections[idx]
            self.refresh_data()

    def refresh_data(self) -> None:
        if not self.client or not self.current:
            return
        patient_id = self.current.patient_id
        self.status_label.configure(text="Updating…")
        self.refresh_button.configure(state="disabled")
        self._run_async("graph", lambda: self.client.get_graph(patient_id))

    # ------------------------------------------------------------------ #
    # Result handling (main thread)
    # ------------------------------------------------------------------ #

    def _poll_results(self) -> None:
        try:
            while True:
                tag, payload = self._results.get_nowait()
                self._handle_result(tag, payload)
        except queue.Empty:
            pass
        self.after(120, self._poll_results)

    def _handle_result(self, tag: str, payload: object) -> None:
        if tag == "login":
            self._on_login_success(payload)  # type: ignore[arg-type]
        elif tag == "login:error":
            self._on_login_error(payload)  # type: ignore[arg-type]
        elif tag == "graph":
            self._on_graph_success(payload)  # type: ignore[arg-type]
        elif tag == "graph:error":
            self._on_graph_error(payload)  # type: ignore[arg-type]
        elif tag.startswith("cb"):
            # One-shot callbacks registered via _run_async_cb (overview, logbook).
            base = tag.split(":", 1)[0]
            callback = getattr(self, "_cb_registry", {}).pop(base, None)
            if callback is not None:
                callback(tag, payload)

    def _on_login_success(self, connections: List[Connection]) -> None:
        self.login_button.configure(state="normal")
        self._persist_login()

        if not connections:
            self.login_status.configure(
                text="Login OK, but no followed connections were found on this account.",
                foreground="#c62828",
            )
            return

        self.connections = connections
        self.current = connections[0]
        self.connection_combo.configure(values=[c.full_name for c in connections])
        self.connection_combo.current(0)

        self._show_dashboard()
        self.refresh_data()
        self._reschedule()

    def _on_login_error(self, exc: object) -> None:
        self.login_button.configure(state="normal")
        message = str(exc)
        colour = "#c62828"
        if isinstance(exc, AuthenticationError):
            message = f"Sign-in failed: {message}"
        elif isinstance(exc, LibreLinkUpError):
            message = f"Connection problem: {message}"
        self.login_status.configure(text=message, foreground=colour)

    def _on_graph_success(self, payload: object) -> None:
        self.refresh_button.configure(state="normal")
        latest, history = payload  # type: ignore[misc]
        self._last_latest = latest
        self._last_history = list(history)
        if self.current is not None:
            self.current.latest = latest
            self.notifier.evaluate(self.current.patient_id, self.current.full_name, latest)
            # Persist everything we fetched so long-range windows fill up.
            recordable = list(history)
            if latest is not None:
                recordable.append(latest)
            self.store.record_many(self.current, recordable)
        self._refresh_views()
        self._maybe_refresh_agp()
        now = datetime.now().strftime("%H:%M:%S")
        self.status_label.configure(text=f"Last updated {now}")

    def _refresh_views(self) -> None:
        """Re-render all panels from the cached fetch (no network I/O)."""
        self._render_reading(self._last_latest)
        self._render_delta()
        self._render_stats()
        self._render_sensor()
        self._render_graph()

    def _on_graph_error(self, exc: object) -> None:
        self.refresh_button.configure(state="normal")
        self.status_label.configure(text=f"Update failed: {exc}")
        if isinstance(exc, AuthenticationError):
            messagebox.showwarning(
                "Session expired",
                "Your session has expired. Please sign in again.",
            )
            self._on_logout()

    # ------------------------------------------------------------------ #
    # Rendering
    # ------------------------------------------------------------------ #

    def _render_reading(self, reading: Optional[GlucoseReading]) -> None:
        if not reading:
            self.value_label.configure(text="--", fg="#455a64")
            self.trend_label.configure(text="")
            self.unit_label.configure(text="No recent data")
            self.delta_label.configure(text="")
            return

        value_text = self._fmt(reading.value_mgdl)
        unit = self._unit_label()

        # When the reading is stale the sensor is likely out of range; grey it
        # out and drop the trend arrow instead of showing a misleading value.
        if is_stale(reading):
            age = reading_age_minutes(reading)
            mins = int(age) if age is not None else 0
            self.value_label.configure(text=value_text, fg="#90a4ae")
            self.trend_label.configure(text="", fg="#90a4ae")
            self.unit_label.configure(
                text=f"{unit}   ·   NO SIGNAL · last seen {mins} min ago"
            )
            return

        colour = reading.color_hex
        self.value_label.configure(text=value_text, fg=colour)
        self.trend_label.configure(text=reading.trend_arrow, fg=colour)

        parts = [unit]
        if reading.is_high:
            parts.append("HIGH")
        elif reading.is_low:
            parts.append("LOW")
        parts.append(reading.trend_label)
        self.unit_label.configure(text="   ·   ".join(parts))

    def _render_delta(self) -> None:
        latest = self._last_latest
        history = self._last_history
        if not latest or is_stale(latest):
            self.delta_label.configure(text="")
            return
        bits: List[str] = []
        delta = recent_delta_mgdl(history + [latest])
        if delta is not None:
            bits.append(f"Δ {self._fmt_delta(delta)}")
        projected = projected_mgdl(latest, rate_of_change(history + [latest]))
        if projected is not None:
            bits.append(f"~{self._fmt(projected)} in 15 min")
        self.delta_label.configure(text="\n".join(bits))

    def _render_stats(self) -> None:
        readings = self._window_readings()
        # Time-in-range is measured against the target band (mg/dL).
        low, high = self._target_band(is_mgdl=True)
        stats = compute_stats(readings, low, high)
        if not stats:
            for var in self._stat_vars.values():
                var.set("—")
            return
        self._stat_vars["avg"].set(self._fmt(stats.average_mgdl))
        self._stat_vars["tir"].set(f"{stats.in_range_pct:.0f}%")
        self._stat_vars["gmi"].set(f"{stats.gmi:.1f}%")
        self._stat_vars["cv"].set(f"{stats.cv:.0f}%")

    def _render_sensor(self) -> None:
        sensor = self.current.sensor if self.current else None
        if sensor and sensor.activation:
            self.sensor_var.set(sensor.summary)
        else:
            self.sensor_var.set("")

    def _reset_graph(self) -> None:
        self.axes.clear()
        self.axes.set_title("Glucose history", fontsize=11)
        self.axes.text(
            0.5, 0.5, "No data yet", ha="center", va="center",
            transform=self.axes.transAxes, color="#90a4ae",
        )
        self.axes.set_xticks([])
        self.axes.set_yticks([])
        self.figure.tight_layout()
        self.canvas.draw_idle()

    def _render_graph(self) -> None:
        points = self._window_readings()
        latest = self._last_latest

        self.axes.clear()

        if not points:
            self._reset_graph()
            return

        is_mgdl = self._use_mgdl()
        conv = (lambda v: v) if is_mgdl else (lambda v: v / MGDL_PER_MMOL)
        times = [r.timestamp for r in points]
        values = [conv(r.value_mgdl) for r in points]
        unit = self._unit_label()

        # A day or more of data plots better as a line without per-point dots.
        hours = self._window_hours()
        self.axes.plot(times, values, color="#1976d2", linewidth=1.5, zorder=3)
        if hours <= 12:
            self.axes.scatter(times, values, color="#1976d2", s=8, zorder=4)

        # Target range band.
        low, high = self._target_band(is_mgdl)
        if low is not None and high is not None:
            self.axes.axhspan(low, high, color="#2e7d32", alpha=0.10, zorder=1)
            self.axes.axhline(low, color="#2e7d32", alpha=0.35, linewidth=1, linestyle="--", zorder=2)
            self.axes.axhline(high, color="#2e7d32", alpha=0.35, linewidth=1, linestyle="--", zorder=2)

        # Configured alarm thresholds (distinct from the target range).
        if self.current:
            for level in (self.current.alarm_low, self.current.alarm_high):
                if level is None:
                    continue
                self.axes.axhline(conv(level), color="#c62828", alpha=0.5, linewidth=1,
                                  linestyle=":", zorder=2)

        # Highlight the most recent point.
        if latest and latest.timestamp and hours <= 12:
            self.axes.scatter(
                [latest.timestamp], [conv(latest.value_mgdl)],
                color=latest.color_hex, s=60, zorder=5, edgecolors="white",
            )

        self.axes.set_ylabel(unit, fontsize=10)
        self.axes.set_title(f"Glucose history · {self.window_var.get()}", fontsize=11)
        self.axes.grid(True, alpha=0.2)
        # Use date+time on multi-day windows, time-only on short ones.
        fmt = "%m-%d" if hours >= 48 else ("%d %H:%M" if hours >= 24 else "%H:%M")
        self.axes.xaxis.set_major_formatter(mdates.DateFormatter(fmt))
        self.figure.autofmt_xdate(rotation=0, ha="center")
        self.figure.tight_layout()
        self.canvas.draw_idle()

    # ------------------------------------------------------------------ #
    # AGP report tab (multi-day analytics over the local history store)
    # ------------------------------------------------------------------ #

    def _build_agp_tab(self) -> None:
        tab = self.agp_tab

        # Controls: look-back period, manual rebuild, and save-report.
        ctl = ttk.Frame(tab)
        ctl.pack(fill="x", pady=(0, 6))
        ttk.Label(ctl, text="Period:").pack(side="left")
        self.agp_period_var = tk.StringVar(value=get_pref("agp_period", "14 days"))
        period_combo = ttk.Combobox(ctl, textvariable=self.agp_period_var,
                                    values=list(AGP_PERIOD_DAYS), state="readonly", width=9)
        period_combo.pack(side="left", padx=(6, 12))
        period_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_agp_period_change())
        ttk.Button(ctl, text="↻ Rebuild", command=self._render_agp).pack(side="left")
        ttk.Button(ctl, text="Save report", command=self._export_agp).pack(side="right")

        self.agp_status_var = tk.StringVar(value="")
        ttk.Label(tab, textvariable=self.agp_status_var, style="Hint.TLabel").pack(
            fill="x", pady=(0, 6))

        # Metric tiles: average, GMI, CV, tight-range, sensor-active.
        tiles_frame = ttk.Frame(tab)
        tiles_frame.pack(fill="x", pady=(0, 8))
        self._agp_stat_vars: dict[str, tk.StringVar] = {}
        tiles = [
            ("avg", "Average"),
            ("gmi", "Est. A1C (GMI)"),
            ("cv", "Variability (CV)"),
            ("titr", "Tight 70–140"),
            ("active", "Sensor active"),
        ]
        for i, (key, caption) in enumerate(tiles):
            tile = tk.Frame(tiles_frame, bg="#ffffff", highlightthickness=1,
                            highlightbackground="#dfe4e8")
            tile.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            tiles_frame.columnconfigure(i, weight=1)
            var = tk.StringVar(value="—")
            self._agp_stat_vars[key] = var
            tk.Label(tile, textvariable=var, font=("Segoe UI", 16, "bold"),
                     bg="#ffffff", fg="#37474f").pack(pady=(8, 0))
            tk.Label(tile, text=caption, font=("Segoe UI", 8),
                     bg="#ffffff", fg="#90a4ae").pack(pady=(0, 8))

        # Discrete hypo/hyper episode counts.
        self.agp_events_var = tk.StringVar(value="")
        ttk.Label(tab, textvariable=self.agp_events_var, style="Hint.TLabel").pack(
            fill="x", pady=(0, 6))

        # Figure: left = stacked Time-in-Ranges bar, right = AGP percentile chart.
        fig_wrap = ttk.Frame(tab)
        fig_wrap.pack(fill="both", expand=True)
        # constrained_layout copes with the two-panel gridspec (a plain
        # tight_layout warns about the incompatible bar axis).
        self.agp_figure = Figure(figsize=(7, 3.6), dpi=100, constrained_layout=True)
        gs = self.agp_figure.add_gridspec(1, 2, width_ratios=[1, 4], wspace=0.28)
        self.agp_ax_bar = self.agp_figure.add_subplot(gs[0, 0])
        self.agp_ax_main = self.agp_figure.add_subplot(gs[0, 1])
        self.agp_canvas = FigureCanvasTkAgg(self.agp_figure, master=fig_wrap)
        self.agp_canvas.get_tk_widget().pack(fill="both", expand=True)
        self._reset_agp()

    def _agp_period_days(self) -> int:
        return AGP_PERIOD_DAYS.get(self.agp_period_var.get(), 14)

    def _agp_readings(self) -> List[GlucoseReading]:
        """All stored readings for the current person over the selected period.

        Reads from the local history store (which the dashboard keeps writing on
        every refresh), so the report grows the longer the app runs.
        """
        if not self.current:
            return []
        since = datetime.now() - timedelta(days=self._agp_period_days())
        return self.store.read(self.current.patient_id, since)

    def _on_agp_period_change(self) -> None:
        set_pref("agp_period", self.agp_period_var.get())
        self._render_agp()

    def _maybe_refresh_agp(self) -> None:
        """Rebuild the report only when its tab is the one on screen (it reads
        the whole history store, so it is heavier than the live re-render)."""
        try:
            selected = self.notebook.select()
        except tk.TclError:
            return
        if selected and selected == str(self.agp_tab):
            self._render_agp()

    def _reset_agp(self) -> None:
        for ax in (self.agp_ax_bar, self.agp_ax_main):
            ax.clear()
            ax.set_xticks([])
            ax.set_yticks([])
        self.agp_ax_main.text(
            0.5, 0.5,
            "Not enough history yet.\nKeep the dashboard running to build the report.",
            ha="center", va="center", transform=self.agp_ax_main.transAxes,
            color="#90a4ae",
        )
        self.agp_canvas.draw_idle()

    def _render_agp(self) -> None:
        if not hasattr(self, "agp_ax_main"):
            return
        reads = self._agp_readings()
        tir = analytics.compute_time_in_ranges(reads)
        if tir is None or tir.count < 2:
            self.agp_status_var.set(
                "No history recorded yet for this person — the dashboard logs "
                "every reading, so leave it running and the report will fill in."
            )
            for var in self._agp_stat_vars.values():
                var.set("—")
            self.agp_events_var.set("")
            self._reset_agp()
            return

        is_mgdl = self._use_mgdl()
        unit = self._unit_label()

        # Metric tiles.
        stats = compute_stats(reads, analytics.LOW_MGDL, analytics.HIGH_MGDL)
        if stats:
            self._agp_stat_vars["avg"].set(f"{self._fmt(stats.average_mgdl)} {unit}")
            self._agp_stat_vars["gmi"].set(f"{stats.gmi:.1f}%")
            self._agp_stat_vars["cv"].set(f"{stats.cv:.0f}%")
        titr = analytics.time_in_tight_range_pct(reads)
        self._agp_stat_vars["titr"].set(f"{titr:.0f}%" if titr is not None else "—")
        cov = analytics.compute_coverage(reads)
        self._agp_stat_vars["active"].set(f"{cov.active_pct:.0f}%" if cov else "—")

        # Data-status line (warn when below the consensus 14-day / 70% bar).
        if cov:
            note = (f"{cov.days_with_data} days with data · {cov.count} readings · "
                    f"{cov.active_pct:.0f}% sensor-active over {cov.span_days:.1f} days")
            if not cov.sufficient:
                note += "   ·   ⚠ under 14 days / 70% active — figures are indicative"
            self.agp_status_var.set(note)

        # Discrete episode counts (consensus level-2 thresholds).
        lows = analytics.detect_events(reads, analytics.LOW_MGDL, "low")
        highs = analytics.detect_events(reads, analytics.VERY_HIGH_MGDL, "high")
        self.agp_events_var.set(
            f"Low episodes (<70, ≥15 min): {len(lows)}       "
            f"High episodes (>250, ≥15 min): {len(highs)}"
        )

        self._draw_tir_bar(tir)
        self._draw_agp_chart(reads, is_mgdl, unit)
        self.agp_canvas.draw_idle()

    def _draw_tir_bar(self, tir: "analytics.TimeInRanges") -> None:
        ax = self.agp_ax_bar
        ax.clear()
        bottom = 0.0
        for _key, _label, pct, colour in tir.bars():
            ax.bar(0, pct, bottom=bottom, width=0.85, color=colour)
            if pct >= 4.0:
                ax.text(0, bottom + pct / 2.0, f"{pct:.0f}%", ha="center", va="center",
                        color="white", fontsize=9, fontweight="bold")
            bottom += pct
        ax.set_xlim(-0.6, 0.6)
        ax.set_ylim(0, 100)
        ax.set_xticks([])
        ax.set_yticks([0, 25, 50, 75, 100])
        ax.set_yticklabels(["0", "25", "50", "75", "100%"], fontsize=8)
        ax.set_title("Time in\nranges", fontsize=10)

    def _draw_agp_chart(self, reads: List[GlucoseReading], is_mgdl: bool, unit: str) -> None:
        ax = self.agp_ax_main
        ax.clear()
        conv = (lambda v: v) if is_mgdl else (lambda v: v / MGDL_PER_MMOL)
        bins = analytics.compute_agp(reads, bin_minutes=30)
        if bins:
            xs = [b.hour for b in bins]
            p05 = [conv(b.values[5]) for b in bins]
            p25 = [conv(b.values[25]) for b in bins]
            p50 = [conv(b.values[50]) for b in bins]
            p75 = [conv(b.values[75]) for b in bins]
            p95 = [conv(b.values[95]) for b in bins]
            ax.fill_between(xs, p05, p95, color="#1976d2", alpha=0.15, zorder=2, label="5–95%")
            ax.fill_between(xs, p25, p75, color="#1976d2", alpha=0.30, zorder=3, label="25–75%")
            ax.plot(xs, p50, color="#0d47a1", linewidth=2, zorder=4, label="Median")

        low, high = self._target_band(is_mgdl)
        if low is not None and high is not None:
            ax.axhspan(low, high, color="#2e7d32", alpha=0.08, zorder=1)
            ax.axhline(low, color="#2e7d32", alpha=0.4, linewidth=1, linestyle="--", zorder=2)
            ax.axhline(high, color="#2e7d32", alpha=0.4, linewidth=1, linestyle="--", zorder=2)

        ax.set_xlim(0, 24)
        ax.set_xticks([0, 3, 6, 9, 12, 15, 18, 21, 24])
        ax.set_xticklabels(["12am", "3", "6", "9", "12pm", "3", "6", "9", "12am"], fontsize=8)
        ax.set_ylabel(unit, fontsize=9)
        ax.set_title("Ambulatory Glucose Profile · a typical day", fontsize=11)
        ax.grid(True, alpha=0.2)
        if bins:
            ax.legend(loc="upper right", fontsize=7, framealpha=0.9)

    def _export_agp(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Save AGP report", defaultextension=".png",
            filetypes=[("PNG image", "*.png"), ("PDF", "*.pdf"), ("SVG", "*.svg")],
        )
        if not path:
            return
        try:
            self.agp_figure.savefig(path, dpi=150, bbox_inches="tight")
            self.status_label.configure(text=f"Saved AGP report to {path}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Save failed", str(exc))

    # ------------------------------------------------------------------ #
    # Units / window / interval helpers
    # ------------------------------------------------------------------ #

    def _use_mgdl(self) -> bool:
        mode = self.unit_mode_var.get()
        if mode == "mg/dL":
            return True
        if mode == "mmol/L":
            return False
        # Auto: follow the account's own unit.
        if self._last_latest is not None:
            return self._last_latest.is_mgdl
        return True

    def _unit_label(self) -> str:
        return "mg/dL" if self._use_mgdl() else "mmol/L"

    def _fmt(self, value_mgdl: float) -> str:
        if self._use_mgdl():
            return f"{value_mgdl:.0f}"
        return f"{value_mgdl / MGDL_PER_MMOL:.1f}"

    def _fmt_delta(self, delta_mgdl: float) -> str:
        sign = "+" if delta_mgdl >= 0 else "−"
        if self._use_mgdl():
            return f"{sign}{abs(delta_mgdl):.0f} {self._unit_label()}"
        return f"{sign}{abs(delta_mgdl) / MGDL_PER_MMOL:.1f} {self._unit_label()}"

    def _window_hours(self) -> int:
        return WINDOW_HOURS.get(self.window_var.get(), 12)

    def _window_readings(self) -> List[GlucoseReading]:
        """Readings to plot for the selected window: the live API graph for
        short windows, the local store for long ones. Always includes the
        latest reading."""
        hours = self._window_hours()
        since = datetime.now() - timedelta(hours=hours)
        if hours <= 12:
            pts = list(self._last_history)
        elif self.current:
            pts = self.store.read(self.current.patient_id, since)
        else:
            pts = []
        if self._last_latest is not None:
            pts.append(self._last_latest)
        # Clip to the window and de-duplicate by timestamp.
        seen: set = set()
        out: List[GlucoseReading] = []
        for r in sorted((p for p in pts if p.timestamp), key=lambda r: r.timestamp):
            if r.timestamp < since:
                continue
            key = r.timestamp.isoformat()
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
        return out

    @staticmethod
    def _interval_label(seconds: int) -> str:
        for label, secs in INTERVAL_SECONDS.items():
            if secs == seconds:
                return label
        return "1 min"

    def _on_unit_change(self) -> None:
        set_pref("unit_mode", self.unit_mode_var.get())
        self._refresh_views()
        self._maybe_refresh_agp()

    def _on_window_change(self) -> None:
        set_pref("window", self.window_var.get())
        self._render_stats()
        self._render_graph()

    def _on_interval_change(self) -> None:
        self.refresh_seconds = INTERVAL_SECONDS.get(self.interval_var.get(), 60)
        set_pref("refresh_seconds", self.refresh_seconds)
        self._reschedule()

    def _target_band(self, is_mgdl: bool) -> tuple[Optional[float], Optional[float]]:
        low = high = None
        if self.current:
            low = self.current.target_low
            high = self.current.target_high
        # Sensible defaults if the account exposes none.
        if low is None:
            low = 70.0
        if high is None:
            high = 180.0
        if not is_mgdl:
            low = low / MGDL_PER_MMOL
            high = high / MGDL_PER_MMOL
        return low, high

    # ------------------------------------------------------------------ #
    # Overview / logbook / export
    # ------------------------------------------------------------------ #

    def _open_overview(self) -> None:
        """Show a card per followed person with their latest reading."""
        if not self.client:
            return
        win = tk.Toplevel(self)
        win.title("All followers")
        win.geometry("420x320")
        win.configure(bg="#f4f6f8")
        ttk.Label(win, text="Loading…", style="Hint.TLabel").pack(padx=20, pady=20)

        def work() -> object:
            return self.client.get_connections()

        def done(tag: str, payload: object) -> None:
            for child in win.winfo_children():
                child.destroy()
            if tag.endswith(":error"):
                ttk.Label(win, text=f"Could not load: {payload}",
                          style="Hint.TLabel").pack(padx=20, pady=20)
                return
            connections: List[Connection] = payload  # type: ignore[assignment]
            if not connections:
                ttk.Label(win, text="No followed connections.",
                          style="Hint.TLabel").pack(padx=20, pady=20)
                return
            for conn in connections:
                self._overview_card(win, conn)

        self._run_async_cb(work, done)

    def _overview_card(self, parent: tk.Widget, conn: Connection) -> None:
        reading = conn.latest
        card = tk.Frame(parent, bg="#ffffff", highlightthickness=1,
                        highlightbackground="#dfe4e8")
        card.pack(fill="x", padx=12, pady=6)
        tk.Label(card, text=conn.full_name, font=("Segoe UI", 12, "bold"),
                 bg="#ffffff", fg="#37474f").grid(row=0, column=0, sticky="w",
                                                  padx=12, pady=(8, 0))
        if reading:
            colour = "#90a4ae" if is_stale(reading) else reading.color_hex
            value = self._fmt(reading.value_mgdl)
            tk.Label(card, text=f"{value} {reading.trend_arrow}",
                     font=("Segoe UI", 22, "bold"), bg="#ffffff", fg=colour).grid(
                row=1, column=0, sticky="w", padx=12, pady=(0, 8))
            extra = self._unit_label()
            if reading.is_high:
                extra += " · HIGH"
            elif reading.is_low:
                extra += " · LOW"
            if is_stale(reading):
                extra += " · stale"
            tk.Label(card, text=extra, font=("Segoe UI", 10), bg="#ffffff",
                     fg="#90a4ae").grid(row=1, column=1, sticky="w", padx=8)
        else:
            tk.Label(card, text="No recent reading", font=("Segoe UI", 11),
                     bg="#ffffff", fg="#90a4ae").grid(row=1, column=0, sticky="w",
                                                      padx=12, pady=(0, 8))
        if conn.sensor and conn.sensor.activation:
            tk.Label(card, text=conn.sensor.summary, font=("Segoe UI", 9),
                     bg="#ffffff", fg="#607d8b").grid(row=2, column=0, columnspan=2,
                                                      sticky="w", padx=12, pady=(0, 8))

    def _open_logbook(self) -> None:
        """Show recent high/low episodes from the logbook endpoint."""
        if not self.client or not self.current:
            return
        patient_id = self.current.patient_id
        win = tk.Toplevel(self)
        win.title(f"Logbook · {self.current.full_name}")
        win.geometry("460x420")
        tree = ttk.Treeview(win, columns=("time", "event", "value"),
                            show="headings", height=16)
        for col, text, width in (("time", "When", 170), ("event", "Event", 120),
                                 ("value", "Glucose", 120)):
            tree.heading(col, text=text)
            tree.column(col, width=width, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=8)
        tree.insert("", "end", values=("Loading…", "", ""))

        def work() -> object:
            return self.client.get_logbook(patient_id)

        def done(tag: str, payload: object) -> None:
            tree.delete(*tree.get_children())
            if tag.endswith(":error"):
                tree.insert("", "end", values=(f"Error: {payload}", "", ""))
                return
            entries: List[LogbookEntry] = payload  # type: ignore[assignment]
            if not entries:
                tree.insert("", "end", values=("No recent events", "", ""))
                return
            for e in entries:
                when = e.timestamp.strftime("%Y-%m-%d %H:%M") if e.timestamp else "—"
                value = f"{self._fmt(e.reading.value_mgdl)} {self._unit_label()}"
                tree.insert("", "end", values=(when, e.label, value))

        self._run_async_cb(work, done)

    def _export_graph(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Save graph", defaultextension=".png",
            filetypes=[("PNG image", "*.png"), ("PDF", "*.pdf"), ("SVG", "*.svg")],
        )
        if not path:
            return
        try:
            self.figure.savefig(path, dpi=150, bbox_inches="tight")
            self.status_label.configure(text=f"Saved graph to {path}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Save failed", str(exc))

    def _export_csv(self) -> None:
        if not self.store.path.exists():
            messagebox.showinfo(
                "No history yet",
                "No readings have been recorded yet. Keep the app running to "
                "build up history, then export.",
            )
            return
        path = filedialog.asksaveasfilename(
            title="Export history CSV", defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
        )
        if not path:
            return
        try:
            shutil.copyfile(self.store.path, path)
            self.status_label.configure(text=f"Exported history to {path}")
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))

    def _run_async_cb(self, func: Callable[[], object],
                      callback: Callable[[str, object], None]) -> None:
        """Run ``func`` off-thread; deliver its result to ``callback`` on the
        main thread via the existing result queue."""
        tag = f"cb{id(callback)}"
        self._cb_registry = getattr(self, "_cb_registry", {})
        self._cb_registry[tag] = callback
        self._run_async(tag, func)

    # ------------------------------------------------------------------ #
    # Auto-refresh scheduling
    # ------------------------------------------------------------------ #

    def _reschedule(self) -> None:
        self._cancel_refresh()
        if self.auto_var.get() and self.client:
            self._refresh_job = self.after(self.refresh_seconds * 1000, self._auto_refresh_tick)

    def _auto_refresh_tick(self) -> None:
        self.refresh_data()
        self._reschedule()

    def _cancel_refresh(self) -> None:
        if self._refresh_job is not None:
            self.after_cancel(self._refresh_job)
            self._refresh_job = None

    # ------------------------------------------------------------------ #
    # Config + shutdown
    # ------------------------------------------------------------------ #

    def _persist_login(self) -> None:
        # save_credentials merges into the existing config (keeping prefs) and
        # uses the OS keyring for the password when available.
        save_credentials(
            self.email_var.get().strip(),
            self.region_var.get(),
            password=self.password_var.get(),
            remember=self.remember_var.get(),
        )

    def _on_close(self) -> None:
        self._cancel_refresh()
        self.destroy()


def run() -> None:
    app = LibreLinkUpApp()
    app.mainloop()
