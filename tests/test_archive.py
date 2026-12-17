from __future__ import annotations

import json
import tempfile
from pathlib import Path
import unittest

from calendar_archive.archive import FetchResult, synchronize
from calendar_archive.ical import parse_calendar


def feed(*components: str) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Test//EN",
            *components,
            "END:VCALENDAR",
            "",
        ]
    )


def event(uid: str, summary: str, start: str = "20270101T000000Z") -> str:
    return "\r\n".join(
        [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTART:{start}",
            f"SUMMARY:{summary}",
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            "TRIGGER:-P1D",
            "DESCRIPTION:Reminder",
            "END:VALARM",
            "END:VEVENT",
        ]
    )


class FakeFetcher:
    def __init__(self, responses):
        self.responses = responses

    def __call__(self, source, cache, *, timeout):
        value = self.responses[source.id]
        if isinstance(value, Exception):
            raise value
        return FetchResult(status=200, text=value, etag=f'"{source.id}-etag"')


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config = self.root / "sources.json"
        self.state = self.root / "archive.json"
        self.output = self.root / "calendar.ics"

    def tearDown(self):
        self.temporary.cleanup()

    def write_config(self, sources):
        self.config.write_text(
            json.dumps(
                {"calendar_name": "Test Archive", "sources": sources},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def sync(self, responses, *, now="2026-12-17T00:00:00+00:00", env=None):
        return synchronize(
            config_path=self.config,
            state_path=self.state,
            output_path=self.output,
            environment=env or {"CALENDAR_SOURCE_URLS": '{"a":"https://a.test/feed"}'},
            observed_at=now,
            fetcher=FakeFetcher(responses),
        )

    def test_disappeared_events_are_never_deleted(self):
        self.write_config([{"id": "a", "name": "Conference A"}])
        self.sync({"a": feed(event("old", "Old deadline"))})
        self.sync({"a": feed()}, now="2027-01-01T00:00:00+00:00")

        published = self.output.read_text(encoding="utf-8")
        self.assertIn("SUMMARY:Old deadline", published)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(len(state["components"]), 1)

    def test_same_uid_is_updated_and_all_versions_are_archived(self):
        self.write_config([{"id": "a", "name": "Conference A"}])
        self.sync({"a": feed(event("paper", "Original", "20270101T000000Z"))})
        self.sync(
            {"a": feed(event("paper", "Extended", "20270108T000000Z"))},
            now="2026-12-18T00:00:00+00:00",
        )

        published = self.output.read_text(encoding="utf-8")
        self.assertIn("SUMMARY:Extended", published)
        self.assertNotIn("SUMMARY:Original", published)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        record = next(iter(state["components"].values()))
        self.assertEqual(len(record["versions"]), 2)
        self.assertIn("SUMMARY:Original", record["versions"][0]["raw"])

    def test_new_source_requires_only_configuration_and_url_mapping(self):
        self.write_config(
            [
                {"id": "a", "name": "Conference A"},
                {"id": "b", "name": "Conference B"},
            ]
        )
        environment = {
            "CALENDAR_SOURCE_URLS": json.dumps(
                {"a": "https://a.test/feed", "b": "https://b.test/feed"}
            )
        }
        self.sync(
            {
                "a": feed(event("same", "A deadline")),
                "b": feed(event("same", "B deadline")),
            },
            env=environment,
        )

        published = self.output.read_text(encoding="utf-8")
        self.assertIn("SUMMARY:A deadline", published)
        self.assertIn("SUMMARY:B deadline", published)
        components = [c for c in parse_calendar(published) if c.kind == "VEVENT"]
        self.assertEqual(len(components), 2)
        self.assertNotEqual(components[0].uid, components[1].uid)

    def test_unknown_top_level_component_is_preserved(self):
        self.write_config([{"id": "a", "name": "Conference A"}])
        journal = "\r\n".join(
            [
                "BEGIN:VJOURNAL",
                "UID:journal-1",
                "SUMMARY:Official note",
                "END:VJOURNAL",
            ]
        )
        self.sync({"a": feed(journal)})
        self.assertIn("BEGIN:VJOURNAL", self.output.read_text(encoding="utf-8"))

    def test_source_error_preserves_existing_archive(self):
        self.write_config([{"id": "a", "name": "Conference A"}])
        self.sync({"a": feed(event("paper", "Deadline"))})
        before = self.output.read_bytes()
        _, errors = self.sync({"a": RuntimeError("offline")})
        self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(errors, ["a: offline"])

    def test_recurrence_overrides_do_not_overwrite_master(self):
        self.write_config([{"id": "a", "name": "Conference A"}])
        master = event("series", "Master")
        override = "\r\n".join(
            [
                "BEGIN:VEVENT",
                "UID:series",
                "RECURRENCE-ID:20270101T000000Z",
                "DTSTART:20270102T000000Z",
                "SUMMARY:Override",
                "END:VEVENT",
            ]
        )
        self.sync({"a": feed(master, override)})
        published = self.output.read_text(encoding="utf-8")
        self.assertIn("SUMMARY:Master", published)
        self.assertIn("SUMMARY:Override", published)

    def test_generated_lines_are_folded_to_75_utf8_octets(self):
        self.write_config([{"id": "a", "name": "一个很长的会议名称" * 10}])
        self.sync({"a": feed(event("u" * 120, "Deadline"))})
        for line in self.output.read_bytes().split(b"\r\n"):
            self.assertLessEqual(len(line), 75)

    def test_unterminated_calendar_is_rejected_without_losing_history(self):
        self.write_config([{"id": "a", "name": "Conference A"}])
        self.sync({"a": feed(event("paper", "Deadline"))})
        before = self.output.read_bytes()
        broken = "BEGIN:VCALENDAR\r\n" + event("bad", "Broken")
        _, errors = self.sync({"a": broken})
        self.assertTrue(errors)
        self.assertEqual(self.output.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
