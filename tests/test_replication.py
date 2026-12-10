import sys
from pathlib import Path

# Ensure tests import this standalone release package, not the parent project.
RELEASE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RELEASE_ROOT))

# Remove a parent-project scraper package if it was imported first.
for module_name in list(sys.modules):
    if module_name == "scraper" or module_name.startswith("scraper."):
        del sys.modules[module_name]

import csv
import json
from pathlib import Path

import pytest

from house_legis import build_parser
import scraper.build_legislation_master as master_builder
from scraper.build_legislation_master import normalize_record


def test_normalize_house_bill_and_author():
    record = {
        "congress": 8,
        "bill_no": "HB00010",
        "significance": "National",
        "status_text": "Pending",
        "rows": {
            "Session No.": "1",
            "Date Filed": "1987-07-27",
            "Full Title": "An Act Test",
            "Primary Referral": "Committee on Appropriations",
        },
        "authors": [
            {"seq": 1, "name": "TEST AUTHOR", "member_code": "001"}
        ],
    }

    master, authors = normalize_record(record, "HB")

    assert master["measure_id"] == "C8_HB00010"
    assert master["measure_type"] == "HB"
    assert master["legislation_no"] == "HB00010"
    assert master["full_title"] == "An Act Test"
    assert master["date_filed"] == "1987-07-27"

    assert len(authors) == 1
    assert authors[0]["measure_id"] == "C8_HB00010"
    assert authors[0]["author_seq"] == 1
    assert authors[0]["author_name_raw"] == "TEST AUTHOR"
    assert authors[0]["member_code"] == "001"


def test_normalize_non_bill_series():
    record = {
        "congress": 8,
        "legislation_no": "HR00064",
        "legislation_type": "HR",
        "rows": {"Full Title": "A Resolution"},
        "authors": [],
    }

    master, authors = normalize_record(record, "HR")

    assert master["measure_id"] == "C8_HR00064"
    assert master["measure_type"] == "HR"
    assert master["full_title"] == "A Resolution"
    assert authors == []


def write_jsonl(path: Path, records):
    with path.open("w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")


def test_build_master_from_all_four_series(tmp_path):
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "derived"
    raw_dir.mkdir()

    fixtures = {
        "house_8.jsonl": [{
            "congress": 8,
            "bill_no": "HB00010",
            "rows": {"Full Title": "Synthetic House Bill"},
            "authors": [
                {"seq": 1, "name": "TEST AUTHOR", "member_code": "001"}
            ],
        }],
        "house_resolutions_8.jsonl": [{
            "congress": 8,
            "legislation_no": "HR00064",
            "legislation_type": "HR",
            "rows": {"Full Title": "Synthetic House Resolution"},
            "authors": [],
        }],
        "house_concurrent_resolutions_8.jsonl": [{
            "congress": 8,
            "legislation_no": "HCR0001",
            "legislation_type": "HCR",
            "rows": {"Full Title": "Synthetic Concurrent Resolution"},
            "authors": [],
        }],
        "house_joint_resolutions_8.jsonl": [{
            "congress": 8,
            "legislation_no": "HJR0001",
            "legislation_type": "HJ",
            "rows": {"Full Title": "Synthetic Joint Resolution"},
            "authors": [],
        }],
    }

    for filename, records in fixtures.items():
        write_jsonl(raw_dir / filename, records)

    master_builder.main(
        raw_dir=raw_dir,
        out_dir=out_dir,
        congress_start=8,
        congress_end=8,
    )

    master_path = out_dir / "legislation_master_c8_c8.csv"
    authors_path = out_dir / "legislation_authors_c8_c8.csv"

    assert master_path.exists()
    assert authors_path.exists()

    with master_path.open(encoding="utf-8", newline="") as f:
        master = list(csv.DictReader(f))

    with authors_path.open(encoding="utf-8", newline="") as f:
        authors = list(csv.DictReader(f))

    assert len(master) == 4
    assert {row["measure_id"] for row in master} == {
        "C8_HB00010",
        "C8_HR00064",
        "C8_HCR0001",
        "C8_HJR0001",
    }
    assert len(authors) == 1
    assert authors[0]["member_code"] == "001"

    # Output is sorted by measure type and then legislation number.
    assert [row["measure_type"] for row in master] == [
        "HB", "HCR", "HJ", "HR"
    ]


