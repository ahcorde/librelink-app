"""
Client for the (unofficial) LibreLinkUp API.

LibreLinkUp is Abbott's companion service that lets you follow another person's
FreeStyle Libre continuous glucose monitor (CGM). This module wraps the private
JSON API used by the LibreLinkUp Android app.

There is no official/public API. The endpoints and headers below were reverse
engineered by the community and can change without notice. Use responsibly and
only with an account you own.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import requests

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

# The mobile app sends a fixed product/version pair. If Abbott bumps the minimum
# supported version, login starts failing with HTTP 400/429 and this needs a
# bump to match a current app release.
APP_PRODUCT = "llu.android"
# Abbott enforces a minimum app version on some endpoints (e.g. /llu/connections
# rejects older versions with status 920 + HTTP 403). Keep this at/above the
# current minimum; the client also auto-bumps it when the server reports one.
APP_VERSION = "4.16.0"

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)

# LibreView regional data centres. Login against the default host first; it will
# reply with a `redirect` to the correct region, which we then remember.
DEFAULT_HOST = "https://api.libreview.io"
REGION_HOST_TEMPLATE = "https://api-{region}.libreview.io"

# Known selectable regions (used by the GUI dropdown). "Auto" lets the server
# redirect us to the right one.
REGIONS = [
    "Auto",
    "eu",
    "eu2",
    "us",
    "de",
    "fr",
    "jp",
    "ap",
    "au",
    "ca",
    "la",
    "ru",
]

# TrendArrow enum returned by the API -> (label, unicode arrow).
TREND_ARROWS: Dict[int, tuple[str, str]] = {
    0: ("Unknown", "?"),
    1: ("Falling fast", "↓"),   # ↓
    2: ("Falling", "↘"),        # ↘
    3: ("Stable", "→"),         # →
    4: ("Rising", "↗"),         # ↗
    5: ("Rising fast", "↑"),    # ↑
}

# MeasurementColor enum -> hex colour used for the reading display.
MEASUREMENT_COLORS: Dict[int, str] = {
    1: "#2e7d32",  # in target range (green)
    2: "#f9a825",  # borderline (amber)
    3: "#ef6c00",  # out of range (orange)
    4: "#c62828",  # far out of range (red)
}

# mg/dL per mmol/L, for converting between the two glucose units.
MGDL_PER_MMOL = 18.0182

# FreeStyle Libre sensors run for a fixed number of days (Libre 2: 14). Used to
# show a "days remaining" countdown from the sensor's activation timestamp.
SENSOR_LIFE_DAYS = 14

# LibreLinkUp publishes a new reading roughly once a minute. If the most recent
# reading is older than this, the sensor is probably out of range / the signal
# was lost, and the displayed value should be treated as stale.
STALE_MINUTES = 6.0

# Standard "urgent low" glucose threshold (mg/dL) used for the loudest alarm.
URGENT_LOW_MGDL = 55.0


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #

class LibreLinkUpError(Exception):
    """Base error for any LibreLinkUp problem."""


class AuthenticationError(LibreLinkUpError):
    """Raised when login fails (bad credentials, T&C not accepted, etc.)."""


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #

def _parse_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Parse an API timestamp such as '7/7/2026 3:45:12 PM'."""
    if not value:
        return None
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _epoch_to_dt(value: Any) -> Optional[datetime]:
    """Parse a Unix epoch into a local datetime, tolerating seconds or ms."""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts > 1e11:  # value is in milliseconds (any real seconds epoch is < 1e11)
        ts /= 1000.0
    try:
        return datetime.fromtimestamp(ts)
    except (OSError, OverflowError, ValueError):
        return None


