"""Shared helpers: text cleaning, JSONL raw store, CSV writing, polite pacing."""

from __future__ import annotations

import csv
import html
import json
import os
import sys
import tempfile
import time
from collections import OrderedDict
from pathlib import Path

# The LIS data contains Cyrillic homoglyphs from OCR/encoding issues
# (e.g. "AN ACТ" where Т is Cyrillic Te, not Latin T).
HOMOGLYPHS = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M",
    "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "Х": "X", "а": "a", "е": "e", "о": "o", "р": "p",
    "с": "c", "у": "y", "х": "x",
})


def clean_text(value) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = text.translate(HOMOGLYPHS)
    return " ".join(text.split())


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class Pace:
    """Simple rate limiter: at most one call per `delay` seconds."""

    def __init__(self, delay: float):
        self.delay = delay
        self._last = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        remaining = self._last + self.delay - now
        if remaining > 0:
            time.sleep(remaining)
        self._last = time.monotonic()


class RawStore:
    """Resumable JSONL store keyed by an id field.

    Discovery appends records. A complete refresh is collected in a sidecar,
    merged last-write-wins, then atomically replaces the base store. The JSONL
    files remain the source of truth; CSVs are rebuilt from them.
    """

    def __init__(self, path: Path, key: str):
        self.path = path
        self.key = key
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def existing_keys(self) -> set:
        keys = set()
        if self.path.exists():
            with self.path.open() as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        keys.add(json.loads(line)[self.key])
                    except (json.JSONDecodeError, KeyError):
                        continue
        return keys

    def append(self, record: dict) -> None:
        with self.path.open("a") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def iter_records(self):
        if not self.path.exists():
            return
        with self.path.open() as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)

    def merged_records(self, *other_stores: "RawStore") -> list[dict]:
        """Return last-write-wins records while preserving stable key order."""
        records: OrderedDict[object, dict] = OrderedDict()
        for store in (self, *other_stores):
            for record in store.iter_records():
                value = record.get(self.key)
                if value is not None:
                    records[value] = record
        return list(records.values())

    def replace_all(self, records: list[dict]) -> None:
        """Atomically replace the JSONL store after a complete refresh."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=self.path.parent,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for record in records:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_name, self.path)
        except Exception:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
            raise


def write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=fieldnames,
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(rows)
    log(f"wrote {path} ({len(rows)} rows)")
