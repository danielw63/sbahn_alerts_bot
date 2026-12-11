"""
mvg_client.py
-------------
Thin client around MVG's public (unofficial, undocumented) JSON API for
service messages/disruptions, the same one used by mvg.de.

Provides line filtering, expiry checking, stable alert keying, and
deterministic deduplication of duplicate MVG feed records.
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone
from typing import Any, Iterable

import requests

MESSAGES_URL = "https://www.mvg.de/api/bgw-pt/v3/messages"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; mvg-s3-discord-bot/2.0; +https://www.mvg.de)"
    ),
    "Accept": "application/json",
}

_WHITESPACE_RE = re.compile(r"\s+")


def fetch_messages(timeout: float = 10.0) -> list[dict[str, Any]]:
    """Fetch all current service messages from the MVG API."""
    resp = requests.get(MESSAGES_URL, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()

    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("messages", "results", "data"):
            if isinstance(data.get(key), list):
                return data[key]
    raise ValueError(f"Unexpected response shape from MVG API: {type(data)}")


def _line_labels(message: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    lines = message.get("lines") or message.get("line") or []
    if isinstance(lines, dict):
        lines = [lines]
    for line in lines:
        if isinstance(line, dict):
            label = line.get("label") or line.get("name") or line.get("line")
            if label:
                labels.append(str(label))
        elif isinstance(line, str):
            labels.append(line)
    return labels


def filter_by_line(
    messages: Iterable[dict[str, Any]], line: str
) -> list[dict[str, Any]]:
    """Keep only messages that reference the given line label (case-insensitive)."""
    target = line.strip().upper()
    return [m for m in messages if target in [l.upper() for l in _line_labels(m)]]


def message_title(message: dict[str, Any]) -> str:
    title = (message.get("title") or message.get("headline") or "").strip()
    return title or "(ohne Titel)"


def message_raw_description(message: dict[str, Any]) -> str:
    return str(
        message.get("description")
        or message.get("text")
        or message.get("details")
        or ""
    ).strip()


def message_type(message: dict[str, Any]) -> str:
    return str(message.get("type") or message.get("category") or "MELDUNG").upper()


def parse_timestamp(value: Any) -> float | None:
    """Parse an epoch (s or ms) or ISO-8601 string into UTC epoch seconds."""
    if value in (None, "", 0):
        return None
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value / 1000.0 if value > 10_000_000_000 else float(value)
        if isinstance(value, str):
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except (ValueError, OSError, OverflowError):
        return None
    return None


def is_expired(message: dict[str, Any], *, now: float | None = None) -> bool:
    """
    Whether a message's validity window has already passed.

    MVG's API often keeps a message listed for a while after its stated
    end time instead of removing it immediately. Filtering expired messages
    out here causes the reconciliation loop to delete their Discord message.

    A missing or unparseable end time is treated as "not expired" (i.e. an
    open-ended / until-further-notice message), never as a reason to delete
    something prematurely.
    """
    current_time = time.time() if now is None else now

    valid_to = message.get("validTo") or message.get("toTime")
    valid_to_ts = parse_timestamp(valid_to)
    if valid_to_ts is not None:
        return valid_to_ts < current_time

    # Fallback: if MVG omits top-level validTo but provides incidentDurations,
    # consider the alert expired only if every interval has a parseable end
    # time in the past.
    durations = message.get("incidentDurations")
    if isinstance(durations, list) and durations:
        end_timestamps: list[float] = []
        for interval in durations:
            if not isinstance(interval, dict):
                return False
            end_ts = parse_timestamp(interval.get("to") or interval.get("toTime"))
            if end_ts is None:
                return False
            end_timestamps.append(end_ts)
        return max(end_timestamps) < current_time

    return False


def _normalize_text(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value.strip()).lower()


def alert_key(message: dict[str, Any], line: str) -> str:
    """
    Build a stable 16-char hex identifier for an alert on a given line.

    Keying on (line, type, normalized title) instead of including validFrom,
    validTo, or description achieves two things:
      1. Duplicate MVG feed records with the same title and slightly different
         validFrom timestamps collapse into one alert.
      2. When MVG edits an active alert's description or extends its validTo,
         the key stays the same so we PATCH the existing Discord message
         in-place instead of deleting and re-notifying.
    """
    norm_line = line.strip().upper()
    msg_type = message_type(message)
    raw_title = (message.get("title") or message.get("headline") or "").strip()
    norm_title = _normalize_text(raw_title)

    if norm_title:
        fingerprint = f"{norm_line}|{msg_type}|title:{norm_title}"
    else:
        norm_desc = _normalize_text(message_raw_description(message))[:200]
        fingerprint = f"{norm_line}|{msg_type}|desc:{norm_desc}"

    return hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:16]


def _pick_timestamp(values: list[Any], *, pick_max: bool) -> Any:
    """Deterministically pick the earliest or latest timestamp from duplicates."""
    parsed: list[tuple[float, Any]] = []
    fallback: list[Any] = []
    for v in values:
        if v in (None, "", 0):
            continue
        ts = parse_timestamp(v)
        if ts is not None:
            parsed.append((ts, v))
        else:
            fallback.append(v)

    if parsed:
        chosen = max(parsed, key=lambda pair: pair[0]) if pick_max else min(parsed, key=lambda pair: pair[0])
        return chosen[1]
    if fallback:
        return sorted(fallback, key=str)[0]
    return None


def deduplicate_messages(
    messages: Iterable[dict[str, Any]], line: str
) -> list[tuple[str, dict[str, Any]]]:
    """
    Collapse duplicate MVG records that share the same alert_key into one
    deterministic normalized record per alert.

    Returns a list of (key, merged_message_dict) tuples sorted deterministically
    so repeated runs never produce spurious edits due to API ordering changes.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for msg in messages:
        key = alert_key(msg, line)
        grouped.setdefault(key, []).append(msg)

    merged: list[tuple[str, dict[str, Any]]] = []
    for key, group in grouped.items():
        titles = [message_title(m) for m in group]
        descriptions = [message_raw_description(m) for m in group]
        valid_froms = [m.get("validFrom") or m.get("fromTime") for m in group]
        valid_tos = [m.get("validTo") or m.get("toTime") for m in group]

        # Deterministic selection: longest text wins, tie-broken lexicographically.
        best_title = max(titles, key=lambda t: (len(t), t))
        best_description = max(descriptions, key=lambda d: (len(d), d))
        best_valid_from = _pick_timestamp(valid_froms, pick_max=False)
        best_valid_to = _pick_timestamp(valid_tos, pick_max=True)

        merged.append(
            (
                key,
                {
                    "title": best_title,
                    "description": best_description,
                    "type": message_type(group[0]),
                    "validFrom": best_valid_from,
                    "validTo": best_valid_to,
                },
            )
        )

    merged.sort(key=lambda item: (parse_timestamp(item[1]["validFrom"]) or 0.0, item[0]))
    return merged
