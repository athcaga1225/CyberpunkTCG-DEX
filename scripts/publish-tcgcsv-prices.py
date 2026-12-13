#!/usr/bin/env python3
"""Publish TCGCSV (TCGplayer market price) data as the site's main-series prices.

Reads the validated output of scripts/update-tcgcsv-prices.py (tcgcsv/beta-prices.json,
tcgcsv/retail-prices.json; every card already matched by number, name and rarity) and
updates the files the site reads:

  prices.json / price-history.json                Beta (main set + Box Toppers T001-T006)
  retail-prices.json / retail-price-history.json  Retail (main set + Box Toppers)

Rules:
  * Only cards with a TCGplayer market price are updated; a card without one keeps its
    previous value and date (nothing is copied across editions).
  * The observation date is TCGCSV's build date, not the run date.
  * One history point per card per date; an existing point for that date is replaced.
  * Existing per-card fields are kept; usd, observedDate, source and the TCGplayer product
    URL (used by the site's TCGplayer button) are updated.
  * Aborts without writing if the TCGCSV snapshot does not cover every site card.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SOURCE = "TCGCSV / TCGplayer US market price"
EDITIONS = {
    "beta": (Path("tcgcsv/beta-prices.json"), Path("prices.json"), Path("price-history.json")),
    "retail": (Path("tcgcsv/retail-prices.json"), Path("retail-prices.json"), Path("retail-price-history.json")),
}


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def printing_word(value) -> str | None:
    text = str(value or "").strip()
    for word in ("Foil", "Normal"):
        if text.endswith(word):
            return word
    return text or None


def main() -> int:
    plans = []
    for edition, (shadow_path, prices_path, history_path) in EDITIONS.items():
        shadow = load(shadow_path)
        site = load(prices_path)
        history = load(history_path)
        snapshot = shadow["prices"]
        missing = sorted(set(site["prices"]) - set(snapshot))
        if missing:
            print(f"{edition}: TCGCSV snapshot is missing {', '.join(missing)}; nothing written.")
            return 1
        plans.append((edition, shadow, site, history, prices_path, history_path))

    for edition, shadow, site, history, prices_path, history_path in plans:
        day = shadow["observedDate"]
        updated = kept = 0
        for code, current in site["prices"].items():
            item = shadow["prices"][code]
            usd = item.get("usd")
            if usd is None:
                kept += 1
                continue
            usd = round(float(usd), 2)
            if printing_word(current.get("printing")) != item.get("printing"):
                current["printing"] = item.get("printing")
            current["usd"] = usd
            current["observedDate"] = day
            current["sourceUrl"] = item["sourceUrl"]
            current["productId"] = item["productId"]
            if "sourceName" in current or edition == "retail":
                current["sourceName"] = SOURCE
            if "source" in current or edition == "beta":
                current["source"] = SOURCE
            series = history["cards"].setdefault(code, [])
            point = next((p for p in series if p.get("date") == day), None)
            new_point = {"date": day, "usd": usd, "source": "tcgcsv"}
            if edition == "retail":
                new_point["sourceUrl"] = item["sourceUrl"]
            if point:
                point.clear()
                point.update(new_point)
            else:
                series.append(new_point)
                series.sort(key=lambda p: p["date"])
            updated += 1

        site["observedDate"] = max(p.get("observedDate", "") for p in site["prices"].values())
        if edition == "beta":
            site["source"] = SOURCE
            site["sourceUrl"] = "https://tcgcsv.com/tcgplayer/92/groups"
            site["kind"] = "daily TCGplayer market-price snapshot"
            site["notes"] = ("Welcome to Night City Beta main set and Box Toppers. TCGplayer US market price via TCGCSV "
                             "(category 92, groups 24845 and 24848), matched by product ID. Market references, not "
                             "completed sales. Up to 2026-12-03 these came from ValueMyCard.")
            history["source"] = "ValueMyCard (to 2026-12-03), then TCGCSV / TCGplayer US market price"
        else:
            site["notes"] = ("Welcome to Night City Retail main set and Box Toppers. TCGplayer US market price via TCGCSV "
                             "(category 92, groups 24855 and 24857), matched by product ID. Quote dates are TCGCSV build "
                             "dates. Not completed sales; Beta prices are never substituted. Up to 2026-12-03 these came "
                             "from ValueMyCard.")
        save(prices_path, site)
        save(history_path, history)
        print(f"{edition}: {updated} cards updated to {day}, {kept} kept (no TCGplayer market price)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
