#!/usr/bin/env python3
"""nit-reader - turn an Indian tender notice (NIT) into one structured record.

Tender notices arrive as 40 to 100 page PDFs where the five numbers that decide
whether a bid is even possible (estimated cost, EMD, turnover bar, submission
deadline, opening time) sit in tables that look different on every portal.

This reads the notice text, pulls those fields out, and checks them against a
contractor profile. Output is JSON so it can feed a CRM, a sheet or an alert.

    python3 nit_reader.py samples_trim/nit_esic_warangal.txt
    python3 nit_reader.py tender.pdf --profile profile.json --json
    python3 nit_reader.py --selftest

PDF input needs pdftotext (poppler-utils) on PATH.
"""

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys

# ---------------------------------------------------------------- text cleanup


def load_text(path):
    """Read a tender as text. PDFs go through pdftotext."""
    if path.lower().endswith(".pdf"):
        if not shutil.which("pdftotext"):
            raise SystemExit("pdftotext is not installed; pass the .txt instead")
        out = subprocess.run(
            ["pdftotext", "-layout", path, "-"], capture_output=True, text=True
        )
        if out.returncode != 0:
            raise SystemExit("pdftotext failed: %s" % out.stderr.strip())
        return out.stdout
    with open(path, encoding="utf-8", errors="ignore") as fh:
        return fh.read()


def flatten(text):
    """One string per table row or paragraph, with the pipes and bold gone.

    Portal exports put label and value in the same row but in different cells,
    so '| | Name of Work | X |' has to read as 'Name of Work | X'.
    """
    lines = []
    for raw in text.splitlines():
        line = raw.replace("**", "").strip()
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            line = " | ".join([c for c in cells if c])
        if line:
            lines.append(line)
    return lines


def tidy(value):
    return value.strip().strip(".:-|\t ").strip()


def is_period(value):
    return bool(re.search(r"month|day|year|week", value, re.I)) and len(value) < 60


def is_percent_or_money(value):
    return "%" in value or money(value) is not None


# ------------------------------------------------------------------- extractors

MONEY = re.compile(r"(?:Rs\.?|INR|\u20b9)\s*([0-9][0-9,]*(?:\.\d{1,2})?)(?:\s*-\s*\d{2})?",
                   re.IGNORECASE)
DATE = re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{4})")
TIME = re.compile(r"(\d{1,2})[:.](\d{2})\s*(AM|PM|am|pm)?")


def money(text):
    """First rupee amount in the text, as an int. Indian grouping is stripped."""
    match = MONEY.search(text)
    if not match:
        return None
    digits = match.group(1).replace(",", "")
    try:
        return int(float(digits))
    except ValueError:
        return None


def first_date(text):
    """First dd.mm.yyyy (or dd/mm/yyyy) in the text, with time if it is there."""
    match = DATE.search(text)
    if not match:
        return None
    day, month, year = (int(match.group(i)) for i in (1, 2, 3))
    hour = minute = None
    rest = text[match.end():]
    clock = TIME.search(rest)
    if clock:
        hour, minute = int(clock.group(1)), int(clock.group(2))
        meridiem = (clock.group(3) or "").lower()
        if meridiem == "pm" and hour < 12:
            hour += 12
        if meridiem == "am" and hour == 12:
            hour = 0
    try:
        return dt.datetime(year, month, day, hour or 0, minute or 0)
    except ValueError:
        return None


# label -> how to pull the value out. Order matters: first hit with a usable
# value wins, because the same label repeats in the cover table and the index.
FIELDS = {
    "nit_no": (["notice inviting e-tender no", "nit no", "tender notice no"], tidy),
    "name_of_work": (["name of work"], tidy),
    "estimated_cost": (["estimated cost put to tender", "estimated cost", "estimated cost:-"],
                       money),
    "emd": (["earnest money deposit (emd)", "emd cost", "earnest money deposit",
             "earnest money"], money),
    "security_deposit": (["security deposit"],
                        lambda v: tidy(v) if is_percent_or_money(v) else None),
    "period": (["period of completion", "time allowed"],
               lambda v: tidy(v) if is_period(v) else None),
    "bid_start": (["date of start of bid submission"], first_date),
    "bid_end": (["last date & time for submission of bids", "last date & time of bid submission",
                 "last date & time of submission", "last date of submission of bid",
                 "last date and time for submission"], first_date),
    "technical_open": (["date & time of opening of technical bids",
                        "date and time of opening of technical bid",
                        "time & date of opening of bid"], first_date),
    "financial_open": (["date & time of opening of financial bids"], first_date),
    "pre_bid": (["date of pre bid meeting", "date ,time and address of pre bid meeting",
                 "pre bid meeting"], first_date),
}

