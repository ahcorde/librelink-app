"""LibreLinkUp desktop client package."""

from .client import (
    LibreLinkUpClient,
    LibreLinkUpError,
    AuthenticationError,
    Connection,
    GlucoseReading,
    TREND_ARROWS,
)

__all__ = [
    "LibreLinkUpClient",
    "LibreLinkUpError",
    "AuthenticationError",
    "Connection",
    "GlucoseReading",
    "TREND_ARROWS",
]

__version__ = "1.0.0"
