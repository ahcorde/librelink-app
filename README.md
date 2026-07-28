# LibreLinkUp Desktop

A small Python desktop app (Tkinter) that logs into **LibreLinkUp** and shows the
current glucose reading and a live-updating history graph for the people you
follow with a FreeStyle Libre CGM.

![screenshot](docs/screenshot.png)

## Features

- Sign in with your LibreLinkUp / LibreView follower account
- Automatic **region redirect** (EU, US, etc.) — just pick `Auto`
- Big current-reading display with **trend arrow** and in-range colour coding
- **Rate of change** — the change since the last reading and a **15-minute
  projection** next to the value
- **History graph** (matplotlib) with a shaded target range and the account's
  configured **high/low alarm thresholds** drawn on top
- **Selectable time window** — 3h / 6h / 12h from the live API, and 24h / 7d /
  30d from the locally recorded history
- **Stats strip**: average, **Time-in-Range**, estimated A1C (**GMI**), and
  glucose **variability (CV)** over the visible window
- **AGP report tab** — a clinical-style **Ambulatory Glucose Profile** built from
  the recorded history: the five-band **Time-in-Ranges** stack (very low / low /
  in range / high / very high), a percentile "typical day" chart (median +
  25–75% IQR + 5–95% bands), plus **tight-range (70–140)**, **sensor-active %**,
  and **low/high episode** counts over a selectable 7 / 14 / 30 / 90-day period.
  Save the whole report as an image/PDF
- **Sensor countdown** — how many days are left before the sensor expires
- **Stale-data detection** — greys out the value and shows "no signal" when the
  last reading is more than a few minutes old (sensor out of range)
- **Desktop alerts** on high / low / urgent-low (via `notify-send`)
- **mg/dL ↔ mmol/L toggle** (or follow the account's own unit)
- **Logbook** view of recent high/low episodes
- **All-followers overview** — a card per person with their current reading
- Switch between multiple followed people
- **Auto-refresh** on a configurable interval (30 s – 10 min)
- **Export** the graph as an image or the recorded history as CSV
- Optional "remember password" — stored in the **OS keyring** when available,
  otherwise obfuscated in `~/.librelinkup_desktop.json`
- Readings are logged automatically to `~/.librelinkup_history.csv` so the
  long-range views fill up while the app runs

## Requirements

- Python 3.9+
- `tkinter` (bundled with most Python installs; on Debian/Ubuntu:
  `sudo apt install python3-tk`)
- The Python packages in `requirements.txt`

## Install

```bash
pip install -r requirements.txt
```

## Run

```bash
python main.py
```

Enter the email and password of a **LibreLinkUp** account that is already
following someone. Leave the region on `Auto` unless sign-in fails, in which
case pick your data region (e.g. `eu`, `us`).

> **First-time tip:** if login succeeds but no token is returned, open the
> official LibreLinkUp mobile app once and accept the latest terms of use, then
> try again.

## GNOME panel widget

Prefer a glance in the top panel instead of a full window? There's an
**app-indicator widget** that shows the current value + trend arrow with a
colour-coded dot (green in range, amber high, red low/critical):

![widget](docs/widget.png)

Run it:

```bash
python widget.py
```

The first launch shows a small sign-in dialog (reusing any credentials saved by
the dashboard). Click the indicator for a menu with the reading details (with
the **change since last reading**), a **Time-in-Range / average / GMI** summary,
the **sensor countdown**, **Recent events** (logbook), a person switcher showing
each person's current value, plus **Units**, **Refresh interval**, **Refresh
now**, **Open full dashboard…**, and **Sign out**. It shows a `?` and "no
signal" when readings go stale, highlights the icon (attention state) and fires
a desktop alert when out of range, and refreshes on its own.

Start it automatically at login:

```bash
./install-widget.sh
```

This writes a `~/.config/autostart/librelinkup-widget.desktop` entry and starts
the widget immediately. Remove it with
`rm ~/.config/autostart/librelinkup-widget.desktop`.

**Requirements:** PyGObject + an app-indicator library, both usually present on
GNOME:

```bash
sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1
```

Desktop high/low **alerts** use `notify-send`, which is part of `libnotify` and
already installed on most desktops. If alerts don't appear, install it (it is
optional — the apps run fine without it):

```bash
sudo apt install libnotify-bin
```

