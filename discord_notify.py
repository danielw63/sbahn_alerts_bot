"""
discord_notify.py
------------------
Formats MVG alerts as Discord embeds and manages them via the Discord
REST API using a Bot token (stateless — no local state file required).

Each alert embed carries its stable alert key in the footer:
    Quelle: mvg.de • S3 • #<16-hex-key>

On every run, main.py reads the bot's existing messages directly from the
Discord channel, then reconciles them against active MVG alerts:
  - new alert      -> POST   /channels/{id}/messages
  - updated alert  -> PATCH  /channels/{id}/messages/{msg_id}
  - expired alert  -> DELETE /channels/{id}/messages/{msg_id}
  - duplicate msg  -> DELETE /channels/{id}/messages/{msg_id}
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import requests

from segments import SEVERITY_COLOR, SEVERITY_EMOJI, SEVERITY_LABELS, Severity

DISCORD_API_BASE = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com/mvg-s3-alerts, 2.0)"
BERLIN_TZ = ZoneInfo("Europe/Berlin")


def _fmt_timestamp(value: Any) -> str | None:
    """
    Best-effort formatting of a timestamp field (ms/s epoch or ISO string).

    MVG's API returns epoch seconds/milliseconds in UTC. We explicitly
    convert to Europe/Berlin (rather than relying on the runner's local
    timezone, which on GitHub Actions is UTC).
    """
    if value in (None, "", 0):
        return None
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            seconds = value / 1000 if value > 10_000_000_000 else value
            dt = datetime.fromtimestamp(seconds, tz=timezone.utc).astimezone(BERLIN_TZ)
            return dt.strftime("%Y-%m-%d %H:%M %Z")
        if isinstance(value, str):
            return value
    except (ValueError, OSError, OverflowError):
        pass
    return str(value)


def format_footer(line_label: str, alert_key: str) -> str:
    return f"Quelle: mvg.de • {line_label.strip().upper()} • #{alert_key}"


def extract_alert_key(embed: dict[str, Any], line_label: str) -> str | None:
    """
    Extract the 16-char hex alert key from an embed footer for the given line.
    Returns None if the embed is not a managed alert for this line.
    """
    footer = embed.get("footer")
    if not isinstance(footer, dict):
        return None
    text = footer.get("text")
    if not isinstance(text, str):
        return None

    pattern = rf"•\s*{re.escape(line_label.strip().upper())}\s*•\s*#([0-9a-f]{{16}})\b"
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(1).lower() if match else None


def build_embed(
    *,
    title: str,
    description: str,
    severity: Severity,
    line_label: str,
    msg_type: str,
    matched_stations: list[str],
    alert_key: str,
    valid_from: Any = None,
    valid_to: Any = None,
) -> dict[str, Any]:
    emoji = SEVERITY_EMOJI[severity]
    label = SEVERITY_LABELS[severity]
    color = SEVERITY_COLOR[severity]

    fields = [
        {"name": "Linie", "value": line_label, "inline": True},
        {"name": "Kategorie", "value": f"{emoji} {label}", "inline": True},
        {"name": "Typ", "value": msg_type.title(), "inline": True},
    ]

    if matched_stations:
        stations_value = ", ".join(
            sorted(set(matched_stations), key=matched_stations.index)
        )
        fields.append(
            {
                "name": "Erkannte Haltestellen",
                "value": stations_value[:1024],
                "inline": False,
            }
        )

    vf, vt = _fmt_timestamp(valid_from), _fmt_timestamp(valid_to)
    if vf or vt:
        fields.append(
            {
                "name": "Zeitraum",
                "value": f"{vf or '?'} → {vt or 'bis auf Weiteres'}",
                "inline": False,
            }
        )

    description = (description or "").strip()
    # Discord's hard per-embed description limit is 4096, and the combined
    # size of title+description+fields+footer must stay under 6000 for the
    # whole message.
    max_description = 3500
    if len(description) > max_description:
        description = (
            description[:max_description].rstrip() + "\n… (gekürzt, siehe mvg.de)"
        )

    embed: dict[str, Any] = {
        "title": f"{emoji} {title}"[:256].strip(),
        "description": description,
        "color": int(color),
        "fields": fields,
        "footer": {"text": format_footer(line_label, alert_key)},
    }

    # Belt-and-braces: actually measure combined size and trim description
    # further if something pushes it close to Discord's 6000 limit.
    overage = _embed_size(embed) - 5800
    if overage > 0:
        new_len = max(0, len(embed["description"]) - overage - 20)
        embed["description"] = embed["description"][:new_len].rstrip() + "\n… (gekürzt)"

    return embed


def _embed_size(embed: dict[str, Any]) -> int:
    """Total characters Discord counts toward the 6000-per-message limit."""
    total = len(embed.get("title", "")) + len(embed.get("description", ""))
    total += len(embed.get("footer", {}).get("text", ""))
    total += len(embed.get("author", {}).get("name", ""))
    for field in embed.get("fields", []):
        total += len(field.get("name", "")) + len(field.get("value", ""))
    return total


def _normalize_embed(embed: dict[str, Any]) -> dict[str, Any]:
    """
    Project an embed down to the fields we manage so we can compare a
    freshly built embed against the one returned by Discord's REST API
    (which includes extra metadata keys like "type": "rich").
    """
    fields = [
        {
            "name": str(f.get("name") or "").strip(),
            "value": str(f.get("value") or "").strip(),
            "inline": bool(f.get("inline", False)),
        }
        for f in (embed.get("fields") or [])
        if isinstance(f, dict)
    ]
    footer = embed.get("footer")
    footer_text = (
        str(footer.get("text") or "").strip() if isinstance(footer, dict) else ""
    )
    return {
        "title": str(embed.get("title") or "").strip(),
        "description": str(embed.get("description") or "").strip(),
        "color": embed.get("color"),
        "fields": fields,
        "footer": footer_text,
    }


def embeds_equal(desired: dict[str, Any], existing: dict[str, Any]) -> bool:
    """Whether two embeds have identical user-visible content."""
    return _normalize_embed(desired) == _normalize_embed(existing)


class DiscordBotClient:
    """Minimal REST-only Discord Bot client with rate-limit handling."""

    def __init__(
        self,
        bot_token: str,
        channel_id: str,
        *,
        timeout: float = 10.0,
        session: requests.Session | None = None,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.channel_id = channel_id.strip()
        self.timeout = timeout
        self.session = session or requests.Session()
        self.headers = {
            "Authorization": f"Bot {self.bot_token}",
            "User-Agent": USER_AGENT,
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        ok_statuses: tuple[int, ...] = (200, 201, 204),
        max_retries: int = 3,
    ) -> requests.Response:
        url = f"{DISCORD_API_BASE}{path}"

        for attempt in range(max_retries + 1):
            resp = self.session.request(
                method,
                url,
                headers=self.headers,
                params=params,
                json=json,
                timeout=self.timeout,
            )

            if resp.status_code == 429 and attempt < max_retries:
                retry_after = self._extract_retry_after(resp)
                time.sleep(min(retry_after + 0.1, 30.0))
                continue

            if resp.status_code >= 500 and attempt < max_retries:
                time.sleep(1.0 * (attempt + 1))
                continue

            if resp.status_code not in ok_statuses:
                raise RuntimeError(
                    f"Discord {method} {path} returned {resp.status_code}: "
                    f"{resp.text[:500]}"
                )

            # Proactively respect bucket exhaustion to avoid triggering 429s
            # on subsequent requests in a burst.
            if resp.headers.get("X-RateLimit-Remaining") == "0":
                reset_after = resp.headers.get("X-RateLimit-Reset-After")
                try:
                    delay = float(reset_after) if reset_after is not None else 0.0
                    if 0.0 < delay <= 10.0:
                        time.sleep(delay + 0.05)
                except ValueError:
                    pass

            return resp

        raise RuntimeError(f"Discord {method} {path} exhausted retries.")

    @staticmethod
    def _extract_retry_after(resp: requests.Response) -> float:
        try:
            data = resp.json()
            if isinstance(data, dict) and "retry_after" in data:
                return float(data["retry_after"])
        except (ValueError, TypeError):
            pass
        header = resp.headers.get("Retry-After")
        try:
            return float(header) if header is not None else 1.0
        except ValueError:
            return 1.0

    def get_bot_user_id(self) -> str:
        resp = self._request("GET", "/users/@me", ok_statuses=(200,))
        user_id = resp.json().get("id")
        if not user_id:
            raise RuntimeError("Discord /users/@me response did not include an id.")
        return str(user_id)

    def list_channel_messages(self, *, max_messages: int = 200) -> list[dict[str, Any]]:
        """
        Fetch up to `max_messages` recent messages from the configured channel,
        newest first.
        """
        collected: list[dict[str, Any]] = []
        before: str | None = None

        while len(collected) < max_messages:
            batch_size = min(100, max_messages - len(collected))
            params: dict[str, Any] = {"limit": batch_size}
            if before:
                params["before"] = before

            resp = self._request(
                "GET",
                f"/channels/{self.channel_id}/messages",
                params=params,
                ok_statuses=(200,),
            )
            batch = resp.json()
            if not isinstance(batch, list) or not batch:
                break

            collected.extend(batch)
            if len(batch) < batch_size:
                break
            before = str(batch[-1]["id"])

        return collected

    def send_embed(self, embed: dict[str, Any]) -> str:
        resp = self._request(
            "POST",
            f"/channels/{self.channel_id}/messages",
            json={"embeds": [embed]},
            ok_statuses=(200, 201),
        )
        return str(resp.json()["id"])

    def edit_embed(self, message_id: str, embed: dict[str, Any]) -> None:
        self._request(
            "PATCH",
            f"/channels/{self.channel_id}/messages/{message_id}",
            json={"embeds": [embed]},
            ok_statuses=(200,),
        )

    def delete_message(self, message_id: str) -> None:
        self._request(
            "DELETE",
            f"/channels/{self.channel_id}/messages/{message_id}",
            ok_statuses=(204, 404),
        )
