"""Desktop notifications for glucose alarms.

Uses ``notify-send`` (present on GNOME and most Linux desktops via
``libnotify``). If it is not available the notifier degrades silently — no
notifications and no errors — so the rest of the app is unaffected.
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Dict, Optional

from .client import GlucoseReading, URGENT_LOW_MGDL

_NOTIFY_SEND = shutil.which("notify-send")


def available() -> bool:
    """True if desktop notifications can be sent on this system."""
    return _NOTIFY_SEND is not None


def notify(title: str, body: str = "", urgency: str = "normal") -> None:
    """Fire a desktop notification. Silently no-ops if notify-send is missing.

    ``urgency`` is one of ``low`` / ``normal`` / ``critical``; critical
    notifications stay on screen until dismissed on most desktops.
    """
    if not _NOTIFY_SEND:
        return
    try:
        subprocess.Popen(
            [_NOTIFY_SEND, "-a", "LibreLinkUp", "-u", urgency, title, body]
        )
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Alarm state machine
# --------------------------------------------------------------------------- #

def _state_of(reading: GlucoseReading) -> str:
    """Classify a reading into an alarm state."""
    if reading.value_mgdl and reading.value_mgdl <= URGENT_LOW_MGDL:
        return "urgent_low"
    if reading.is_low:
        return "low"
    if reading.is_high:
        return "high"
    return "in_range"


_TITLES = {
    "urgent_low": "⚠ Urgent LOW glucose",
    "low": "LOW glucose",
    "high": "HIGH glucose",
}
_URGENCY = {"urgent_low": "critical", "low": "critical", "high": "normal"}


class AlarmNotifier:
    """Edge-triggered glucose alarm notifier.

    Only notifies when a patient's state *changes* into an out-of-range state,
    so a value that stays high does not re-notify on every refresh. State is
    tracked per patient id, so switching between followed people is handled
    independently.
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._state: Dict[str, str] = {}

    def reset(self, patient_id: Optional[str] = None) -> None:
        """Forget remembered state (all patients, or just one)."""
        if patient_id is None:
            self._state.clear()
        else:
            self._state.pop(patient_id, None)

    def evaluate(
        self, patient_id: str, name: str, reading: Optional[GlucoseReading]
    ) -> Optional[str]:
        """Notify if ``reading`` crosses into a new out-of-range state.

        Returns the new state string when a notification is sent, else None.
        """
        if not self.enabled or reading is None:
            return None
        state = _state_of(reading)
        previous = self._state.get(patient_id)
        self._state[patient_id] = state
        if state == previous or state == "in_range":
            return None
        title = f"{_TITLES[state]} — {name}"
        body = f"{reading.display_value} {reading.unit_label}  {reading.trend_arrow}"
        notify(title, body, _URGENCY.get(state, "normal"))
        return state