@dataclass
class GlucoseReading:
    """A single glucose measurement."""

    timestamp: Optional[datetime]
    value_mgdl: float
    value: float                 # value in the user's configured units
    is_mgdl: bool                # True: mg/dL, False: mmol/L
    trend: int = 0               # TrendArrow enum (0-5)
    color: int = 0               # MeasurementColor enum
    is_high: bool = False
    is_low: bool = False

    @classmethod
    def from_measurement(cls, m: Dict[str, Any]) -> "GlucoseReading":
        return cls(
            timestamp=_parse_timestamp(m.get("Timestamp")),
            value_mgdl=float(m.get("ValueInMgPerDl", 0) or 0),
            value=float(m.get("Value", 0) or 0),
            is_mgdl=int(m.get("GlucoseUnits", 1)) == 1,
            trend=int(m.get("TrendArrow", 0) or 0),
            color=int(m.get("MeasurementColor", 0) or 0),
            is_high=bool(m.get("isHigh", False)),
            is_low=bool(m.get("isLow", False)),
        )

    @property
    def unit_label(self) -> str:
        return "mg/dL" if self.is_mgdl else "mmol/L"

    @property
    def display_value(self) -> str:
        if self.is_mgdl:
            return f"{self.value_mgdl:.0f}"
        return f"{self.value:.1f}"

    @property
    def trend_label(self) -> str:
        return TREND_ARROWS.get(self.trend, TREND_ARROWS[0])[0]

    @property
    def trend_arrow(self) -> str:
        return TREND_ARROWS.get(self.trend, TREND_ARROWS[0])[1]

    @property
    def color_hex(self) -> str:
        return MEASUREMENT_COLORS.get(self.color, "#455a64")


@dataclass
class SensorInfo:
    """Active sensor metadata (serial number + activation time)."""

    serial: Optional[str] = None
    activation: Optional[datetime] = None
    life_days: int = SENSOR_LIFE_DAYS

    @classmethod
    def from_json(cls, s: Optional[Dict[str, Any]]) -> Optional["SensorInfo"]:
        if not isinstance(s, dict):
            return None
        activation = _epoch_to_dt(s.get("a"))
        serial = s.get("sn") or s.get("serialNumber")
        if activation is None and not serial:
            return None
        return cls(serial=serial, activation=activation)

    @property
    def expires_at(self) -> Optional[datetime]:
        if self.activation is None:
            return None
        return self.activation + timedelta(days=self.life_days)

    @property
    def age_days(self) -> Optional[float]:
        if self.activation is None:
            return None
        return (datetime.now() - self.activation).total_seconds() / 86400.0

    @property
    def days_remaining(self) -> Optional[float]:
        expires = self.expires_at
        if expires is None:
            return None
        return (expires - datetime.now()).total_seconds() / 86400.0

    @property
    def summary(self) -> str:
        """One-line status, e.g. 'Sensor: day 6 of 14 · 8 days left'."""
        age = self.age_days
        remaining = self.days_remaining
        if age is None or remaining is None:
            return "Sensor: active" if self.serial else "Sensor: unknown"
        day_no = int(age) + 1
        if remaining <= 0:
            return f"Sensor: day {day_no} · replace now (expired)"
        if remaining < 1:
            return f"Sensor: day {day_no} of {self.life_days} · {int(remaining * 24)}h left"
        return (
            f"Sensor: day {day_no} of {self.life_days} · "
            f"{int(round(remaining))} days left"
        )


def _parse_alarm_rules(rules: Any) -> tuple[Optional[float], Optional[float]]:
    """Extract the user's configured (low, high) alarm thresholds in mg/dL from
    a connection's ``alarmRules`` block. Returns (None, None) if unavailable.

    These are the alarm levels the follower set, which are distinct from the
    ``targetLow``/``targetHigh`` range used for in-range colour coding.
    """
    if not isinstance(rules, dict):
        return None, None
    low = high = None
    low_rule = rules.get("l")
    if isinstance(low_rule, dict):
        low = _to_float(low_rule.get("th"))
    high_rule = rules.get("h")
    if isinstance(high_rule, dict):
        high = _to_float(high_rule.get("th"))
    return low, high


@dataclass
class Connection:
    """A person (patient) you are following."""

    patient_id: str
    first_name: str
    last_name: str
    latest: Optional[GlucoseReading] = None
    target_low: Optional[float] = None
    target_high: Optional[float] = None
    alarm_low: Optional[float] = None
    alarm_high: Optional[float] = None
    sensor: Optional[SensorInfo] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def full_name(self) -> str:
        name = f"{self.first_name} {self.last_name}".strip()
        return name or self.patient_id

    @classmethod
    def from_json(cls, c: Dict[str, Any]) -> "Connection":
        measurement = c.get("glucoseMeasurement")
        latest = GlucoseReading.from_measurement(measurement) if measurement else None
        alarm_low, alarm_high = _parse_alarm_rules(c.get("alarmRules"))
        return cls(
            patient_id=c.get("patientId") or c.get("id", ""),
            first_name=c.get("firstName", ""),
            last_name=c.get("lastName", ""),
            latest=latest,
            target_low=_to_float(c.get("targetLow")),
            target_high=_to_float(c.get("targetHigh")),
            alarm_low=alarm_low,
            alarm_high=alarm_high,
            sensor=SensorInfo.from_json(c.get("sensor")),
            raw=c,
        )


