# House LEGIS replication code

Code to collect, and to rebuild from raw files, records of the Philippine
House of Representatives from the House's official legislative information
system, LEGIS: <https://www.congress.gov.ph/legis>.

It collects four series of House measures (bills, resolutions, concurrent
resolutions and joint resolutions), recovers co-author associations that the
bill cards do not list, collects member profiles, and builds analysis-ready CSVs.
It contains no data: you collect the records yourself, and every collected page
or card is kept as raw JSONL/HTML so the construction steps can be re-run.

> **Status:** research code. Collection depends on the live LEGIS website,
> which can change or throttle requests. See [Known limitations](#known-limitations).

## Python package

`house-legis-replication` is a Python package for collecting and processing legislative records from the Philippine House of Representatives' Legislative Information System (LEGIS).

The package provides a command-line interface for collecting House bills, resolutions, member profiles, and committee records; recovering co-author associations through member searches; and building structured, analysis-ready CSV files from the collected records.

**Install from PyPI:**

```bash
python -m pip install house-legis-replication
```

For the test dependencies:

```bash
python -m pip install "house-legis-replication[test]"
```

The package installs the `house-legis` command. To see the available operations:

```bash
house-legis --help
```

For example, to collect House bills for the 19th Congress:

```bash
house-legis collect-bills --congress 19
```

**Package:** [house-legis-replication on PyPI](https://pypi.org/project/house-legis-replication/)

**Version:** 0.1.0

The package distributes the collection and processing code, not a pre-collected legislative dataset. Collection depends on the availability and behavior of the official LEGIS website. A locally installed version of Google Chrome is recommended because LEGIS may present Cloudflare challenges. See the repository documentation for installation details, recommended workflows, data organization, and known limitations.

## Requirements

* Python 3.10 or later (developed and tested with 3.12).
* **Google Chrome installed** is strongly recommended. LEGIS sits behind a
  Cloudflare challenge; the scraper drives your installed Chrome through
  Playwright. If Chrome is not found it falls back to Playwright's bundled
  Chromium, which the code comments report is often not accepted by the challenge.
* A display. Collection runs a visible browser window by default; `--headless`
  exists but the challenge may not clear.

## Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
python -m playwright install chromium     # fallback browser; installed Chrome is preferred
house-legis --help
```


## Data directory

All commands take `--data-dir` (default `data/`). Nothing in `data/` is meant to
be committed or shared (the repository tracks only `data/.gitkeep`).

| Path | Contents |
|---|---|
| `data/.chrome-profile/` | Persistent browser profile (keeps the Cloudflare clearance between runs). **Contains browser session data; never publish or share it.** |
| `data/raw/house_{N}.jsonl` | House bill cards, Congress N |
| `data/raw/house_resolutions_{N}.jsonl` | House resolutions (HR) |
| `data/raw/house_concurrent_resolutions_{N}.jsonl` | House concurrent resolutions (HCR) |
| `data/raw/house_joint_resolutions_{N}.jsonl` | House joint resolutions (HJR) |
| `data/raw/house_data_{N}.jsonl` | LEGIS member and committee roster for Congress N |
| `data/raw/house_{N}_coauthor_recovery.jsonl` | Append-only coauthor-recovery checkpoint (latest record per member wins) |
| `data/raw/house_{N}_member_search/` | Raw HTML of every member-search results page, `C{N}_{author_id}_page_{k}.html` |
| `data/raw/house_member_profiles.jsonl` | Member profile records |
| `data/reports/` | Run reports, e.g. identifiers a recovery run asked for but LEGIS did not return |
| `data/*.csv` | Output of `build-house-csvs` and `build-member-csvs` |
| `data/derived/` | Output of `build-master` |

## Commands

Run `house-legis <command> --help` for every option.

| Command | Purpose |
|---|---|
| `collect-bills` | Collect House bills (`HBnnnnn`) for one Congress |
| `recover-coauthors` | Recover co-author associations by member search (recovery only) |
| `collect-series` | Collect resolutions: `--series HR`, `HCR` or `HJ` (identifier prefix `HJR`) |
| `collect-members` | Collect member profile pages |
| `build-house-csvs` | Build bill, bill-author, roster and committee CSVs |
| `build-member-csvs` | Build member-profile and member-committee CSVs |
| `build-master` | Build normalized master legislation and author CSVs across the four series |

### collect-bills

```bash
house-legis collect-bills --congress 19
```

Requests bill numbers `HB00001`, `HB00002`, … in batches (`--batch-size`, default
20), paced by `--delay` seconds (default 2.1). Records already on disk are skipped,
so an interrupted run resumes. It also stores the Congress roster in
`data/raw/house_data_{N}.jsonl`, which the other commands rely on.

`--refresh-existing` re-fetches current cards for bills already collected, through a
resumable side file that replaces the base file only after every known bill was returned.

### collect-series

```bash
house-legis collect-series --congress 20 --series HR
house-legis collect-series --congress 20 --series HCR
house-legis collect-series --congress 20 --series HJ
```

`--identifiers-file ids.txt` (one identifier per line, `#` comments allowed; `HR` and
`HJ` only) requests exactly those identifiers and saves only exact matches;
`--dry-run` shows what would be found and writes nothing. Identifiers LEGIS did not
return are listed in `data/reports/`.

### recover-coauthors

```bash
house-legis recover-coauthors --congress 8 --delay 5
```

Run this after `collect-bills` for the same Congress. For each member in the LEGIS
author selector it runs the site's author search with the co-author flag, follows every
results page, and keeps the raw HTML. It does **not** re-enumerate bill numbers.

* Progress is checkpointed per member; re-running retries only members whose latest
  record is not `ok`. Repeat until it reports nothing incomplete (the command exits
  with an error while members remain).
* A member is marked complete only after every page was captured and validated; challenge
  pages, HTTP 403/429/503, unrecognised pages and pagination loops are recorded as errors.
* The site may throttle. The code rests after every 10 members (300 s) and cools down after
  a block; after 3 consecutive blocks it stops and can simply be re-run later.
  Tune with the environment variables `COAUTHOR_BATCH_SIZE` and `COAUTHOR_BATCH_REST_S`.
  These settings are what worked in our runs, not guarantees.
* `build-house-csvs` merges recovered associations into `house_bill_authors.csv`. Rows
  carry `source` (`card` or `recovered`), `selector_author_id` and `resolution`
  (`exact_id`, `unique_name`, `ambiguous_name`, `unresolved`); recovered rows have an empty `seq`.
  A selector id is mapped to a roster member code only by exact id or by a name that
  identifies exactly one roster member. Associations for bills that were not collected
  (for example resolutions) are reported, not added.

### collect-members, build-*

```bash
house-legis collect-members          # needs data/raw/house_data_*.jsonl
house-legis build-house-csvs --congresses 8 9 10
house-legis build-member-csvs
house-legis build-master --first-congress 8 --last-congress 20
```

Member profile pages exist only for members of the current Congress; codes of former
members return a not-found page and are recorded as such.

`build-master` reads the raw files listed above (it does not read the coauthor-recovery files), writes
`data/derived/legislation_master_c{first}_c{last}.csv` and
`legislation_authors_c{first}_c{last}.csv`, identifies each measure as
`C{congress}_{legislation_no}`, and **stops with an error if a measure id occurs twice**
instead of silently de-duplicating.

## Recommended workflow

1. `collect-bills` for each Congress (the first run opens Chrome; if Cloudflare shows a
   checkbox, click it).
2. `collect-series` for `HR`, `HCR`, `HJ` for each Congress that has them.
3. `recover-coauthors` for each Congress where the bill cards list only some authors; repeat until complete.
4. `collect-members`.
5. `build-house-csvs`, `build-member-csvs`, `build-master`.

## Tests

```bash
python -m pip install ".[test]"
python -m pytest -q
```

The tests never use the network or a real browser: Playwright is replaced by a fake LEGIS.
They check identifier formatting (including `HJR`), that `--max-bills` and `--max-records`
cannot be exceeded, that unrequested identifiers are never saved, that explicit-identifier
recovery saves only exact matches, that coauthor recovery skips bill enumeration, that the CLI
forwards `--series` unchanged, and the master builder.

## Known limitations

* **Enumeration is sequential.** Bill and resolution numbers are requested in order, and a
  run stops after `--empty-batches-to-stop` consecutive batches (default 50) return nothing. A
  longer gap in numbering would end a run early, and the code cannot prove that the last
  number it saw is the last one that exists. Check coverage of each Congress yourself.
* **`--end` is applied per batch.** Numbers are requested in whole batches, so a run can save
  records past `--end` (by up to `--batch-size` − 1 numbers).
* **`--max-bills` and `--max-records` cap how many *new* records are saved.** They are for
  smoke tests. With `--refresh-existing`, a small `--max-bills` makes the refresh incomplete
  and the run ends with an error.
* **Older Congresses list few authors on the bill card.** Recovery adds co-author
  associations found by member search; it was developed and checked against Congress 8.
* **The `build-master` author table is not a complete authorship record.** It reflects only
  the authors printed on each raw legislative card and does **not** include recovered
  coauthors. Recovered associations are available only through the separate
  `build-house-csvs` workflow (`house_bill_authors.csv`, bills only). Merging them into the
  master table is planned for a later version.
* **Live-site dependence.** LEGIS markup, Cloudflare behaviour and rate limits can change. If
  results look wrong, inspect the raw files first.
* Please keep request rates polite, and check the site's terms of use before collecting at scale.

## Citation

See [`CITATION.cff`](CITATION.cff) (GitHub shows a "Cite this repository" button from it).
A repository URL, release version and DOI will be added to that file when they exist. Please
also cite LEGIS (<https://www.congress.gov.ph/legis>) as the data source.

## License

MIT License. See [`LICENSE`](LICENSE). The license covers this code only; it does not grant any
rights in the records published on LEGIS.
