"""
Unit tests for MVG S3 Discord Alert Bot.

Run with:
    python -m unittest discover -s tests
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from discord_notify import build_embed, embeds_equal, extract_alert_key
from main import build_desired_embeds, reconcile_channel
from mvg_client import alert_key, deduplicate_messages, is_expired
from segments import Severity, classify, find_stations


class TestSegments(unittest.TestCase):
    def test_berg_am_laim_does_not_match_laim(self) -> None:
        text = "Ersatzverkehr zwischen Ostbahnhof, Berg am Laim und Trudering."
        stations = find_stations(text)
        self.assertIn("Ostbahnhof", stations)
        self.assertNotIn("Laim", stations)

    def test_berg_am_laim_and_laim_together(self) -> None:
        text = "Umleitung zwischen Laim und Berg am Laim."
        stations = find_stations(text)
        self.assertIn("Laim", stations)

    def test_laimer_platz_does_not_match_laim(self) -> None:
        self.assertEqual(find_stations("Bauarbeiten am Laimer Platz."), [])

    def test_word_boundaries_prevent_partial_matches(self) -> None:
        self.assertEqual(find_stations("Störung in Obergiesing."), [])
        self.assertIn("Giesing", find_stations("Störung am Bahnhof Giesing."))

    def test_punctuation_aliases_still_match(self) -> None:
        self.assertIn("St.-Martin-Straße", find_stations("Halt entfällt an St.-Martin-Str. heute."))
        self.assertIn("Karlsplatz (Stachus)", find_stations("Störung am Karlsplatz (Stachus)."))

    def test_severity_hierarchy(self) -> None:
        self.assertEqual(classify("Störung in Maisach")[0], Severity.INFO)
        self.assertEqual(classify("Störung in Pasing und Maisach")[0], Severity.KLEINE_WARNUNG)
        self.assertEqual(classify("Störung in Pasing und Taufkirchen")[0], Severity.GROSSE_WARNUNG)
        self.assertEqual(classify("Gesamte Linie betroffen")[0], Severity.GROSSE_WARNUNG)


class TestMvgClient(unittest.TestCase):
    def test_is_expired_top_level_valid_to(self) -> None:
        now = 1_800_000_000.0
        self.assertTrue(is_expired({"validTo": int((now - 60) * 1000)}, now=now))
        self.assertFalse(is_expired({"validTo": int((now + 60) * 1000)}, now=now))
        self.assertFalse(is_expired({"validTo": None}, now=now))

    def test_is_expired_incident_durations_fallback(self) -> None:
        now = 1_800_000_000.0
        past = {"incidentDurations": [{"from": 1, "to": int((now - 10) * 1000)}]}
        mixed = {
            "incidentDurations": [
                {"from": 1, "to": int((now - 10) * 1000)},
                {"from": 1, "to": int((now + 100) * 1000)},
            ]
        }
        open_ended = {"incidentDurations": [{"from": 1, "to": None}]}
        self.assertTrue(is_expired(past, now=now))
        self.assertFalse(is_expired(mixed, now=now))
        self.assertFalse(is_expired(open_ended, now=now))

    def test_deduplicate_messages_collapses_valid_from_variants(self) -> None:
        rec_a = {
            "title": "Bauarbeiten am Bahnhof Laim",
            "description": "Kurz",
            "type": "SCHEDULE_CHANGE",
            "validFrom": 1791553080000,
            "validTo": 1851371940000,
        }
        rec_b = {
            "title": "Bauarbeiten am Bahnhof Laim",
            "description": "Längere Beschreibung",
            "type": "SCHEDULE_CHANGE",
            "validFrom": 1791550800000,
            "validTo": 1851371940000,
        }
        # Same result regardless of input ordering.
        res1 = deduplicate_messages([rec_a, rec_b], "S3")
        res2 = deduplicate_messages([rec_b, rec_a], "S3")
        self.assertEqual(len(res1), 1)
        self.assertEqual(res1, res2)
        key, merged = res1[0]
        self.assertEqual(key, alert_key(rec_a, "S3"))
        self.assertEqual(merged["description"], "Längere Beschreibung")
        self.assertEqual(merged["validFrom"], 1791550800000)


class TestReconcile(unittest.TestCase):
    def _make_embed(self, key: str, title: str, desc: str) -> dict:
        return build_embed(
            title=title,
            description=desc,
            severity=Severity.KLEINE_WARNUNG,
            line_label="S3",
            msg_type="INCIDENT",
            matched_stations=["Pasing"],
            alert_key=key,
            valid_from=1796399280000,
            valid_to=1797306000000,
        )

    def test_extract_alert_key_respects_line(self) -> None:
        embed = self._make_embed("0123456789abcdef", "Test", "Desc")
        self.assertEqual(extract_alert_key(embed, "S3"), "0123456789abcdef")
        self.assertIsNone(extract_alert_key(embed, "S4"))

    def test_embeds_equal_ignores_discord_extra_keys(self) -> None:
        desired = self._make_embed("0123456789abcdef", "Test", "Desc")
        from_discord = {**desired, "type": "rich", "content_scan_version": 2}
        self.assertTrue(embeds_equal(desired, from_discord))

    def test_reconcile_create_update_unchanged_delete_and_dedup(self) -> None:
        key_unchanged = "1111111111111111"
        key_updated = "2222222222222222"
        key_new = "3333333333333333"
        key_expired = "4444444444444444"

        embed_unchanged = self._make_embed(key_unchanged, "Unchanged", "Same")
        embed_updated_old = self._make_embed(key_updated, "Updated", "Old text")
        embed_updated_new = self._make_embed(key_updated, "Updated", "New text")
        embed_new = self._make_embed(key_new, "New", "Fresh alert")
        embed_expired = self._make_embed(key_expired, "Old", "Gone")

        desired = {
            key_unchanged: embed_unchanged,
            key_updated: embed_updated_new,
            key_new: embed_new,
        }

        channel_messages = [
            # Managed messages (newest first)
            {"id": "101", "author": {"id": "BOT"}, "embeds": [{**embed_unchanged, "type": "rich"}]},
            # Duplicate older copy of key_unchanged -> should be deleted
            {"id": "100", "author": {"id": "BOT"}, "embeds": [embed_unchanged]},
            # Updated alert -> should be patched in-place
            {"id": "102", "author": {"id": "BOT"}, "embeds": [embed_updated_old]},
            # Expired alert -> should be deleted
            {"id": "103", "author": {"id": "BOT"}, "embeds": [embed_expired]},
            # Human message -> must never be touched
            {"id": "104", "author": {"id": "HUMAN"}, "content": "Hello", "embeds": []},
            # Unmanaged bot message (e.g. different line S4) -> must never be touched
            {
                "id": "105",
                "author": {"id": "BOT"},
                "embeds": [
                    build_embed(
                        title="S4 Alert",
                        description="Other line",
                        severity=Severity.INFO,
                        line_label="S4",
                        msg_type="INCIDENT",
                        matched_stations=[],
                        alert_key="5555555555555555",
                    )
                ],
            },
        ]

        client = MagicMock()
        result = reconcile_channel(
            desired_embeds=desired,
            channel_messages=channel_messages,
            bot_user_id="BOT",
            line="S3",
            client=client,
            delete_resolved=True,
        )

        self.assertEqual(result.sent, 1)
        self.assertEqual(result.updated, 1)
        self.assertEqual(result.unchanged, 1)
        self.assertEqual(result.deleted, 2)
        self.assertEqual(result.errors, 0)

        client.send_embed.assert_called_once_with(embed_new)
        client.edit_embed.assert_called_once_with("102", embed_updated_new)
        deleted_ids = {call.args[0] for call in client.delete_message.call_args_list}
        self.assertEqual(deleted_ids, {"100", "103"})

    def test_build_desired_embeds_filters_line_and_deduplicates(self) -> None:
        future_ms = 2_500_000_000_000
        past_ms = 1_000_000_000_000
        raw = [
            {
                "title": "Bauarbeiten Laim",
                "description": "<p>Text</p>",
                "type": "SCHEDULE_CHANGE",
                "lines": [{"label": "S3"}],
                "validFrom": 1_791_553_080_000,
                "validTo": future_ms,
            },
            {
                "title": "Bauarbeiten Laim",
                "description": "<p>Text</p>",
                "type": "SCHEDULE_CHANGE",
                "lines": [{"label": "S3"}],
                "validFrom": 1_791_550_800_000,
                "validTo": future_ms,
            },
            {
                "title": "Abgelaufen",
                "description": "Alt",
                "type": "INCIDENT",
                "lines": [{"label": "S3"}],
                "validTo": past_ms,
            },
            {
                "title": "Andere Linie",
                "description": "U2",
                "type": "INCIDENT",
                "lines": [{"label": "U2"}],
                "validTo": future_ms,
            },
        ]
        desired, expired, collapsed = build_desired_embeds(raw, "S3")
        self.assertEqual(len(desired), 1)
        self.assertEqual(expired, 1)
        self.assertEqual(collapsed, 1)


if __name__ == "__main__":
    unittest.main()
