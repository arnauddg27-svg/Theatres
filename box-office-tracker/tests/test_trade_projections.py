"""Weekend projections read from trade articles (fetch_trade_projections.py)
and their place in the combined forecast. Sentences are invented."""
import math
import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import ensemble_forecast as E  # noqa: E402
import fetch_trade_projections as F  # noqa: E402

FILMS = ["Night Harbor", "The Paper Fox: Homecoming"]


def read(text, films=FILMS):
    return F.extract(F.article_text(text), films)


@pytest.mark.parametrize("text, want", [
    ("<p>“Night Harbor” is on track to open with $20 million to $24 million.</p>", {"Night Harbor": 22.0}),
    ("“Night Harbor” is expected to earn between $5 million and $7 million this weekend.", {"Night Harbor": 6.0}),
    ("“The Paper Fox” made $2 million in previews and is aiming for $12 million by Sunday.", {FILMS[1]: 12.0}),
    ("“Night Harbor” cost $80 million. It’s projected to debut to $30 million.", {"Night Harbor": 30.0}),
    # Not a projection of this weekend.
    ("“Night Harbor” collected $3 million in Thursday previews.", {}),
    ("“Night Harbor,” which carries a $90 million budget, is expected to win the weekend.", {}),
    ("“Night Harbor” should earn $40 million overseas this weekend.", {}),
    ("“Night Harbor” is expected to make $50 million over the five-day weekend.", {}),
    ("“Night Harbor” should add this weekend, for a cumulative $64 million.", {}),
    # Another film's number.
    ("“Night Harbor” faces “Old Rival,” which is projected to make $9 million this weekend.", {}),
    ("“Night Harbor” trails “Old Rival.” It is expected to make $33 million through the weekend.", {}),
    # The current figure, not the one it replaces.
    ("“Night Harbor” should reach $18 million by Sunday, above initial estimates of a $12 million opening.",
     {"Night Harbor": 18.0}),
])
def test_extract(text, want):
    assert read(text) == want


def test_an_alias_names_the_film():
    text = F.article_text("“Harbor 3” is projected to open to $15 million.")
    assert F.extract(text, {"Night Harbor": ["Harbor 3"]}) == {"Night Harbor": 15.0}


def post(pid, at, text):
    return {"id": pid, "date_gmt": at, "modified_gmt": at, "link": f"https://example.test/{pid}",
            "title": {"rendered": "Box Office"}, "content": {"rendered": text}}


def test_rows_take_the_first_article_of_each_day_and_store_no_text():
    say = "“Night Harbor” is projected to open to ${} million.".format
    rows = F.rows_from_posts([post(3, "2026-12-19T16:30:00", say(28)), post(2, "2026-12-18T20:00:00", say(26)),
                              post(1, "2026-12-18T15:00:00", say(25)), post(0, "2026-12-17T15:00:00", say(99))],
                             "variety", "2026-12-18", FILMS, "2026-12-19T17:00:00Z")
    assert [(r["day"], r["value_m"], r["post_id"]) for r in rows] == [("friday", 25.0, "1"), ("saturday", 28.0, "3")]
    assert set(rows[0]) == set(F.FIELDS)


def test_the_query_reaches_past_the_window_for_sites_on_local_time(monkeypatch):
    asked = []

    class Reply:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b"[]"
    monkeypatch.setattr(F.urllib.request, "urlopen", lambda req, timeout: asked.append(req.full_url) or Reply())
    F.fetch_posts("https://example.test", "2026-12-18")
    q = F.urllib.parse.parse_qs(asked[0].split("?")[1])
    # A post of Friday 15:55Z is 07:55 on a site at UTC-8.
    assert q["after"][0] <= "2026-12-18T00:00:00" and q["before"][0] >= "2026-12-20T02:00:00"


def test_merge_adds_a_reading_only_when_the_article_says_something_new():
    row = {"seen_at": "a", "weekend_of": W, "movie": "M", "source": "s", "post_id": "1", "value_m": 25.0}
    have, added = F.merge([], [row])
    assert len(added) == 1
    assert F.merge(have, [dict(row, seen_at="b")])[1] == []
    have, added = F.merge(have, [dict(row, seen_at="c", value_m=27.0)])
    assert len(have) == 2 and F.merge(have, [dict(row, seen_at="d", value_m=27.0)])[1] == []