def _to_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class LogbookEntry:
    """A notable past event from the logbook (usually a high/low episode)."""

    reading: GlucoseReading
    type: int = 0  # measurement type reported by the API

    @property
    def timestamp(self) -> Optional[datetime]:
        return self.reading.timestamp

    @property
    def label(self) -> str:
        r = self.reading
        if r.value_mgdl and r.value_mgdl <= URGENT_LOW_MGDL:
            return "Urgent low"
        if r.is_low:
            return "Low"
        if r.is_high:
            return "High"
        return "Reading"


# --------------------------------------------------------------------------- #
# Derived metrics (pure helpers, reusable by any frontend)
# --------------------------------------------------------------------------- #

def rate_of_change(
    history: List["GlucoseReading"], window_minutes: float = 20.0
) -> Optional[float]:
    """Least-squares slope of recent glucose in **mg/dL per minute**.

    Uses points within ``window_minutes`` of the latest reading (falling back to
    the last two points). Returns None if there isn't enough data.
    """
    pts = [(r.timestamp, r.value_mgdl) for r in history
           if r.timestamp is not None and r.value_mgdl > 0]
    if len(pts) < 2:
        return None
    pts.sort(key=lambda p: p[0])
    latest_t = pts[-1][0]
    recent = [(t, v) for t, v in pts
              if (latest_t - t).total_seconds() <= window_minutes * 60]
    if len(recent) < 2:
        recent = pts[-2:]
    base = recent[0][0]
    xs = [(t - base).total_seconds() / 60.0 for t, _ in recent]
    ys = [v for _, v in recent]
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom


def projected_mgdl(
    latest: Optional["GlucoseReading"],
    rate: Optional[float],
    minutes: float = 15.0,
) -> Optional[float]:
    """Extrapolate the latest reading ``minutes`` ahead at ``rate`` mg/dL/min."""
    if latest is None or rate is None or latest.value_mgdl <= 0:
        return None
    return max(0.0, latest.value_mgdl + rate * minutes)


def recent_delta_mgdl(history: List["GlucoseReading"]) -> Optional[float]:
    """Change in mg/dL between the last two readings, or None."""
    pts = [r for r in history if r.value_mgdl > 0]
    if len(pts) < 2:
        return None
    return pts[-1].value_mgdl - pts[-2].value_mgdl


@dataclass
class GlucoseStats:
    """Summary statistics over a window of readings (all glucose in mg/dL)."""

    count: int
    average_mgdl: float
    min_mgdl: float
    max_mgdl: float
    gmi: float          # Glucose Management Indicator (estimated A1C), %
    cv: float           # coefficient of variation, %
    in_range_pct: float
    below_pct: float
    above_pct: float

    def average(self, is_mgdl: bool) -> float:
        return self.average_mgdl if is_mgdl else self.average_mgdl / MGDL_PER_MMOL


def compute_stats(
    history: List["GlucoseReading"],
    low_mgdl: float,
    high_mgdl: float,
) -> Optional[GlucoseStats]:
    """Compute average / time-in-range / GMI / variability over ``history``.

    Time-in-range is a simple point count (readings are ~evenly spaced, so this
    approximates the time-weighted figure the official app shows). ``low_mgdl``
    and ``high_mgdl`` bound the in-range band. Returns None if there is no data.
    """
    values = [r.value_mgdl for r in history if r.value_mgdl > 0]
    n = len(values)
    if n == 0:
        return None
    mean = sum(values) / n
    variance = sum((v - mean) ** 2 for v in values) / n
    std = variance ** 0.5
    below = sum(1 for v in values if v < low_mgdl)
    above = sum(1 for v in values if v > high_mgdl)
    in_range = n - below - above
    return GlucoseStats(
        count=n,
        average_mgdl=mean,
        min_mgdl=min(values),
        max_mgdl=max(values),
        # ADA/Bergenstal formula: estimated A1C from mean glucose.
        gmi=3.31 + 0.02392 * mean,
        cv=(std / mean * 100.0) if mean else 0.0,
        in_range_pct=in_range / n * 100.0,
        below_pct=below / n * 100.0,
        above_pct=above / n * 100.0,
    )


