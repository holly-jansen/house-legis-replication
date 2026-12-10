"""Regression tests for the collection safeguards.

No test touches the network or a real browser. Playwright is replaced by a
small fake whose "LEGIS" returns scripted result cards for whichever
identifiers are requested, plus unrequested decoy cards, so the tests can show
that the scrapers (a) never save more than the requested cap, (b) never save
identifiers that were not requested, and (c) request only the remaining cap.
All files are written under pytest's tmp_path.
"""

import json
import sys
import types
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

# Make sure the standalone release package is the one imported (not a parent
# project's `scraper`). Purge only if a different copy is already loaded, so
# test modules keep sharing one copy of the package.
RELEASE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RELEASE_ROOT))
_loaded = sys.modules.get("scraper")
if _loaded is not None and not str(Path(_loaded.__file__).resolve()).startswith(str(RELEASE_ROOT)):
    for _name in list(sys.modules):
        if _name == "scraper" or _name.startswith("scraper."):
            del sys.modules[_name]

import house_legis  # noqa: E402

house = house_legis.house
house_resolutions = house_legis.house_resolutions


# ---------------------------------------------------------------------------
# Fake Playwright / LEGIS
# ---------------------------------------------------------------------------

def card_html(identifier: str) -> str:
    return (
        '<div class="lg-result-card">'
        f'<span class="lg-pill">{identifier}</span>'
        '<span class="lg-chip">National</span>'
        '<span class="lg-chip lg-chip-accent">Pending</span>'
        '<div class="lg-info-row"><span class="lg-label">Full Title</span>'
        f"<span>Title of {identifier}</span></div></div>"
    )


class FakePage:
    """Answers LEGIS requests. `exists(id)` says which identifiers exist;
    `decoys` are always appended even though they were not requested."""

    MAX_REQUESTS = 100  # a correct run never needs this many; stops accidental infinite loops

    def __init__(self, exists, decoys=(), responses=(), tokens=()):
        self.exists = exists
        self.decoys = list(decoys)
        self.responses = list(responses)
        self.tokens = list(tokens) or ["TOKEN"]
        self.token_calls = 0
        self.requests = []  # one list of requested identifiers per results call
        self.request_urls = []
        self.reloads = 0
        self.visited = []

    def goto(self, url, **kwargs):
        self.visited.append(url)

    def reload(self, **kwargs):
        self.reloads += 1

    def wait_for_selector(self, *args, **kwargs):
        return None

    def evaluate(self, script, arg=None):
        if arg is None:  # _wait_for_legis token lookup
            value = self.tokens[min(self.token_calls, len(self.tokens) - 1)]
            self.token_calls += 1
            return value
        if "/legis/data/" in arg:
            return {
                "status": 200,
                "url": arg,
                "body": json.dumps({"authors": [], "committees": []}),
            }
        if len(self.requests) >= self.MAX_REQUESTS:
            raise AssertionError("runaway enumeration: fake LEGIS request limit hit")
        query = parse_qs(urlparse(arg).query)
        requested = [x for x in query["oth_nos"][0].split(",") if x]
        self.requests.append(requested)
        self.request_urls.append(arg)

        if self.responses:
            scripted = self.responses.pop(0)
            return {
                "status": scripted.get("status", 200),
                "url": scripted.get("url", arg),
                "body": scripted.get("body", ""),
            }

        found = [i for i in requested if self.exists(i)]
        body = "".join(card_html(i) for i in found + self.decoys)
        if not body:
            body = "NO RESULTS FOUND."
        return {
            "status": 200,
            "url": arg,
            "body": "<html><body>" + body + "</body></html>",
        }


class FakeContext:
    def __init__(self, page):
        self.pages = [page]
        self.closed = False

    def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self, context):
        self.context = context
        self.profile_dirs = []

    def launch_persistent_context(self, profile_dir, **kwargs):
        self.profile_dirs.append(profile_dir)
        return self.context