DATE_FIELDS = {"bid_start", "bid_end", "technical_open", "financial_open", "pre_bid"}
MONEY_FIELDS = {"estimated_cost", "emd"}


def value_after(lines, labels, extractor, look_ahead=2, inline_only=False):
    """Scan for the label, then take the value from the same row or just after it.

    A row like 'Date & Time of Opening of Technical Bids | 15.06.2026, 11:00 AM'
    carries the value inline. Some layouts put the label in one column and the
    value in the next block, so a couple of following lines are allowed.
    """
    for index, line in enumerate(lines):
        low = line.lower()
        for label in labels:
            if label not in low:
                continue
            tail = line[low.index(label) + len(label):]
            window = [tail] if inline_only else [tail] + lines[index + 1:index + 1 + look_ahead]
            for candidate in window:
                found = extractor(candidate)
                if found not in (None, "", 0):
                    return found
    return None


def parse(text):
    lines = flatten(text)
    record = {}
    for field, (labels, extractor) in FIELDS.items():
        # Inline value first: a label row carries its own value in most portals.
        # Only fall back to the lines below it when no row in the document does,
        # which keeps an unrelated date from a footnote out of the deadline.
        record[field] = value_after(lines, labels, extractor, inline_only=True)
        if record[field] in (None, ""):
            record[field] = value_after(lines, labels, extractor, look_ahead=3)
    record["eligibility"] = eligibility(lines)
    record["source_lines"] = len(lines)
    return record


def eligibility(lines):
    """The money bars a bidder has to clear, where the notice states them."""
    found = {}
    for line in lines:
        low = line.lower()
        if "turnover" in low:
            amount = money(line)
            if amount:
                found.setdefault("turnover_required", amount)
        if "similar work" in low or "similar works" in low:
            amounts = [int(float(m.replace(",", ""))) for m in
                       re.findall(r"Rs\.?\s*([0-9][0-9,]*(?:\.\d{1,2})?)", line, re.I)]
            if amounts:
                found.setdefault("similar_work_values", amounts[:3])
        if "solvency" in low:
            amount = money(line)
            if amount:
                found.setdefault("solvency_required", amount)
    return found


# ----------------------------------------------------------------------- checks


def checks(record, profile, today):
    out = {}
    cost, emd = record.get("estimated_cost"), record.get("emd")
    if cost and emd:
        out["emd_percent_of_cost"] = round(emd * 100.0 / cost, 2)
    deadline = record.get("bid_end")
    if deadline:
        days = (deadline.date() - today).days
        out["days_to_deadline"] = days
        out["deadline_passed"] = days < 0
    if profile:
        turnover = profile.get("annual_turnover")
        need = record.get("eligibility", {}).get("turnover_required")
        if turnover and need:
            out["turnover_ok"] = turnover >= need
            out["turnover_shortfall"] = max(0, need - turnover)
        limit = profile.get("emd_limit")
        if limit and emd:
            out["emd_affordable"] = emd <= limit
        worked = profile.get("largest_similar_work")
        need_work = (record.get("eligibility", {}).get("similar_work_values") or [None])[0]
        if worked and need_work:
            out["similar_work_ok"] = worked >= need_work
    return out


# ------------------------------------------------------------------------ output


def rupee(amount):
    if amount is None:
        return "-"
    whole = "{:,}".format(amount).replace(",", "_").replace("_", ",")
    return "Rs " + whole


def summarise(record, check):
    rows = [
        ("NIT", record.get("nit_no") or "-"),
        ("Work", (record.get("name_of_work") or "-")[:110]),
        ("Estimated cost", rupee(record.get("estimated_cost"))),
        ("EMD", rupee(record.get("emd"))),
        ("Bid closes", record["bid_end"].strftime("%d %b %Y, %I:%M %p")
         if record.get("bid_end") else "-"),
        ("Technical opening", record["technical_open"].strftime("%d %b %Y, %I:%M %p")
         if record.get("technical_open") else "-"),
    ]
    if "days_to_deadline" in check:
        rows.append(("Days left", str(check["days_to_deadline"])))
    if "emd_percent_of_cost" in check:
        rows.append(("EMD as % of cost", "%.2f%%" % check["emd_percent_of_cost"]))
    if record.get("eligibility", {}).get("turnover_required"):
        rows.append(("Turnover bar", rupee(record["eligibility"]["turnover_required"])))
    width = max(len(label) for label, _ in rows)
    return "\n".join("%-*s  %s" % (width, label, value) for label, value in rows)


