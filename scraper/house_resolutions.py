"""
Comprehensive House of Representatives LEGIS scraper.

Scrapes official House LEGIS records by legislative series:
    HB  = House Bills
    HR  = House Resolutions
    HCR = House Concurrent Resolutions

The existing scraper/house.py is intentionally left untouched.
Raw records are stored separately by legislative type and Congress.

Official source:
    https://www.congress.gov.ph/legis
"""

from __future__ import annotations

import argparse

import json
import re
from pathlib import Path

from bs4 import BeautifulSoup

from .common import Pace, RawStore, clean_text, log


BASE = "https://www.congress.gov.ph"

MEMBER_CODE_RE = re.compile(
    r"/house-members/view/([A-Za-z0-9]+)"
)

RA_RE = re.compile(
    r"Republic Act\s+RA\s*(\d+).{0,20}?"
    r"(?:enacted on|lapsed into law on)\s*([0-9-]+)",
    re.I,
)

SUBSTITUTED_RE = re.compile(
    r"Substituted by\s+(HB\s*\d+)",
    re.I,
)


# ---------------------------------------------------------------------
# LEGIS SERIES
# ---------------------------------------------------------------------

SERIES_CONFIG = {
    "HB": {
        "width": 5,
        "label": "House Bills",
        "filename": "house_bills",
    },
    "HR": {
        "width": 5,
        "label": "House Resolutions",
        "filename": "house_resolutions",
    },
    "HCR": {
        "width": 4,
        "label": "House Concurrent Resolutions",
        "filename": "house_concurrent_resolutions",
    },
    "HJ": {
        "width": 4,
        "label": "House Joint Resolutions",
        "filename": "house_joint_resolutions",
    },
}


def raw_path(
    data_dir: Path,
    congress: int,
    series: str,
) -> Path:
    config = SERIES_CONFIG[series]
    return (
        data_dir
        / "raw"
        / f"{config['filename']}_{congress}.jsonl"
    )


def format_number(series: str, number: int) -> str:
    width = SERIES_CONFIG[series]["width"]
    prefix = "HJR" if series == "HJ" else series
    return f"{prefix}{number:0{width}d}"


# ---------------------------------------------------------------------
# LEGIS / CLOUDFLARE
# ---------------------------------------------------------------------

def _wait_for_legis(page, timeout_s: int = 180) -> str:
    """
    Wait for the LEGIS search form to become available and return
    its CSRF token.
    """

    page.wait_for_selector(
        'input[name="qrytype"]',
        state="attached",
        timeout=timeout_s * 1000,
    )

    return page.evaluate(
        """
        document.querySelector('input[name="qrytype"]').form
        .querySelector('input[name="_token"]').value
        """
    )


def _fetch_in_page(page, url: str) -> str:
    return page.evaluate(
        """
        async (u) => {
            const r = await fetch(u);
            return await r.text();
        }
        """,
        url,
    )


# ---------------------------------------------------------------------
# PARSER
# ---------------------------------------------------------------------