class FakePlaywrightCM:
    def __init__(self, chromium):
        self.chromium = chromium

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def fake_site(monkeypatch):
    """Install a fake `playwright.sync_api`; returns a factory(exists, decoys)."""

    def install(exists, decoys=(), responses=(), tokens=()):
        page = FakePage(exists, decoys, responses=responses, tokens=tokens)
        context = FakeContext(page)
        chromium = FakeChromium(context)
        pkg = types.ModuleType("playwright")
        api = types.ModuleType("playwright.sync_api")
        api.sync_playwright = lambda: FakePlaywrightCM(chromium)
        monkeypatch.setitem(sys.modules, "playwright", pkg)
        monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
        return page, context, chromium

    return install


def read_ids(path: Path, key: str) -> list[str]:
    if not path.exists():
        return []
    return [json.loads(line)[key] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Identifier formatting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("series,number,expected", [
    ("HR", 1, "HR00001"),
    ("HCR", 1, "HCR0001"),
    ("HJ", 1, "HJR0001"),   # internal series code HJ, official prefix HJR
    ("HJ", 123, "HJR0123"),
    ("HR", 12345, "HR12345"),
])
def test_format_number(series, number, expected):
    assert house_resolutions.format_number(series, number) == expected


# ---------------------------------------------------------------------------
# House bills: --max-bills and requested-identifier filtering
# ---------------------------------------------------------------------------

def test_house_max_bills_is_an_exact_cap(fake_site, tmp_path):
    page, context, _ = fake_site(lambda i: True, decoys=["HB99999"])

    house.scrape(8, tmp_path, max_bills=25, batch_size=20, delay=0)

    saved = read_ids(house.raw_path(tmp_path, 8), "bill_no")
    assert saved == [f"HB{n:05d}" for n in range(1, 26)]
    # the second request was shrunk to the 5 bills still needed
    assert [len(r) for r in page.requests] == [20, 5]
    assert context.closed


def test_house_never_saves_unrequested_identifiers(fake_site, tmp_path):
    page, _, _ = fake_site(lambda i: int(i[2:]) <= 3, decoys=["HB99999", "HR00001"])

    house.scrape(8, tmp_path, end=3, batch_size=20, delay=0, empty_batches_to_stop=1)

    assert read_ids(house.raw_path(tmp_path, 8), "bill_no") == ["HB00001", "HB00002", "HB00003"]


def test_house_cap_counts_only_new_bills(fake_site, tmp_path):
    """Bills already on disk are skipped and do not count toward --max-bills."""
    raw = house.raw_path(tmp_path, 8)
    raw.parent.mkdir(parents=True)
    raw.write_text("".join(json.dumps({"bill_no": f"HB{n:05d}"}) + "\n" for n in range(1, 6)))
    fake_site(lambda i: True)

    house.scrape(8, tmp_path, max_bills=3, batch_size=20, delay=0)

    assert read_ids(raw, "bill_no") == [f"HB{n:05d}" for n in range(1, 9)]  # 5 old + 3 new


def test_house_refresh_cannot_exceed_max_bills(fake_site, tmp_path):
    """In refresh mode the retry pass uses full batches, so only the save-level
    cap keeps --max-bills exact. The run must refuse to finish as 'complete'."""
    raw = house.raw_path(tmp_path, 8)
    raw.parent.mkdir(parents=True)
    raw.write_text("".join(json.dumps({"bill_no": f"HB{n:05d}"}) + "\n" for n in range(1, 6)))
    fake_site(lambda i: True)

    with pytest.raises(RuntimeError, match="refresh incomplete"):
        house.scrape(8, tmp_path, max_bills=2, batch_size=20, delay=0, refresh_existing=True, end=5)

    refreshed = read_ids(raw.with_suffix(".refresh.jsonl"), "bill_no")
    assert len(refreshed) == 2                      # never more than the cap
    assert read_ids(raw, "bill_no") == [f"HB{n:05d}" for n in range(1, 6)]  # base store untouched


# ---------------------------------------------------------------------------
# Coauthor recovery is recovery-only
# ---------------------------------------------------------------------------

def test_recover_coauthors_skips_bill_enumeration(fake_site, tmp_path, monkeypatch):
    page, context, chromium = fake_site(lambda i: True)
    calls = {}

    def fake_recover(page_arg, congress, data_dir, delay=2.1):
        calls.update(page=page_arg, congress=congress, data_dir=data_dir)
        return {"congress": congress, "incomplete": 0}

    import scraper.house_coauthors as coauthors
    monkeypatch.setattr(coauthors, "recover_coauthors", fake_recover)

    result = house.scrape(8, tmp_path, delay=0, recover_coauthors=True)

    assert result == {"congress": 8, "incomplete": 0}
    assert calls["page"] is page            # same browser page/session is reused
    assert calls["congress"] == 8
    assert page.requests == []              # no bill-number enumeration
    assert not house.raw_path(tmp_path, 8).exists()
    assert not (tmp_path / "raw" / "house_data_8.jsonl").exists()  # roster untouched
    assert context.closed                   # context closed cleanly
    assert chromium.profile_dirs == [str(tmp_path / ".chrome-profile")]  # persistent profile


# ---------------------------------------------------------------------------
# House resolutions / series: --max-records and requested-identifier filtering
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("series,prefix,width", [("HR", "HR", 5), ("HCR", "HCR", 4), ("HJ", "HJR", 4)])
def test_series_max_records_is_an_exact_cap(fake_site, tmp_path, series, prefix, width):
    page, context, _ = fake_site(lambda i: True, decoys=[f"{prefix}{9999:0{width}d}"])

    house_resolutions.scrape(8, series, tmp_path, max_records=25, batch_size=20, delay=0)

    saved = read_ids(house_resolutions.raw_path(tmp_path, 8, series), "legislation_no")
    assert saved == [f"{prefix}{n:0{width}d}" for n in range(1, 26)]
    assert [len(r) for r in page.requests] == [20, 5]
    assert context.closed


def test_series_never_saves_unrequested_identifiers(fake_site, tmp_path):
    """A HJ run must not save HR (or any other) records that LEGIS also returns."""
    fake_site(lambda i: int(i[3:]) <= 2, decoys=["HR00001", "HJR9999", "HB00001"])

    house_resolutions.scrape(8, "HJ", tmp_path, end=2, batch_size=20, delay=0, empty_batches_to_stop=1)

    saved = read_ids(house_resolutions.raw_path(tmp_path, 8, "HJ"), "legislation_no")
    assert saved == ["HJR0001", "HJR0002"]
    assert not house_resolutions.raw_path(tmp_path, 8, "HR").exists()


def test_series_rejects_unknown_series(tmp_path):
    with pytest.raises(ValueError):
        house_resolutions.scrape(8, "XX", tmp_path, delay=0)


# ---------------------------------------------------------------------------
# Explicit-identifier recovery
# ---------------------------------------------------------------------------

def write_ids(path: Path, ids):
    path.write_text("# comment\n" + "\n".join(ids) + "\n", encoding="utf-8")


def test_explicit_ids_respect_cap_and_exact_match(fake_site, tmp_path):
    ids = [f"HR{n:05d}" for n in range(1, 31)]
    id_file = tmp_path / "ids.txt"
    write_ids(id_file, ids)
    page, _, _ = fake_site(lambda i: True, decoys=["HR00500", "HR00031"])

    house_resolutions.scrape(8, "HR", tmp_path, batch_size=20, delay=0,
                             max_records=25, identifiers_file=id_file)

    saved = read_ids(house_resolutions.raw_path(tmp_path, 8, "HR"), "legislation_no")
    assert saved == ids[:25]                                  # capped, in order
    assert set(saved) <= set(ids)                             # decoys refused
    assert "HR00500" not in saved and "HR00031" not in saved


def test_explicit_ids_without_cap_save_exactly_the_requested_set(fake_site, tmp_path):
    ids = ["HR00010", "HR00020", "HR00030"]
    id_file = tmp_path / "ids.txt"
    write_ids(id_file, ids)
    fake_site(lambda i: i != "HR00020", decoys=["HR00999"])    # HR00020 does not exist

    house_resolutions.scrape(8, "HR", tmp_path, delay=0, identifiers_file=id_file)

    assert read_ids(house_resolutions.raw_path(tmp_path, 8, "HR"), "legislation_no") == ["HR00010", "HR00030"]
    report = tmp_path / "reports" / "C8_HR_not_returned.txt"
    assert report.read_text(encoding="utf-8").split() == ["HR00020"]


def test_explicit_ids_dry_run_writes_nothing(fake_site, tmp_path):
    id_file = tmp_path / "ids.txt"
    write_ids(id_file, ["HR00001", "HR00002"])
    fake_site(lambda i: True)

    house_resolutions.scrape(8, "HR", tmp_path, delay=0, identifiers_file=id_file, dry_run=True)

    assert read_ids(house_resolutions.raw_path(tmp_path, 8, "HR"), "legislation_no") == []


def test_explicit_ids_reject_wrong_series_format(fake_site, tmp_path):
    id_file = tmp_path / "ids.txt"
    write_ids(id_file, ["HR00001"])  # an HR id in an HJ run
    fake_site(lambda i: True)

    with pytest.raises(ValueError):
        house_resolutions.scrape(8, "HJ", tmp_path, delay=0, identifiers_file=id_file)


def test_explicit_ids_hjr_format_accepted(fake_site, tmp_path):
    id_file = tmp_path / "ids.txt"
    write_ids(id_file, ["HJR0001", "HJR0002"])
    fake_site(lambda i: True)

    house_resolutions.scrape(8, "HJ", tmp_path, delay=0, identifiers_file=id_file)

    assert read_ids(house_resolutions.raw_path(tmp_path, 8, "HJ"), "legislation_no") == ["HJR0001", "HJR0002"]


# ---------------------------------------------------------------------------
# CLI dispatch
# ---------------------------------------------------------------------------

@pytest.fixture
def run_cli(monkeypatch):
    """Run house_legis.main() with argv and capture calls to the scrapers."""
    captured = {}

    def recorder(name):
        def _record(*args, **kwargs):
            captured[name] = kwargs
            return None
        return _record

    monkeypatch.setattr(house_legis.house_resolutions, "scrape", recorder("series"))
    monkeypatch.setattr(house_legis.house, "scrape", recorder("bills"))

    def run(*argv):
        captured.clear()
        monkeypatch.setattr(sys, "argv", ["house_legis.py", *argv])
        house_legis.main()
        return dict(captured)

    return run


@pytest.mark.parametrize("series", ["HR", "HCR", "HJ"])
def test_cli_forwards_series_unchanged(run_cli, series):
    kwargs = run_cli("collect-series", "--congress", "20", "--series", series)["series"]
    assert kwargs["series"] == series      # HJ stays HJ; never relabelled HR
    assert kwargs["congress"] == 20


def test_cli_forwards_series_options(run_cli, tmp_path):
    id_file = tmp_path / "ids.txt"
    kwargs = run_cli("collect-series", "--congress", "20", "--series", "HJ",
                     "--max-records", "7", "--batch-size", "5", "--identifiers-file", str(id_file),
                     "--dry-run", "--data-dir", str(tmp_path))["series"]
    assert (kwargs["max_records"], kwargs["batch_size"], kwargs["dry_run"]) == (7, 5, True)
    assert kwargs["identifiers_file"] == id_file and kwargs["data_dir"] == tmp_path


def test_cli_forwards_max_bills(run_cli):
    kwargs = run_cli("collect-bills", "--congress", "8", "--max-bills", "25")["bills"]
    assert kwargs["max_bills"] == 25 and kwargs["congress"] == 8
    assert not kwargs.get("recover_coauthors")


def test_cli_recover_coauthors_is_recovery_only(run_cli):
    kwargs = run_cli("recover-coauthors", "--congress", "9")["bills"]
    assert kwargs["recover_coauthors"] is True and kwargs["congress"] == 9


def test_cli_rejects_unknown_series(run_cli):
    with pytest.raises(SystemExit):
        run_cli("collect-series", "--congress", "20", "--series", "HB")


# ---------------------------------------------------------------------------
# HTTP response validation and challenge recovery
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("collector,series,prefix", [
    ("house", None, "HB"),
    ("series", "HR", "HR"),
])
def test_challenge_retry_uses_refreshed_token(
    fake_site, tmp_path, collector, series, prefix
):
    identifier = f"{prefix}00001"
    challenge = {
        "status": 200,
        "body": "<html><title>Just a moment...</title></html>",
    }
    valid = {
        "status": 200,
        "body": "<html><body>" + card_html(identifier) + "</body></html>",
    }
    page, _, _ = fake_site(
        lambda value: value == identifier,
        responses=[challenge, valid],
        tokens=["OLD_TOKEN", "NEW_TOKEN"],
    )

    if collector == "house":
        house.scrape(8, tmp_path, end=1, batch_size=1, delay=0)
        raw = house.raw_path(tmp_path, 8)
    else:
        house_resolutions.scrape(
            8, series, tmp_path, end=1, batch_size=1, delay=0
        )
        raw = house_resolutions.raw_path(tmp_path, 8, series)

    assert read_ids(raw, "bill_no" if collector == "house" else "legislation_no") == [
        identifier
    ]
    assert len(page.request_urls) == 2
    assert parse_qs(urlparse(page.request_urls[0]).query)["_token"] == ["OLD_TOKEN"]
    assert parse_qs(urlparse(page.request_urls[1]).query)["_token"] == ["NEW_TOKEN"]
    assert page.reloads == 1


@pytest.mark.parametrize("collector,series,prefix", [
    ("house", None, "HB"),
    ("series", "HR", "HR"),
])
@pytest.mark.parametrize("bad_response", [
    {"status": 503, "body": "<html>Service unavailable</html>"},
    {"status": 200, "body": "<html><body></body></html>"},
    {"status": 200, "body": "<html>Just a moment... challenge</html>"},
])
def test_invalid_results_response_aborts_without_checkpoint(
    fake_site, tmp_path, collector, series, prefix, bad_response
):
    scripted_responses = (
        [bad_response, bad_response]
        if "Just a moment" in bad_response.get("body", "")
        else [bad_response]
    )
    page, _, _ = fake_site(
        lambda value: True,
        responses=scripted_responses,
    )

    raw = (
        house.raw_path(tmp_path, 8)
        if collector == "house"
        else house_resolutions.raw_path(tmp_path, 8, series)
    )

    with pytest.raises(RuntimeError):
        if collector == "house":
            house.scrape(8, tmp_path, end=1, batch_size=1, delay=0)
        else:
            house_resolutions.scrape(
                8, series, tmp_path, end=1, batch_size=1, delay=0
            )

    assert not raw.exists()
    assert len(page.request_urls) == len(scripted_responses)


@pytest.mark.parametrize("collector,series", [
    ("house", None),
    ("series", "HR"),
])
def test_persistent_cloudflare_challenge_aborts(
    fake_site, tmp_path, collector, series
):
    challenge = {
        "status": 200,
        "body": "<html><title>Just a moment...</title></html>",
    }
    page, _, _ = fake_site(
        lambda value: True,
        responses=[challenge, challenge],
        tokens=["TOKEN_1", "TOKEN_2"],
    )

    with pytest.raises(RuntimeError, match="Cloudflare challenge"):
        if collector == "house":
            house.scrape(8, tmp_path, end=1, batch_size=1, delay=0)
        else:
            house_resolutions.scrape(
                8, series, tmp_path, end=1, batch_size=1, delay=0
            )

    assert len(page.request_urls) == 2
    assert page.reloads == 1
    assert parse_qs(urlparse(page.request_urls[1]).query)["_token"] == ["TOKEN_2"]


def test_roster_http_failure_does_not_replace_existing_checkpoint(
    fake_site, tmp_path
):
    raw = tmp_path / "raw" / "house_data_8.jsonl"
    raw.parent.mkdir(parents=True)
    original = '{"_k":"data","congress":8,"data":{"authors":[],"committees":[]}}\\n'
    raw.write_text(original, encoding="utf-8")

    page, _, _ = fake_site(
        lambda value: True,
    )

    # The roster request is the first fetch after the page is initialized.
    original_evaluate = page.evaluate

    def failed_roster(script, arg=None):
        if arg and "/legis/data/" in arg:
            return {"status": 503, "url": arg, "body": "temporarily unavailable"}
        return original_evaluate(script, arg)

    page.evaluate = failed_roster

    with pytest.raises(RuntimeError, match="HTTP status"):
        house.scrape(8, tmp_path, end=1, batch_size=1, delay=0)

    assert raw.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# Member-profile response validation and checkpoint safeguards
# ---------------------------------------------------------------------------

from scraper import house_members


class FakeProfilePage:
    def __init__(self, responses):
        self.responses = list(responses)
        self.visited = []
        self.reloads = 0

    def goto(self, url, **kwargs):
        self.visited.append(url)

    def wait_for_selector(self, *args, **kwargs):
        return None

    def reload(self, **kwargs):
        self.reloads += 1

    def evaluate(self, script, url=None):
        if not self.responses:
            raise AssertionError("Unexpected additional profile request")
        response = self.responses.pop(0)
        return {
            "status": response.get("status", 200),
            "url": response.get("url", url),
            "body": response.get("body", ""),
        }


class FakeProfileContext:
    def __init__(self, page):
        self.pages = [page]
        self.closed = False

    def close(self):
        self.closed = True


class FakeProfileChromium:
    def __init__(self, context):
        self.context = context

    def launch_persistent_context(self, *args, **kwargs):
        return self.context


@pytest.fixture
def fake_profile_browser(monkeypatch):
    def install(responses):
        page = FakeProfilePage(responses)
        context = FakeProfileContext(page)
        chromium = FakeProfileChromium(context)
        pkg = types.ModuleType("playwright")
        api = types.ModuleType("playwright.sync_api")
        api.sync_playwright = lambda: FakePlaywrightCM(chromium)
        monkeypatch.setitem(sys.modules, "playwright", pkg)
        monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
        monkeypatch.setattr(
            house_members,
            "collect_codes",
            lambda data_dir: {"K001": [8]},
        )
        return page, context

    return install


VALID_PROFILE_HTML = """
<html><body>
  <div class="hm-show-name-row">
    <span class="hm-show-name">JUAN DELA CRUZ</span>
    <span>Active</span>
  </div>
  <div class="hm-show-role">District Representative · First District</div>
</body></html>
"""


@pytest.mark.parametrize("bad_response", [
    {"status": 404, "body": "<html>Not Found</html>"},
    {"status": 503, "body": "<html>Service unavailable</html>"},
    {"status": 200, "body": "<html>Just a moment...</html>"},
    {"status": 200, "body": "<html><body>Unrecognized page</body></html>"},
    {"status": 200, "body": '<div class="hm-show-name">   </div>'},
])
def test_member_profile_failure_does_not_checkpoint(
    fake_profile_browser, tmp_path, bad_response
):
    responses = (
        [bad_response, bad_response]
        if "Just a moment" in bad_response.get("body", "")
        else [bad_response]
    )
    page, _ = fake_profile_browser(responses)

    with pytest.raises(RuntimeError):
        house_members.scrape(tmp_path, delay=0)

    checkpoint = tmp_path / "raw" / "house_member_profiles.jsonl"
    assert not checkpoint.exists()
    assert len(page.visited) == 1
    assert not page.responses
    assert page.reloads == (
        1 if "Just a moment" in bad_response.get("body", "") else 0
    )


def test_member_profile_valid_response_is_checkpointed(
    fake_profile_browser, tmp_path
):
    page, context = fake_profile_browser([
        {"status": 200, "body": VALID_PROFILE_HTML}
    ])

    house_members.scrape(tmp_path, delay=0)

    checkpoint = tmp_path / "raw" / "house_member_profiles.jsonl"
    records = [
        json.loads(line)
        for line in checkpoint.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["member_code"] == "K001"
    assert records[0]["found"] is True
    assert records[0]["name"] == "JUAN DELA CRUZ"
    assert records[0]["congresses"] == [8]
    assert context.closed
    assert len(page.visited) == 1


def test_parse_profile_rejects_missing_or_blank_name():
    with pytest.raises(RuntimeError, match="hm-show-name"):
        house_members.parse_profile("<html><body>Not a profile</body></html>")

    with pytest.raises(RuntimeError, match="empty"):
        house_members.parse_profile(
            '<html><body><div class="hm-show-name"> </div></body></html>'
        )
