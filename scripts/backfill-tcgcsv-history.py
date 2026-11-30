#!/usr/bin/env python3
"""Fill gaps in the site's price history from TCGCSV's daily price archives.

TCGCSV keeps one archive per day of every TCGplayer price it published:
  https://tcgcsv.com/archive/tcgplayer/prices-YYYY-MM-DD.ppmd.7z
  -> YYYY-MM-DD/<categoryId>/<groupId>/prices   (same JSON as the live API)

This script only ADDS points for dates a card does not already have; existing
ValueMyCard observations are never changed. Product IDs and printings come
from the validated shadow data in tcgcsv/*.json (name / number / rarity were
checked there), so no new matching is done here.

It also refreshes a card's current price when that price is older than
STALE_DAYS and the archive has a newer market price (this is what fixes the
Beta box toppers T001–T006, which ValueMyCard stopped reporting on 11/21).

Usage:
  python scripts/backfill-tcgcsv-history.py --start 2026-11-21 --end 2026-11-29
  python scripts/backfill-tcgcsv-history.py --days 7          # last 7 archive days
  python scripts/backfill-tcgcsv-history.py ... --archives DIR  # pre-extracted, offline
  python scripts/backfill-tcgcsv-history.py ... --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ARCHIVE_URL = "https://tcgcsv.com/archive/tcgplayer/prices-{day}.ppmd.7z"
USER_AGENT = "CyberDEX/1.0 (+https://github.com/athcaga1225/CyberpunkTCG-DEX)"
CATEGORY_ID = 92
SOURCE_NAME = "TCGCSV archive / TCGplayer US market price"
STALE_DAYS = 3

EDITIONS = {
    "beta": {
        "shadow": Path("tcgcsv/beta-prices.json"),
        "prices": Path("prices.json"),
        "history": Path("price-history.json"),
        "groups": (24845, 24848),
        "history_has_url": False,
    },
    "retail": {
        "shadow": Path("tcgcsv/retail-prices.json"),
        "prices": Path("retail-prices.json"),
        "history": Path("retail-price-history.json"),
        "groups": (24855, 24857),
        "history_has_url": True,
    },
}


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def printing_of(value) -> str | None:
    if not value:
        return None
    for word in ("Foil", "Normal"):
        if str(value).strip().endswith(word):
            return word
    return str(value)


def days_between(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def fetch_archive(day: str, workdir: Path) -> Path | None:
    """Download and extract one day's archive; return the extracted day folder or None if absent."""
    target = workdir / f"prices-{day}.ppmd.7z"
    request = urllib.request.Request(ARCHIVE_URL.format(day=day), headers={"User-Agent": USER_AGENT})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response, target.open("wb") as out:
                shutil.copyfileobj(response, out)
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                print(f"  {day}: no archive (404)")
                return None
            error = exc
        except Exception as exc:  # network error
            error = exc
        time.sleep(3 * (attempt + 1))
    else:
        raise SystemExit(f"Could not download archive for {day}: {error}")
    subprocess.run(["7z", "x", "-y", f"-o{workdir}", str(target), f"{day}/{CATEGORY_ID}/*", "-r"],
                   check=True, stdout=subprocess.DEVNULL)
    target.unlink()
    folder = workdir / day
    return folder if folder.exists() else None


def read_prices(day_dir: Path, group: int) -> dict[int, dict[str, dict]]:
    path = day_dir / str(CATEGORY_ID) / str(group) / "prices"
    if not path.exists():
        return {}
    payload = load(path)
    rows = payload.get("results", payload) if isinstance(payload, dict) else payload
    out: dict[int, dict[str, dict]] = {}
    for row in rows:
        out.setdefault(row["productId"], {})[row.get("subTypeName") or "Normal"] = row
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--archives", type=Path, help="folder holding pre-extracted YYYY-MM-DD/ dirs")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    end = date.fromisoformat(args.end) if args.end else yesterday
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=args.days - 1)
    print(f"Backfilling {start} .. {end}")

    # Product id + printing per site code, from the validated shadow data and the live printing.
    plan = {}
    for key, cfg in EDITIONS.items():
        shadow = {k: v for k, v in load(cfg["shadow"])["prices"].items() if isinstance(v, dict) and "productId" in v}
        site = load(cfg["prices"])
        history = load(cfg["history"])
        missing = sorted(set(history["cards"]) - set(shadow))
        if missing:
            raise SystemExit(f"{key}: no validated TCGCSV product for {', '.join(missing)}")
        plan[key] = (cfg, shadow, site, history)

    workdir = Path(tempfile.mkdtemp(prefix="tcgcsv-archive-"))
    report = {key: {"added": 0, "cards": set(), "refreshed": []} for key in EDITIONS}
    latest: dict[str, dict[str, tuple[str, float, str]]] = {key: {} for key in EDITIONS}
    try:
        for d in days_between(start, end):
            day = d.isoformat()
            day_dir = (args.archives / day) if args.archives else fetch_archive(day, workdir)
            if not day_dir or not day_dir.exists():
                continue
            for key, (cfg, shadow, site, history) in plan.items():
                rows = {}
                for group in cfg["groups"]:
                    rows.update(read_prices(day_dir, group))
                if not rows:
                    print(f"  {day} {key}: no Cyberpunk prices in archive")
                    continue
                for code, series in history["cards"].items():
                    item = shadow[code]
                    printings = rows.get(item["productId"], {})
                    want = printing_of(site["prices"].get(code, {}).get("printing")) or item.get("printing")
                    row = printings.get(want) or (next(iter(printings.values())) if len(printings) == 1 else None)
                    usd = row.get("marketPrice") if row else None
                    if usd is None:
                        continue
                    usd = round(float(usd), 2)
                    url = item.get("sourceUrl")
                    latest[key][code] = (day, usd, url)
                    if any(p.get("date") == day for p in series):
                        continue
                    point = {"date": day, "usd": usd, "source": "tcgcsv"}
                    if cfg["history_has_url"]:
                        point["sourceUrl"] = url
                    series.append(point)
                    series.sort(key=lambda p: p["date"])
                    report[key]["added"] += 1
                    report[key]["cards"].add(code)
            if not args.archives:
                shutil.rmtree(day_dir, ignore_errors=True)

        stale_before = (end - timedelta(days=STALE_DAYS)).isoformat()
        for key, (cfg, shadow, site, history) in plan.items():
            for code, current in site["prices"].items():
                if code not in latest[key]:
                    continue
                day, usd, url = latest[key][code]
                if current.get("observedDate", "0000-00-00") < stale_before and day > current.get("observedDate", ""):
                    report[key]["refreshed"].append(f"{code} {current.get('observedDate')} ${current.get('usd')} -> {day} ${usd}")
                    current.update({"usd": usd, "observedDate": day})
                    for field in ("source", "sourceName"):
                        if field in current:
                            current[field] = SOURCE_NAME
                    if "sourceUrl" in current:
                        current["sourceUrl"] = url
            if not args.dry_run:
                save(cfg["history"], history)
                save(cfg["prices"], site)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    lines = [f"## TCGCSV history backfill {start} .. {end}", ""]
    for key, r in report.items():
        lines.append(f"- **{key}**: {r['added']} points added across {len(r['cards'])} cards")
        for line in r["refreshed"]:
            lines.append(f"  - current price refreshed: {line}")
    text = "\n".join(lines)
    print(text)
    summary = Path(os.environ.get("GITHUB_STEP_SUMMARY", "/dev/null"))
    with summary.open("a", encoding="utf-8") as fh:
        fh.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
