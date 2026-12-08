"""Retrospective LEGIS coauthor recovery for the House scraper.

LEGIS bill cards for older congresses list only some authors. The member
search form (author selector + "co-author" flag) exposes the remaining
bill<->member associations. This module:

  * recover_coauthors(): drives the *already open* Playwright page (the same
    persistent Chrome profile/session used by ``house.scrape``) through the
    member search for every selector author, retaining raw HTML evidence and
    an append-only, latest-record-wins checkpoint.
  * recovered_author_rows() / reconcile_recovered_author_rows(): the single
    shared place where recovered associations are merged into author rows
    (used by house.build_csvs and the historical builders).

Identity policy is conservative: selector ids map to roster member codes only
by exact id, or by a normalized name that identifies exactly one roster
member. Ambiguous names are never collapsed.
"""

from __future__ import annotations

import html as _html
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

from .common import HOMOGLYPHS, Pace, RawStore, log

BASE = "https://www.congress.gov.ph"
SEARCH_URL = f"{BASE}/legis"
MAX_PAGES_PER_AUTHOR = 500
BLOCK_STATUSES = {403, 429, 503}
MAX_CONSECUTIVE_BLOCKS = 3      # stop the run after this many blocked authors in a row
MAX_CONSECUTIVE_ERRORS = 5      # ...or this many errors of any kind in a row
COOLDOWN_BASE_S = 300           # cooldown after a block: 300s, 600s (cap 600s)
# Proactive throttle: rest between batches of authors (env-tunable) so the site's
# request quota/window is not exhausted. 0 disables.
BATCH_SIZE = int(os.environ.get("COAUTHOR_BATCH_SIZE", "10"))
BATCH_REST_S = int(os.environ.get("COAUTHOR_BATCH_REST_S", "300"))


class BlockedError(RuntimeError):
    """HTTP 403/429/503 or a challenge page: the site is throttling/blocking us."""
CHALLENGE_WAIT_S = 180

CHALLENGE_MARKERS = (
    "just a moment", "verify you are human", "cf-chl-opt", "cf_chl_opt",
    "access denied", "attention required", "error 1020", "checking your browser",
)
NO_RESULTS_RE = re.compile(
    r"\bno\s+(?:matching\s+)?(?:results?|records?|bills?|data)\b"
    r"(?:\s+(?:found|available|matched))?|\b0\s+results?\b|\bnothing\s+found\b",
    re.I)
SKIP_OPTION_RE = re.compile(r"loading|select|choose|author", re.I)


# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

def checkpoint_path(data_dir: Path, congress: int) -> Path:
    return Path(data_dir) / "raw" / f"house_{congress}_coauthor_recovery.jsonl"


def evidence_dir(data_dir: Path, congress: int) -> Path:
    return Path(data_dir) / "raw" / f"house_{congress}_member_search"


def evidence_path(data_dir: Path, congress: int, author_id: str, page_no: int) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(author_id))
    return evidence_dir(data_dir, congress) / f"C{congress}_{safe}_page_{page_no}.html"


# --------------------------------------------------------------------------
# names and checkpoints
# --------------------------------------------------------------------------

def normalise_author_name(value) -> str:
    """Upper-case, de-accent, homoglyph-fold, strip punctuation, collapse space.

    Token order is preserved (no surname/given-name reordering), so only names
    that are the same up to case/punctuation/spacing compare equal.
    """
    if value is None:
        return ""
    text = _html.unescape(str(value)).translate(HOMOGLYPHS)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.upper().replace("Ñ", "N")
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    return " ".join(text.split())


def latest_checkpoint_records(records) -> dict[str, dict]:
    """Collapse append-only records to the latest record per author_id."""
    latest: dict[str, dict] = {}
    for rec in records:
        author_id = rec.get("author_id")
        if author_id in (None, ""):
            continue
        latest[str(author_id)] = rec
    return latest


