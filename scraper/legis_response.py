"""Validation for same-origin LEGIS fetch responses."""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup


BASE = "https://www.congress.gov.ph"
CHALLENGE_RE = re.compile(
    r"Just a moment|Verify you are human|cf-chl-|Attention Required!|"
    r"Checking your browser",
    re.I,
)


def fetch_in_page(page, url: str) -> dict:
    """Fetch from the browser session and retain response metadata."""
    result = page.evaluate(
        """async (u) => {
            const r = await fetch(u);
            return {
                status: r.status,
                url: r.url,
                body: await r.text()
            };
        }""",
        url,
    )
    if not isinstance(result, dict):
        raise RuntimeError("Browser fetch returned an invalid response object")
    return result


def is_challenge(response: dict) -> bool:
    body = response.get("body", "")
    return isinstance(body, str) and bool(CHALLENGE_RE.search(body[:10000]))


def _validate_endpoint(response: dict, expected_url: str) -> str:
    if not isinstance(response, dict):
        raise RuntimeError("Invalid browser response")
    status = response.get("status")
    if status != 200:
        raise RuntimeError(f"LEGIS request failed with HTTP status {status!r}")
    actual = response.get("url")
    expected = urlparse(expected_url)
    received = urlparse(actual or "")
    if (
        received.scheme != expected.scheme
        or received.netloc != expected.netloc
        or received.path != expected.path
    ):
        raise RuntimeError(
            f"LEGIS returned an unexpected URL: {actual!r}; "
            f"expected endpoint {expected.scheme}://{expected.netloc}{expected.path}"
        )
    body = response.get("body")
    if not isinstance(body, str) or not body.strip():
        raise RuntimeError("LEGIS returned an empty or invalid response body")
    if is_challenge(response):
        raise RuntimeError("LEGIS returned a Cloudflare challenge instead of data")
    return body


def validate_results_response(response: dict, expected_url: str) -> str:
    """Accept result cards or the site's explicit verified-empty marker."""
    body = _validate_endpoint(response, expected_url)
    soup = BeautifulSoup(body, "lxml")
    if soup.select(".lg-result-card"):
        return body
    if "NO RESULTS FOUND." in soup.get_text(" ", strip=True):
        return body
    raise RuntimeError(
        "Unrecognized LEGIS results response: neither result cards nor "
        "the explicit 'NO RESULTS FOUND.' marker were present"
    )


def validate_roster_response(response: dict, expected_url: str) -> dict:
    """Validate roster HTTP response and its expected JSON structure."""
    body = _validate_endpoint(response, expected_url)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"LEGIS roster returned malformed JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("LEGIS roster JSON must be an object")
    for key in ("authors", "committees"):
        if key not in data or not isinstance(data[key], list):
            raise RuntimeError(
                f"LEGIS roster JSON must contain a {key!r} array"
            )
    return data

def validate_profile_response(response: dict, expected_url: str) -> str:
    """Accept only a recognizable member profile at the requested endpoint."""
    body = _validate_endpoint(response, expected_url)
    soup = BeautifulSoup(body, "lxml")
    name_el = soup.select_one(".hm-show-name")
    if name_el is None or not name_el.get_text(" ", strip=True):
        raise RuntimeError(
            "Unrecognized LEGIS member profile response: "
            "a nonempty .hm-show-name element was not present"
        )
    return body
