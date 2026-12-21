"""A Box Office Mojo page without genres borrows the release calendar's (audit 2026-12-21).

All four 2026-12-25 films had a title page but no genres in release week, and
their metadata rows stayed blank: the calendar was asked only without a page.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("fill_meta_cal", ROOT / "scripts" / "fill_movie_metadata.py")
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)


def page(genres=(), widest=None):
    return {"rating": "", "genres": list(genres), "widest": widest, "bom_title": "Werwulf", "url": "https://bom/x"}


class CalendarGenresTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cal = Path(tmp.name) / "cal.json"
        self.cal.write_text(json.dumps({"titles": [{"title": "Werwulf", "genres": ["Horror", "Thriller"]}]}))

    def test_page_without_genres_borrows_the_calendars(self):
        info = F.with_calendar_genres(page(widest=3100), "Werwulf", self.cal)
        self.assertEqual(info["genres"], ["Horror", "Thriller"])
        self.assertEqual(info["widest"], 3100)
        self.assertIn("release-calendar", info["url"])
        rows = []
        F.fill(rows, "Werwulf", "2026-12-25", info)
        self.assertEqual((rows[0]["genre"], rows[0]["audience_type"]), ("horror", "horror_fan"))

    def test_separator_only_genres_count_as_none(self):
        self.assertEqual(F.with_calendar_genres(page(["·"]), "Werwulf", self.cal)["genres"], ["Horror", "Thriller"])

    def test_a_page_with_genres_is_kept(self):
        self.assertEqual(F.with_calendar_genres(page(["Drama"]), "Werwulf", self.cal), page(["Drama"]))

    def test_no_page_uses_the_calendar_and_neither_is_none(self):
        self.assertEqual(F.with_calendar_genres(None, "Werwulf", self.cal)["genres"], ["Horror", "Thriller"])
        self.assertIsNone(F.with_calendar_genres(None, "Unknown Film", self.cal))
        self.assertEqual(F.with_calendar_genres(page(), "Unknown Film", self.cal), page())


if __name__ == "__main__":
    unittest.main()
