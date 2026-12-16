#!/usr/bin/env python3
"""Weekly news aggregation prototype (task-0012 rev2, HUB-P12-R2-K6V4).

Usage:
    python3 weekly_summary.py INPUT_CSV START_DATE END_DATE

Reads a local UTF-8 CSV file with the exact header
``article_id,published_date,keyword,title,url`` and prints one JSON
object with the per-keyword counts and the unique total for the
inclusive 7-day period. Standard library only; no network access,
no file writes.
"""

import csv
import io
import json
import re
import sys
from datetime import date

EXPECTED_HEADER = ["article_id", "published_date", "keyword", "title", "url"]
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class InputError(Exception):
    """Raised when the input does not satisfy the specification."""


def parse_date(value, label):
    if not DATE_PATTERN.match(value):
        raise InputError(f"invalid {label}: {value!r} (expected YYYY-MM-DD)")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise InputError(f"invalid {label}: {value!r} (not a calendar date)")


def validate_csv_quotes(text):
    """Reject bare quotes that csv.reader(strict=True) would accept.

    A double quote is only allowed as the first character of a field,
    starting a quoted field. Inside a quoted field, a doubled quote
    is an escaped quote and commas and newlines are literal. After a
    closing quote, only a comma, a line ending (LF or CRLF), or EOF
    may follow.
    """
    index = 0
    length = len(text)
    field_start = True
    while index < length:
        char = text[index]
        if field_start and char == '"':
            index += 1
            closed = False
            while index < length:
                if text[index] == '"':
                    if index + 1 < length and text[index + 1] == '"':
                        index += 2
                        continue
                    index += 1
                    closed = True
                    break
                index += 1
            if not closed:
                raise InputError("malformed CSV: unterminated quoted field")
            if index >= length:
                break
            char = text[index]
            if char == ",":
                index += 1
                field_start = True
                continue
            if char == "\n":
                index += 1
                field_start = True
                continue
            if char == "\r":
                index += 1
                if index < length and text[index] == "\n":
                    index += 1
                field_start = True
                continue
            raise InputError(
                "malformed CSV: unexpected character after closing quote"
            )
        if char == '"':
            raise InputError(
                "malformed CSV: bare double quote in unquoted field"
            )
        if char == ",":
            index += 1
            field_start = True
            continue
        if char == "\n":
            index += 1
            field_start = True
            continue
        if char == "\r":
            index += 1
            if index < length and text[index] == "\n":
                index += 1
            field_start = True
            continue
        index += 1
        field_start = False


def load_rows(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise InputError(f"cannot read input file: {exc.strerror or exc}")
    if not raw:
        raise InputError("input file is empty")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise InputError("input file is not valid UTF-8")

    validate_csv_quotes(text)

    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        rows = list(reader)
    except csv.Error as exc:
        raise InputError(f"malformed CSV: {exc}")

    if not rows or rows[0] != EXPECTED_HEADER:
        raise InputError(
            "invalid header: expected " + ",".join(EXPECTED_HEADER)
        )

    records = []
    for line_number, row in enumerate(rows[1:], start=2):
        if len(row) != len(EXPECTED_HEADER):
            raise InputError(
                f"line {line_number}: expected {len(EXPECTED_HEADER)} "
                f"fields, got {len(row)}"
            )
        if any(field.strip() == "" for field in row):
            raise InputError(f"line {line_number}: blank required field")
        published = parse_date(row[1], f"published_date on line {line_number}")
        records.append((tuple(row), published))
    return records


def summarize(records, start, end):
    unique_rows = {}
    for row, published in records:
        if not (start <= published <= end):
            continue
        article_id = row[0]
        existing = unique_rows.get(article_id)
        if existing is None:
            unique_rows[article_id] = row
        elif existing != row:
            raise InputError(
                f"conflicting duplicate article_id in range: {article_id}"
            )

    counts_by_keyword = {}
    for row in unique_rows.values():
        keyword = row[2]
        counts_by_keyword[keyword] = counts_by_keyword.get(keyword, 0) + 1
    return counts_by_keyword, len(unique_rows)


def main(argv):
    if len(argv) != 4:
        print(
            "usage: python3 weekly_summary.py INPUT_CSV START_DATE END_DATE",
            file=sys.stderr,
        )
        return 2

    _, input_csv, start_text, end_text = argv
    try:
        start = parse_date(start_text, "start date")
        end = parse_date(end_text, "end date")
        if end < start:
            raise InputError("end date is before start date")
        if (end - start).days != 6:
            raise InputError("period must be exactly 7 inclusive days")

        records = load_rows(input_csv)
        counts_by_keyword, unique_total = summarize(records, start, end)
    except InputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    result = {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "counts_by_keyword": counts_by_keyword,
        "unique_total": unique_total,
    }
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
