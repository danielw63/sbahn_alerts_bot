#!/usr/bin/env python3
"""
main.py
-------
Entry point for the GitHub Action. Statelessly syncs active MVG service
messages for a line (default: S3) to a Discord channel using a Bot token.

On every run it:
  1. Fetches all current MVG service messages, keeps only LINE, filters out
     expired alerts, and deduplicates duplicate MVG feed records.
  2. Classifies each alert into Info / Kleine Warnung / Große Warnung
     based on mentioned stations (see segments.py).
  3. Reads the bot's existing alert messages directly from the Discord channel
     (identifying each alert via its stable key in the embed footer) and
     reconciles them declaratively:
       - New alert            -> POST new Discord message
       - Updated alert        -> PATCH existing Discord message in-place
       - Expired / gone alert -> DELETE Discord message (unless DELETE_RESOLVED=false)
       - Duplicate bot msg    -> DELETE extra copy

No local state file or git commits are needed; Discord itself is the
source of truth.

Required environment variables:
    DISCORD_BOT_TOKEN     Discord Bot token
    DISCORD_CHANNEL_ID    Target Discord channel ID

Optional environment variables:
    LINE                  Line label to watch, default "S3"
    DELETE_RESOLVED       "true"/"false", default "true"
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Any

from discord_notify import (
    DiscordBotClient,
    build_embed,
    embeds_equal,
    extract_alert_key,
)
from html_utils import html_to_discord_text
from mvg_client import (
    deduplicate_messages,
    fetch_messages,
    filter_by_line,
    is_expired,
)
from segments import classify


@dataclass
class SyncResult:
    active: int = 0
    expired_filtered: int = 0
    duplicates_collapsed: int = 0
    sent: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    errors: int = 0


def env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def build_desired_embeds(
    raw_messages: list[dict[str, Any]], line: str
) -> tuple[dict[str, dict[str, Any]], int, int]:
    """
    Filter, expire, deduplicate, classify, and render active MVG messages
    into a mapping of alert_key -> Discord embed.

    Returns (desired_embeds, expired_count, collapsed_duplicates_count).
    """
    line_messages = filter_by_line(raw_messages, line)

    active_raw = [m for m in line_messages if not is_expired(m)]
    expired_count = len(line_messages) - len(active_raw)

    deduped = deduplicate_messages(active_raw, line)
    collapsed_duplicates = len(active_raw) - len(deduped)

    desired: dict[str, dict[str, Any]] = {}
    for key, msg in deduped:
        clean_description = html_to_discord_text(msg["description"])
        title = msg["title"]

        # Classify on title + cleaned description so HTML tags cannot split
        # station names across tag boundaries.
        severity, stations = classify(f"{title}\n{clean_description}")

        desired[key] = build_embed(
            title=title,
            description=clean_description,
            severity=severity,
            line_label=line,
            msg_type=msg["type"],
            matched_stations=stations,
            alert_key=key,
            valid_from=msg["validFrom"],
            valid_to=msg["validTo"],
        )

    return desired, expired_count, collapsed_duplicates


def reconcile_channel(
    *,
    desired_embeds: dict[str, dict[str, Any]],
    channel_messages: list[dict[str, Any]],
    bot_user_id: str,
    line: str,
    client: DiscordBotClient,
    delete_resolved: bool = True,
) -> SyncResult:
    """Reconcile Discord channel messages against the desired active alerts."""
    result = SyncResult(active=len(desired_embeds))

    # Index managed messages authored by this bot (channel_messages is newest-first).
    existing_by_key: dict[str, dict[str, Any]] = {}
    duplicate_msg_ids: list[str] = []
    empty_bot_messages = 0

    for msg in channel_messages:
        author = msg.get("author") or {}
        if str(author.get("id", "")) != bot_user_id:
            continue

        embeds = msg.get("embeds") or []
        if not embeds:
            if not (msg.get("content") or "").strip():
                empty_bot_messages += 1
            continue

        key = extract_alert_key(embeds[0], line)
        if not key:
            continue

        if key in existing_by_key:
            duplicate_msg_ids.append(str(msg["id"]))
        else:
            existing_by_key[key] = msg

    if empty_bot_messages and not existing_by_key:
        print(
            f"Warning: saw {empty_bot_messages} bot message(s) with empty embeds/content. "
            "Check that 'Message Content Intent' is enabled in the Discord Developer Portal.",
            file=sys.stderr,
        )

    # 1. Create new alerts or update changed ones in-place.
    for key, embed in desired_embeds.items():
        existing_msg = existing_by_key.get(key)
        if existing_msg is None:
            try:
                client.send_embed(embed)
                result.sent += 1
            except Exception as exc:  # noqa: BLE001
                print(f"Error sending alert '{embed['title']}': {exc}", file=sys.stderr)
                result.errors += 1
        else:
            existing_embed = (existing_msg.get("embeds") or [{}])[0]
            if embeds_equal(embed, existing_embed):
                result.unchanged += 1
            else:
                try:
                    client.edit_embed(str(existing_msg["id"]), embed)
                    result.updated += 1
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"Error updating alert '{embed['title']}': {exc}",
                        file=sys.stderr,
                    )
                    result.errors += 1

    # 2. Delete resolved/expired alerts and any duplicate copies in the channel.
    if delete_resolved:
        to_delete: list[tuple[str, str]] = [
            (str(msg["id"]), key)
            for key, msg in existing_by_key.items()
            if key not in desired_embeds
        ]
        to_delete.extend((msg_id, "duplicate") for msg_id in duplicate_msg_ids)

        for msg_id, label in to_delete:
            try:
                client.delete_message(msg_id)
                result.deleted += 1
            except Exception as exc:  # noqa: BLE001
                print(
                    f"Error deleting message {msg_id} ({label}): {exc}",
                    file=sys.stderr,
                )
                result.errors += 1

    return result


def main() -> int:
    bot_token = os.environ.get("DISCORD_BOT_TOKEN")
    channel_id = os.environ.get("DISCORD_CHANNEL_ID")

    if not bot_token:
        print("DISCORD_BOT_TOKEN is not set.", file=sys.stderr)
        return 1
    if not channel_id:
        print("DISCORD_CHANNEL_ID is not set.", file=sys.stderr)
        return 1

    line = os.environ.get("LINE", "S3")
    delete_resolved = env_bool("DELETE_RESOLVED", True)

    try:
        all_messages = fetch_messages()
    except Exception as exc:  # noqa: BLE001
        print(f"Error fetching MVG messages: {exc}", file=sys.stderr)
        return 1

    desired_embeds, expired_count, collapsed_dups = build_desired_embeds(
        all_messages, line
    )

    client = DiscordBotClient(bot_token, channel_id)
    try:
        bot_user_id = client.get_bot_user_id()
        channel_messages = client.list_channel_messages()
    except Exception as exc:  # noqa: BLE001
        print(f"Error reading Discord channel state: {exc}", file=sys.stderr)
        return 1

    result = reconcile_channel(
        desired_embeds=desired_embeds,
        channel_messages=channel_messages,
        bot_user_id=bot_user_id,
        line=line,
        client=client,
        delete_resolved=delete_resolved,
    )
    result.expired_filtered = expired_count
    result.duplicates_collapsed = collapsed_dups

    print(
        f"Line {line}: {result.active} active alert(s) "
        f"({result.expired_filtered} expired filtered, "
        f"{result.duplicates_collapsed} MVG duplicate(s) collapsed), "
        f"{result.sent} sent, {result.updated} updated, "
        f"{result.unchanged} unchanged, {result.deleted} deleted, "
        f"{result.errors} error(s)."
    )
    return 0 if result.errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
