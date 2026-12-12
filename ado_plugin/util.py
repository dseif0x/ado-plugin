"""Small helpers shared by the tools and the plugin watchers."""
from __future__ import annotations

import datetime as dt
import hashlib

MAX_KEY = 200  # the hub's dedupe_key limit


def dedupe_key(prefix: str, value: str) -> str:
    """A dedupe_key within the hub's 200 characters (long ones hashed)."""
    k = prefix + value
    if len(k) <= MAX_KEY:
        return k
    return prefix + "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def trim(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def rfc3339(value: str) -> str:
    """Normalise an Azure DevOps timestamp (already ISO-8601, usually ...Z, often
    with fractional seconds) to RFC 3339. Returns it unchanged if it can't be
    parsed."""
    if not value:
        return ""
    try:
        d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    """The current UTC time as an ISO-8601 instant (what the watchers store as a
    cursor and send as a `minTime`/WIQL date bound)."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