def parse_cards(
    html_text: str,
    series: str,
) -> list[dict]:

    soup = BeautifulSoup(html_text, "lxml")

    cards = []

    for card in soup.select(".lg-result-card"):

        pill = card.select_one(".lg-pill")

        chips = [
            c
            for c in card.select(".lg-chip")
            if "lg-chip-accent" not in c.get("class", [])
        ]

        accent = card.select_one(".lg-chip-accent")

        row_values: dict[str, str] = {}
        authors: list[dict] = []

        for row in card.select(".lg-info-row"):

            label_el = row.select_one(".lg-label")

            if not label_el:
                continue

            label = clean_text(label_el.get_text())

            # ---------------------------------------------------------
            # AUTHORS
            # ---------------------------------------------------------

            if label == "Authors":

                links = row.select("a")

                if links:

                    for seq, a in enumerate(links, 1):

                        match = MEMBER_CODE_RE.search(
                            a.get("href") or ""
                        )

                        authors.append(
                            {
                                "seq": seq,
                                "name": clean_text(a.get_text()),
                                "member_code": (
                                    match.group(1)
                                    if match
                                    else ""
                                ),
                            }
                        )

                else:

                    # Older Congresses often have plain numbered
                    # author text rather than member hyperlinks.

                    text = clean_text(
                        row.get_text().replace(label, "", 1)
                    )

                    for seq, name in enumerate(
                        re.split(r"\s*\d+\.\s*", text),
                        0,
                    ):

                        if name.strip():

                            authors.append(
                                {
                                    "seq": seq,
                                    "name": name.strip(),
                                    "member_code": "",
                                }
                            )

            # ---------------------------------------------------------
            # ALL OTHER FIELDS
            # ---------------------------------------------------------

            else:

                value_el = label_el.find_next_sibling()

                row_values[label] = clean_text(
                    value_el.get_text()
                    if value_el
                    else ""
                )

        legislation_no = (
            clean_text(pill.get_text())
            if pill
            else ""
        )

        cards.append(
            {
                "legislation_no": legislation_no,
                "legislation_type": (
                    re.match(r"^(HJR|HCR|HR|HB)", legislation_no).group(1)
                    if re.match(r"^(HJR|HCR|HR|HB)", legislation_no)
                    else series
                ),
                "significance": (
                    clean_text(chips[0].get_text())
                    if chips
                    else ""
                ),
                "status_text": (
                    clean_text(accent.get_text())
                    if accent
                    else ""
                ),
                "rows": row_values,
                "authors": authors,
            }
        )

    return cards


# ---------------------------------------------------------------------
# SCRAPER
# ---------------------------------------------------------------------

