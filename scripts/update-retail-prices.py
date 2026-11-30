#!/usr/bin/env python3
"""Refresh independently verified Retail market-reference prices, without invented history."""
import json
import re
import unicodedata
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://valuemycard.com"
GUIDE = BASE + "/expansions/cyberpunk-tcg/24855-welcome-to-night-city-retail"
TOPPERS = BASE + "/expansions/cyberpunk-tcg/24857-box-toppers-retail"
PRICE_PATH = Path("retail-prices.json")
HISTORY_PATH = Path("retail-price-history.json")
prices = json.loads(PRICE_PATH.read_text(encoding="utf-8"))
history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
beta_catalog = json.loads(Path("card-catalog.json").read_text(encoding="utf-8"))["cards"]
expected_main = {code for code in prices["prices"] if not code.startswith("T")}
expected_toppers = {code for code in prices["prices"] if code.startswith("T")}
assert len(expected_main) == 172 and len(expected_toppers) == 6, "Unexpected existing Retail catalog"
assert set(prices["prices"]) == set(history["cards"]), "Price/history code mismatch"

MONTHS = {month: number for number, month in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1
)}
RARITY_CODES = {
    "Common": "C", "Uncommon": "UC", "Rare": "R", "Epic": "E",
    "Secret": "S", "Iconic Legend": "IL", "Iconic Other": "IO", "Iconic Secret": "IS",
}
ROW_RE = re.compile(
    r"#\s*(\d{3}[ab]?)\s+(.+?)\s+(IL|IS|IO|UC|NR|C|R|E|S)\s+"
    r"\$(\d+(?:\.\d+)?)\s+(Foil|Normal)\s+Updated\s+"
    r"(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)",
    re.I,
)

def normalize(name):
    name = re.sub(r"\((?:ISecret|ILegend|IO|Rare|Secret|Epic|Uncommon|Common|a|b)\)", "", name, flags=re.I)
    name = unicodedata.normalize("NFKD", name)
    return "".join(c for c in name.lower() if c.isascii() and c.isalnum())

def source_date(day, month):
    today = date.today()
    stamp = date(today.year, MONTHS[month.title()], int(day))
    if stamp > today + timedelta(days=1):
        stamp = date(today.year - 1, MONTHS[month.title()], int(day))
    return stamp.isoformat()

session = requests.Session()
session.headers.update({"User-Agent": "Mozilla/5.0 (CyberDEX Retail card price verification)"})

def read_page(url, topper=False):
    response = session.get(url, timeout=30)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    links = soup.find_all("a", href=re.compile(r"^/card/\d+"))
    if not links:
        raise RuntimeError(f"No card records found at {url}")
    records = {}
    errors = []
    for link in links:
        label = link.get_text(" ", strip=True)
        match = ROW_RE.search(label)
        if not match:
            errors.append(("unparsed", label))
            continue
        number, name, rarity, amount, printing, day, month = match.groups()
        code = ("T" + number) if topper else number.upper()
        allowed = expected_toppers if topper else expected_main
        if code not in allowed:
            errors.append(("unexpected-code", code))
            continue
        if code in records:
            errors.append(("duplicate-in-page", code))
            continue
        if topper:
            if rarity.upper() != "NR":
                errors.append(("topper-rarity", code, rarity))
                continue
        else:
            card = beta_catalog.get("B" + code)
            if not card:
                errors.append(("no-catalog-match", code))
                continue
            expected_rarity = RARITY_CODES.get(card.get("rarity"))
            if rarity.upper() != expected_rarity:
                errors.append(("rarity-mismatch", code, rarity, expected_rarity))
                continue
            similarity = SequenceMatcher(None, normalize(name), normalize(card["name"])).ratio()
            if similarity < 0.80:
                errors.append(("name-mismatch", code, name, card["name"], round(similarity, 3)))
                continue
        records[code] = {
            "usd": float(amount), "printing": printing.title(),
            "observedDate": source_date(day, month),
            "sourceName": "ValueMyCard / TCGplayer US market reference",
            "sourceUrl": BASE + link["href"],
            "priceType": "market_reference",
        }
    return records, errors, len(links)

# Price-sorted pagination is dynamic; retry a full snapshot when items shift
# between pages. Do not silently accept missing or inconsistent card records.
verified = None
for attempt in range(1, 6):
    snapshot, errors = {}, []
    for page in range(1, 4):
        url = GUIDE + (f"?page={page}" if page > 1 else "")
        rows, page_errors, count = read_page(url)
        print(f"Retail pass {attempt} page {page}: {count} rows", flush=True)
        errors.extend(page_errors)
        for code, item in rows.items():
            snapshot.setdefault(code, item)
    missing = sorted(expected_main - set(snapshot))
    if not errors and not missing and len(snapshot) == 172:
        verified = snapshot
        break
    print(f"Retail pass {attempt}: {len(snapshot)} cards, missing {missing}, errors {errors[:5]}", flush=True)
if verified is None:
    raise SystemExit("Refusing incomplete Retail market-reference update")

toppers, errors, count = read_page(TOPPERS, topper=True)
missing = sorted(expected_toppers - set(toppers))
if errors or missing or len(toppers) != 6:
    print(f"Box toppers: {count} rows, missing {missing}, errors {errors[:10]}", flush=True)
    raise SystemExit("Refusing incomplete Retail box-topper update")
verified.update(toppers)

changed = 0
added = 0
history.setdefault("cards", {})
for code, fresh in verified.items():
    old = prices["prices"][code]
    # Never roll back the current quote to an older source date.
    if fresh["observedDate"] >= old.get("observedDate", "0000-00-00"):
        if old != fresh:
            prices["prices"][code] = fresh
            changed += 1
    series = history["cards"].setdefault(code, [])
    point = {"date": fresh["observedDate"], "usd": fresh["usd"], "sourceUrl": fresh["sourceUrl"]}
    same_day = next((entry for entry in series if entry["date"] == point["date"]), None)
    if same_day is None:
        series.append(point)
        added += 1
    elif same_day["usd"] != point["usd"]:
        same_day.update(point)
    series.sort(key=lambda entry: entry["date"])

prices["observedDate"] = max(item["observedDate"] for item in prices["prices"].values())
prices["notes"] = (
    "178 verified Retail market-reference prices (172 main-set cards and six Box Toppers), "
    "independently checked against ValueMyCard / TCGplayer US. Quote dates come from the "
    "source, not the collection date. Not completed sales; Beta prices are never substituted."
)
assert len(prices["prices"]) == 178
assert len(history["cards"]) == 178
PRICE_PATH.write_text(json.dumps(prices, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"Verified 178 Retail records. Quotes changed: {changed}; new historical observations: {added}; latest source date: {prices['observedDate']}", flush=True)
