"""Shared local config for the LibreLinkUp desktop app and panel widget.

Stores the last-used email, region, preferences, and (optionally) the password
in ``~/.librelinkup_desktop.json``.

Passwords are stored in the OS keyring (via the ``keyring`` package) when it is
available — the recommended, encrypted option. If ``keyring`` is not installed
the password falls back to a base64-obfuscated value in the JSON file, which is
NOT encryption; it just avoids storing it in plain sight.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Dict

try:  # keyring is optional; degrade gracefully if it's missing or has no backend
    import keyring
    import keyring.errors

    def _keyring_ok() -> bool:
        try:
            from keyring.backends.fail import Keyring as _Fail
            return not isinstance(keyring.get_keyring(), _Fail)
        except Exception:  # noqa: BLE001
            return False
except Exception:  # noqa: BLE001 - ImportError or backend probe failure
    keyring = None  # type: ignore[assignment]

    def _keyring_ok() -> bool:
        return False


CONFIG_PATH = Path.home() / ".librelinkup_desktop.json"
_KEYRING_SERVICE = "librelinkup"


def load_config() -> Dict[str, Any]:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_config(cfg: Dict[str, Any]) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    except OSError:
        pass


def obfuscate(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def deobfuscate(text: str) -> str:
    try:
        return base64.b64decode(text.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""


# --------------------------------------------------------------------------- #
# Password storage (keyring preferred, obfuscated file fallback)
# --------------------------------------------------------------------------- #

def _keyring_set(email: str, password: str) -> bool:
    if not email or not _keyring_ok():
        return False
    try:
        keyring.set_password(_KEYRING_SERVICE, email, password)
        return True
    except Exception:  # noqa: BLE001
        return False


def _keyring_get(email: str) -> str:
    if not email or not _keyring_ok():
        return ""
    try:
        return keyring.get_password(_KEYRING_SERVICE, email) or ""
    except Exception:  # noqa: BLE001
        return ""


def _keyring_delete(email: str) -> None:
    if not email or not _keyring_ok():
        return
    try:
        keyring.delete_password(_KEYRING_SERVICE, email)
    except Exception:  # noqa: BLE001 - not stored / no backend
        pass


def keyring_available() -> bool:
    """True if passwords will be stored in the OS keyring."""
    return _keyring_ok()


# --------------------------------------------------------------------------- #
# Credentials
# --------------------------------------------------------------------------- #

def load_credentials() -> Dict[str, str]:
    """Return {email, password, region} from config (password may be empty)."""
    cfg = load_config()
    email = cfg.get("email", "")
    if cfg.get("password_in_keyring"):
        password = _keyring_get(email)
    else:
        password = deobfuscate(cfg.get("password", ""))
    return {"email": email, "password": password, "region": cfg.get("region", "Auto")}


def save_credentials(
    email: str, region: str, password: str = "", remember: bool = False
) -> None:
    cfg = load_config()
    email = email.strip()
    cfg["email"] = email
    cfg["region"] = region

    # Clear any previously stored secret in both locations first.
    cfg.pop("password", None)
    cfg.pop("password_in_keyring", None)

    if remember and password:
        if _keyring_set(email, password):
            cfg["password_in_keyring"] = True
        else:
            cfg["password"] = obfuscate(password)
    else:
        _keyring_delete(email)

    save_config(cfg)


# --------------------------------------------------------------------------- #
# Preferences (refresh interval, display unit, …)
# --------------------------------------------------------------------------- #

def get_pref(key: str, default: Any = None) -> Any:
    return load_config().get(key, default)


def set_pref(key: str, value: Any) -> None:
    cfg = load_config()
    if value is None:
        cfg.pop(key, None)
    else:
        cfg[key] = value
    save_config(cfg)
