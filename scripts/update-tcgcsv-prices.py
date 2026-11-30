#!/usr/bin/env python3
"""TCGCSV shadow price collector for CyberDEX.

Pulls TCGplayer market data for Cyberpunk TCG (categoryId 92) from TCGCSV
(https://tcgcsv.com) and writes it to the tcgcsv/ folder ONLY. It never touches
prices.json, retail-prices.json or their history files, so the live site keeps
using the existing ValueMyCard data while the two sources are compared.

Data rules (same as the rest of the project):
  * Only source-backed values are written. A null marketPrice stays null.
  * The observation date is the TCGCSV build date, never the run date.
  * If TCGCSV has not rebuilt since the last run, nothing is written.
  * If any expected card is missing, duplicated or fails the name / rarity
    check, the run aborts and nothing is written.

Usage:
  python scripts/update-tcgcsv-prices.py            # normal daily run
  python scripts/update-tcgcsv-prices.py --force    # ignore the freshness check
  python scripts/update-tcgcsv-prices.py --fixtures DIR   # offline test data
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

BASE_URL = "https://tcgcsv.com"
CATEGORY_ID = 92  # Cyberpunk TCG
USER_AGENT = "CyberDEX/1.0 (+https://github.com/athcaga1225/CyberpunkTCG-DEX)"
REQUEST_GAP_SECONDS = 0.15  # TCGCSV asks for >= 100 ms between requests
NAME_SIMILARITY_MIN = 0.80
SOURCE_NAME = "TCGCSV / TCGplayer US market price"

# TCGplayer rarity code -> rarity name used in card-catalog.json.
# Codes not listed here are not checked (reported as a warning instead).
RARITY_CODES = {
    "C": "Common",
    "UC": "Uncommon",
    "R": "Rare",
    "E": "Epic",
    "S": "Secret",
    "IL": "Iconic Legend",
    "IO": "Iconic Other",
    "IS": "Iconic Secret",
}
TOPPER_RARITY = "NR"
TOPPER_CODES = [f"T{n:03d}" for n in range(1, 7)]

EDITIONS = {
    "beta": {
        "label": "Welcome to Night City — Beta",
        "main_group": 24845,
        "topper_group": 24848,
        "site_file": "prices.json",
        # Beta numbers on TCGplayer already look like "B001", "B005a".
        "main_code": lambda number: number.upper(),
        "catalog_key": lambda code: code,
    },
    "retail": {
        "label": "Welcome to Night City — Retail",
        "main_group": 24855,
        "topper_group": 24857,
        "site_file": "retail-prices.json",
        # Retail numbers look like "001", "005a"; the site keys them "001", "005A".
        "main_code": lambda number: number.upper(),
        "catalog_key": lambda code: "B" + code,
    },
}


class CollectError(RuntimeError):
    """Raised when the source data is incomplete or fails validation."""


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
class Fetcher:
    def __init__(self, fixtures: Path | None = None):
        self.fixtures = fixtures
        self.session = None
        self.requests_made = 0
        if fixtures is None:
            import requests  # imported lazily so fixture tests need no network

            self.session = requests.Session()
            self.session.headers["User-Agent"] = USER_AGENT

    def _fixture_path(self, path: str) -> Path:
        return self.fixtures / path.strip("/").replace("/", "__")

    def text(self, path: str) -> str:
        if self.fixtures is not None:
            return self._fixture_path(path).read_text(encoding="utf-8")
        last_error = None
        for attempt in range(4):
            if self.requests_made:
                time.sleep(REQUEST_GAP_SECONDS)
            self.requests_made += 1
            try:
                response = self.session.get(BASE_URL + path, timeout=30)
                if response.status_code == 200:
                    return response.text
                last_error = f"HTTP {response.status_code}"
            except Exception as exc:  # network error
                last_error = str(exc)
            time.sleep(2 * (attempt + 1))
        raise CollectError(f"Could not fetch {path}: {last_error}")

    def json(self, path: str) -> dict:
        payload = json.loads(self.text(path))
        if payload.get("success") is False or payload.get("errors"):
            raise CollectError(f"TCGCSV reported an error for {path}: {payload.get('errors')}")
        return payload


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def normalize_name(name: str) -> str:
    name = unicodedata.normalize("NFKD", name)
    name = re.sub(r"\([^)]*\)", " ", name)  # drop "(Epic)", "(a)" etc.
    name = name.lower().replace("&", " and ")
    name = re.sub(r"[^a-z0-9]+", " ", name)
    return " ".join(name.split())


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, normalize_name(a), normalize_name(b)).ratio()


def extended(product: dict, key: str) -> str | None:
    for item in product.get("extendedData") or []:
        if item.get("name") == key:
            value = item.get("value")
            return str(value).strip() if value is not None else None
    return None


def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def printing_of(value) -> str | None:
    """Beta prices.json stores e.g. 'Welcome to Night City Beta B001 Epic Foil'."""
    if not value:
        return None
    for word in ("Foil", "Normal"):
        if str(value).strip().endswith(word):
            return word
    return str(value)


def money(value):
    return None if value is None else round(float(value), 2)


# --------------------------------------------------------------------------- #
# Collection
# --------------------------------------------------------------------------- #
def group_snapshot(fetcher: Fetcher, group_id: int):
    products = fetcher.json(f"/tcgplayer/{CATEGORY_ID}/{group_id}/products")["results"]
    prices = fetcher.json(f"/tcgplayer/{CATEGORY_ID}/{group_id}/prices")["results"]
    prices_by_product: dict[int, dict[str, dict]] = {}
    for row in prices:
        sub = row.get("subTypeName") or "Normal"
        prices_by_product.setdefault(row["productId"], {})[sub] = row
    return products, prices_by_product


def choose_printing(price_rows: dict[str, dict], previous_printing: str | None):
    """Pick which printing represents the card, without inventing anything."""
    if not price_rows:
        return None, None
    with_market = {k: v for k, v in price_rows.items() if v.get("marketPrice") is not None}
    pool = with_market or price_rows
    if previous_printing in pool:
        return previous_printing, pool[previous_printing]
    if len(pool) == 1:
        return next(iter(pool.items()))
    if "Normal" in pool:
        return "Normal", pool["Normal"]
    key = sorted(pool)[0]
    return key, pool[key]


def build_entry(product: dict, price_rows: dict[str, dict], previous: dict | None, observed: str, updated_at: str):
    printing, row = choose_printing(price_rows, printing_of((previous or {}).get("printing")))
    entry = {
        "usd": money(row.get("marketPrice")) if row else None,
        "printing": printing,
        "observedDate": observed,
        "sourceName": SOURCE_NAME,
        "sourceUrl": product.get("url") or f"https://www.tcgplayer.com/product/{product['productId']}",
        "priceType": "market_reference",
        "productId": product["productId"],
        "tcgplayerName": product.get("name"),
        "lowPrice": money(row.get("lowPrice")) if row else None,
        "midPrice": money(row.get("midPrice")) if row else None,
        "sourceUpdatedAt": updated_at,
    }
    if len(price_rows) > 1:
        entry["printings"] = {
            sub: {
                "market": money(r.get("marketPrice")),
                "low": money(r.get("lowPrice")),
                "mid": money(r.get("midPrice")),
            }
            for sub, r in sorted(price_rows.items())
        }
    return entry


def collect_edition(fetcher, key, cfg, catalog_cards, site_prices, observed, updated_at):
    errors: list[str] = []
    warnings: list[str] = []
    result: dict[str, dict] = {}
    previous = site_prices.get("prices", {})

    expected_main = {}
    for cat_key, card in catalog_cards.items():
        if cat_key.startswith("B"):
            code = cat_key if key == "beta" else cat_key[1:]
            expected_main[code] = card

    # ---- main set -------------------------------------------------------- #
    products, prices = group_snapshot(fetcher, cfg["main_group"])
    seen: dict[str, int] = {}
    for product in products:
        number = extended(product, "Number")
        if not number:
            continue  # sealed product (boxes, packs, kits)
        code = cfg["main_code"](number)
        if code not in expected_main:
            warnings.append(f"{key}: ignored unexpected card number {number} ({product.get('name')})")
            continue
        if code in seen:
            errors.append(f"{key}: duplicate card number {code} (products {seen[code]} and {product['productId']})")
            continue
        seen[code] = product["productId"]

        card = expected_main[code]
        score = similarity(product.get("name", ""), card.get("name", ""))
        if score < NAME_SIMILARITY_MIN:
            errors.append(
                f"{key}: {code} name mismatch ({score:.2f}): TCGplayer '{product.get('name')}' vs catalog '{card.get('name')}'"
            )
            continue

        rarity_code = extended(product, "Rarity")
        expected_rarity = RARITY_CODES.get(rarity_code or "")
        if expected_rarity is None:
            warnings.append(f"{key}: {code} rarity code '{rarity_code}' not checked")
        elif card.get("rarity") and expected_rarity != card["rarity"]:
            errors.append(f"{key}: {code} rarity mismatch: TCGplayer {rarity_code} vs catalog {card['rarity']}")
            continue

        result[code] = build_entry(product, prices.get(product["productId"], {}), previous.get(code), observed, updated_at)

    missing = sorted(set(expected_main) - set(seen))
    if missing:
        errors.append(f"{key}: {len(missing)} catalog cards not found on TCGCSV: {', '.join(missing[:20])}")

    # ---- box toppers ----------------------------------------------------- #
    products, prices = group_snapshot(fetcher, cfg["topper_group"])
    topper_seen: dict[str, int] = {}
    for product in products:
        number = extended(product, "Number")
        if not number:
            continue
        digits = re.sub(r"\D", "", number)
        code = f"T{int(digits):03d}" if digits else None
        if code not in TOPPER_CODES:
            warnings.append(f"{key}: ignored unexpected topper number {number}")
            continue
        if code in topper_seen:
            errors.append(f"{key}: duplicate topper {code}")
            continue
        rarity_code = extended(product, "Rarity")
        if rarity_code != TOPPER_RARITY:
            errors.append(f"{key}: topper {code} has rarity {rarity_code}, expected {TOPPER_RARITY}")
            continue
        topper_seen[code] = product["productId"]
        catalog_topper = catalog_cards.get(code)
        if catalog_topper and similarity(product.get("name", ""), catalog_topper.get("name", "")) < NAME_SIMILARITY_MIN:
            warnings.append(f"{key}: topper {code} name differs from catalog: '{product.get('name')}'")
        result[code] = build_entry(product, prices.get(product["productId"], {}), previous.get(code), observed, updated_at)

    missing_toppers = sorted(set(TOPPER_CODES) - set(topper_seen))
    if missing_toppers:
        errors.append(f"{key}: toppers not found on TCGCSV: {', '.join(missing_toppers)}")

    return result, errors, warnings


# --------------------------------------------------------------------------- #
# Comparison report
# --------------------------------------------------------------------------- #
def compare(edition: str, tcgcsv_prices: dict, site_prices: dict):
    site = site_prices.get("prices", {})
    rows = []
    for code in sorted(set(tcgcsv_prices) | set(site)):
        new = tcgcsv_prices.get(code, {})
        old = site.get(code, {})
        a, b = old.get("usd"), new.get("usd")
        diff = pct = None
        if a is not None and b is not None:
            diff = round(b - a, 2)
            pct = round(diff / a * 100, 1) if a else None
        flagged = (
            a is None
            or b is None
            or (diff is not None and abs(diff) >= 0.5 and (pct is None or abs(pct) >= 25))
            or (printing_of(old.get("printing")) and new.get("printing")
                and printing_of(old.get("printing")) != new["printing"])
        )
        rows.append({
            "code": code,
            "siteUsd": a,
            "siteDate": old.get("observedDate"),
            "sitePrinting": printing_of(old.get("printing")),
            "tcgcsvUsd": b,
            "tcgcsvLow": new.get("lowPrice"),
            "tcgcsvPrinting": new.get("printing"),
            "diff": diff,
            "pct": pct,
            "flagged": bool(flagged),
        })
    both = [r for r in rows if r["diff"] is not None]
    summary = {
        "edition": edition,
        "cardsCompared": len(both),
        "exactMatches": sum(1 for r in both if r["diff"] == 0),
        "within5pct": sum(1 for r in both if r["pct"] is not None and abs(r["pct"]) <= 5),
        "flagged": sum(1 for r in rows if r["flagged"]),
        "medianAbsPct": None,
    }
    pcts = sorted(abs(r["pct"]) for r in both if r["pct"] is not None)
    if pcts:
        mid = len(pcts) // 2
        summary["medianAbsPct"] = pcts[mid] if len(pcts) % 2 else round((pcts[mid - 1] + pcts[mid]) / 2, 1)
    return summary, rows


def fmt(value, prefix="$"):
    return "—" if value is None else f"{prefix}{value:,.2f}"


def write_report(path: Path, updated_at: str, reports: dict):
    lines = [
        "# TCGCSV vs 現行價格比對報告",
        "",
        f"- TCGCSV 資料建置時間：`{updated_at}`",
        f"- 產生時間（UTC）：`{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}`",
        "- 現行價格＝網站正在使用的 ValueMyCard 資料；TCGCSV＝TCGplayer marketPrice。",
        "- 標記條件：任一邊缺價、版本（Normal/Foil）不同，或差額 ≥ US$0.50 且差幅 ≥ 25%。",
        "",
    ]
    for edition, (summary, rows) in reports.items():
        lines += [
            f"## {edition.capitalize()}",
            "",
            f"- 兩邊都有價格：{summary['cardsCompared']} 張",
            f"- 完全相同：{summary['exactMatches']} 張",
            f"- 差幅 5% 以內：{summary['within5pct']} 張",
            f"- 差幅中位數：{summary['medianAbsPct'] if summary['medianAbsPct'] is not None else '—'}%",
            f"- 需要人工確認：{summary['flagged']} 張",
            "",
        ]
        flagged = [r for r in rows if r["flagged"]]
        if flagged:
            lines += [
                "| 卡號 | 現行 | 現行日期 | TCGCSV market | TCGCSV low | 版本（現行→TCGCSV） | 差額 | 差幅 |",
                "|---|---|---|---|---|---|---|---|",
            ]
            for r in flagged:
                pct = "—" if r["pct"] is None else f"{r['pct']:+.1f}%"
                diff = "—" if r["diff"] is None else f"{r['diff']:+.2f}"
                lines.append(
                    f"| {r['code']} | {fmt(r['siteUsd'])} | {r['siteDate'] or '—'} | {fmt(r['tcgcsvUsd'])} | "
                    f"{fmt(r['tcgcsvLow'])} | {r['sitePrinting'] or '—'} → {r['tcgcsvPrinting'] or '—'} | {diff} | {pct} |"
                )
            lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--force", action="store_true", help="run even if TCGCSV has not rebuilt")
    parser.add_argument("--fixtures", type=Path, help="read TCGCSV responses from this folder (offline test)")
    args = parser.parse_args()

    root: Path = args.root
    out_dir = root / "tcgcsv"
    state_path = out_dir / "state.json"
    state = load_json(state_path, {})

    fetcher = Fetcher(args.fixtures)
    updated_at = fetcher.text("/last-updated.txt").strip()
    try:
        updated_dt = datetime.strptime(updated_at, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        print(f"ERROR: unexpected last-updated.txt value: {updated_at!r}", file=sys.stderr)
        return 1
    observed = updated_dt.astimezone(timezone.utc).strftime("%Y-%m-%d")

    if not args.force and state.get("sourceUpdatedAt") == updated_at:
        print(f"TCGCSV has not rebuilt since {updated_at}; nothing to do.")
        return 0

    catalog = load_json(root / "card-catalog.json", None)
    if not catalog or "cards" not in catalog:
        print("ERROR: card-catalog.json missing or invalid", file=sys.stderr)
        return 1
    cards = catalog["cards"]

    collected, all_errors, all_warnings = {}, [], []
    site_files = {}
    for key, cfg in EDITIONS.items():
        site_files[key] = load_json(root / cfg["site_file"], {})
        try:
            prices, errors, warnings = collect_edition(fetcher, key, cfg, cards, site_files[key], observed, updated_at)
        except CollectError as exc:
            prices, errors, warnings = {}, [str(exc)], []
        collected[key] = prices
        all_errors += errors
        all_warnings += warnings

    for warning in all_warnings:
        print(f"warning: {warning}")
    if all_errors:
        for error in all_errors:
            print(f"ERROR: {error}", file=sys.stderr)
        print("Aborted: TCGCSV snapshot incomplete or failed validation. Nothing was written.", file=sys.stderr)
        return 1

    reports = {}
    for key, cfg in EDITIONS.items():
        prices = dict(sorted(collected[key].items()))
        null_market = sum(1 for p in prices.values() if p["usd"] is None)
        write_json(out_dir / f"{key}-prices.json", {
            "version": 1,
            "edition": cfg["label"],
            "observedDate": observed,
            "sourceUpdatedAt": updated_at,
            "priceType": "market_reference",
            "currency": "USD",
            "notes": (
                f"{len(prices)} TCGplayer US market prices via TCGCSV (category {CATEGORY_ID}, groups "
                f"{cfg['main_group']} and {cfg['topper_group']}). usd = marketPrice; null when TCGplayer has "
                f"too few sales ({null_market} cards). Shadow data for comparison only — not used by the site yet. "
                "Not completed sales."
            ),
            "prices": prices,
        })

        # Append-only history keyed by TCGCSV build date. Existing dates are never rewritten.
        history_path = out_dir / f"{key}-history.json"
        history = load_json(history_path, {"version": 1, "currency": "USD", "series": {}})
        for code, entry in prices.items():
            series = history["series"].setdefault(code, {})
            if observed not in series:
                series[observed] = {"usd": entry["usd"], "low": entry["lowPrice"], "printing": entry["printing"]}
        history["series"] = {c: dict(sorted(s.items())) for c, s in sorted(history["series"].items())}
        write_json(history_path, history)

        reports[key] = compare(key, prices, site_files[key])

    write_report(out_dir / "compare-report.md", updated_at, reports)
    write_json(out_dir / "compare-summary.json", {k: v[0] for k, v in reports.items()})
    write_json(state_path, {
        "sourceUpdatedAt": updated_at,
        "observedDate": observed,
        "requests": fetcher.requests_made,
        "counts": {k: len(v) for k, v in collected.items()},
    })

    for key, (summary, _) in reports.items():
        print(
            f"{key}: {len(collected[key])} cards written; compared {summary['cardsCompared']}, "
            f"within 5% {summary['within5pct']}, flagged {summary['flagged']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