def to_json(record, check):
    def clean(value):
        if isinstance(value, dt.datetime):
            return value.isoformat()
        return value
    body = {k: clean(v) for k, v in record.items()}
    body["checks"] = check
    return json.dumps(body, indent=2, sort_keys=True)


# ---------------------------------------------------------------------- selftest

SAMPLES = {
    "samples_trim/nit_esic_warangal.txt": dict(
        estimated_cost=2670003, emd=53400, nit_no="10/2026-27/PMD/RO-HYD/TG/ARM/C-4",
        bid_end="2026-12-31T16:00:00", technical_open="2027-01-01T16:00:00"),
    "samples_trim/nit_moef_jorbagh.txt": dict(
        estimated_cost=6309958, emd=126199, bid_end="2026-03-27T00:00:00"),
    "samples_trim/nit_esic_sanathnagar.txt": dict(
        estimated_cost=41081968, emd=821639, bid_end="2026-06-12T15:00:00"),
}


def selftest():
    failures = 0
    here = os.path.dirname(os.path.abspath(__file__))
    for name, expected in SAMPLES.items():
        record = parse(load_text(os.path.join(here, name)))
        for field, want in expected.items():
            got = record.get(field)
            if isinstance(got, dt.datetime):
                got = got.isoformat()
            if got != want:
                failures += 1
                print("FAIL %s %s: got %r want %r" % (name, field, got, want))
    print("%d checks failed" % failures if failures else "all sample checks passed")
    return 1 if failures else 0


# -------------------------------------------------------------------------- cli


def batch(folder, profile, today):
    """Every tender in a folder, as CSV rows, soonest deadline first."""
    rows = []
    for name in sorted(os.listdir(folder)):
        if not name.lower().endswith((".txt", ".pdf")):
            continue
        record = parse(load_text(os.path.join(folder, name)))
        check = checks(record, profile, today)
        rows.append({
            "file": name,
            "nit_no": record.get("nit_no") or "",
            "work": (record.get("name_of_work") or "").replace(",", ";")[:120],
            "estimated_cost": record.get("estimated_cost") or "",
            "emd": record.get("emd") or "",
            "bid_end": record["bid_end"].strftime("%Y-%m-%d %H:%M") if record.get("bid_end") else "",
            "days_left": check.get("days_to_deadline", ""),
            "turnover_required": record.get("eligibility", {}).get("turnover_required", ""),
        })
    rows.sort(key=lambda row: (row["days_left"] == "", row["days_left"]
                               if isinstance(row["days_left"], int) else 10 ** 6))
    headers = ["file", "nit_no", "work", "estimated_cost", "emd", "bid_end",
               "days_left", "turnover_required"]
    print(",".join(headers))
    for row in rows:
        print(",".join(str(row[head]) for head in headers))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description="Turn an NIT into structured JSON.")
    parser.add_argument("path", nargs="?", help="tender .pdf or .txt")
    parser.add_argument("--profile", help="JSON file with annual_turnover, emd_limit, "
                                          "largest_similar_work")
    parser.add_argument("--batch", metavar="DIR", help="read every tender in a folder and "
                                                       "print one CSV row each, soonest first")
    parser.add_argument("--json", action="store_true", help="print the record as JSON")
    parser.add_argument("--today", help="YYYY-MM-DD to measure the deadline against")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    profile = None
    if args.profile:
        with open(args.profile, encoding="utf-8") as fh:
            profile = json.load(fh)
    today = (dt.date.fromisoformat(args.today) if args.today else dt.date.today())

    if args.batch:
        batch(args.batch, profile, today)
        return 0
    if not args.path:
        parser.error("give a tender file, --batch DIR, or --selftest")

    record = parse(load_text(args.path))
    check = checks(record, profile, today)
    print(to_json(record, check) if args.json else summarise(record, check))
    return 0


if __name__ == "__main__":
    sys.exit(main())