def load_latest(data_dir: Path, congress: int) -> dict[str, dict]:
    store = RawStore(checkpoint_path(data_dir, congress), key="author_id")
    return latest_checkpoint_records(store.iter_records())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# page validation
# --------------------------------------------------------------------------

def _page_text_lower(html_text: str) -> str:
    return html_text[:200000].lower()


def classify_results_page(html_text: str, url: str = "") -> tuple[str, list[str]]:
    """Return (kind, bill_nos); kind is 'results', 'empty' or raises ValueError.

    results: at least one [data-billno] element.
    empty:   explicit no-results wording, no bills, no challenge markers.
    Anything else (challenge, access denied, unrecognised page) raises.
    """
    from bs4 import BeautifulSoup

    if "/legis/results" not in url:
        raise ValueError(f"not a LEGIS results URL: {url}")
    soup = BeautifulSoup(html_text, "lxml")
    bills = []
    for el in soup.select("[data-billno]"):
        value = (el.get("data-billno") or "").strip()
        if value:
            bills.append(value)
    if bills:
        return "results", bills
    low = _page_text_lower(html_text)
    for marker in CHALLENGE_MARKERS:
        if marker in low:
            raise BlockedError(f"challenge/denied page detected ({marker!r}) at {url}")
    text = " ".join(soup.get_text(" ").split())
    if NO_RESULTS_RE.search(text):
        return "empty", []
    raise ValueError(
        f"results page has no [data-billno] and no explicit no-results text ({url}); "
        "raw HTML retained for inspection")


def next_page_href(html_text: str, base_url: str) -> str | None:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html_text, "lxml")
    link = soup.select_one("a[rel='next']")
    if not link:
        return None
    href = (link.get("href") or "").strip()
    if not href or href.startswith("#") or href.lower().startswith("javascript"):
        return None
    return urljoin(base_url, _html.unescape(href))


# --------------------------------------------------------------------------
# browser driving (sync Playwright, same page/context as house.scrape)
# --------------------------------------------------------------------------

def _open_form(page, congress: int) -> list[dict]:
    """Open /legis, select the congress, return real selector options."""
    resp = page.goto(SEARCH_URL, wait_until="domcontentloaded")
    status = getattr(resp, "status", None)
    wait_s = CHALLENGE_WAIT_S
    if status in BLOCK_STATUSES:
        # Cloudflare challenges also return 403; give a human time only if it is one.
        low = page.content()[:6000].lower()
        if not any(m in low for m in ("just a moment", "verify you are human",
                                      "checking your browser", "cf-chl")):
            raise BlockedError(f"HTTP {status} on {SEARCH_URL} (plain block, not a challenge)")
    try:
        page.wait_for_selector("select[name='congress']", state="attached",
                               timeout=wait_s * 1000)
    except Exception as exc:  # noqa: BLE001
        raise BlockedError(f"LEGIS search form did not load (HTTP {status}): {exc}") from exc
    for _ in range(3):
        try:
            if page.locator("select[name='congress']").input_value() != str(congress):
                page.locator("select[name='congress']").evaluate(
                    "(s, c) => { s.value = c; s.dispatchEvent(new Event('change', {bubbles: true})); }",
                    str(congress))
            page.wait_for_timeout(2000)
            options = _author_options(page)
            if options:
                return options
        except Exception as exc:  # noqa: BLE001
            if "execution context was destroyed" not in str(exc):
                raise
        page.wait_for_timeout(1000)
    raise RuntimeError(f"Congress {congress} author selector did not stabilise")


def _author_options(page) -> list[dict]:
    for _ in range(20):
        try:
            options = page.locator("select[name='author']").evaluate(
                "s => Array.from(s.options).map(o => ({value: o.value.trim(), text: o.textContent.trim()}))")
            if any(o["value"] and o["value"] not in {"0", "-1"}
                   and not SKIP_OPTION_RE.search(o["text"]) for o in options):
                return options
        except Exception as exc:  # noqa: BLE001
            if "execution context was destroyed" not in str(exc):
                raise
        page.wait_for_timeout(500)
    raise RuntimeError("could not read stable author options")


