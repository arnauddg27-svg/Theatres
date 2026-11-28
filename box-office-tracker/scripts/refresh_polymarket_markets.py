#!/usr/bin/env python3
"""Refresh data/polymarket-markets.csv from the forecast-only job.

The market list (bracket questions and the rules text that states each
market's settlement dates) was written only by the AMC scrape legs and by
collect-links. The forecast job reads it -- forecast_windows.market_frame()
decides from it whether a market settles on other dates than the model's --
so a market listed after the last scrape run was invisible to it. This is the
same fetch, selection and save those phases use, for the weekend the forecast
is about to run on.

Advisory: any failure prints a ::warning:: and exits 0.
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def collection_weekend(scraper, now_utc):
    """The weekend the lanes and predict.live_weekend_titles are on."""
    local = now_utc.replace(tzinfo=None)
    if now_utc.weekday() == 0 and now_utc.hour < 12:        # Sunday evening in the US
        return scraper.opening_weekend_friday(local)
    return scraper.phase1_weekend_anchor(local, full_weekend=True)


def main(now_utc=None):
    try:
        import scraper
        now_utc = now_utc or datetime.now(timezone.utc)
        weekend = collection_weekend(scraper, now_utc)
        live = scraper.fetch_polymarket_box_office()
        markets = scraper.select_collection_markets(
            live, now_utc.replace(tzinfo=None), "forecast",
            weekend_override=weekend, prefer_live_markets=now_utc.weekday() in (0, 1, 2))
        with_brackets = [m for m in markets or [] if m.get("bracket_markets")]
        if not with_brackets:
            print(f"polymarket markets: none listed for {weekend}; file unchanged")
            return 0
        scraper.save_polymarket_data(with_brackets, weekend_of=weekend)
        print(f"polymarket markets: {len(with_brackets)} film(s) for {weekend} checked into data/polymarket-markets.csv")
    except Exception as exc:
        print(f"::warning::polymarket market list not refreshed ({type(exc).__name__}: {exc}); "
              "the forecast uses the list on file")
    return 0


if __name__ == "__main__":
    sys.exit(main())
