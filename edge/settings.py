"""
settings.py — Persistent edge settings (fma21.env), editable from /admin
=========================================================================
Settings live in a small KEY=VALUE file the service itself can write:

    $FMA21_SETTINGS_FILE                  if set explicitly
    $STATE_DIRECTORY/fma21.env            under systemd (StateDirectory=fma21
                                          → /var/lib/fma21, owned by the service user)
    edge/fma21.env                        otherwise (development; git-ignored)

Values in this file take precedence over environment variables, so what is
saved from /admin always wins after a restart. Environment variables
(e.g. from /etc/fma21.env via systemd EnvironmentFile=) act as defaults.
"""

from __future__ import annotations

import os
import re
import tempfile
from urllib.parse import urlsplit, urlunsplit

KEYS = (
    "FMA21_PISTE_ID",
    "FMA21_RELAY_URL",
    "FMA21_RELAY_TOKEN",
    "FMA21_SERIAL_PORT",
    "FMA21_UPLINK_ENABLED",
)

PISTE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
NO_SPACE_RE = re.compile(r"^\S*$")      # also rules out newlines (file injection)


def settings_path() -> str:
    explicit = os.environ.get("FMA21_SETTINGS_FILE")
    if explicit:
        return explicit
    state_dir = os.environ.get("STATE_DIRECTORY")
    if state_dir:
        return os.path.join(state_dir.split(":")[0], "fma21.env")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "fma21.env")


def load(path: str | None = None) -> dict:
    """Read KEY=VALUE lines; comments, blanks and malformed lines are skipped."""
    path = path or settings_path()
    values: dict = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                values[key.strip()] = val
    except FileNotFoundError:
        pass
    return values


def save(values: dict, path: str | None = None) -> str:
    """Merge `values` into the file atomically (mode 600). Returns the path."""
    path = path or settings_path()
    merged = load(path)
    merged.update({k: str(v) for k, v in values.items()})

    lines = ["# FMA21 edge settings — written by the /admin page.",
             "# Same format as fma21.env.example; may also be edited by hand.", ""]
    lines += [f"{k}={merged[k]}" for k in KEYS if k in merged]
    lines += [f"{k}={v}" for k, v in merged.items() if k not in KEYS]

    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".fma21.env.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def writable(path: str | None = None) -> bool:
    path = path or settings_path()
    if os.path.exists(path):
        return os.access(path, os.W_OK)
    directory = os.path.dirname(os.path.abspath(path))
    while not os.path.isdir(directory):
        directory = os.path.dirname(directory)
    return os.access(directory, os.W_OK)


def normalize_relay_url(url: str) -> str:
    """
    Accept what people copy from the Render dashboard:
        https://fma21-relay.onrender.com   → wss://fma21-relay.onrender.com/ingest
        fma21-relay.onrender.com           → wss://fma21-relay.onrender.com/ingest
        http://192.168.1.10:8000           → ws://192.168.1.10:8000/ingest
    A trailing piste id is not expected: it is added from FMA21_PISTE_ID.
    """
    url = url.strip()
    if not url:
        return ""
    if "://" not in url:
        url = "wss://" + url
    parts = urlsplit(url)
    scheme = {"https": "wss", "http": "ws"}.get(parts.scheme, parts.scheme)
    path = parts.path.rstrip("/") or "/ingest"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def validate(form: dict, current: dict) -> tuple[dict, dict]:
    """
    Validate a settings form from /admin.
    form:    {"piste_id", "relay_url", "relay_token", "serial_port", "uplink_enabled"}
             relay_token empty/missing = keep the current token
    current: currently effective values keyed by KEYS
    Returns (values keyed by KEYS, errors keyed by form field).
    """
    errors: dict = {}
    values: dict = {}

    piste = str(form.get("piste_id", "")).strip()
    if not PISTE_ID_RE.match(piste):
        errors["piste_id"] = "1–32 characters: Latin letters, digits, - or _"
    values["FMA21_PISTE_ID"] = piste

    try:
        url = normalize_relay_url(str(form.get("relay_url", "")))
    except ValueError:
        url = None
    if url is None or (url and (urlsplit(url).scheme not in ("ws", "wss")
                                or not urlsplit(url).netloc
                                or not NO_SPACE_RE.match(url))):
        errors["relay_url"] = "Expected the relay address, e.g. https://fma21-relay.onrender.com"
        url = url or ""
    values["FMA21_RELAY_URL"] = url

    token = str(form.get("relay_token") or "").strip()
    if token:
        if not NO_SPACE_RE.match(token) or len(token) > 256:
            errors["relay_token"] = "No spaces, at most 256 characters"
    else:
        token = current.get("FMA21_RELAY_TOKEN", "")
        # Never hand the stored token to a different host: whoever can open
        # /admin could otherwise point the Pi at their own server and read it
        old_host = urlsplit(current.get("FMA21_RELAY_URL", "")).netloc
        new_host = urlsplit(url).netloc
        if token and new_host and new_host != old_host:
            errors["relay_token"] = "Relay address changed: enter the token for the new relay"
    values["FMA21_RELAY_TOKEN"] = token

    port = str(form.get("serial_port", "")).strip()
    if not port or not NO_SPACE_RE.match(port):
        errors["serial_port"] = "Device path without spaces, e.g. /dev/ttyACM0"
    values["FMA21_SERIAL_PORT"] = port

    values["FMA21_UPLINK_ENABLED"] = "1" if form.get("uplink_enabled", True) else "0"
    return values, errors
