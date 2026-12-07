"""A chain's subtitled / foreign-language listing is the same film (audit
2026-11-12: Harkins never read Godzilla Minus Zero, Cinemark lost it in
weekend 2 and every 'en-espanol-' showing)."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cinemark_collect as cc  # noqa: E402
import fandango_collect as fc  # noqa: E402
import harkins_collect as H  # noqa: E402

TARGETS = {fc.slugify_title(t): t for t in
           ["Godzilla Minus Zero", "Ebenezer", "The Cat in the Hat", "The Dark", "Scene"]}


class LanguageVariantTest(unittest.TestCase):
    def test_live_variants_resolve(self):
        for listed, want in (
                ("Godzilla Minus Zero [Japanese, subtitled]", "Godzilla Minus Zero"),
                ("godzilla-minus-zero-japanese-with-english-subtitles", "Godzilla Minus Zero"),
                ("en-espanol-ebenezer", "Ebenezer"),
                ("en-espanol-the-cat-in-the-hat", "The Cat in the Hat"),
                ("Scene [Tamil, subtitled]", "Scene"),
                ("Ebenezer", "Ebenezer")):
            self.assertEqual(want, fc.resolve_target_title(listed, TARGETS), listed)

    def test_other_films_do_not_resolve(self):
        for listed in ("In the Dark",                 # filler word only, no language word
                       "Ebenezer 2", "Ebenezer: The Musical",
                       "Godzilla [Japanese, subtitled]",   # 'Godzilla' is not tracked
                       "The Cat in the Hat Double Feature",
                       "Spanish Lessons", ""):
            self.assertIsNone(fc.resolve_target_title(listed, TARGETS), listed)

    def test_two_tracked_titles_fitting_is_no_match(self):
        targets = {"scene": "Scene", "scene-tamil": "Scene Tamil"}
        self.assertEqual("Scene Tamil", fc.resolve_target_title("Scene Tamil", targets))   # exact wins
        self.assertIsNone(fc.language_variant_title("scene-tamil-dubbed-hindi", {"scene-tamil": "A", "scene-hindi": "B"}))

    def test_cinemark_slug_matcher_accepts_variants(self):
        self.assertEqual("Godzilla Minus Zero", cc.match_movie_slug(
            "/movies/godzilla-minus-zero-japanese-with-english-subtitles", TARGETS))
        self.assertEqual("Ebenezer", cc.match_movie_slug("/movies/en-espanol-ebenezer", TARGETS))
        self.assertIsNone(cc.match_movie_slug("/movies/ebenezer-2", TARGETS))

    def test_harkins_reads_the_subtitled_listing_under_the_tracked_title(self):
        day = {"movies": [{"movieId": 15903, "performances": [
            {"showtimeUtc": "11/14/2026 2:35:00 AM", "showtime": "November 13, 2026 7:35 PM",
             "url": "https://harkins.com/ticketing/theatre/16/movie/HO00015903/session/600001/date/2026-11-13 19:35"}]}]}
        picked = H.pick_performances(day, {15903: "Godzilla Minus Zero [Japanese, subtitled]"}, TARGETS,
                                     datetime(2026, 11, 13, 20, 0, tzinfo=timezone.utc), "pre")
        self.assertEqual([("600001", "Godzilla Minus Zero")], [(p["sessionId"], t) for p, t in picked])


if __name__ == "__main__":
    unittest.main()


# Audit 2026-11-24: Cinemark listed the tracked 'Hexed' as 'disneys-hexed' (and
# 'en-espanol-disneys-hexed'); the studio possessive zeroed the film on every
# lane that shares this matcher.
def test_studio_possessive_prefix_matches_tracked_title():
    from cinemark_collect import match_movie_slug
    from fandango_collect import match_target_title, resolve_target_title, strip_studio_prefix
    targets = {"hexed": "Hexed", "toy-story-5": "Toy Story 5", "the-marvels": "The Marvels"}
    assert match_movie_slug("/movies/disneys-hexed", targets) == "Hexed"
    assert match_movie_slug("/movies/en-espanol-disneys-hexed", targets) == "Hexed"
    assert match_movie_slug("/movies/disney-pixars-toy-story-5", targets) == "Toy Story 5"
    assert resolve_target_title("Disney's Hexed", targets) == "Hexed"
    assert match_target_title("/disneys-hexed-2026-245001/movie-overview", targets) == "Hexed"
    # only a leading studio possessive is dropped; real titles are untouched
    assert strip_studio_prefix("the-marvels") == "the-marvels"
    assert strip_studio_prefix("disney") == "disney"
    assert resolve_target_title("Disney", targets) is None


# Audit 2026-12-07: Cinemark lists 'Zero A.D.: The Birth of Christ' as
# 'zero-ad-the-birth-of-christ'; our slug spells the initials out
# ('zero-a-d-...'), so the 12-11 opener had zero Cinemark rows.
def test_dotted_initials_match_as_one_word():
    from fandango_collect import _slug_tokens, match_target_title
    from fandango_collect import slugify_title
    from cinemark_collect import match_movie_slug
    targets = {slugify_title("Zero A.D.: The Birth of Christ"): "Zero A.D.: The Birth of Christ",
               slugify_title("Plan B"): "Plan B"}
    assert match_movie_slug("/movies/zero-ad-the-birth-of-christ", targets) == "Zero A.D.: The Birth of Christ"
    assert match_target_title("/zero-ad-the-birth-of-christ-2026-250001/movie-overview", targets) \
        == "Zero A.D.: The Birth of Christ"
    assert match_movie_slug("/movies/planb", targets) is None          # a lone letter stays a word
    assert _slug_tokens("a-quiet-place") == frozenset({"a", "quiet", "place"})
