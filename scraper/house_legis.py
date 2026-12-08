#!/usr/bin/env python3
"""Command-line interface for the Philippine House LEGIS replication project."""

from __future__ import annotations

import argparse
from pathlib import Path

from scraper import house, house_members, house_resolutions
from scraper.build_legislation_master import main as build_master


def add_browser_options(parser):
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--delay", type=float, default=2.1)
    parser.add_argument("--headless", action="store_true")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="house-legis",
        description="Collect and reproduce Philippine House LEGIS records.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # House bills
    p = sub.add_parser("collect-bills", help="Collect House bill records.")
    p.add_argument("--congress", type=int, required=True)
    p.add_argument("--start", type=int, default=1)
    p.add_argument("--end", type=int)
    p.add_argument("--batch-size", type=int, default=20)
    p.add_argument("--empty-batches-to-stop", type=int, default=50)
    p.add_argument("--max-bills", type=int)
    p.add_argument("--refresh-existing", action="store_true")
    add_browser_options(p)

    # Coauthor recovery
    p = sub.add_parser(
        "recover-coauthors",
        help="Run resumable member-search coauthor recovery only.",
    )
    p.add_argument("--congress", type=int, required=True)
    add_browser_options(p)

    # Other House legislative series
    p = sub.add_parser(
        "collect-series",
        help="Collect HR, HCR, or HJ records.",
    )
    p.add_argument("--congress", type=int, required=True)
    p.add_argument("--series", choices=["HR", "HCR", "HJ"], required=True)
    p.add_argument("--start", type=int, default=1)
    p.add_argument("--end", type=int)
    p.add_argument("--batch-size", type=int, default=20)
    p.add_argument("--empty-batches-to-stop", type=int, default=50)
    p.add_argument("--max-records", type=int)
    p.add_argument("--identifiers-file", type=Path)
    p.add_argument("--dry-run", action="store_true")
    add_browser_options(p)

    # Member profiles
    p = sub.add_parser(
        "collect-members",
        help="Collect House member profile records.",
    )
    p.add_argument("--limit", type=int)
    p.add_argument("--only-codes", nargs="+")
    p.add_argument("--delay", type=float, default=0.8)
    p.add_argument("--headless", action="store_true")
    p.add_argument("--data-dir", type=Path, default=Path("data"))

    # Build source CSVs
    p = sub.add_parser(
        "build-house-csvs",
        help="Build House bill, author, roster, and committee CSVs.",
    )
    p.add_argument(
        "--congresses",
        type=int,
        nargs="+",
        required=True,
    )
    p.add_argument("--data-dir", type=Path, default=Path("data"))

    p = sub.add_parser(
        "build-member-csvs",
        help="Build member profile and committee CSVs.",
    )
    p.add_argument("--data-dir", type=Path, default=Path("data"))

    # Build normalized four-series master
    p = sub.add_parser(
        "build-master",
        help="Build normalized legislation and author master CSVs.",
    )
    p.add_argument("--data-dir", type=Path, default=Path("data"))
    p.add_argument("--output-dir", type=Path, default=Path("data/derived"))
    p.add_argument("--first-congress", type=int, default=8)
    p.add_argument("--last-congress", type=int, default=20)

    return parser


def main():
    args = build_parser().parse_args()

    if args.command == "collect-bills":
        house.scrape(
            congress=args.congress,
            data_dir=args.data_dir,
            start=args.start,
            end=args.end,
            batch_size=args.batch_size,
            delay=args.delay,
            headless=args.headless,
            empty_batches_to_stop=args.empty_batches_to_stop,
            max_bills=args.max_bills,
            refresh_existing=args.refresh_existing,
        )

    elif args.command == "recover-coauthors":
        result = house.scrape(
            congress=args.congress,
            data_dir=args.data_dir,
            delay=args.delay,
            headless=args.headless,
            recover_coauthors=True,
        )
        if result and result.get("incomplete"):
            raise SystemExit("Coauthor recovery remains incomplete.")

    elif args.command == "collect-series":
        house_resolutions.scrape(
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

    elif args.command == "collect-members":
        house_members.scrape(
            data_dir=args.data_dir,
            delay=args.delay,
            headless=args.headless,
            limit=args.limit,
            only_codes=args.only_codes,
        )

    elif args.command == "build-house-csvs":
        house.build_csvs(args.congresses, args.data_dir)

    elif args.command == "build-member-csvs":
        house_members.build_csvs(args.data_dir)

    elif args.command == "build-master":
        build_master(
            raw_dir=args.data_dir / "raw",
            out_dir=args.output_dir,
            congress_start=args.first_congress,
            congress_end=args.last_congress,
        )


if __name__ == "__main__":
    main()