def test_a_refusing_outlet_is_skipped_and_the_job_goes_on(tmp_path, monkeypatch, capsys):
    log = tmp_path / "prediction-log.csv"
    log.write_text("weekend_of,movie\n2026-12-18,Night Harbor\n")
    monkeypatch.setattr(F, "OUT_CSV", str(tmp_path / "out.csv"))
    monkeypatch.setattr(F, "films_of", lambda w: {"Night Harbor": []} if w == "2026-12-18" else {})
    monkeypatch.setattr(F, "load_existing", lambda path=None: [])

    def fetch(base, weekend):
        if "variety" in base:
            raise OSError("HTTP Error 403")
        return [post(1, "2026-12-18T15:00:00", "“Night Harbor” is projected to open to $25 million.")]
    monkeypatch.setattr(F, "fetch_posts", fetch)
    assert F.main([], now=datetime(2026, 12, 22, 10)) == 0          # Tuesday: still last weekend
    out = capsys.readouterr().out
    assert "::warning::trade projections: variety not read" in out and "2 new for 2026-12-18" in out


W = "2026-12-18"


def pred(**kw):
    return {"logged_at": "2026-12-18T18:20:00Z", "weekend_of": W, "movie": "M", "headline_mid_m": "30",
            "forecast_stage": "after-previews", "market_window_compatible": "", "poly_implied_mid_m": "", **kw}


def proj(value, source="variety", day="friday", at="2026-12-18T16:00:00", seen=None, **kw):
    return {"weekend_of": W, "movie": "M", "source": source, "day": day, "published_gmt": at,
            "seen_at": seen or at, "value_m": str(value), **kw}


def mix(model, article, w):
    return pytest.approx(math.exp((1 - w) * math.log(model) + w * math.log(article)), abs=0.01)


def test_friday_takes_the_median_of_the_outlets():
    row = E.ensemble_row(pred(), [], projections=[proj(20), proj(24, "thr"), proj(40, "darkhorizons")])
    assert row["ensemble_mid_m"] == mix(30, 24, 0.30)
    assert (row["ensemble_source"], row["projection_mid_m"]) == ("model+projection", 24.0)
    assert row["model_mid_m"] == 30.0                                 # the seat headline is untouched


def test_saturday_prefers_variety():
    at = "2026-12-19T16:30:00"
    p = pred(logged_at="2026-12-19T18:20:00Z", forecast_stage="after-friday")
    both = [proj(24, day="saturday", at=at), proj(40, "thr", day="saturday", at=at), proj(10)]
    assert E.ensemble_row(p, [], projections=both)["ensemble_mid_m"] == mix(30, 24, 0.35)
    assert E.ensemble_row(p, [], projections=both[1:])["ensemble_mid_m"] == mix(30, 40, 0.35)


@pytest.mark.parametrize("row, article", [
    (pred(logged_at="2026-12-18T15:00:00Z"), proj(24)),                                  # not published yet
    (pred(), proj(24, seen="2026-12-18T20:00:00")),                                      # not read yet
    (pred(), proj(70)),                                                                  # misread sentence
    (pred(), proj(24, day="saturday")),
    (pred(forecast_stage="presales"), proj(24)),
    (pred(forecast_stage="after-saturday", logged_at="2026-12-20T18:00:00Z"), proj(24, day="saturday")),
    (pred(forecast_stage="after-friday", logged_at="2026-12-20T10:20:00Z"), proj(24, day="saturday")),   # stale
    (pred(forecast_stage="midweek-after-thursday"), proj(24)),
    (pred(market_window_compatible="0"), proj(24)),
])
def test_no_projection(row, article):
    out = E.ensemble_row(row, [], projections=[article])
    assert (out["projection_mid_m"], out["projection_sources"]) == ("", "")
    assert "projection" not in out["ensemble_source"]


def test_an_edited_article_counts_from_when_it_was_seen():
    rows = [proj(24, seen="2026-12-18T16:20:00"), proj(28, seen="2026-12-18T20:25:00")]
    early, late = pred(), pred(logged_at="2026-12-18T20:20:00Z")
    assert E.ensemble_row(early, [], projections=rows)["projection_mid_m"] == 24.0
    assert E.ensemble_row(late, [], projections=rows)["projection_mid_m"] == 28.0


def test_both_run_paths_fetch_before_combining():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for path in ("box-office-tracker/scripts/run_forecast.sh", ".github/workflows/box-office-pipeline.yml"):
        with open(os.path.join(root, path)) as fh:
            text = fh.read()
        assert 0 < text.index("scripts/fetch_trade_projections.py") < text.index("python3 scripts/ensemble_forecast.py")
    import stage_finalize_outputs as S
    assert "box-office-tracker/data/trade-projections.csv" in S.FORECAST_OUTPUT_FILES
