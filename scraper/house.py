"""House of Representatives LEGIS scraper (congress.gov.ph).

congress.gov.ph sits behind a Cloudflare JS challenge that blocks every plain
HTTP client (curl, requests, curl_cffi all get 403). So this module drives a
real Chromium via Playwright: it loads /legis once, lets Cloudflare clear,
then issues same-origin fetch() calls from inside the page.

Endpoints used (all discovered from the LEGIS search form):
  - GET /legis/results?_token=..&congress=19&signif=NL&qrytype=N&oth_nos=HB00001,HB00002
      -> HTML result cards (bill no, National/Local significance, status incl.
         "Republic Act RAxxxxx enacted on ...", titles, dates, committees,
         full author list with stable member codes)
  - GET /legis/data/{NN} -> JSON rosters: authors + committees for a congress

Bills are enumerated by number (HB00001, HB00002, ...) in batches; numbering is
sequential per congress, so we stop after a long run of empty batches.
Raw parsed cards land in data/raw/house_{N}.jsonl (resumable).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from bs4 import BeautifulSoup

from .common import Pace, RawStore, clean_text, log, write_csv
from .legis_response import (fetch_in_page, is_challenge, validate_results_response, validate_roster_response)

BASE = "https://www.congress.gov.ph"
MEMBER_CODE_RE = re.compile(r"/house-members/view/([A-Za-z0-9]+)")
# two observed formats:
#   "Republic Act RA11936 enacted on 2022-12-16"
#   "REPUBLIC ACT RA12234 (Lapsed into law on 2025-08-24)"
RA_RE = re.compile(
    r"Republic Act\s+RA\s*(\d+).{0,20}?(?:enacted on|lapsed into law on)\s*([0-9-]+)", re.I)
SUBSTITUTED_RE = re.compile(r"Substituted by\s+(HB\s*\d+)", re.I)


def raw_path(data_dir: Path, congress: int) -> Path:
    return data_dir / "raw" / f"house_{congress}.jsonl"


def _wait_for_legis(page, timeout_s: int = 180) -> str:
    """Wait out the Cloudflare challenge and return the LEGIS form token.

    Cloudflare sometimes shows a checkbox ("Verify you are human") — if the
    challenge doesn't clear on its own, click it in the browser window.
    """
    page.wait_for_selector('input[name="qrytype"]', state="attached",
                           timeout=timeout_s * 1000)
    return page.evaluate(
        "document.querySelector('input[name=\"qrytype\"]').form"
        ".querySelector('input[name=\"_token\"]').value")


def _fetch_in_page(page, url: str) -> dict:
    return fetch_in_page(page, url)


def parse_cards(html_text: str) -> list[dict]:
    soup = BeautifulSoup(html_text, "lxml")
    cards = []
    for card in soup.select(".lg-result-card"):
        pill = card.select_one(".lg-pill")
        chips = [c for c in card.select(".lg-chip") if "lg-chip-accent" not in c.get("class", [])]
        accent = card.select_one(".lg-chip-accent")
        row_values: dict[str, str] = {}
        authors: list[dict] = []
        for row in card.select(".lg-info-row"):
            label_el = row.select_one(".lg-label")
            if not label_el:
                continue
            label = clean_text(label_el.get_text())
            if label == "Authors":
                links = row.select("a")
                if links:
                    for seq, a in enumerate(links, 1):
                        match = MEMBER_CODE_RE.search(a.get("href") or "")
                        authors.append({"seq": seq, "name": clean_text(a.get_text()),
                                        "member_code": match.group(1) if match else ""})
                else:  # older congresses: plain numbered text, no links
                    text = clean_text(row.get_text().replace(label, "", 1))
                    for seq, name in enumerate(re.split(r"\s*\d+\.\s*", text), 0):
                        if name.strip():
                            authors.append({"seq": seq, "name": name.strip(),
                                            "member_code": ""})
            else:
                value_el = label_el.find_next_sibling()
                row_values[label] = clean_text(value_el.get_text() if value_el else "")
        cards.append({
            "bill_no": clean_text(pill.get_text()) if pill else "",
            "significance": clean_text(chips[0].get_text()) if chips else "",
            "status_text": clean_text(accent.get_text()) if accent else "",
            "rows": row_values,
            "authors": authors,
        })
    return cards


def scrape(congress: int, data_dir: Path, start: int = 1, end: int | None = None,
           batch_size: int = 20, delay: float = 2.1, headless: bool = False,
           empty_batches_to_stop: int = 50, max_bills: int | None = None,
           refresh_existing: bool = False,
           recover_coauthors: bool = False) -> dict | None:  # coauthor-recovery
    from playwright.sync_api import sync_playwright

    store = RawStore(raw_path(data_dir, congress), key="bill_no")
    done = store.existing_keys()
    initial_keys = set(done)
    log(f"[house {congress}] {len(done)} bills already fetched")
    refresh_store = RawStore(store.path.with_suffix(".refresh.jsonl"), key="bill_no")
    refreshed = refresh_store.existing_keys() if refresh_existing else set()
    if refresh_existing and refreshed:
        log(
            f"[house {congress}] resuming refresh "
            f"({len(refreshed)} bills already refreshed)"
        )
    pace = Pace(delay)

    profile_dir = data_dir / ".chrome-profile"  # persists cf_clearance across runs
    with sync_playwright() as p:
        # Playwright's bundled Chromium is fingerprinted as automation and the
        # Cloudflare challenge never clears. Real installed Chrome with the
        # AutomationControlled blink feature disabled passes; fall back to
        # bundled Chromium only if Chrome isn't installed.
        launch_kwargs = dict(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        try:
            context = p.chromium.launch_persistent_context(
                str(profile_dir), channel="chrome", **launch_kwargs)
        except Exception:
            log("[house] system Chrome not found, falling back to bundled Chromium")
            context = p.chromium.launch_persistent_context(
                str(profile_dir), **launch_kwargs)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(f"{BASE}/legis", wait_until="domcontentloaded")
        log("[house] waiting for Cloudflare challenge to clear "
            "(if it shows a checkbox, click it in the browser window)...")
        token = _wait_for_legis(page)
        log("[house] challenge cleared, scraping")

        if recover_coauthors:  # coauthor-recovery: recovery-only, no bill enumeration
            from .house_coauthors import recover_coauthors as _recover
            try:
                summary = _recover(page, congress, data_dir, delay=delay)
            finally:
                context.close()
            return summary

        # rosters
        roster_url = f"{BASE}/legis/data/{congress:02d}"
        roster_response = _fetch_in_page(page, roster_url)
        data = validate_roster_response(roster_response, roster_url)
        roster_store = RawStore(data_dir / "raw" / f"house_data_{congress}.jsonl", key="_k")
        if not roster_store.existing_keys():
            roster_store.append({"_k": "data", "congress": congress, "data": data})

        fetched = 0
        empty_streak = 0
        empty_number_batches: list[str] = []
        number = start

        def fetch_cards(numbers: list[str]) -> list[dict]:
            nonlocal token

            def request_url() -> str:
                return (f"{BASE}/legis/results?_token={token}&congress={congress}"
                        f"&signif=NL&qrytype=N&oth_nos={','.join(numbers)}")

            pace.wait()
            url = request_url()
            response = _fetch_in_page(page, url)
            if is_challenge(response):
                log("[house] re-challenged by Cloudflare; reloading page")
                page.reload(wait_until="domcontentloaded")
                token = _wait_for_legis(page)
                url = request_url()
                response = _fetch_in_page(page, url)

            html_text = validate_results_response(response, url)
            return parse_cards(html_text)

        def save_cards(
            cards: list[dict],
            requested_ids: set[str] | None = None,
        ) -> int:
            nonlocal fetched
            saved = 0

            for card in cards:
                bill_no = str(card.get("bill_no", "")).strip().upper()

                if not bill_no:
                    continue
                if requested_ids is not None and bill_no not in requested_ids:
                    continue
                if max_bills is not None and fetched >= max_bills:
                    break
                if refresh_existing:
                    if bill_no in refreshed:
                        continue
                elif bill_no in done:
                    continue

                card["congress"] = congress
                target_store = refresh_store if refresh_existing else store
                target_store.append(card)
                done.add(bill_no)
                refreshed.add(bill_no)
                fetched += 1
                saved += 1

            return saved

        while True:
            if end is not None and number > end:
                break
            if end is None and empty_streak >= empty_batches_to_stop:
                log(f"[house {congress}] {empty_streak} empty batches in a row, stopping")
                break
            if max_bills is not None and fetched >= max_bills:
                log(f"[house {congress}] hit --max-bills={max_bills}, stopping")
                break

            remaining = (
                None if max_bills is None
                else max_bills - fetched
            )
            current_batch_size = (
                batch_size if remaining is None
                else min(batch_size, remaining)
            )
            if current_batch_size <= 0:
                break

            batch_end = number + current_batch_size
            numbers = [
                f"HB{n:05d}"
                for n in range(number, batch_end)
                if (
                    f"HB{n:05d}" not in refreshed
                    if refresh_existing
                    else f"HB{n:05d}" not in done
                )
            ]
            number = batch_end
            if not numbers:
                continue

            cards = fetch_cards(numbers)
            save_cards(cards, set(numbers))
            if refresh_existing and not cards:
                empty_number_batches.extend(numbers)
            empty_streak = empty_streak + 1 if not cards else 0
            if fetched and fetched % 200 < len(cards):
                verb = "refreshed" if refresh_existing else "fetched"
                log(
                    f"[house {congress}] {verb} {fetched} bills "
                    f"(at {numbers[-1]})"
                )

        if refresh_existing:
            highest_returned = max(
                (
                    int(value[2:])
                    for value in refreshed
                    if value.startswith("HB") and value[2:].isdigit()
                ),
                default=0,
            )
            required_refresh_keys = initial_keys | {
                value
                for value in empty_number_batches
                if value.startswith("HB")
                and value[2:].isdigit()
                and int(value[2:]) <= highest_returned
            }
            for retry_round in range(1, 4):
                missing_keys = sorted(required_refresh_keys - refreshed)
                if not missing_keys:
                    break
                log(
                    f"[house {congress}] retry pass {retry_round}: "
                    f"{len(missing_keys)} known bills were not returned"
                )
                before = len(refreshed)
                for offset in range(0, len(missing_keys), batch_size):
                    batch = missing_keys[offset:offset + batch_size]
                    save_cards(fetch_cards(batch), set(batch))
                if len(refreshed) == before:
                    break

        context.close()
    if refresh_existing:
        missing = len(required_refresh_keys - refreshed)
        if missing:
            raise RuntimeError(
                f"[house {congress}] refresh incomplete: {missing} known bills "
                "were not returned after retries; checkpoint retained"
            )
        store.replace_all(store.merged_records(refresh_store))
        refresh_store.path.unlink(missing_ok=True)
    verb = "refreshed" if refresh_existing else "new"
    log(f"[house {congress}] done ({fetched} {verb}, {len(done)} total)")


def build_csvs(congresses: list[int], data_dir: Path) -> None:
    bills, bill_authors, members, committees = [], [], [], []
    for congress in congresses:
        for record in RawStore(data_dir / "raw" / f"house_data_{congress}.jsonl",
                               key="_k").iter_records():
            data = record.get("data") or {}
            for a in data.get("authors") or []:
                members.append({"congress": congress, "code": a.get("code"),
                                "name": clean_text(a.get("offi_name") or a.get("name"))})
            for c in data.get("committees") or []:
                committees.append({"congress": congress, "code": c.get("code"),
                                   "name": clean_text(c.get("name"))})

        for card in RawStore(raw_path(data_dir, congress), key="bill_no").iter_records():
            rows = card.get("rows") or {}
            status_text = card.get("status_text") or ""
            ra = RA_RE.search(status_text)
            substituted = SUBSTITUTED_RE.search(status_text)
            bills.append({
                "congress": congress,
                "chamber_source": "house",
                "bill_no": card.get("bill_no"),
                "significance": card.get("significance"),
                "status_text": status_text,
                "session_no": rows.get("Session No.", ""),
                "date_filed": rows.get("Date Filed", ""),
                "date_urgent": rows.get("Date Urgent", ""),
                "date_read": rows.get("Date Read", ""),
                "full_title": rows.get("Full Title", ""),
                "short_title": rows.get("Short Title", ""),
                "primary_referral": rows.get("Primary Referral", ""),
                "committee_report_no": rows.get("Committee Report No.", ""),
                "submitting_committees": rows.get("Submitting Committees", ""),
                "approved_second_reading": rows.get("Approved on Second Reading", ""),
                "approved_third_reading": rows.get("Approved on Third Reading", ""),
                "committee_actions_raw": rows.get("Committee Actions", ""),
                "senate_bill_counterpart": rows.get("Senate Bill Counterpart", ""),
                "mother_bill_status": rows.get("Mother Bill Status", ""),
                "ra_no": ra.group(1) if ra else "",
                "ra_date": ra.group(2) if ra else "",
                "substituted_by": substituted.group(1).replace(" ", "") if substituted else "",
                "n_authors": len(card.get("authors") or []),
            })
            for author in card.get("authors") or []:
                bill_authors.append({
                    "congress": congress, "bill_no": card.get("bill_no"),
                    "seq": author.get("seq"), "name": author.get("name"),
                    "member_code": author.get("member_code"),
                })

    from .house_coauthors import reconcile_recovered_author_rows, print_reconcile_report  # coauthor-recovery
    bill_authors, _recon = reconcile_recovered_author_rows(congresses, data_dir, bills, bill_authors)
    print_reconcile_report(_recon)

    write_csv(data_dir / "house_bills.csv", bills, [
        "congress", "chamber_source", "bill_no", "significance", "status_text",
        "session_no", "date_filed", "date_urgent", "date_read", "full_title",
        "short_title", "primary_referral", "committee_report_no",
        "submitting_committees", "approved_second_reading",
        "approved_third_reading", "committee_actions_raw", "senate_bill_counterpart",
        "mother_bill_status", "ra_no", "ra_date", "substituted_by", "n_authors"])
    write_csv(data_dir / "house_bill_authors.csv", bill_authors,
              ["congress", "bill_no", "seq", "name", "member_code",
               "selector_author_id", "resolution", "source"])
    write_csv(data_dir / "house_members.csv", members, ["congress", "code", "name"])
    write_csv(data_dir / "house_committees.csv", committees, ["congress", "code", "name"])