- **GNOME Flashback** (your session) and most desktops show it in the panel out
  of the box.
- On **standard GNOME Shell**, enable the *"AppIndicator and KStatusNotifier
  Support"* extension (from Extension Manager) so the indicator appears.

## Record readings to a file

To log readings to a CSV instead of (or alongside) the GUI, use the recorder:

```bash
python record.py                 # one snapshot -> glucose_log.csv
python record.py -o me.csv       # choose the output file
python record.py --history       # also backfill the recent history graph
python record.py --watch         # keep recording every minute (Ctrl-C to stop)
python record.py --watch --interval 300   # ...every 5 minutes
```

It reuses the credentials saved by the dashboard (prompting if none are stored)
and de-duplicates rows by patient + sensor timestamp, so it is safe to run
repeatedly or on a schedule. Columns: `recorded_at, patient_id, patient_name,
reading_timestamp, value_mgdl, value, unit, trend, trend_label, color, is_high,
is_low`.

The recorder shares its CSV format with the GUIs, which log to
`~/.librelinkup_history.csv` as they run. Point the recorder at that same file
(`python record.py -o ~/.librelinkup_history.csv --watch`) to pool all readings
into one long-term history that the dashboard's 7d / 30d views can read.

## How it works

The app talks to the private JSON API used by the LibreLinkUp Android app:

| Step | Endpoint |
|------|----------|
| Log in | `POST /llu/auth/login` |
| List followed people | `GET /llu/connections` |
| Glucose + history | `GET /llu/connections/{patientId}/graph` |
| Recent events (logbook) | `GET /llu/connections/{patientId}/logbook` |

Requests send the app's `product`/`version` headers, a `Bearer` token, and an
`Account-Id` header (the SHA-256 of your user id, required by the API since
2024). See `librelink/client.py` for the details.

## Project layout

```
main.py                 # dashboard entry point
widget.py               # panel widget entry point
record.py               # log readings to a CSV file
diagnose.py             # connection troubleshooting tool
install-widget.sh       # install the widget as a login autostart
librelink/
  __init__.py
  client.py             # LibreLinkUp API client + derived metrics (no GUI deps)
  analytics.py          # clinical CGM analytics: Time-in-Ranges, AGP, events (no GUI deps)
  config.py             # shared credential/config storage (keyring + prefs)
  store.py              # local CSV history store (24h/7d/30d views)
  notify.py             # desktop alarm notifications (notify-send)
  gui.py                # Tkinter dashboard + matplotlib graph
  indicator.py          # GNOME app-indicator panel widget (GTK)
requirements.txt
```

The `LibreLinkUpClient` in `client.py` has no GUI dependencies, so you can reuse
it in scripts:

```python
from librelink.client import LibreLinkUpClient

client = LibreLinkUpClient("me@example.com", "password", region="Auto")
client.authenticate()
for conn in client.get_connections():
    latest, history = client.get_graph(conn.patient_id)
    print(conn.full_name, latest.display_value, latest.unit_label, latest.trend_label)
```

## Troubleshooting

If sign-in works but you get **"could not load connections"**, run the
diagnostic tool to see exactly what the server says:

```bash
python diagnose.py
```

It prints the raw responses (secrets redacted) and the numeric server status.
Common causes:

| Symptom | Cause & fix |
|---------|-------------|
| `server status 4` / a "step" message | Open the official LibreLinkUp mobile app and **accept the latest terms of use / privacy policy**, then retry. |
| Login OK, **0 connections** (no error) | This account isn't following anyone yet. The Libre user must invite you in their app and you must accept, with an **active sensor**. |
| `HTTP 429` / rate limited | Too many requests. Wait a minute and retry; avoid restarting repeatedly. |
| `server status 920` (HTTP 403, `minimumVersion`) | The `version` header is below Abbott's current minimum. The client auto-bumps and retries; if it persists, set `APP_VERSION` in `librelink/client.py` to the reported version. |
| Non-JSON / Cloudflare body | Transient block — wait and retry. |

## Disclaimer

This project is **not affiliated with or endorsed by Abbott**. It uses an
unofficial, community-reverse-engineered API that can change or break at any
time. It is intended for personal use with an account you own. **Do not use it
for medical decisions** — always rely on the official app/reader and consult a
professional.