def scrape(
    congress: int,
    series: str,
    data_dir: Path,
    start: int = 1,
    end: int | None = None,
    batch_size: int = 20,
    delay: float = 2.1,
    headless: bool = False,
    empty_batches_to_stop: int = 50,
    max_records: int | None = None,
    identifiers_file: Path | None = None,
    dry_run: bool = False,
) -> None:

    from playwright.sync_api import sync_playwright

    if series not in SERIES_CONFIG:
        raise ValueError(
            f"Unknown series {series!r}. "
            f"Choose from {list(SERIES_CONFIG)}."
        )

    requested_identifiers: list[str] = []
    if identifiers_file is not None:
        identifiers_file = Path(identifiers_file)
        if not identifiers_file.is_file():
            raise FileNotFoundError(identifiers_file)

        expected_pattern = r"HJR\d{4}" if series == "HJ" else (
            r"HR\d{5}" if series == "HR" else None
        )
        if expected_pattern is None:
            raise ValueError(
                "--identifiers-file supports --series HR and --series HJ only."
            )

        for line in identifiers_file.read_text(encoding="utf-8").splitlines():
            identifier = line.strip().upper()
            if not identifier or identifier.startswith("#"):
                continue
            if not re.fullmatch(expected_pattern, identifier):
                raise ValueError(
                    f"Invalid identifier {identifier!r}; "
                    f"expected {expected_pattern}"
                )
            requested_identifiers.append(identifier)

        requested_identifiers = list(dict.fromkeys(requested_identifiers))
        if not requested_identifiers:
            raise ValueError(f"No identifiers found in {identifiers_file}")

        log(
            f"[{series} {congress}] explicit identifier mode: "
            f"{len(requested_identifiers)} identifiers; dry_run={dry_run}"
        )

    store = RawStore(
        raw_path(data_dir, congress, series),
        key="legislation_no",
    )

    done = store.existing_keys()

    log(
        f"[{series} {congress}] "
        f"{len(done)} records already fetched"
    )

    pace = Pace(delay)

    profile_dir = data_dir / ".chrome-profile"

    with sync_playwright() as p:

        launch_kwargs = dict(
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled"
            ],
            ignore_default_args=["--enable-automation"],
        )

        try:

            context = p.chromium.launch_persistent_context(
                str(profile_dir),
                channel="chrome",
                **launch_kwargs,
            )

        except Exception:

            log(
                "[house_legislation] system Chrome not found; "
                "falling back to bundled Chromium"
            )

            context = p.chromium.launch_persistent_context(
                str(profile_dir),
                **launch_kwargs,
            )

        page = (
            context.pages[0]
            if context.pages
            else context.new_page()
        )

        page.goto(
            f"{BASE}/legis",
            wait_until="domcontentloaded",
        )

        log(
            "[house_legislation] waiting for Cloudflare "
            "challenge to clear"
        )

        token = _wait_for_legis(page)

        log(
            f"[{series} {congress}] "
            "challenge cleared; scraping"
        )

        # -------------------------------------------------------------
        # CONGRESS ROSTER
        # -------------------------------------------------------------

        data = json.loads(
            _fetch_in_page(
                page,
                f"{BASE}/legis/data/{congress:02d}",
            )
        )

        roster_store = RawStore(
            data_dir
            / "raw"
            / f"house_data_{congress}.jsonl",
            key="_k",
        )

        # Do not delete an existing roster unnecessarily.
        # Store it once under the same structure used by the HB scraper.

        if not roster_store.existing_keys():
            roster_store.append(
                {
                    "_k": "data",
                    "congress": congress,
                    "data": data,
                }
            )

        fetched = 0
        empty_streak = 0
        number = start

        # -------------------------------------------------------------
        # REQUEST
        # -------------------------------------------------------------

        def fetch_cards(
            numbers: list[str],
        ) -> list[dict]:

            nonlocal token

            url = (
                f"{BASE}/legis/results"
                f"?_token={token}"
                f"&congress={congress}"
                f"&signif=NL"
                f"&qrytype=N"
                f"&oth_nos={','.join(numbers)}"
            )

            pace.wait()

            html_text = _fetch_in_page(
                page,
                url,
            )

            if "Just a moment" in html_text[:3000]:

                log(
                    "[house_legislation] Cloudflare "
                    "challenge reappeared; reloading"
                )

                page.reload(
                    wait_until="domcontentloaded"
                )

                token = _wait_for_legis(page)

                html_text = _fetch_in_page(
                    page,
                    url,
                )

            return parse_cards(
                html_text,
                series,
            )

        # -------------------------------------------------------------
        # SAVE
        # -------------------------------------------------------------

        def save_cards(
            cards: list[dict],
            requested_ids: set[str] | None = None,
        ) -> int:
            nonlocal fetched
            saved = 0

            for card in cards:
                legislation_no = str(
                    card.get("legislation_no", "")
                ).strip().upper()

                if not legislation_no:
                    continue
                if requested_ids is not None and legislation_no not in requested_ids:
                    continue
                if max_records is not None and fetched >= max_records:
                    break
                if legislation_no in done:
                    continue

                card["congress"] = congress
                store.append(card)
                done.add(legislation_no)
                fetched += 1
                saved += 1

            return saved

        # ENUMERATION
        # -------------------------------------------------------------

        if identifiers_file is not None:
            found_ids = set(done).intersection(requested_identifiers)

            for offset in range(0, len(requested_identifiers), batch_size):
                if max_records is not None and fetched >= max_records:
                    break
                batch = requested_identifiers[offset:offset + batch_size]
                to_request = [identifier for identifier in batch if identifier not in done]
                if not to_request:
                    continue

                cards = fetch_cards(to_request)
                requested_set = set(to_request)
                exact_cards = []
                returned_ids = set()

                for card in cards:
                    returned_id = card.get("legislation_no", "").strip().upper()
                    if returned_id in requested_set:
                        returned_ids.add(returned_id)
                        exact_cards.append(card)
                    elif returned_id:
                        log(
                            f"[{series} {congress}] ignoring unexpected "
                            f"result card {returned_id}"
                        )

                found_ids.update(returned_ids)

                if dry_run:
                    log(
                        f"[{series} {congress}] DRY RUN: "
                        f"{len(returned_ids)}/{len(to_request)} exact matches; "
                        "nothing written"
                    )
                else:
                    saved = save_cards(exact_cards, requested_set)
                    log(
                        f"[{series} {congress}] "
                        f"{len(returned_ids)}/{len(to_request)} exact matches; "
                        f"{saved} records saved"
                    )

            missing_ids = [
                identifier for identifier in requested_identifiers
                if identifier not in found_ids
            ]
            log(
                f"[{series} {congress}] recovery complete: "
                f"{len(found_ids)}/{len(requested_identifiers)} found; "
                f"{len(missing_ids)} not returned"
            )

            if missing_ids:
                label = "HJR" if series == "HJ" else "HR"
                report = (
                    data_dir / "reports" /
                    f"C{congress}_{label}_not_returned.txt"
                )
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text("\n".join(missing_ids) + "\n", encoding="utf-8")
                log(f"[{series} {congress}] not-returned IDs: {report}")

        else:
            while True:

                if end is not None and number > end:
                    break

                if (
                    end is None
                    and empty_streak >= empty_batches_to_stop
                ):
                    log(
                        f"[{series} {congress}] "
                        f"{empty_streak} empty batches in a row; "
                        "stopping"
                    )
                    break

                if (
                    max_records is not None
                    and fetched >= max_records
                ):
                    log(
                        f"[{series} {congress}] "
                        f"hit --max-records={max_records}; stopping"
                    )
                    break

                remaining = (
                    None if max_records is None
                    else max_records - fetched
                )
                current_batch_size = (
                    batch_size if remaining is None
                    else min(batch_size, remaining)
                )
                if current_batch_size <= 0:
                    break

                batch_end = number + current_batch_size
                numbers = [
                    format_number(series, n)
                    for n in range(number, batch_end)
                    if format_number(series, n) not in done
                ]
                number = batch_end

                if not numbers:
                    continue

                cards = fetch_cards(numbers)
                saved = save_cards(cards, set(numbers))

                if saved:
                    empty_streak = 0
                else:
                    empty_streak += 1

                if saved:

                    log(
                        f"[{series} {congress}] "
                        f"+{saved}; total {len(done)}; "
                        f"through {numbers[-1]}"
                    )

        context.close()

    log(
        f"[{series} {congress}] DONE: "
        f"{fetched} new; "
        f"{len(done)} total"
    )

# ---------------------------------------------------------------------
# COMMAND LINE INTERFACE
# ---------------------------------------------------------------------

if __name__ == "__main__":

    parser = argparse.ArgumentParser(
        description="Scrape official House of Representatives LEGIS records."
    )

    parser.add_argument("--congress", type=int, required=True)
    parser.add_argument(
        "--series",
        required=True,
        choices=list(SERIES_CONFIG),
    )
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--delay", type=float, default=2.1)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument(
        "--empty-batches-to-stop",
        type=int,
        default=50,
    )
    parser.add_argument("--max-records", type=int, default=None)
    parser.add_argument(
        "--identifiers-file",
        type=Path,
        default=None,
        help="Recover only these exact legislation identifiers, one per line.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and validate identifiers without writing records.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
    )

    args = parser.parse_args()

    scrape(
        congress=args.congress,
        series=args.series,
        data_dir=args.data_dir,
        start=args.start,
        end=args.end,
        batch_size=args.batch_size,
        delay=args.delay,
        headless=args.headless,
        empty_batches_to_stop=args.empty_batches_to_stop,
        max_records=args.max_records,
        identifiers_file=args.identifiers_file,
        dry_run=args.dry_run,
    )

