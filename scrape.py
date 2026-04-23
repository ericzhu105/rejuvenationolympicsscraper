#!/usr/bin/env python3
"""Scrape the full DunedinPACE leaderboard from rejuvenationolympics.com.

The site is Webflow + Finsweet CMS Load. Each collection "page" is a real
Webflow-rendered URL: ?0fec668d_page=N with up to 25 rows per page. Probing
shows pages 1..548 return data (last page has 21 rows) → ~13,696 entries.

Symphony Age used to be a separate leaderboard but /symphony-age now 301s to
home, which only renders the top-5 preview — captured separately below.
"""
from __future__ import annotations

import csv
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup

BASE = "https://www.rejuvenationolympics.com"
DUNEDIN_URL = f"{BASE}/dunedin-pace"
HOME_URL = f"{BASE}/"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
PAGE_PARAM = "0fec668d_page"
OUT_DIR = Path(__file__).parent / "data"


def session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    return s


def fetch_page(sess: requests.Session, page: int, retries: int = 4) -> str:
    url = DUNEDIN_URL if page == 1 else f"{DUNEDIN_URL}?{PAGE_PARAM}={page}"
    for attempt in range(retries):
        try:
            r = sess.get(url, timeout=30)
            if r.status_code == 200:
                return r.text
            if r.status_code in (429, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
        except requests.RequestException:
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError(f"failed to fetch page {page}")


VERIFIED_BADGE_RE = re.compile(r"check-verified", re.I)


def parse_row(item) -> Optional[dict]:
    rank_el = item.select_one(".directory_rank-num")
    name_el = item.select_one(".table-name")
    if not rank_el or not name_el:
        return None
    pace_fields = item.select('[fs-cmssort-field]')
    avg = best = None
    for f in pace_fields:
        key = f.get("fs-cmssort-field")
        if key == "avg-pace":
            avg = f.get_text(strip=True)
        elif key == "best-pace":
            best = f.get_text(strip=True)

    clinic_el = item.select_one('[fs-cmsfilter-field="clinic"]')
    gender_el = item.select_one('[fs-cmsfilter-field="gender"]')
    country_el = item.select_one('[fs-cmsfilter-field="Country"]')
    verified_el = item.select_one('[fs-cmsfilter-field="Verified"]')

    verified_text = verified_el.get_text(strip=True).lower() if verified_el else ""

    return {
        "rank": int(rank_el.get_text(strip=True)),
        "name": name_el.get_text(strip=True),
        "avg_pace": avg,
        "best_pace": best,
        "clinic": clinic_el.get_text(strip=True) if clinic_el else None,
        "gender": gender_el.get_text(strip=True) if gender_el else None,
        "country": country_el.get_text(strip=True) if country_el else None,
        "verified": verified_text == "true",
    }


def parse_leaderboard(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    # Find the CMS list containing the rank column (exclude filter lists)
    rows: list[dict] = []
    for item in soup.select(".w-dyn-item"):
        if item.select_one(".directory_rank-num"):
            row = parse_row(item)
            if row:
                rows.append(row)
    return rows


def find_last_page(sess: requests.Session) -> int:
    lo, hi = 1, 2000
    # Expand upper bound if needed
    while True:
        html = fetch_page(sess, hi)
        if not parse_leaderboard(html):
            break
        lo = hi
        hi *= 2
        if hi > 100_000:
            raise RuntimeError("pagination runaway")
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        html = fetch_page(sess, mid)
        if parse_leaderboard(html):
            lo = mid
        else:
            hi = mid
    return lo


def scrape_dunedin(workers: int = 12) -> list[dict]:
    sess = session()
    last = find_last_page(sess)
    print(f"Last page: {last}", file=sys.stderr)

    results: dict[int, list[dict]] = {}

    def job(p: int) -> tuple[int, list[dict]]:
        s = session()
        html = fetch_page(s, p)
        return p, parse_leaderboard(html)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(job, p): p for p in range(1, last + 1)}
        done = 0
        for fut in as_completed(futures):
            p, rows = fut.result()
            results[p] = rows
            done += 1
            if done % 25 == 0 or done == last:
                print(f"  fetched {done}/{last}", file=sys.stderr)

    all_rows: list[dict] = []
    for p in sorted(results):
        all_rows.extend(results[p])
    all_rows.sort(key=lambda r: r["rank"])
    return all_rows


def scrape_symphony_preview() -> list[dict]:
    sess = session()
    r = sess.get(HOME_URL, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    rows: list[dict] = []
    for item in soup.select(".w-dyn-item"):
        if not item.select_one(".directory_rank-num"):
            continue
        rank_el = item.select_one(".directory_rank-num")
        name_el = item.select_one(".table-name")
        avg_el = item.select_one('[fs-cmssort-field="avg-pace"]')
        has_badge = bool(item.find("img", src=VERIFIED_BADGE_RE))
        rows.append({
            "rank": int(rank_el.get_text(strip=True)),
            "name": name_el.get_text(strip=True),
            "symphony_age": avg_el.get_text(strip=True) if avg_el else None,
            "verified": has_badge,
        })
    rows.sort(key=lambda r: r["rank"])
    return rows


def write_csv(rows: list[dict], path: Path) -> None:
    if not rows:
        path.write_text("")
        return
    fields = list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def main() -> None:
    OUT_DIR.mkdir(exist_ok=True)

    print("Scraping DunedinPACE leaderboard...", file=sys.stderr)
    dunedin = scrape_dunedin()
    print(f"  {len(dunedin)} entries", file=sys.stderr)
    (OUT_DIR / "dunedin_pace.json").write_text(json.dumps(dunedin, indent=2))
    write_csv(dunedin, OUT_DIR / "dunedin_pace.csv")

    print("Scraping Symphony Age preview (top-5 on home)...", file=sys.stderr)
    sym = scrape_symphony_preview()
    print(f"  {len(sym)} entries", file=sys.stderr)
    (OUT_DIR / "symphony_age_top5.json").write_text(json.dumps(sym, indent=2))
    write_csv(sym, OUT_DIR / "symphony_age_top5.csv")

    print(f"Wrote files to {OUT_DIR}", file=sys.stderr)


if __name__ == "__main__":
    main()
