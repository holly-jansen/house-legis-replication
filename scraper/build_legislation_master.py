import os
import json
from pathlib import Path
import csv


RAW = Path(os.environ.get("LEGISLATION_MASTER_RAW", "data/raw"))
OUT = Path(os.environ.get("LEGISLATION_MASTER_OUT", "data/derived"))


SERIES_FILES = {
    "HB": "house_{congress}.jsonl",
    "HR": "house_resolutions_{congress}.jsonl",
    "HCR": "house_concurrent_resolutions_{congress}.jsonl",
    "HJ": "house_joint_resolutions_{congress}.jsonl",
}


def read_jsonl(path):
    if not path.exists():
        return []

    records = []

    with path.open(encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()

            if not line:
                continue

            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as e:
                print(f"WARNING: invalid JSON in {path}, line {line_no}: {e}")

    return records


def normalize_record(rec, series):
    congress = int(rec["congress"])

    if series == "HB":
        legislation_no = rec["bill_no"]
        legislation_type = "HB"
    else:
        legislation_no = rec["legislation_no"]
        legislation_type = rec.get("legislation_type", series)

    rows = rec.get("rows") or {}

    measure_id = f"C{congress}_{legislation_no}"

    master = {
        "measure_id": measure_id,
        "congress": congress,
        "measure_type": legislation_type,
        "legislation_no": legislation_no,
        "significance": rec.get("significance"),
        "status_text": rec.get("status_text"),

        "session_no": rows.get("Session No."),
        "date_filed": rows.get("Date Filed"),
        "full_title": rows.get("Full Title"),
        "date_read": rows.get("Date Read"),
        "primary_referral": rows.get("Primary Referral"),
        "committee_actions": rows.get("Committee Actions"),
        "date_adopted": rows.get("Date Adopted"),
    }

    authors = []

    for author in rec.get("authors") or []:
        authors.append({
            "measure_id": measure_id,
            "congress": congress,
            "measure_type": legislation_type,
            "legislation_no": legislation_no,
            "author_seq": author.get("seq"),
            "author_name_raw": author.get("name"),
            "member_code": author.get("member_code"),
        })

    return master, authors


def write_csv(path, rows, fieldnames):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=fieldnames,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def main(raw_dir=None, out_dir=None, congress_start=8, congress_end=20):
    raw_dir = Path(raw_dir) if raw_dir is not None else RAW
    out_dir = Path(out_dir) if out_dir is not None else OUT
    out_dir.mkdir(parents=True, exist_ok=True)
    legislation = []
    authors = []

    for congress in range(congress_start, congress_end + 1):

        for series, filename_template in SERIES_FILES.items():

            path = raw_dir / filename_template.format(congress=congress)

            if not path.exists():
                print(f"[SKIP] C{congress} {series}: file not found")
                continue

            records = read_jsonl(path)

            print(
                f"[READ] C{congress} {series}: "
                f"{len(records):,} raw records"
            )

            for rec in records:
                master, author_rows = normalize_record(rec, series)

                legislation.append(master)
                authors.extend(author_rows)

    # ------------------------------------------------------------
    # CHECK FOR DUPLICATE MEASURES
    # ------------------------------------------------------------

    seen_measure_ids = set()
    duplicates = set()
    for row in legislation:
        measure_id = row["measure_id"]
        if measure_id in seen_measure_ids:
            duplicates.add(measure_id)
        else:
            seen_measure_ids.add(measure_id)

    if duplicates:
        print("\nERROR: duplicate measure_id values found:")
        for x in sorted(duplicates):
            print(" ", x)

        raise SystemExit(
            "Stopping. Resolve duplicate legislative records before proceeding."
        )

    # ------------------------------------------------------------
    # SORT
    # ------------------------------------------------------------

    legislation.sort(
        key=lambda x: (
            x["congress"],
            x["measure_type"],
            x["legislation_no"],
        )
    )

    authors.sort(
        key=lambda x: (
            x["congress"],
            x["measure_type"],
            x["legislation_no"],
            x["author_seq"] if x["author_seq"] is not None else 999999,
        )
    )

    # ------------------------------------------------------------
    # WRITE MASTER
    # ------------------------------------------------------------

    master_fields = [
        "measure_id",
        "congress",
        "measure_type",
        "legislation_no",
        "significance",
        "status_text",
        "session_no",
        "date_filed",
        "full_title",
        "date_read",
        "primary_referral",
        "committee_actions",
        "date_adopted",
    ]

    author_fields = [
        "measure_id",
        "congress",
        "measure_type",
        "legislation_no",
        "author_seq",
        "author_name_raw",
        "member_code",
    ]

    write_csv(
        out_dir / f"legislation_master_c{congress_start}_c{congress_end}.csv",
        legislation,
        master_fields,
    )

    write_csv(
        out_dir / f"legislation_authors_c{congress_start}_c{congress_end}.csv",
        authors,
        author_fields,
    )

    # ------------------------------------------------------------
    # SUMMARY
    # ------------------------------------------------------------

    print("\n" + "=" * 70)
    print("LEGISLATION MASTER")
    print("=" * 70)

    print(f"Total measures: {len(legislation):,}")
    print(f"Total author rows: {len(authors):,}")

    print("\nMeasures by congress and type:")

    counts = {}

    for row in legislation:
        key = (row["congress"], row["measure_type"])
        counts[key] = counts.get(key, 0) + 1

    for congress in range(congress_start, congress_end + 1):
        parts = []

        for series in ["HB", "HR", "HCR", "HJ"]:
            n = counts.get((congress, series), 0)
            parts.append(f"{series}={n:,}")

        print(f"C{congress}: " + " | ".join(parts))

    print("\nOutput:")
    print(out_dir / f"legislation_master_c{congress_start}_c{congress_end}.csv")
    print(out_dir / f"legislation_authors_c{congress_start}_c{congress_end}.csv")


if __name__ == "__main__":
    main()