def reading_age_minutes(reading: Optional["GlucoseReading"]) -> Optional[float]:
    """Minutes since a reading's sensor timestamp, or None if unavailable."""
    if reading is None or reading.timestamp is None:
        return None
    return (datetime.now() - reading.timestamp).total_seconds() / 60.0


def is_stale(
    reading: Optional["GlucoseReading"], limit_minutes: float = STALE_MINUTES
) -> bool:
    """True if the reading is old enough to likely mean signal loss."""
    age = reading_age_minutes(reading)
    return age is not None and age > limit_minutes


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #

class LibreLinkUpClient:
    """
    Minimal client for LibreLinkUp.

    Typical usage::

        client = LibreLinkUpClient("me@example.com", "password")
        client.authenticate()
        connections = client.get_connections()
        reading, history = client.get_graph(connections[0].patient_id)
    """

    def __init__(
        self,
        email: str,
        password: str,
        region: Optional[str] = None,
        timeout: int = 20,
    ) -> None:
        self.email = email
        self.password = password
        # region None or "Auto" -> start at the default host and follow redirect.
        self.region = None if not region or region.lower() == "auto" else region
        self.timeout = timeout

        # Sent as the `version` header; may be auto-bumped if the server reports
        # a higher minimum version (status 920).
        self.version = APP_VERSION

        self.token: Optional[str] = None
        self.account_id: Optional[str] = None
        self.user_id: Optional[str] = None

        # Populated with the raw payload of the most recent request, for
        # troubleshooting (see diagnose.py).
        self.last_response: Optional[Dict[str, Any]] = None
        self.last_status_code: Optional[int] = None

        self._session = requests.Session()

    # -- internal helpers --------------------------------------------------- #

    @property
    def _host(self) -> str:
        if self.region:
            return REGION_HOST_TEMPLATE.format(region=self.region)
        return DEFAULT_HOST

    def _headers(self) -> Dict[str, str]:
        headers = {
            "accept-encoding": "gzip",
            "cache-control": "no-cache",
            "connection": "Keep-Alive",
            "content-type": "application/json",
            "product": APP_PRODUCT,
            "version": self.version,
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.account_id:
            # Required since early 2024: SHA-256 hex of the account/user id.
            headers["Account-Id"] = self.account_id
        return headers

    def _request(
        self, method: str, path: str, _allow_version_retry: bool = True, **kwargs: Any
    ) -> Dict[str, Any]:
        url = f"{self._host}{path}"
        try:
            resp = self._session.request(
                method,
                url,
                headers=self._headers(),
                timeout=self.timeout,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise LibreLinkUpError(f"Network error contacting LibreLinkUp: {exc}") from exc

        self.last_status_code = resp.status_code

        if resp.status_code == 401:
            raise AuthenticationError("Session expired or unauthorized (HTTP 401).")
        if resp.status_code == 429:
            raise LibreLinkUpError("Rate limited by LibreLinkUp (HTTP 429). Try again later.")
        if resp.status_code >= 500:
            raise LibreLinkUpError(f"LibreLinkUp server error (HTTP {resp.status_code}).")

        try:
            payload = resp.json()
        except ValueError as exc:
            snippet = (resp.text or "").strip()[:200]
            raise LibreLinkUpError(
                f"Unexpected non-JSON response (HTTP {resp.status_code}). "
                f"This often means Cloudflare blocked the request. Body: {snippet!r}"
            ) from exc

        self.last_response = payload

        # Status 920 (HTTP 403) means our `version` header is below Abbott's
        # current minimum. The response tells us the required version, so bump
        # it and retry the request once.
        if (
            _allow_version_retry
            and isinstance(payload, dict)
            and payload.get("status") == 920
        ):
            data = payload.get("data")
            required = data.get("minimumVersion") if isinstance(data, dict) else None
            if required and required != self.version:
                self.version = required
                return self._request(
                    method, path, _allow_version_retry=False, **kwargs
                )

        return payload

    # -- public API --------------------------------------------------------- #

    def authenticate(self) -> None:
        """
        Log in and store the bearer token + account id.

        Handles the region redirect automatically when region is Auto.
        """
        payload = self._login_once()

        # The server may tell us to talk to a different regional host.
        data = payload.get("data", {})
        if isinstance(data, dict) and data.get("redirect"):
            region = data.get("region")
            if not region:
                raise AuthenticationError("Server requested a redirect but gave no region.")
            self.region = region
            payload = self._login_once()
            data = payload.get("data", {})

        status = payload.get("status")
        if status != 0 or not isinstance(data, dict):
            raise AuthenticationError(self._error_message(payload, default="Login failed."))

        auth_ticket = data.get("authTicket") or {}
        token = auth_ticket.get("token")
        if not token:
            # Common cause: the account must accept updated terms in the app first.
            raise AuthenticationError(
                self._error_message(
                    payload,
                    default=(
                        "No auth token returned. You may need to open the LibreLinkUp "
                        "app once and accept the latest terms of use."
                    ),
                )
            )

        self.token = token
        user = data.get("user") or {}
        self.user_id = user.get("id")
        if self.user_id:
            self.account_id = hashlib.sha256(self.user_id.encode("utf-8")).hexdigest()

    def _login_once(self) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/llu/auth/login",
            json={"email": self.email, "password": self.password},
        )

    def get_connections(self) -> List[Connection]:
        """Return the list of people (patients) this account follows."""
        self._ensure_authenticated()
        payload = self._request("GET", "/llu/connections")
        if payload.get("status") != 0:
            raise LibreLinkUpError(self._error_message(payload, default="Could not load connections."))
        data = payload.get("data") or []
        return [Connection.from_json(c) for c in data]

    def get_graph(self, patient_id: str) -> tuple[Optional[GlucoseReading], List[GlucoseReading]]:
        """
        Fetch the latest reading and the recent history graph for a patient.

        Returns a tuple ``(latest_reading, history)`` where ``history`` is a list
        of :class:`GlucoseReading` ordered oldest -> newest.
        """
        self._ensure_authenticated()
        payload = self._request("GET", f"/llu/connections/{patient_id}/graph")
        if payload.get("status") != 0:
            raise LibreLinkUpError(self._error_message(payload, default="Could not load glucose data."))

        data = payload.get("data") or {}
        connection = data.get("connection") or {}
        measurement = connection.get("glucoseMeasurement")
        latest = GlucoseReading.from_measurement(measurement) if measurement else None

        history = [
            GlucoseReading.from_measurement(point)
            for point in data.get("graphData") or []
        ]
        history.sort(key=lambda r: r.timestamp or datetime.min)
        return latest, history

    def get_logbook(self, patient_id: str) -> List[LogbookEntry]:
        """Fetch the recent logbook (past high/low episodes and scans).

        Returns entries newest-first. The logbook typically spans the last ~14
        days and mostly contains notable events rather than every reading.
        """
        self._ensure_authenticated()
        payload = self._request("GET", f"/llu/connections/{patient_id}/logbook")
        if payload.get("status") != 0:
            raise LibreLinkUpError(self._error_message(payload, default="Could not load logbook."))
        entries: List[LogbookEntry] = []
        for item in payload.get("data") or []:
            if not isinstance(item, dict):
                continue
            entries.append(
                LogbookEntry(
                    reading=GlucoseReading.from_measurement(item),
                    type=int(item.get("type", 0) or 0),
                )
            )
        entries.sort(key=lambda e: e.timestamp or datetime.min, reverse=True)
        return entries

    def logout(self) -> None:
        self.token = None
        self.account_id = None
        self.user_id = None

    # -- misc --------------------------------------------------------------- #

    def _ensure_authenticated(self) -> None:
        if not self.token:
            raise AuthenticationError("Not authenticated. Call authenticate() first.")

    @staticmethod
    def _error_message(payload: Dict[str, Any], default: str) -> str:
        status = payload.get("status")
        msg: Optional[str] = None

        data = payload.get("data")
        if isinstance(data, dict):
            msg = data.get("message") or data.get("error")
            # Login/consent flows return a "step" the user must complete in the
            # official app (accept terms of use, privacy policy, etc.).
            step = data.get("step")
            if not msg and isinstance(step, dict):
                step_type = step.get("type") or "an update"
                msg = (
                    f"The account must complete '{step_type}' in the official "
                    "LibreLinkUp app first (e.g. accept the latest terms)."
                )
        if not msg:
            msg = payload.get("message") or payload.get("error")

        text = str(msg) if msg else default
        if status not in (None, 0):
            text = f"{text} (server status {status})"
        return text
