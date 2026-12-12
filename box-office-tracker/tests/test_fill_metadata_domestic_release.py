"""BOM auto-fill reads the theatre count from the Domestic release only (audit 2026-12-12).

Zero A.D.'s title page listed Australia first; its 27-theatre Australian run
became the film's US national_theatre_count.
"""
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("fill_meta", ROOT / "scripts" / "fill_movie_metadata.py")
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)

SEARCH = '<a href="/title/tt1/?ref_=x">Some Film</a><span> (2026)</span>'


def release(widest, genres="Drama"):
    return (f'<span>Genres</span><span>{genres}</span>'
            f'<span>Widest Release</span><span>{widest} theaters</span>')


class DomesticReleaseTest(unittest.TestCase):
    def run_lookup(self, title_page, pages):
        def fake_get(url):
            if "/search/" in url:
                return SEARCH
            if url.endswith("/title/tt1/"):
                return title_page
            for key, body in pages.items():
                if key in url:
                    return body
            raise AssertionError(url)
        old = F._get
        F._get = fake_get
        try:
            return F.bom_lookup("Some Film", "2026")
        finally:
            F._get = old

    def test_domestic_release_wins_over_a_foreign_one_listed_first(self):
        title = ('<a href="/release/rl111/?ref_=bo_tt_gr_1">Australia</a>'
                 '<a href="/release/rl222/?ref_=bo_tt_gr_1">Domestic</a>')
        info = self.run_lookup(title, {"rl111": release(27), "rl222": release(3100)})
        self.assertEqual(info["widest"], 3100)
        self.assertIn("rl222", info["url"])

    def test_picker_option_labelled_domestic_is_used(self):
        title = ('<option value="/release/rl222/">Domestic</option>'
                 '<a href="/release/rl111/?ref_=bo_tt_rls">Australia</a>')
        info = self.run_lookup(title, {"rl111": release(27), "rl222": release(3100)})
        self.assertEqual(info["widest"], 3100)

    def test_foreign_only_release_lends_genres_but_no_theatre_count(self):
        title = '<a href="/release/rl111/?ref_=bo_tt_gr_1">Australia</a>'
        info = self.run_lookup(title, {"rl111": release(27, "Drama")})
        self.assertIsNone(info["widest"])
        self.assertEqual(info["genres"], ["Drama"])


if __name__ == "__main__":
    unittest.main()