def test_duplicate_measure_ids_stop_build(tmp_path):
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "derived"
    raw_dir.mkdir()

    duplicate_records = [
        {"congress": 8, "bill_no": "HB00010", "authors": []},
        {"congress": 8, "bill_no": "HB00010", "authors": []},
    ]
    write_jsonl(raw_dir / "house_8.jsonl", duplicate_records)

    with pytest.raises(SystemExit, match="Resolve duplicate"):
        master_builder.main(
            raw_dir=raw_dir,
            out_dir=out_dir,
            congress_start=8,
            congress_end=8,
        )

    assert not (out_dir / "legislation_master_c8_c8.csv").exists()
    assert not (out_dir / "legislation_authors_c8_c8.csv").exists()


def test_cli_registers_all_public_commands():
    parser = build_parser()
    subparsers_action = next(
        action
        for action in parser._actions
        if getattr(action, "choices", None) is not None
    )

    assert set(subparsers_action.choices) == {
        "collect-bills",
        "recover-coauthors",
        "collect-series",
        "collect-members",
        "build-house-csvs",
        "build-member-csvs",
        "build-master",
    }


def test_malformed_jsonl_stops_build_without_changing_outputs(tmp_path):
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "derived"
    raw_dir.mkdir()
    out_dir.mkdir()

    master_path = out_dir / "legislation_master_c8_c8.csv"
    authors_path = out_dir / "legislation_authors_c8_c8.csv"
    master_path.write_bytes(b"existing master output\n")
    authors_path.write_bytes(b"existing authors output\n")

    raw_path = raw_dir / "house_8.jsonl"
    raw_path.write_text(
        json.dumps({"congress": 8, "bill_no": "HB00010", "authors": []})
        + "\n"
        + '{"congress": 8, broken json}\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"house_8\.jsonl, line 2"):
        master_builder.main(
            raw_dir=raw_dir,
            out_dir=out_dir,
            congress_start=8,
            congress_end=8,
        )

    assert master_path.read_bytes() == b"existing master output\n"
    assert authors_path.read_bytes() == b"existing authors output\n"


def test_non_object_jsonl_record_stops_build_with_location(tmp_path):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "house_8.jsonl").write_text(
        json.dumps(["not", "an", "object"]) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(
        ValueError,
        match=r"house_8\.jsonl, line 1: expected a JSON object",
    ):
        master_builder.main(
            raw_dir=raw_dir,
            out_dir=tmp_path / "derived",
            congress_start=8,
            congress_end=8,
        )

def test_second_csv_commit_failure_restores_both_existing_outputs(
    tmp_path, monkeypatch
):
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "derived"
    raw_dir.mkdir()
    out_dir.mkdir()

    write_jsonl(
        raw_dir / "house_8.jsonl",
        [{"congress": 8, "bill_no": "HB00010", "authors": []}],
    )

    master_path = out_dir / "legislation_master_c8_c8.csv"
    authors_path = out_dir / "legislation_authors_c8_c8.csv"
    master_path.write_bytes(b"old master bytes\n")
    authors_path.write_bytes(b"old authors bytes\n")

    original_replace = master_builder.os.replace
    failed_commit = False

    def fail_second_commit(source, destination):
        nonlocal failed_commit
        source = Path(source)
        destination = Path(destination)

        if (
            destination == authors_path
            and source.suffix == ".tmp"
            and not failed_commit
        ):
            failed_commit = True
            raise OSError("simulated second-output replacement failure")

        return original_replace(source, destination)

    monkeypatch.setattr(master_builder.os, "replace", fail_second_commit)

    with pytest.raises(OSError, match="simulated second-output"):
        master_builder.main(
            raw_dir=raw_dir,
            out_dir=out_dir,
            congress_start=8,
            congress_end=8,
        )

    assert failed_commit
    assert master_path.read_bytes() == b"old master bytes\n"
    assert authors_path.read_bytes() == b"old authors bytes\n"
