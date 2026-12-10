"""House member profile scraper (congress.gov.ph/house-members/view/{code}).

Enriches the member codes collected during the bill scrape with profile data:
name, status (e.g. Resigned), role type (District / Party-list Representative),
district or party-list, and current committee memberships.

Notes:
  - Party is only shown for party-list representatives (the party-list IS the
    "party"); district representatives' pages carry no party at all. Historical
    per-congress party + majority/minority bloc comes from enrich/wiki_terms.py.
  - Committee membership reflects the CURRENT congress only.
  - Same Cloudflare situation as house.py: drives real Chrome via Playwright
    and fetches profile pages in-page.

Run AFTER at least one `scrape.py house --congress N` run (it needs the
member codes from data/raw/house_data_{N}.jsonl).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from bs4 import BeautifulSoup

from .common import Pace, RawStore, clean_text, log, write_csv
from .legis_response import (
    fetch_in_page,
    is_challenge,
    validate_profile_response,
)

BASE = "https://www.congress.gov.ph"


def collect_codes(data_dir: Path) -> dict[str, list[int]]:
    """Union of member codes across all scraped congress rosters."""
    codes: dict[str, list[int]] = {}
    raw = data_dir / "raw"
    if not raw.exists():
        return codes
    for path in sorted(raw.glob("house_data_*.jsonl")):
        with path.open() as fh:
            for line in fh:
                record = json.loads(line)
                congress = record.get("congress")
                for author in (record.get("data") or {}).get("authors") or []:
                    code = author.get("code")
                    if code:
                        codes.setdefault(code, []).append(congress)
    return codes


def parse_profile(html_text: str) -> dict:
    """Profile pages exist only for CURRENT-congress members; former members'
    codes return a 404 page (parsed here as found=False)."""
    soup = BeautifulSoup(html_text, "lxml")
    name_el = soup.select_one(".hm-show-name")
    if name_el is None:
        raise RuntimeError(
            "Unrecognized LEGIS member profile: .hm-show-name was not present"
        )
    name = clean_text(name_el.get_text())
    if not name:
        raise RuntimeError(
            "Unrecognized LEGIS member profile: .hm-show-name was empty"
        )
    name_row = soup.select_one(".hm-show-name-row")
    status = ""
    if name_row:
        status = clean_text(name_row.get_text().replace(name, "", 1))
    role_el = soup.select_one(".hm-show-role")
    role_type, affiliation = "", ""
    if role_el:
        parts = [clean_text(p) for p in role_el.get_text().split("·", 1)]
        role_type = parts[0]
        affiliation = parts[1] if len(parts) > 1 else ""
    committees = []
    for table in soup.select("table"):
        first = table.find("tr")
        header = clean_text(first.get_text(" ")) if first else ""
        if "Committee" in header and "Position" in header:
            for row in table.find_all("tr")[1:]:
                cells = [clean_text(c.get_text()) for c in row.find_all(["td", "th"])]
                if len(cells) >= 2 and cells[0]:
                    committees.append({
                        "committee": re.sub(r"^\d+\.\s*", "", cells[0]),
                        "position": re.sub(r"\s*Journal No\..*$", "", cells[1]),
                    })
    return {"found": True, "name": name, "status": status, "role_type": role_type,
            "affiliation": affiliation, "committees": committees}


def scrape(data_dir: Path, delay: float = 0.8, headless: bool = False,
           limit: int | None = None, only_codes: list[str] | None = None) -> None:
    from playwright.sync_api import sync_playwright

    codes = collect_codes(data_dir)
    if only_codes:
        codes = {c: codes.get(c, []) for c in only_codes}
    if not codes:
        log("no member codes found - run `scrape.py house --congress N` first")
        return

    store = RawStore(data_dir / "raw" / "house_member_profiles.jsonl", key="member_code")
    done = store.existing_keys()
    todo = [c for c in codes if c not in done]
    if limit is not None:
        todo = todo[:limit]
    log(f"[house-members] {len(codes)} codes known, {len(done)} done, "
        f"{len(todo)} to fetch")
    if not todo:
        return

    pace = Pace(delay)
    profile_dir = data_dir / ".chrome-profile"
    with sync_playwright() as p:
        launch_kwargs = dict(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        try:
            context = p.chromium.launch_persistent_context(
                str(profile_dir), channel="chrome", **launch_kwargs)
        except Exception:
            context = p.chromium.launch_persistent_context(str(profile_dir), **launch_kwargs)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(f"{BASE}/house-members", wait_until="domcontentloaded")
        log("[house-members] waiting for Cloudflare to clear...")
        page.wait_for_selector("footer, .hm-index, nav", state="attached", timeout=180_000)

        for i, code in enumerate(todo, 1):
            pace.wait()
            profile_url = f"{BASE}/house-members/view/{code}"
            response = fetch_in_page(page, profile_url)
            if is_challenge(response):
                log("[house-members] re-challenged; reloading")
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector(
                    "footer, nav", state="attached", timeout=180_000
                )
                response = fetch_in_page(page, profile_url)

            html_text = validate_profile_response(response, profile_url)
            profile = parse_profile(html_text)
            profile["member_code"] = code
            profile["congresses"] = sorted(set(codes.get(code) or []))
            store.append(profile)
            if i % 50 == 0:
                log(f"[house-members] {i}/{len(todo)}")
        context.close()
    log(f"[house-members] done ({len(todo)} fetched)")


def build_csvs(data_dir: Path) -> None:
    store = RawStore(data_dir / "raw" / "house_member_profiles.jsonl", key="member_code")
    profiles, member_committees = [], []
    for rec in store.iter_records():
        profiles.append({
            "member_code": rec.get("member_code"),
            "name": rec.get("name"),
            "status": (rec.get("status") if rec.get("found", True)
                       else "no_profile_page_not_current_member"),
            "role_type": rec.get("role_type"),
            "district_or_partylist": rec.get("affiliation"),
            "congresses": "|".join(str(c) for c in rec.get("congresses") or []),
        })
        for c in rec.get("committees") or []:
            member_committees.append({
                "member_code": rec.get("member_code"), "name": rec.get("name"),
                "committee": c.get("committee"), "position": c.get("position"),
            })
    write_csv(data_dir / "house_members_full.csv", profiles,
              ["member_code", "name", "status", "role_type",
               "district_or_partylist", "congresses"])
    write_csv(data_dir / "house_member_committees.csv", member_committees,
              ["member_code", "name", "committee", "position"])