def selector_authors(options: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split raw options into searchable authors and skipped placeholders."""
    authors, skipped, seen = [], [], set()
    for opt in options:
        value, text = opt["value"], opt["text"]
        if (not value or value in {"0", "-1"} or SKIP_OPTION_RE.search(text)
                or text.strip().upper() == "ALL"):
            skipped.append(opt)
            continue
        if value in seen:
            continue
        seen.add(value)
        authors.append({"author_id": value, "name": text})
    return authors, skipped


def _check_status(resp, what: str) -> None:
    status = getattr(resp, "status", None)
    if status in BLOCK_STATUSES:
        raise BlockedError(f"HTTP {status} on {what}")


def _submit_author(page, congress: int, author_id: str) -> None:
    options = _open_form(page, congress)
    if not any(o["value"] == author_id for o in options):
        raise RuntimeError(f"author {author_id} not in live selector for Congress {congress}")
    ok = page.locator("select[name='author']").evaluate(
        """(s, id) => { const o = Array.from(s.options).find(x => x.value === id);
                        if (!o) return false; s.disabled = false; s.value = id;
                        s.dispatchEvent(new Event('change', {bubbles: true}));
                        return s.value === id; }""", author_id)
    if not ok:
        raise RuntimeError(f"could not select author {author_id}")
    page.locator('input[name="signif"][value="NL"]').check()
    page.locator('input[name="qrytype"][value="A"]').check()
    page.locator('input[name="authflag"][value="C"]').check()
    with page.expect_navigation(wait_until="domcontentloaded") as nav:
        page.locator("#searchButton").click()
    page.wait_for_timeout(500)
    _check_status(nav.value, f"search for author {author_id}")


def scrape_author(page, congress: int, author_id: str, data_dir: Path,
                  pace: Pace | None = None) -> tuple[list[str], int]:
    """Capture and validate every results page for one author.

    Raises on any problem: the caller records an error and the author stays
    resumable. Never returns a partial result.
    """
    _submit_author(page, congress, author_id)
    all_bills: list[str] = []
    visited_urls: set[str] = set()
    seen_page_bills: list[tuple[str, ...]] = []
    page_no = 0
    while True:
        page_no += 1
        if page_no > MAX_PAGES_PER_AUTHOR:
            raise RuntimeError(f"exceeded {MAX_PAGES_PER_AUTHOR} pages (possible runaway pagination)")
        url = page.url
        html_text = page.content()
        path = evidence_path(data_dir, congress, author_id, page_no)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html_text, encoding="utf-8")  # evidence kept even if invalid
        if url in visited_urls:
            raise RuntimeError(f"pagination cycle: URL repeated on page {page_no}: {url}")
        visited_urls.add(url)
        kind, bills = classify_results_page(html_text, url)
        if kind == "empty" and page_no > 1:
            raise RuntimeError(f"page {page_no} unexpectedly empty after earlier results")
        key = tuple(bills)
        if bills and key in seen_page_bills:
            raise RuntimeError(f"pagination cycle: page {page_no} repeats an earlier page's bills")
        seen_page_bills.append(key)
        all_bills.extend(bills)
        nxt = next_page_href(html_text, url)
        if not nxt:
            break
        if nxt in visited_urls:
            raise RuntimeError(f"pagination cycle: next link {nxt} already visited")
        if pace:
            pace.wait()  # pace every page load, not just every author
        resp = page.goto(nxt, wait_until="domcontentloaded")
        page.wait_for_timeout(500)
        _check_status(resp, f"page {page_no + 1} for author {author_id}")
    return list(dict.fromkeys(all_bills)), page_no


def recover_coauthors(page, congress: int, data_dir: Path, delay: float = 2.1) -> dict:
    """Run member-based coauthor recovery for one congress; resumable."""
    data_dir = Path(data_dir)
    store = RawStore(checkpoint_path(data_dir, congress), key="author_id")
    pace = Pace(delay)

    try:
        options = _open_form(page, congress)
    except BlockedError as exc:
        log(f"[coauthors {congress}] blocked before starting: {exc}. "
            "Wait 30-60 minutes until /legis loads normally in the browser, then re-run.")
        return {"congress": congress, "incomplete": "unknown (blocked before start)",
                "blocked": str(exc)}
    authors, skipped = selector_authors(options)
    latest = latest_checkpoint_records(store.iter_records())
    remaining = [a for a in authors
                 if (latest.get(a["author_id"]) or {}).get("status") != "ok"]
    log(f"[coauthors {congress}] selector authors: {len(authors)} "
        f"(skipped placeholders: {len(skipped)}); already ok: {len(authors) - len(remaining)}; "
        f"remaining: {len(remaining)}")

    done = errors = 0
    consec_errors = consec_blocks = 0
    stopped = ""
    for i, author in enumerate(remaining, 1):
        author_id, name = author["author_id"], author["name"]
        pace.wait()
        try:
            bills, pages = scrape_author(page, congress, author_id, data_dir, pace)
            store.append({"congress": congress, "author_id": author_id, "name": name,
                          "status": "ok", "bill_nos": bills, "pages": pages,
                          "error": "", "timestamp": _now()})
            done += 1
            consec_errors = consec_blocks = 0
            log(f"[coauthors {congress}] {i}/{len(remaining)} {author_id} {name}: "
                f"{len(bills)} bill associations over {pages} page(s)")
            if BATCH_SIZE and BATCH_REST_S and done % BATCH_SIZE == 0 and i < len(remaining):
                log(f"[coauthors {congress}] batch of {BATCH_SIZE} done; resting {BATCH_REST_S}s")
                time.sleep(BATCH_REST_S)
        except Exception as exc:  # noqa: BLE001 - recorded, author stays retryable
            errors += 1
            consec_errors += 1
            blocked = isinstance(exc, BlockedError)
            consec_blocks = consec_blocks + 1 if blocked else 0
            err = f"{type(exc).__name__}: {exc}"
            store.append({"congress": congress, "author_id": author_id, "name": name,
                          "status": "error", "bill_nos": [], "pages": 0,
                          "error": err, "timestamp": _now()})
            log(f"[coauthors {congress}] {i}/{len(remaining)} {author_id} {name}: ERROR {err}")
            if consec_blocks >= MAX_CONSECUTIVE_BLOCKS:
                stopped = (f"stopped: {consec_blocks} consecutive blocked requests. "
                           "Wait a while (or clear the challenge in the browser), "
                           "then re-run with a larger --delay; finished authors are kept.")
            elif consec_errors >= MAX_CONSECUTIVE_ERRORS:
                stopped = f"stopped: {consec_errors} consecutive errors; see checkpoint errors."
            if stopped:
                log(f"[coauthors {congress}] {stopped}")
                break
            if blocked:
                wait_s = min(COOLDOWN_BASE_S * 2 ** (consec_blocks - 1), 600)
                log(f"[coauthors {congress}] blocked; cooling down {wait_s}s "
                    "(if the browser shows a Cloudflare checkbox, click it)")
                time.sleep(wait_s)

    latest = load_latest(data_dir, congress)
    ok_total = sum(1 for a in authors if (latest.get(a["author_id"]) or {}).get("status") == "ok")
    summary = {"congress": congress, "selector_authors": len(authors),
               "skipped_options": len(skipped), "ok_total": ok_total,
               "completed_this_run": done, "errors_this_run": errors,
               "incomplete": len(authors) - ok_total, "stopped": stopped}
    log(f"[coauthors {congress}] done: {summary}")
    return summary


# --------------------------------------------------------------------------
# reconciliation (shared by house.build_csvs and the historical builders)
# --------------------------------------------------------------------------

def _roster(data_dir: Path, congress: int) -> dict[str, str]:
    path = Path(data_dir) / "raw" / f"house_data_{congress}.jsonl"
    roster: dict[str, str] = {}
    for rec in RawStore(path, key="_k").iter_records():
        for a in (rec.get("data") or {}).get("authors") or []:
            code = a.get("code")
            if code is None:
                continue
            roster[str(code)] = a.get("offi_name") or a.get("name") or ""
    return roster


def build_crosswalk(data_dir: Path, congress: int, authors: list[tuple[str, str]]) -> dict[str, dict]:
    """Map selector (author_id, name) pairs to roster member codes.

    resolution: exact_id | unique_name | ambiguous_name | unresolved
    """
    roster = _roster(data_dir, congress)
    by_name: dict[str, list[str]] = {}
    for code, name in roster.items():
        if code == "000" or not name or name.strip().upper() == "ALL":
            continue
        by_name.setdefault(normalise_author_name(name), []).append(code)
    out: dict[str, dict] = {}
    for author_id, name in authors:
        norm = normalise_author_name(name)
        if author_id in roster and author_id != "000":
            roster_norm = normalise_author_name(roster[author_id])
            out[author_id] = {"member_code": author_id, "resolution": "exact_id",
                              "name_agrees": bool(roster_norm) and roster_norm == norm}
            continue
        codes = by_name.get(norm, []) if norm else []
        if len(codes) == 1:
            out[author_id] = {"member_code": codes[0], "resolution": "unique_name",
                              "name_agrees": True}
        elif len(codes) > 1:
            out[author_id] = {"member_code": "", "resolution": "ambiguous_name",
                              "name_agrees": False, "candidates": sorted(codes)}
        else:
            out[author_id] = {"member_code": "", "resolution": "unresolved",
                              "name_agrees": False}
    return out


def recovered_author_rows(congresses, data_dir: Path) -> list[dict]:
    """Association rows from the latest *ok* checkpoint record per author."""
    rows: list[dict] = []
    for congress in congresses:
        latest = load_latest(data_dir, congress)
        ok = {k: v for k, v in latest.items() if v.get("status") == "ok"}
        if not ok:
            continue
        xwalk = build_crosswalk(data_dir, congress,
                                [(k, v.get("name", "")) for k, v in ok.items()])
        for author_id in sorted(ok):
            rec, x = ok[author_id], xwalk[author_id]
            for bill_no in rec.get("bill_nos") or []:
                rows.append({
                    "congress": congress, "bill_no": bill_no, "seq": "",
                    "name": rec.get("name", ""), "member_code": x["member_code"],
                    "selector_author_id": author_id, "resolution": x["resolution"],
                    "name_agrees": x["name_agrees"], "source": "recovered",
                })
    return rows


def reconcile_recovered_author_rows(congresses, data_dir: Path, bills, author_rows):
    """Merge recovered associations into ``author_rows`` without collapsing people.

    Returns (rows, report). Existing rows are never altered or removed (they
    only gain ``source='card'``). A recovered row is skipped as a duplicate only if:
      * its member_code already appears on that bill; or
      * it has a code and an existing code-less row has the same normalised
        name AND that name belongs to exactly one roster member; or
      * it is 'unresolved' and an existing row on that bill has the same
        normalised name (no roster name competes, so it is the same record).
    'ambiguous_name' recoveries are always kept (flagged) so identical names
    are never silently merged. Recovered rows for bills absent from ``bills``
    are reported as orphans and not added.
    """
    data_dir = Path(data_dir)
    congresses = list(congresses)
    merged = []
    for r in author_rows:
        r = dict(r)
        r.setdefault("selector_author_id", "")
        r.setdefault("resolution", "")
        r.setdefault("source", "card")
        merged.append(r)

    recovered = recovered_author_rows(congresses, data_dir)
    report = {"recovered_rows": len(recovered), "added": 0, "duplicate_code": 0,
              "duplicate_name_unique": 0, "duplicate_name_unresolved": 0,
              "orphan_bills": {}, "orphan_rows": 0, "orphan_detail": [], "unresolved": {}, "ambiguous": {},
              "id_name_mismatch": {}, "by_congress_added": {}}
    if not recovered:
        return merged, report

    bill_keys = {(int(b["congress"]), str(b["bill_no"]).strip().upper()) for b in bills}
    per_bill: dict[tuple, list[dict]] = {}
    for r in merged:
        per_bill.setdefault((int(r["congress"]), str(r["bill_no"]).strip().upper()), []).append(r)

    unique_names: dict[int, set[str]] = {}
    for c in congresses:
        counts: dict[str, int] = {}
        for code, name in _roster(data_dir, c).items():
            if code == "000" or not name:
                continue
            n = normalise_author_name(name)
            counts[n] = counts.get(n, 0) + 1
        unique_names[c] = {n for n, k in counts.items() if k == 1}

    for rec in recovered:
        c = int(rec["congress"])
        bill_no = str(rec["bill_no"]).strip().upper()
        key = (c, bill_no)
        aid = rec["selector_author_id"]
        if rec["resolution"] == "unresolved":
            report["unresolved"][(c, aid)] = rec["name"]
        elif rec["resolution"] == "ambiguous_name":
            report["ambiguous"][(c, aid)] = rec["name"]
        elif rec["resolution"] == "exact_id" and not rec["name_agrees"]:
            report["id_name_mismatch"][(c, aid)] = rec["name"]
        if key not in bill_keys:
            report["orphan_bills"].setdefault((c, bill_no), []).append(aid)
            report["orphan_rows"] += 1
            report["orphan_detail"].append((c, rec["bill_no"], aid, rec["member_code"], rec["name"]))
            continue
        existing = per_bill.setdefault(key, [])
        code, norm = rec["member_code"], normalise_author_name(rec["name"])
        dup = None
        if code and any(str(e.get("member_code") or "") == code for e in existing):
            dup = "duplicate_code"
        elif code and any(not e.get("member_code") and normalise_author_name(e.get("name")) ==
                          normalise_author_name(_roster(data_dir, c).get(code, ""))
                          and normalise_author_name(e.get("name")) in unique_names[c]
                          for e in existing):
            dup = "duplicate_name_unique"
        elif rec["resolution"] == "unresolved" and any(
                normalise_author_name(e.get("name")) == norm for e in existing):
            dup = "duplicate_name_unresolved"
        if dup:
            report[dup] += 1
            continue
        row = {k: rec[k] for k in ("congress", "bill_no", "name", "member_code",
                                   "selector_author_id", "resolution", "source")}
        row["bill_no"] = next((e["bill_no"] for e in existing), rec["bill_no"])
        row["seq"] = ""  # recovered rows have no card display order
        existing.append(row)
        merged.append(row)
        report["added"] += 1
        report["by_congress_added"][c] = report["by_congress_added"].get(c, 0) + 1
    return merged, report


def print_reconcile_report(report: dict) -> None:
    if not report.get("recovered_rows"):
        return
    print(f"Recovered coauthor reconciliation: {report['recovered_rows']:,} associations; "
          f"added {report['added']:,}; duplicates skipped "
          f"(code {report['duplicate_code']:,}, unique-name {report['duplicate_name_unique']:,}, "
          f"unresolved-name {report['duplicate_name_unresolved']:,})")
    print(f"  orphan associations (bill not in scraped bills): {report['orphan_rows']:,} rows "
          f"across {len(report['orphan_bills']):,} bills")
    part = (report["added"] + report["duplicate_code"] + report["duplicate_name_unique"]
            + report["duplicate_name_unresolved"] + report["orphan_rows"])
    print(f"  partition check: added + duplicates + orphans = {part:,} "
          f"(recovered {report['recovered_rows']:,}; {'OK' if part == report['recovered_rows'] else 'MISMATCH'})")
    print(f"  unresolved selector authors: {len(report['unresolved']):,}")
    print(f"  ambiguous-name selector authors: {len(report['ambiguous']):,}")
    print(f"  exact-id matches whose names disagree: {len(report['id_name_mismatch']):,}")
