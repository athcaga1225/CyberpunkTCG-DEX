#!/usr/bin/env python3
"""Daily Retail starter-deck prices from TCGCSV (TCGplayer market price).

Updates retail-starter-prices.json for The Heist (SD01, TCGplayer group 24859)
and Embracing Power (SD02, group 24858), and appends one dated point per card
to retail-starter-price-history.json.

Rules (same as the rest of the project):
  * Each card is matched by the TCGplayer product ID already recorded in
    retail-starter-catalog.json, then checked against TCGCSV's product name
    (similarity >= 0.80) and collector number. Any mismatch aborts the run.
  * A card with no TCGplayer market price keeps its previous value (or stays
    blank); nothing is copied from Beta or booster printings.
  * The observation date is the TCGCSV build date, not the run date.
  * Exits quietly when retail-starter-catalog.json does not exist (branches
    without the starter feature).

History backfill: with --archive-from DATE, any day from DATE to the day
before today's observation that has no history point at all is filled from
TCGCSV's daily archive (https://tcgcsv.com/archive/tcgplayer/prices-DATE.ppmd.7z,
needs the 7z tool). Days already present are never downloaded again, so this is
cheap to leave on.

Usage:
  python scripts/update-retail-starter-prices.py [--fixtures DIR] [--archive-from 2026-11-06]
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
import shutil
import subprocess
import tempfile
from pathlib import Path

BASE_URL = "https://tcgcsv.com"
CATEGORY_ID = 92
GROUPS = {"heist": 24859, "power": 24858}
USER_AGENT = "CyberDEX/1.0 (+https://github.com/athcaga1225/CyberpunkTCG-DEX)"
SOURCE_NAME = "TCGCSV / TCGplayer US market price"
NAME_SIMILARITY_MIN = 0.80

CATALOG = Path("retail-starter-catalog.json")
PRICES = Path("retail-starter-prices.json")
HISTORY = Path("retail-starter-price-history.json")


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def normalize(name: str) -> str:
    name = unicodedata.normalize("NFKD", name)
    name = re.sub(r"\([^)]*\)", " ", name).lower().replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", name).split())


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def extended(product: dict, key: str):
    for item in product.get("extendedData") or []:
        if item.get("name") == key:
            return item.get("value")
    return None


class Fetcher:
    def __init__(self, fixtures: Path | None):
        self.fixtures = fixtures
        self.count = 0

    def text(self, path: str) -> str:
        if self.fixtures:
            return (self.fixtures / path.strip("/").replace("/", "__")).read_text(encoding="utf-8")
        import urllib.request

        error = None
        for attempt in range(4):
            if self.count:
                time.sleep(0.15)
            self.count += 1
            try:
                request = urllib.request.Request(BASE_URL + path, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(request, timeout=30) as response:
                    return response.read().decode("utf-8")
            except Exception as exc:
                error = exc
                time.sleep(2 * (attempt + 1))
        raise SystemExit(f"Could not fetch {path}: {error}")

    def json(self, path: str):
        payload = json.loads(self.text(path))
        if isinstance(payload, dict) and (payload.get("success") is False or payload.get("errors")):
            raise SystemExit(f"TCGCSV error for {path}: {payload.get('errors')}")
        return payload


def backfill(history: dict, catalog: dict, prices: dict, start: date, end: date) -> None:
    import urllib.request

    present = {p["date"] for cards in history["sets"].values() for series in cards.values() for p in series}
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    missing = [d.isoformat() for d in days if d.isoformat() not in present]
    if not missing:
        return
    print(f"Backfilling {len(missing)} archive days: {missing[0]} .. {missing[-1]}")
    work = Path(tempfile.mkdtemp(prefix="starter-archive-"))
    try:
        for day in missing:
            target = work / f"{day}.7z"
            url = f"{BASE_URL}/archive/tcgplayer/prices-{day}.ppmd.7z"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=60) as response, target.open("wb") as out:
                    shutil.copyfileobj(response, out)
            except Exception as exc:
                print(f"  {day}: no archive ({exc})")
                continue
            subprocess.run(["7z", "x", "-y", f"-o{work}", str(target), f"{day}/{CATEGORY_ID}/*", "-r"],
                           check=True, stdout=subprocess.DEVNULL)
            added = 0
            for set_key, group in GROUPS.items():
                path = work / day / str(CATEGORY_ID) / str(group) / "prices"
                if not path.exists():
                    continue
                payload = load(path)
                rows: dict[int, dict[str, dict]] = {}
                for row in payload.get("results", payload) if isinstance(payload, dict) else payload:
                    rows.setdefault(row["productId"], {})[row.get("subTypeName") or "Normal"] = row
                series_set = history["sets"].setdefault(set_key, {})
                for code, card in catalog["sets"][set_key]["cards"].items():
                    printings = {k: v.get("marketPrice") for k, v in rows.get(card.get("tcgplayerProductId"), {}).items()
                                 if v.get("marketPrice") is not None}
                    if not printings:
                        continue
                    want = (prices["sets"][set_key]["prices"].get(code) or {}).get("printing")
                    printing = want if want in printings else ("Normal" if "Normal" in printings else next(iter(printings)))
                    series = series_set.setdefault(code, [])
                    if any(p["date"] == day for p in series):
                        continue
                    series.append({"date": day, "usd": round(float(printings[printing]), 2)})
                    series.sort(key=lambda p: p["date"])
                    added += 1
            print(f"  {day}: {added} points")
            target.unlink(missing_ok=True)
            shutil.rmtree(work / day, ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixtures", type=Path)
    parser.add_argument("--archive-from", help="fill missing history days from TCGCSV archives starting at this date")
    args = parser.parse_args()

    if not CATALOG.exists():
        print("No retail-starter-catalog.json on this branch; nothing to do.")
        return 0

    fetch = Fetcher(args.fixtures)
    updated = fetch.text("/last-updated.txt").strip()
    day = datetime.fromisoformat(updated.replace("Z", "+00:00")).astimezone(timezone.utc).date().isoformat()

    catalog = load(CATALOG)
    prices = load(PRICES)
    history = load(HISTORY) if HISTORY.exists() else {
        "kind": "observed market price history (not individual transactions)",
        "source": SOURCE_NAME,
        "sets": {},
    }

    problems: list[str] = []
    report: list[str] = []
    staged: dict[str, dict[str, tuple[float, str, str]]] = {}
    for set_key, group in GROUPS.items():
        cards = catalog["sets"][set_key]["cards"]
        products = {p["productId"]: p for p in fetch.json(f"/tcgplayer/{CATEGORY_ID}/{group}/products")["results"]}
        rows: dict[int, dict[str, dict]] = {}
        for row in fetch.json(f"/tcgplayer/{CATEGORY_ID}/{group}/prices")["results"]:
            rows.setdefault(row["productId"], {})[row.get("subTypeName") or "Normal"] = row
        old = prices["sets"][set_key]["prices"]
        staged[set_key] = {}
        for code, card in cards.items():
            pid = card.get("tcgplayerProductId")
            product = products.get(pid)
            if product is None:
                problems.append(f"{set_key} {code}: product {pid} not in TCGCSV group {group}")
                continue
            score = similarity(product.get("name", ""), card["name"])
            if score < NAME_SIMILARITY_MIN:
                problems.append(f"{set_key} {code}: name '{product.get('name')}' vs '{card['name']}' ({score:.2f})")
            number = (extended(product, "Number") or "").strip()
            digits = re.sub(r"\D", "", number)
            if digits and int(digits) != int(re.sub(r"\D", "", code)):
                problems.append(f"{set_key} {code}: TCGplayer number {number}")
            printings = {k: v.get("marketPrice") for k, v in rows.get(pid, {}).items()}
            priced = {k: v for k, v in printings.items() if v is not None}
            if not priced:
                continue
            want = (old.get(code) or {}).get("printing")
            printing = want if want in priced else ("Normal" if "Normal" in priced else next(iter(priced)))
            staged[set_key][code] = (round(float(priced[printing]), 2), printing, product.get("url") or card.get("sourceUrl"))

    if problems:
        print("Validation failed; nothing written:\n  " + "\n  ".join(problems))
        return 1

    for set_key, group in GROUPS.items():
        target = prices["sets"][set_key]
        target["prices"] = dict(target["prices"])
        series_set = history["sets"].setdefault(set_key, {})
        for code, (usd, printing, url) in sorted(staged[set_key].items()):
            before = target["prices"].get(code, {}).get("usd")
            target["prices"][code] = {
                "usd": usd,
                "printing": printing,
                "name": catalog["sets"][set_key]["cards"][code]["name"],
                "observedDate": day,
                "source": SOURCE_NAME,
                "sourceUrl": url,
                "condition": "Ungraded market reference",
            }
            series = series_set.setdefault(code, [])
            point = next((p for p in series if p["date"] == day), None)
            if point:
                point["usd"] = usd
            else:
                series.append({"date": day, "usd": usd})
                series.sort(key=lambda p: p["date"])
            if before != usd:
                report.append(f"{set_key} {code}: {before} -> {usd}")
        target["prices"] = dict(sorted(target["prices"].items()))
        target["observedDate"] = day
        target["sourceUrl"] = f"https://www.tcgplayer.com/search/cyberpunk-tcg/product?setName=all&productLineName=cyberpunk-tcg&groupId={group}"
        print(f"{set_key}: {len(staged[set_key])}/{len(catalog['sets'][set_key]['cards'])} cards priced")

    if args.archive_from and not args.fixtures:
        backfill(history, catalog, prices, date.fromisoformat(args.archive_from), date.fromisoformat(day) - timedelta(days=1))

    prices["source"] = SOURCE_NAME
    prices["kind"] = "daily observed market-price reference"
    prices["notes"] = ("Retail starter printings only, matched by TCGplayer product ID. Cards with no TCGplayer "
                       "market price stay blank; Beta or booster prices are never substituted.")
    prices["observedDate"] = day
    save(PRICES, prices)
    save(HISTORY, history)
    print(f"Observed {day}; {len(report)} price changes")
    for line in report:
        print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
